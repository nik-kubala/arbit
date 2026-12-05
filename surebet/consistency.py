"""Zdieľaná cenová validácia a detekcia anomálií (WP1.5a/D7 + Wave 1 P3).

1. Zachováva existujúcu tieňovú kontrolu (`shadow()`, `exceeds()`, `ENFORCE`) pre spätnú kompatibilitu.
2. Pridáva zdieľanú evaluáciu cenových anomálií (`evaluate_price_anomalies()`):
   - `favourite_disagreement`: ≥20 p.b. rozdiel v de-vigovanej implicitnej pravdepodobnosti
     zarovnaných výsledkov (konfigurovateľný cez `PrematchFreshnessPolicy.favourite_disagreement_pp`,
     NIE 20 % ROI a BEZ stropu maximálneho ROI!).
   - `self_ladder_break`: porušenie monotónnosti rebríka čiar v rámci jednej stávkovky
     (napr. Over 2.5 lacnejší ako Over 3.5 — matematicky nemožná nekonzistencia).
   - `cross_line_dev`: anomália implicitnej pravdepodobnosti medzi susednými čiarami naprieč stávkovkami.
   - `ladder_shift_fit`: podozrenie na systematicky posunutú čiaru (napr. ±1 gól/bod na celom rebríku).
   - `high_profit_recheck`: prísnejšia požiadavka čerstvosti (15 s pri zisku ≥ 10 %), bez stropu ROI.
   - `kickoff_discrepancy` / `competition_conflict`: štrukturálne signály na cielenú revalidáciu.
   - Integrácia so sesterskými feedmi (`surebet.sister_feeds.check_sister_staleness`).

Všetky anomálie sú signály na cielenú revalidáciu (`requires_recheck=True`, dočasné pozdržanie
s dôvodovým kódom), NIKDY tiché vyhodenie príležitosti ani bezpodmienečný zákaz publikácie.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Mapping, Sequence

from .ingestion.freshness import PrematchFreshnessPolicy
from .markets import parse as parse_key
from .models import Event, Quote, Surebet
from . import sister_feeds
# schválené prahy (WP1.5c): vrstva "šport|fáza|počet rodín stávkoviek" -> prah max. odchýlky;
# prázdne, kým vlastník po kalibrácii (WP1.5b) prahy neschváli
ENFORCE: dict[str, float] = {}

_MAIN_MARKETS = ("h2h_regtime", "h2h")


def _price(price) -> float | None:
    if isinstance(price, (int, float)) and math.isfinite(price) and price > 1:
        return float(price)
    return None


def shadow(ev, fam=None) -> dict | None:
    """Tienový záznam hlavného trhu k jednému zápasu; None, ak sa nedá porovnať (menej než 2 rodiny).

    `fam` = funkcia rodiny stávkovky (arbitrage.book_family); None = každá stávkovka je sama rodinou.
    """
    market = next((m for m in _MAIN_MARKETS if ev.markets.get(m)), None)
    if market is None:
        return None
    outs = ev.markets[market]
    outcomes = [o for o in ("home", "draw", "away") if outs.get(o)]
    if len(outcomes) < 2:
        return None
    fam = fam or (lambda b: b)
    best: dict[str, dict[str, float]] = {}
    for o in outcomes:
        for q in outs[o]:
            p = _price(q.price)
            if p is not None:
                d = best.setdefault(fam(q.bookmaker), {})
                d[o] = max(d.get(o, 0.0), p)
    books = sorted(f for f, d in best.items() if len(d) == len(outcomes))
    if len(books) < 2:
        return None
    # de-vig: 1/kurz / súčet 1/kurz rodiny = implicitná pravdepodobnosť bez marže stávkovky
    inv = {f: sum(1 / best[f][o] for o in outcomes) for f in books}
    probs = {f: {o: (1 / best[f][o]) / inv[f] for o in outcomes} for f in books}
    max_dev = max_log = 0.0
    for o in outcomes:
        # Medián po vynechaní i: v raz zoradenom poli preskoč jeho pozíciu.
        ordered = sorted(probs[f][o] for f in books)
        lo, hi = (len(ordered) - 2) // 2, (len(ordered) - 1) // 2
        for i, p in enumerate(ordered):
            a = ordered[lo + (i <= lo)]
            ref = a if lo == hi else (a + ordered[hi + (i <= hi)]) / 2
            max_dev = max(max_dev, abs(p - ref))
            if 0 < p < 1 and 0 < ref < 1:
                max_log = max(max_log, abs(math.log(p / (1 - p))
                                           - math.log(ref / (1 - ref))))
    return {"market": market, "stratum": f"{ev.sport}|{'live' if ev.live else 'prematch'}|{len(books)}",
            "books": books, "max_dev": round(max_dev, 6), "max_log": round(max_log, 6),
            "probs": {f: {o: round(probs[f][o], 4) for o in outcomes} for f in books}}


def exceeds(rec: dict | None) -> bool:
    """WP1.5c: odchýlka nad schváleným prahom vrstvy -> demote na PROVISIONAL (price_inconsistent)."""
    thr = ENFORCE.get(rec["stratum"]) if rec else None
    return thr is not None and rec["max_dev"] > thr


# ---------- Wave 1 (P3): Zdieľaná detekcia cenových anomálií ----------
# Audit a adaptácia mechanizmov z referenčného `arb.js`:
# - `dropIncoherent` / `flippedFavourite` / `pairingDoubts`: nahradené konfigurovateľným
#   spúšťačom `favourite_disagreement` (≥20 p.b. no-vig implied probability gap, bez auto-rejectu).
# - `selfLadderBreak`: adaptované ako deterministická kontrola monotónnosti vlastného rebríka.
# - `crossLineDev` + `ladderShiftFit`: adaptované ako diagnostický + recheck signál bez tichého mazania.
# - `dropStale`: nahradené Wave 0 `PrematchFreshnessPolicy` (30 s / 15 s) + `sister_feeds` (C9).
# - Žiadny pevný strop maximálneho ROI!

DEFAULT_FAVOURITE_DISAGREEMENT_PP = 20.0
DEFAULT_CROSS_LINE_DEV_PP = 18.0
DEFAULT_SHIFT_ERR = 0.03
DEFAULT_SHIFT_MIN_POINTS = 2
DEFAULT_KICKOFF_ANOMALY_SEC = 1800.0


@dataclass(frozen=True)
class PriceAnomalyReport:
    """Výsledok zdieľanej cenovej validácie pre jednu arbitrážnu príležitosť."""
    requires_recheck: bool
    requires_review: bool = False
    reasons: tuple[str, ...] = ()
    diagnosis: str = "none"
    max_prob_diff_pp: float = 0.0
    ladder_breaks: tuple[dict, ...] = ()
    cross_line_anomalies: tuple[dict, ...] = ()
    shifted_line: dict | None = None
    sister_results: tuple[dict, ...] = ()
    details: Mapping[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "requires_recheck": self.requires_recheck,
            "requires_review": self.requires_review,
            "reasons": list(self.reasons),
            "diagnosis": self.diagnosis,
            "max_prob_diff_pp": round(self.max_prob_diff_pp, 2),
            "ladder_breaks": list(self.ladder_breaks),
            "cross_line_anomalies": list(self.cross_line_anomalies),
            "shifted_line": self.shifted_line,
            "sister_results": list(self.sister_results),
            "details": dict(self.details),
        }


def _book_no_vig_for_market(ev: Event, market_key: str, fam=None) -> dict[str, dict[str, float]]:
    """De-vigované implicitné pravdepodobnosti všetkých kompletných stávkoviek na danom trhu."""
    outs = (ev.markets or {}).get(market_key)
    if not outs:
        return {}
    outcomes = [o for o, qs in outs.items() if qs]
    if len(outcomes) < 2:
        return {}
    fam = fam or (lambda b: b)
    best: dict[str, dict[str, float]] = {}
    for o in outcomes:
        for q in outs[o]:
            p = _price(q.price)
            if p is not None:
                d = best.setdefault(fam(q.bookmaker), {})
                d[o] = max(d.get(o, 0.0), p)
    out: dict[str, dict[str, float]] = {}
    for b, d in best.items():
        if len(d) < len(outcomes):
            continue
        inv = sum(1.0 / d[o] for o in outcomes)
        if inv > 0 and math.isfinite(inv):
            out[b] = {o: (1.0 / d[o]) / inv for o in outcomes}
    return out


def favourite_disagreement_pp(ev: Event, market_key: str | None = None, *, fam=None) -> tuple[float, dict]:
    """Maximálny rozdiel (v percentuálnych bodoch, 0–100) de-vigovanej implicitnej pravdepodobnosti
    pre zarovnané výsledky rovnakého trhu naprieč stávkovkami (vrátane prípadov otočeného favorita).

    Vráti `(max_diff_pp, detail_dict)`. Ak má menej než 2 stávkovky kompletný trh, skúsi aj hlavný trh.
    """
    candidates = [market_key] if market_key else []
    for m in _MAIN_MARKETS:
        if m not in candidates and (ev.markets or {}).get(m):
            candidates.append(m)
    best_pp = 0.0
    best_info: dict = {}
    for mk in candidates:
        if not mk:
            continue
        probs = _book_no_vig_for_market(ev, mk, fam=fam)
        books = sorted(probs)
        if len(books) < 2:
            continue
        outcomes = sorted(next(iter(probs.values())))
        for i, ba in enumerate(books):
            for bb in books[i + 1:]:
                for o in outcomes:
                    pa = probs[ba].get(o)
                    pb = probs[bb].get(o)
                    if pa is None or pb is None:
                        continue
                    diff_pp = abs(pa - pb) * 100.0
                    if diff_pp > best_pp:
                        fav_a = max(probs[ba], key=probs[ba].get)
                        fav_b = max(probs[bb], key=probs[bb].get)
                        best_pp = diff_pp
                        best_info = {
                            "market": mk,
                            "outcome": o,
                            "book_a": ba,
                            "book_b": bb,
                            "prob_a": round(pa, 4),
                            "prob_b": round(pb, 4),
                            "diff_pp": round(diff_pp, 2),
                            "fav_a": fav_a,
                            "fav_b": fav_b,
                            "flipped_favourite": fav_a != fav_b,
                        }
        if best_info:
            break
    return best_pp, best_info


def _collect_ladders(ev: Event, base_family: str, period: str) -> dict[str, dict[float, dict[str, float]]]:
    """Zozbiera rebrík čiar pre každú stávkovku: `{book: {line: {outcome: no_vig_prob}}}`."""
    ladders: dict[str, dict[float, dict[str, float]]] = {}
    for mk in (ev.markets or {}):
        p = parse_key(mk)
        if p.family != base_family or p.period != period or p.line is None:
            continue
        probs = _book_no_vig_for_market(ev, mk)
        for book, omap in probs.items():
            ladders.setdefault(book, {})[float(p.line)] = omap
    return ladders


def self_ladder_breaks(ev: Event, market_key: str, *, tolerance: float = 0.015) -> list[dict]:
    """Deteguje porušenie monotónnosti vlastného rebríka čiar u tej istej stávkovky.

    Pre totals (over/under): vyššia čiara L2 > L1 musí mať P(over, L2) <= P(over, L1) + tol.
    Pre spreads (home/away): vyšší handicap pre home (L2 > L1, t. j. +1.5 > +0.5) musí mať
    P(home, L2) >= P(home, L1) - tol.
    """
    p = parse_key(market_key)
    if p.line is None or p.family not in ("totals", "ah", "spreads", "team_totals_home", "team_totals_away"):
        return []
    ladders = _collect_ladders(ev, p.family, p.period)
    breaks: list[dict] = []
    is_total = "totals" in p.family
    for book, lines in sorted(ladders.items()):
        ordered = sorted(lines)
        for l1, l2 in zip(ordered, ordered[1:]):
            if is_total:
                p1 = lines[l1].get("over")
                p2 = lines[l2].get("over")
                if p1 is not None and p2 is not None and p2 > p1 + tolerance:
                    breaks.append({
                        "bookmaker": book, "family": p.family, "period": p.period,
                        "line_low": l1, "line_high": l2,
                        "prob_low": round(p1, 4), "prob_high": round(p2, 4),
                        "reason": "over_prob_increased_with_higher_line",
                    })
            else:
                p1 = lines[l1].get("home")
                p2 = lines[l2].get("home")
                if p1 is not None and p2 is not None and p2 < p1 - tolerance:
                    breaks.append({
                        "bookmaker": book, "family": p.family, "period": p.period,
                        "line_low": l1, "line_high": l2,
                        "prob_low": round(p1, 4), "prob_high": round(p2, 4),
                        "reason": "home_spread_prob_decreased_with_higher_line",
                    })
    return breaks


def detect_cross_line_and_shift(
    ev: Event,
    market_key: str,
    *,
    cross_line_dev_pp: float = DEFAULT_CROSS_LINE_DEV_PP,
    shift_err: float = DEFAULT_SHIFT_ERR,
) -> tuple[list[dict], dict | None]:
    """Deteguje krížové odchýlky čiar a podozrenie na posunutý rebrík (`ladderShiftFit`).

    Nikdy nemaže príležitosť; vracia štruktúrované dôkazy na rozlíšenie posunutej čiary
    od skutočného cenového rozdielu.
    """
    p = parse_key(market_key)
    if p.line is None or p.family not in ("totals", "ah", "spreads", "team_totals_home", "team_totals_away"):
        return [], None
    ladders = _collect_ladders(ev, p.family, p.period)
    books = sorted(ladders)
    if len(books) < 2:
        return [], None
    key_out = "over" if "totals" in p.family else "home"
    anomalies: list[dict] = []
    shift_hit: dict | None = None
    for i, ba in enumerate(books):
        la = ladders[ba]
        for bb in books[i + 1:]:
            lb = ladders[bb]
            common = sorted(set(la) & set(lb))
            # 1. Odchýlka na rovnakých čiarach naprieč rebríkom
            same_errs = []
            for ln in common:
                pa, pb = la[ln].get(key_out), lb[ln].get(key_out)
                if pa is not None and pb is not None:
                    diff_pp = abs(pa - pb) * 100.0
                    same_errs.append(abs(pa - pb))
                    if diff_pp >= cross_line_dev_pp:
                        anomalies.append({
                            "book_a": ba, "book_b": bb, "family": p.family, "line": ln,
                            "prob_a": round(pa, 4), "prob_b": round(pb, 4),
                            "diff_pp": round(diff_pp, 2),
                        })
            # 2. Test systematického posunu rebríka o delta ∈ {-2, -1, -0.5, +0.5, +1, +2}
            if len(common) >= DEFAULT_SHIFT_MIN_POINTS and same_errs:
                mean_zero = sum(same_errs) / len(same_errs)
                if mean_zero >= shift_err * 2.0:
                    best_delta = None
                    best_err = mean_zero
                    for delta in (-2.0, -1.0, -0.5, 0.5, 1.0, 2.0):
                        errs = []
                        for ln, oa in la.items():
                            shifted = lb.get(round(ln + delta, 4))
                            if shifted is None:
                                continue
                            pa, pb = oa.get(key_out), shifted.get(key_out)
                            if pa is not None and pb is not None:
                                errs.append(abs(pa - pb))
                        if len(errs) >= DEFAULT_SHIFT_MIN_POINTS:
                            me = sum(errs) / len(errs)
                            if me < best_err and me <= shift_err:
                                best_err = me
                                best_delta = delta
                    if best_delta is not None and shift_hit is None:
                        shift_hit = {
                            "book_a": ba, "book_b": bb, "family": p.family, "period": p.period,
                            "shift_delta": best_delta,
                            "unshifted_mean_err": round(mean_zero, 4),
                            "shifted_mean_err": round(best_err, 4),
                        }
    return anomalies, shift_hit


def evaluate_price_anomalies(
    sb: Surebet,
    *,
    now: float,
    policy: PrematchFreshnessPolicy | None = None,
    sister_relations: Sequence[sister_feeds.SisterFeedRelation] = sister_feeds.DEFAULT_RELATIONS,
    suspended_observations: Mapping[tuple[str, str, str], float] | None = None,
    fam=None,
) -> PriceAnomalyReport:
    """Zdieľaná vyhodnocovacia brána cenových anomálií (Wave 1 P3 + C9).

    Nikdy neaplikuje pevný strop maximálneho ROI a nikdy automaticky nezahodí príležitosť.
    Vráti `PriceAnomalyReport(requires_recheck=..., reasons=..., diagnosis=...)`, na základe
    ktorého `publication` / Scanner vyžiada novú cielenú konfirmáciu (`force_fresh=True`).
    """
    pol = policy or PrematchFreshnessPolicy()
    reasons: list[str] = []
    details: dict[str, object] = {}

    # 1. Favourite disagreement (>=20 p.b. no-vig implied probability gap)
    max_pp, fav_info = favourite_disagreement_pp(sb.event, sb.market, fam=fam)
    if pol.favourite_disagreement_is_anomaly(max_pp / 100.0):
        reasons.append("favourite_disagreement")
        details["favourite_disagreement"] = fav_info

    # 2. Monotónnosť vlastného rebríka (selfLadderBreak)
    lbreaks = self_ladder_breaks(sb.event, sb.market)
    if lbreaks:
        reasons.append("self_ladder_break")

    # 3. Krížové anomálie čiar a posunutý rebrík (crossLineDev / ladderShiftFit)
    xanoms, shifted = detect_cross_line_and_shift(sb.event, sb.market)
    if shifted is not None:
        reasons.append("suspected_shifted_line")
    elif xanoms:
        reasons.append("cross_line_anomaly")

    # 4. Vysoký zdanlivý zisk -> prísnejšia čerstvosť (bez ROI stropu!)
    if (not sb.event.live
            and isinstance(sb.profit_pct, (int, float))
            and math.isfinite(sb.profit_pct)
            and sb.profit_pct >= pol.high_profit_threshold_pct):
        reasons.append("high_profit_recheck")
        details["profit_pct"] = round(float(sb.profit_pct), 4)
        details["high_profit_threshold_pct"] = pol.high_profit_threshold_pct
    # 4b. Vysoké ROI >= 20 % -> zostáva viditeľné, ale automaticky ide do Review Queue a dodatočnej revalidácie
    # (oddelené od 10 % high_profit_recheck aj od 20 p.b. favourite_disagreement)
    if not sb.event.live and pol.requires_high_roi_review(sb.profit_pct):
        reasons.append("high_roi_review")
        details["profit_pct"] = round(float(sb.profit_pct), 4)
        details["high_roi_review_threshold_pct"] = pol.high_roi_review_threshold_pct

    # 5. Materiálny rozdiel výkopu medzi členmi skupiny
    proof = sb.event.identity_proof
    if proof is not None:
        dt = float(getattr(proof, "anchor_dt_sec", 0.0) or 0.0)
        if dt >= DEFAULT_KICKOFF_ANOMALY_SEC:
            reasons.append("kickoff_discrepancy")
            details["kickoff_dt_sec"] = round(dt, 1)

    # 6. Sesterské feedy (C9 staleSister — Tipos/Synottip a rozšíriteľné páry)
    sis_res = sister_feeds.check_sister_staleness(
        sb.event, sb.legs, sb.market, now=now,
        relations=sister_relations,
        suspended_observations=suspended_observations,
    )
    for r in sister_feeds.triggered_reasons(sis_res):
        if r not in reasons:
            reasons.append(r)

    # Určenie najpravdepodobnejšej diagnózy
    if shifted is not None:
        diagnosis = "suspected_shifted_line"
    elif lbreaks:
        diagnosis = "ladder_monotonicity_break"
    elif any(r.triggered for r in sis_res):
        diagnosis = "sister_newer_lower_price"
    elif "favourite_disagreement" in reasons:
        diagnosis = "favourite_disagreement"
    elif "cross_line_anomaly" in reasons:
        diagnosis = "cross_line_anomaly"
    elif "kickoff_discrepancy" in reasons:
        diagnosis = "kickoff_discrepancy"
    elif "high_roi_review" in reasons:
        diagnosis = "high_roi_review"
    elif "high_profit_recheck" in reasons:
        diagnosis = "high_profit_recheck"
    else:
        diagnosis = "none"

    requires_review = any(
        r in ("high_roi_review", "suspected_shifted_line", "self_ladder_break")
        for r in reasons
    )
    return PriceAnomalyReport(
        requires_recheck=bool(reasons),
        requires_review=requires_review,
        reasons=tuple(reasons),
        diagnosis=diagnosis,
        max_prob_diff_pp=max_pp,
        ladder_breaks=tuple(lbreaks),
        cross_line_anomalies=tuple(xanoms),
        shifted_line=shifted,
        sister_results=tuple(r.to_dict() for r in sis_res),
        details=details,
    )
