"""Publikačná brána: overí, že tip stojí na overenej identite skupiny a na presných natívnych kurzoch.

`validate()` nemení klasifikáciu ani settlement. Nastaví `identity_verified` (False pri každom odmietnutí,
True až po poslednej kontrole) a pri úspechu aj `identity_valid_until` = najbližší zdroj, register,
vek kurzu alebo začiatok zápasu, dokedy overenie platí.

Dôkaz skupiny dodáva matcher (`EventIdentityProof`, `verify_event_group`, `verified_orientation`).
Tu sa navyše kontroluje, že každá noha ukazuje na presný objekt kurzu v zlúčenom zápase aj v natívnej
snímke člena, že transformácia trhu sedí (prehodené strany, čiara, obdobie, tímové roly, kríženia),
že token spojitosti súhlasí a – ak volajúci dodá `current` – že aktuálny stav zdroja má ten istý trh
a výber, význam, cenu, čerstvosť a poradie strán.
"""
from __future__ import annotations

import json
import math
from collections.abc import Mapping

from . import identity, matcher
from .arbitrage import leg_market, valid_price
from .ingestion import bridge
from .ingestion.contract import CLOCK_AHEAD_SEC, OPEN, market_confirmed_at, selection_stamp
from .markets import swapped_key, swapped_outcome
from . import consistency
from .ingestion.freshness import PrematchFreshnessPolicy

_SCANNER_POLICY: list = []                      # lazy cache efektívnej politiky scannera (bookmakers.json / predvolená)


def prematch_policy() -> PrematchFreshnessPolicy:
    """Efektívna PREMATCH publikačná politika scannera: `defaults.freshness` z bookmakers.json,
    inak zabudované predvolené hodnoty (30 s publikácia, 15 s pri zisku ≥ 10 %). Chybná konfigurácia
    publikáciu nevypne – použije sa predvolená politika (fail-closed voči starým kurzom)."""
    if not _SCANNER_POLICY:
        pol = None
        try:
            from .bookmaker_config import load_bookmaker_config
            pol = load_bookmaker_config().defaults_freshness
        except Exception:  # noqa: BLE001 – chýbajúca/chybná konfigurácia = predvolená politika
            pol = None
        _SCANNER_POLICY.append(pol if pol is not None else PrematchFreshnessPolicy())
    return _SCANNER_POLICY[0]



def delivery_id(sb) -> str:
    """Kľúč správy nezávisí od nevybratých členov ani od ponuky trhov."""
    native = sorted({(leg.bookmaker, leg.quote.ref) for leg in sb.legs})
    return sb.event.identity_proof.instance + "|" + json.dumps(native, separators=(",", ":"))


def validate_current(bets, evidence, max_age, store, *, policy: PrematchFreshnessPolicy | None = None,
                     anomalies=None) -> bool:
    """Všetky zobrazené príležitosti musia byť platné v tom istom stave lokálneho store.
    PREMATCH vždy cez publikačnú politiku čerstvosti (`policy`, predvolene scanner politiky
    z bookmakers.json). `anomalies(key)` vráti `(report, first_ts)` pre uložené
    vynútené revalidácie (ROI ≥ 20 % a ďalšie anomálie): report sa rešpektuje, kým nohy
    nie sú potvrdené po čase jeho prvého spozorovania."""
    import time

    pol = prematch_policy() if policy is None else policy
    with store.read_lock():
        now = time.time()
        decisions = {}
        for sb in bets:
            report, after = None, None
            if anomalies is not None and not sb.event.live:
                hit = anomalies(f"{sb.event.id}|{sb.market}")
                if hit is not None:
                    report, after = hit
            if _validate(sb, evidence, now, max_age, current=store.authoritative_fixture, decisions=decisions,
                         policy=pol, anomaly_report=report, freshly_confirmed_after=after) is not None:
                return False
            if not matcher.current_cohort(sb.event, evidence, now, store.identity_candidates):
                sb.identity_verified, sb.identity_valid_until = False, None
                return False
    return True


def validate(sb, evidence, now: float, max_age: float | None = None, *, current=None,
             policy: PrematchFreshnessPolicy | None = None,
             anomaly_report: consistency.PriceAnomalyReport | None = None,
             freshly_confirmed_after: float | None = None) -> str | None:
    """Overí tip; None = overený. Inak vráti dôvod odmietnutia (stabilný snake_case kľúč).
    `current(bookmaker, source, fixture_id, now, *, market_id) -> (Fixture, deadline, token) | None`
    vráti autoritatívnu kópiu pre trh; None = len natívna snímka (offline testy).

    Wave 1 (C2/P3): ak je zadaný `policy` (`PrematchFreshnessPolicy`), aplikuje
    publikačnú bránu čerstvosti (v unified režime 30 s, resp. 15 s pri zisku ≥ 10 %).
    Ak `anomaly_report` vyžaduje recheck (`requires_recheck=True`), príležitosť sa
    pozdrží (`pending_recheck:<reasons>`), kým všetky nohy nie sú čerstvo potvrdené
    po `freshly_confirmed_after` (alebo priamo v `current` s novším `confirmed_at`).
    Po čerstvom potvrdení a splnení povinných kontrol sa príležitosť POVAŽUJE ZA PLATNÚ
    aj pri otočenom favoritovi alebo vysokom zisku (žiadny ROI strop).
    """
    return _validate(sb, evidence, now, max_age, current=current, decisions={}, policy=policy,
                     anomaly_report=anomaly_report, freshly_confirmed_after=freshly_confirmed_after)


def _validate(sb, evidence, now, max_age, *, current, decisions, policy, anomaly_report,
              freshly_confirmed_after) -> str | None:
    # Scanner PREMATCH publikácia: politika čerstvosti sa aplikuje vždy (výslovná z testov/vlny,
    # inak efektívna scanner politika z bookmakers.json / predvolená). LIVE politika je mimo tejto vrstvy.
    if policy is None and not sb.event.live:
        policy = prematch_policy()
    sb.identity_verified = False
    sb.identity_valid_until = None
    if not isinstance(now, (int, float)) or not math.isfinite(now):
        return "now_invalid"
    proof = sb.event.identity_proof
    native_map = getattr(proof, "native", None)
    instance = getattr(proof, "instance", None)
    if not isinstance(native_map, dict) or len(native_map) < 2 or not isinstance(instance, str) or not instance:
        return "identity_unverified"
    if not matcher.verify_event_group(sb.event, evidence):
        return "identity_group_unverified"
    if not sb.legs:
        return "no_legs"
    effective_max_age = max_age
    if policy is not None and not sb.event.live and max_age is not None and policy.mode == "unified_300s":
        # Strop TTL prispieva do `identity_valid_until` len z jednotného režimu volajúceho;
        # publikačná čerstvosť (30/15 s) je okamžitá brána (`check_publish_freshness` nižšie),
        # nie skrátenie platnosti overenia identity.
        effective_max_age = min(max_age, policy.publish_age_limit(sb.profit_pct))
    limits: list[float] = []
    until = _registry_until(proof)
    if until is not None:
        limits.append(until)
    if not sb.event.live:
        start = sb.event.start
        if start is None or start.utcoffset() is None or not math.isfinite(start.timestamp()):
            return "event_invalid"
        kickoff = sb.event.native_start if sb.event.native_start is not None else start.timestamp()
        if kickoff <= now:
            return "started"
        limits.append(kickoff)
    contexts = set(proof.contexts) if current is not None else None
    leg_ages: list[float] = []
    leg_confirmed: list[float] = []
    clock_ahead = policy.clock_ahead_sec if not sb.event.live and current is not None else CLOCK_AHEAD_SEC
    for leg in sb.legs:
        why, more, confirmed = _leg(sb, leg, native_map, evidence, now, effective_max_age, current, decisions,
                                    contexts, clock_ahead)
        if why:
            return why
        limits.extend(more)
        leg_ages.append(now - confirmed)
        leg_confirmed.append(confirmed)
    if not all(math.isfinite(x) for x in limits):
        return "event_invalid"
    if limits and min(limits) <= now:
        return "identity_expired"            # vypršanie validity má prednosť pred okamžitou čerstvosťou
    if policy is not None and not sb.event.live:
        if not leg_ages or len(leg_ages) != len(sb.legs):
            return "missing_confirmed_at"
        for age in leg_ages:
            ok, why_pol = policy.check_publish_freshness(
                age_sec=age, trusted_confirmation=True, profit_pct=sb.profit_pct,
            )
            if not ok:
                return why_pol or "quote_stale"
    # vrátia dočasný blokovací kód `pending_recheck` na cielenú revalidáciu.
    if anomaly_report is not None and anomaly_report.requires_recheck:
        if freshly_confirmed_after is None:
            return "pending_recheck"
        if not leg_confirmed or min(leg_confirmed) <= freshly_confirmed_after:
            return "pending_recheck"
    sb.identity_valid_until = min(limits) if limits else None
    sb.identity_verified = True
    return None

def native_fields(leg) -> dict:
    """JSON polia natívneho pôvodu nohy (source/fixture/market_id/selection_id/trace/expires) alebo {}."""
    q = leg.quote
    raw = (q.trace or "").split("|") if q is not None else ()
    if q is None or not q.ref or len(raw) != 3 or not all(raw):
        return {}
    return {"source": raw[0], "fixture": q.ref, "market_id": raw[1], "selection_id": raw[2],
            "trace": q.trace, "expires": q.expires}


def _registry_until(proof) -> float | None:
    """Najbližšia expirácia overených riadkov registra, na ktorých dôkaz stojí."""
    limits = []
    for sig in (getattr(proof, "signatures", None) or {}).values():
        for record in getattr(sig, "records", ()):
            valid = getattr(record, "valid_until", None)
            if valid is not None and math.isfinite(valid):
                limits.append(valid)
    return min(limits) if limits else None


def _leg(sb, leg, native_map, evidence, now: float, max_age: float | None, current, decisions: dict,
         contexts, clock_ahead: float = CLOCK_AHEAD_SEC):
    """(dôvod odmietnutia | None, limity platnosti, čas potvrdenia nohy)."""
    q = leg.quote
    if q is None:
        return "leg_unquoted", (), None
    raw = (q.trace or "").split("|")
    if len(raw) != 3 or not all(raw) or not q.ref:
        return "quote_provenance", (), None
    src, market_id, selection_id = raw
    if (not valid_price(q.price) or not math.isfinite(q.price)
            or leg.bookmaker != q.bookmaker or leg.price != q.price):
        return "leg_mismatch", (), None
    if not (isinstance(leg.stake, (int, float)) and math.isfinite(leg.stake)):
        return "leg_mismatch", (), None
    if not (isinstance(q.updated, (int, float)) and math.isfinite(q.updated)):
        return "quote_undated", (), None
    # So zdrojom (`current`) rozhoduje aktuálny stav: rovnaký token spojitosti a cena + novšie potvrdenie
    # toho istého trhu. Zamrznuté q.expires/q.updated nesú lehotu zdroja z času exportu a výpočet ~30 s.
    if current is None and q.expires is not None and (not math.isfinite(q.expires) or now > q.expires):
        return "quote_stale", (), None
    if current is None and max_age is not None and now - q.updated > max_age:
        return "quote_stale", (), None
    key = leg_market(sb.market, leg.outcome)          # trh zlúčeného zápasu, v ktorom noha leží
    if not any(x is q for x in sb.event.markets.get(key, {}).get(leg.outcome, ())):
        return "quote_not_merged", (), None
    native = native_map.get(f"{q.bookmaker}:{q.ref}")
    if native is None:
        return "native_missing", (), None
    if native.identity_conflict:
        return "native_conflict", (), None
    if native.identity_source != (q.bookmaker, src) and current is None:
        return "native_provenance", (), None
    orientation = matcher.verified_orientation(sb.event, native, evidence)
    if orientation is None:
        return "orientation_unverified", (), None
    nkey, nout = key, leg.outcome
    if orientation == "swapped":
        nkey, nout = swapped_key(nkey), swapped_outcome(key, leg.outcome)
    if native.markets:                               # snímka, z ktorej tip vznikol: presný objekt kurzu
        if not any(x is q for x in native.markets.get(nkey, {}).get(nout, ())):
            return "native_provenance", (), None
    elif current is None:
        return "native_missing", (), None            # dôkaz bez kurzov nemá čím dosvedčiť pôvod
    if current is None:
        limits = [] if q.expires is None else [q.expires]
        if max_age is not None:
            limits.append(q.updated + max_age)
        return None, tuple(limits), float(q.updated)
    why, more, at = _current(native, q, src, market_id, selection_id, key, leg.outcome,
                             orientation, contexts, evidence, now, max_age, current, decisions,
                             bool(getattr(sb.event.identity_proof, "fixture_scoped", False)), clock_ahead)
    return (why, (), None) if why else (None, more, at)


class _FixtureDecisions:
    """Rozhodnutia pre jedinú natívnu snímku a čas jedného čítania."""

    def __init__(self, fx, now):
        self.fx = fx
        self.rows = {r[0].id: r for r in bridge._decide(fx, now)}
        self.historical: bool | None = None


def _historical_market(market, *, legacy_cdp: bool) -> bool:
    """Formát prezrádzajú aj pozastavené výbery a výbery s dočasne skrytou cenou."""
    for cell in market.selections:
        extra = cell.extra
        if (type(extra) is not dict and not isinstance(extra, Mapping)) or "confirmed_at" in extra:
            return False
        if "cdp" in extra:
            cdp = extra["cdp"]
            if (not legacy_cdp or not isinstance(cdp, Mapping) or cdp.get("legacy") is not True
                    or cdp.get("request_started_at") is not None):
                return False
    return True


def _prematch_confirmation(fx, market, selection, now: float, clock_ahead: float, *,
                           decisions: _FixtureDecisions | None = None) -> tuple[float | None, str | None]:
    """C2: skorší čas striktného potvrdenia trhu a dôkazu presného výberu.

    Čas trhu sám stačí pri zdrojovom zápase bez moderných pečiatok alebo pri explicitnom
    legacy CDP bez moderného dôkazu v jeho trhu. Čas prijatia nedokazuje začiatok požiadavky a po
    kompaktnej delte môže zostať starý; kontrolujeme iba platnosť a posun do budúcnosti.
    """
    at, _ = market_confirmed_at(fx, market, strict=True)
    extra = selection.extra
    if at is None or not isinstance(extra, Mapping):
        return None, "native_unconfirmed"
    cdp = None
    if "cdp" in extra:
        cdp = extra["cdp"]
        if not isinstance(cdp, Mapping) or type(cdp.get("legacy", False)) is not bool:
            return None, "native_unconfirmed"
        if cdp.get("legacy"):
            if not _historical_market(market, legacy_cdp=True):
                return None, "native_unconfirmed"
            for key in ("confirmed_at", "captured_at"):
                if key not in cdp:
                    continue
                captured = cdp[key]
                if type(captured) not in (int, float) or not 0 < captured <= now + CLOCK_AHEAD_SEC:
                    return None, "native_unconfirmed"
                if captured - now > clock_ahead:
                    return None, "clock_ahead"
            return at, None
    elif "confirmed_at" not in extra:
        if not _historical_market(market, legacy_cdp=False):
            return None, "native_unconfirmed"
        # Chýbajúca posledná pečiatka trhu nesmie zmeniť formát zápasu. Iný trh
        # môže iba vylúčiť historický formát, nikdy neposkytuje čas vybraného kurzu.
        if decisions is not None and decisions.fx is not fx:
            decisions = None
        historical = decisions.historical if decisions is not None else None
        if historical is None:
            historical = all(_historical_market(m, legacy_cdp=True) for m in fx.markets if m is not market)
            if decisions is not None:
                decisions.historical = historical
        if not historical:
            return None, "native_unconfirmed"
        return at, None
    stamp = selection_stamp(selection)
    if stamp is None:
        return None, "native_unconfirmed"
    if cdp is not None and "request_started_at" in cdp:
        # Kompaktné potvrdenie môže posunúť iba confirmed_at, pôvodná kotva ostáva.
        started = cdp["request_started_at"]
        if type(started) not in (int, float) or not 0 < started <= stamp:
            return None, "native_unconfirmed"
    if stamp > now + CLOCK_AHEAD_SEC:
        return None, "native_clock_ahead"
    # Minimum nesmie zakryť budúci čas ani pri prísnejšej politike skenera.
    if max(at, stamp) - now > clock_ahead:
        return None, "clock_ahead"
    return min(at, stamp), None


def _current(native, q, src, market_id, selection_id, key, outcome, orientation, contexts, evidence,
             now: float, max_age: float | None, current, decisions: dict, _fx_flag: bool = False,
             clock_ahead: float = CLOCK_AHEAD_SEC):
    """Aktuálny stav zdroja: hlavička, spojitosť, trh a výber v poradí strán aktuálneho zápasu.
    -> (dôvod | None, limity platnosti, aktuálne potvrdenie nohy)."""
    hit = current(q.bookmaker, src, q.ref, now, market_id=market_id)
    if not hit:
        return "native_unavailable", (), None
    fx, deadline = hit[0], hit[1]
    token = hit[2] if len(hit) > 2 else None
    if token is None or q.continuity is None:
        # shortcut: bez tokenu spojitosti nevieme odlíšiť ten istý stav od re-addu s rovnakými kurzami
        return "continuity_unverified", (), None
    if token != q.continuity:
        return "continuity_changed", (), None
    limits: list[float] = []
    if deadline is not None:
        if not math.isfinite(deadline) or now > deadline:
            return "native_stale", (), None
        limits.append(deadline)
    why = bridge._fixture_reason(fx, now)
    if why:
        return f"native_{why}", (), None
    head = bridge.native_event(fx, q.bookmaker, src)
    if head is None or head.identity_conflict:
        return "native_header", (), None
    if fx.id != q.ref or fx.live != native.live or fx.sport != native.sport:
        return "native_header", (), None
    original = identity.fixture_evidence(native, evidence, fixture_proof=_fx_flag)
    present = identity.fixture_evidence(head, evidence, fixture_proof=_fx_flag)
    if original is None or present is None or (_fx_flag and original != present):
        return "native_header", (), None
    rel = matcher._verified_orientation(original, present)
    if (rel is None or (present.competition and original.competition and present.competition != original.competition)
            or any(dict(original.refs).get(ns, ref) != ref for ns, ref in present.refs)):
        return "native_header", (), None
    score = matcher._norm_score(head.score)
    if head.live and score is not None and (score[::-1] if rel == "swapped" else score) != matcher._norm_score(native.score):
        return "native_header", (), None
    contexts.intersection_update(present.contexts)
    if not contexts:
        return "carrier_unverified", (), None
    limits.extend(record.valid_until for record in present.records if record.valid_until is not None)
    flip = rel != orientation                        # skupina -> natívny člen -> aktuálny stav
    ckey, cout = (swapped_key(key), swapped_outcome(key, outcome)) if flip else (key, outcome)
    # Ani spojitosť ani rovnosť Fixture nerozlišujú zmenu samotného Selection.extra.
    source_key = (q.bookmaker, src, q.ref)
    snapshot = decisions.get(source_key)
    if snapshot is None or snapshot.fx is not fx:
        snapshot = decisions[source_key] = _FixtureDecisions(fx, now)
    row = snapshot.rows.get(market_id)
    if row is None:
        return "native_missing", (), None
    if row[2]:
        return f"native_{row[2]}", (), None
    if row[1] != ckey:
        return "native_semantics", (), None
    market = row[0]
    selection = next((s for s in market.selections if s.id == selection_id), None)
    if selection is None:
        return "native_missing", (), None
    if selection.status != OPEN or selection.role != cout:
        return "native_semantics", (), None
    if selection.price is None or not valid_price(selection.price) or selection.price != q.price:
        return "native_price", (), None
    # PREMATCH vyžaduje explicitné potvrdenie; LIVE politika ostáva mimo tejto brány.
    if fx.live:
        at = market.confirmed_at or fx.confirmed_at
    else:
        at, why = _prematch_confirmation(fx, market, selection, now, clock_ahead, decisions=snapshot)
        if why:
            return why, (), None
    if not math.isfinite(at):
        return "native_invalid", (), None
    if not fx.live and at < q.updated:
        return "native_confirmation_older", (), None
    if max_age is not None:
        if now - at > max_age:
            return "native_stale", (), None
        limits.append(at + max_age)
    limits.append(at + (market.max_age or fx.max_age))
    return None, tuple(limits), float(at)
