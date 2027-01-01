"""Trvalá história príležitostí arbitráže: logicky oddelené dráhy A (produkcia) a B (tieň) Inspectora
a producent `scanner` v jednom SQLite súbore (rovnaká infraštruktúra ako história zmien). Legacy tabuľky
`runs` a `opps` (19 stĺpcov) ostávajú nezmenené kvôli rollbacku; nad nimi sú aditívne tabuľky `episodes`
a `transitions`: jeden stabilný kľúč = jedna skupina, jeden výskyt (`since` = začiatok aktívneho obdobia)
= jedna epizóda s nemenným prvým snapshotom a len významnými prechodmi (vzhľad, zmena zisku, revalidácia,
koniec). História sa nikdy nepreriedi: retencia (`retain_*`) ostáva len v konfigurácii/štatistikách,
`prune()` už nič nemaže. Zápis pod rezervou voľného miesta sa vynechá, počíta (`skipped`, viditeľný cez
`health`) a nikdy sa ticho nestrácajú DB chyby — `write()` po rollbacku výnimku propaguje volajúcemu.

Jeden proces = jedna inštancia viazaná na producenta (`producer="inspector"`/`"scanner"`): pri otvorení
uzatvára ako prerušené len vlastné aktívne epizódy (stĺpce aj JSON payload, vrátane riadkov poškodených
starým kódom, ktorý opravoval len stĺpce); cudzie živé riadky nikdy. Na prvom otvorení sa staré riadky
`opps` bez epizódy importujú ako epizódy `origin="legacy_import"` (raz, `history_meta`); riadky dráhy
`scanner` sa importujú ako producent `scanner`, nikdy nie ako Inspector. Úprimný limit importu: prežil
len posledný snapshot, skoršie zmeny zisku/revalidácie sa nedajú rekonštruovať.

Čítanie: zoznam epizód (`episodes()`) nikdy nenačítava snapshoty (len metadáta + zhrnutia prechodov);
plné snapshoty patria len detailu (`episode()`, po stranách prechodov).
"""
from __future__ import annotations

import json
import logging
import math
from contextlib import contextmanager, nullcontext
import os
import shutil
import sqlite3
import statistics
import threading
import time
import uuid
import zlib
import urllib.parse

log = logging.getLogger("surebet.inspector")
PRUNE_SEC = 60.0
PAGE_MAX = 1000
LEVEL = 6
MIN_PREP_SAMPLES = 5
_INIT_MIN_TIMEOUT = 5.0          # minimum SQLite busy/connect timeout (sec) during init/migration & RO snapshots
_VALID_PREP_STATUSES = ("prepared", "accepted", "aborted", "expired", "odds_changed", "cancelled")
_ATTEMPT_SOURCES = frozenset({"attempt", "/attempt", "prefill_attempt", "prefill"})
_REASONS = {"inspector": "Inspector sa reštartoval počas aktívneho výskytu",
            "scanner": "Scanner sa reštartoval počas aktívneho výskytu"}
class _DiskGuardRetry(RuntimeError):
    """Forced recovery Inspectora odložená disk-guardom; volajúci (outbox) ju retryuje."""


_EMPTY_META = {"profile": {"name": None, "version": None, "digest": None}, "config_revision": None,
               "input": {"seq": None, "digest": None, "at": None}}
_NOTIFIER_LABEL = None


def _market_leg_label(market: str, outcome: str, sport: str, home: str, away: str):
    global _NOTIFIER_LABEL
    if _NOTIFIER_LABEL is None:
        from ..notifier import _label
        _NOTIFIER_LABEL = _label
    return _NOTIFIER_LABEL(market, outcome, sport, home, away)


def _decode(data) -> dict:
    """Záznam je zlib-komprimovaný JSON (≈5× menší); staršie riadky boli čistý text."""
    return json.loads(zlib.decompress(data) if isinstance(data, bytes) else data)


def _safe_decode(data) -> dict:
    try:
        return _decode(data)
    except Exception:
        return {}


def _phase(rec: dict) -> str:
    live = rec.get("live")
    if live is None and isinstance(rec.get("event"), dict):
        live = rec["event"].get("live")
    return "live" if live else "prematch"


def _live(rec: dict):
    live = rec.get("live")
    if live is None and isinstance(rec.get("event"), dict):
        live = rec["event"].get("live")
    return None if live is None else (1 if live else 0)


def _market(rec: dict) -> str:
    """Kanonický trh (`sb.market`), nikdy preložený label. Producent ho dáva ako `market`/`market_key`."""
    return str(rec.get("market_key") or rec.get("canonical_market") or rec.get("market") or "")


_LEG_FIELDS = ("bookmaker", "source", "outcome", "fixture", "market_id", "selection_id")


def group_key(rec: dict) -> str:
    """Stabilná identita príležitosti naprieč dráhami/profilmi/producentmi: kanonický JSON trhu, fázy a
    zoradených presných natívnych nôh (stávkovka, zdroj, výsledok, zápas, trh, výber). Len ak sú úplné
    všetky nohy; inak úzki fallback viazaný na kľúč záznamu a čiastočné nohy (bez miešania rôznych kľúčov)."""
    tuples, complete = [], True
    for leg in rec.get("legs") or ():
        vals = [str(leg.get(f) or "") for f in _LEG_FIELDS]
        tuples.append(vals)
        complete = complete and all(vals)
    market, phase = _market(rec), _phase(rec)
    if tuples and complete:
        return json.dumps([market, phase, sorted(tuples)], ensure_ascii=False, separators=(",", ":"))
    return json.dumps(["fallback", str(rec.get("key") or ""), market, phase, sorted(tuples)],
                      ensure_ascii=False, separators=(",", ":"))


def _profit(rec: dict):
    return rec.get("profit") if rec.get("profit") is not None else rec.get("profit_pct")


def _fingerprint(rec: dict) -> str:
    """Odtlačok významných natívnych polí: presné nohy (stávkovka/výsledok/zápas/trh/výber) s cenou a
    vkladom + prípadná alokácia. Swap cien pri rovnakom ROI/profite je iný odtlačok; identický repeat nie."""
    legs = []
    for leg in rec.get("legs") or ():
        legs.append([str(leg.get(f) or "") for f in _LEG_FIELDS] +
                    [leg.get("price"), leg.get("stake")])
    payload = {"legs": sorted(legs, key=lambda x: json.dumps(x, default=str)),
               "alloc": rec.get("allocation")}
    if rec.get("settlement") is not None or rec.get("settlement_status") is not None:
        payload["settlement"] = [rec.get("settlement"), rec.get("settlement_status")]
    if rec.get("settlement_tiers"):
        payload["settlement_tiers"] = rec["settlement_tiers"]
    rv = rec.get("revalidation")
    if isinstance(rv, dict) and rv.get("post_refresh_legs"):
        payload["verdict"] = [rv.get("status"), rv.get("cause")]
        payload["post_refresh"] = sorted(
            ([str(l.get(f) or "") for f in _LEG_FIELDS] + [l.get("price"), l.get("updated"), l.get("status")]
             for l in rv["post_refresh_legs"] if isinstance(l, dict)),
            key=lambda x: json.dumps(x, default=str))
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)


def _pub_verified(rec: dict):
    """Tri-state publikácie: True len z explicitného signálu producenta po bráne; None = neznáme.
    Nikdy sa neodvodzuje z `identity_verified` (historické riadky ostávajú None)."""
    v = rec.get("publication_verified")
    return True if v is True else False if v is False else None


def _meaningful(rec: dict) -> tuple:
    """To, čo rozhoduje o významnom prechode (vrátane revalidácie); opakovaný rovnaký záznam je dedup."""
    rv = rec.get("revalidation") or {}
    ek, ec = _end_kind(rec)
    return (rec.get("state") or "active", _profit(rec), rec.get("reason"), bool(rec.get("censored")),
            bool(rec.get("identity_verified")), bool(rec.get("identity_provisional")),
            rv.get("status"), rv.get("confirmed_profit"), rv.get("completed_at"), ek, ec,
            _fingerprint(rec), _pub_verified(rec))


END_KINDS = ("expired", "ended", "rejected")
# R8 exact backfill znak: producer (arb.py _terminal_reason fallback) pri konci zapísal
# end_cause='unknown' + kind='ended' + presný SKTEXT nižšie, keď kombinácia v aktuálnom
# skene absentuje. Presný dôvod PRítomnej informovanosti bez hádania PREČO absentuje:
_SCAN_ABSENT_REASON = ("kombinácia už nie je v aktuálnom skene; "
                       "bez priameho merania zisku/ceny príčina nie je známa")
SCAN_ABSENT_CAUSE = "scan_combination_absent"
# R10 (prod #4354-57): presné Scanner outcome príčiny po refreshi. Producer
# (scanner_arb_history) ich píše priamo ako end_cause; archív ich mapuje na
# kind rovnako ako Inspector cesty — stale → expired, ostatné → ended.
PRICE_MOVED_CAUSE = "price_moved_unprofitable"
REVALIDATION_STALE_CAUSE = "revalidation_stale"
REVALIDATION_TIMEOUT_CAUSE = "revalidation_timeout"
_SCANNER_ABSENT_REASON = ("Scanner už kombináciu v tomto skene nenašiel; "
                          "bez priameho merania ceny/zisku príčina nie je známa.")
_END_EXPIRED = {"identity_expired", "quote_stale", "native_stale", "started", "quote_expired", "over_age",
                REVALIDATION_STALE_CAUSE}
_END_ENDED = {"native_unavailable", PRICE_MOVED_CAUSE, REVALIDATION_TIMEOUT_CAUSE, SCAN_ABSENT_CAUSE}


def _interrupted_rec(rec: dict, last, reason: str) -> dict:
    """Kanonická interrupted projekcia: bez zvyškov end_kind/end_cause/cause, invalid_at = last."""
    return {**{k: v for k, v in rec.items() if k not in ("end_kind", "end_cause", "cause")},
            "state": "interrupted", "invalid_at": last, "reason": reason}

def _strip_end_fields(rec: dict) -> dict:
    """Odstráni zvyškové end_kind/end_cause/cause (interrupted záznam ich nikdy nenesie)."""
    return {k: v for k, v in rec.items() if k not in ("end_kind", "end_cause", "cause")}

def _canon_read(state, rec: dict) -> dict:
    """Kanonická read projekcia: SQL state/kind je autoritatívny. Keď SQL hovorí interrupted,
    dekódovaný snapshot nesmie niesť stale end_kind/end_cause/cause (bez ohľadu na jeho vlastný
    state); inak sa vracia nezmenený. Nikdy sa nezapisuje — čistí len pohľad, nie dôkazný blob."""
    if state == "interrupted" and rec:
        return _strip_end_fields(rec)
    return rec

def _scan_absent(ec, reason, kind) -> bool:
    """Presný R8/R10 znak (pozorovaný fakt neprítomnosti v skene): stĺpcový dôvod 'unknown'
    + kind 'ended' + presný fallback TEXT (Inspector alebo Scanner znenie). Inak False —
    nikdy hádanie z textu."""
    return ec == "unknown" and kind == "ended" and reason in (_SCAN_ABSENT_REASON, _SCANNER_ABSENT_REASON)


def _read_cause(ec, reason, kind):
    return SCAN_ABSENT_CAUSE if _scan_absent(ec, reason, kind) else ec


def _canon_blob_read(state, rec: dict) -> dict:
    """Read projekcia snapshotu: interrupted strip + scan-absent prepis cause len
    pri presnom znaku v samotnom blobe. Nikdy sa nezapisuje."""
    rec = _canon_read(state, rec)
    if (rec and (rec.get("state") or "active") == "invalid"
            and _scan_absent(rec.get("end_cause") or rec.get("cause"),
                             rec.get("reason"), rec.get("end_kind") or "ended")):
        rec = {**rec, "end_cause": SCAN_ABSENT_CAUSE}
        rec.pop("cause", None)
    return rec


def _end_kind(rec: dict) -> tuple[str | None, str | None]:
    """(end_kind, end_cause) zo STABILNEJ príčiny producenta; nikdy zo slovenského `reason`.
    Priorita: explicitné `end_kind` > mapovanie `end_cause`/`cause` > 'ended' (disappeared/close).
    `interrupted` nikdy neniesie end_kind/cause (aj so zvyškovými poľami z aktívneho záznamu)."""
    if (rec.get("state") or "active") == "active":
        return None, None          # aktívne záznamy nenesú end_kind/cause (inak padá dedup)
    if rec.get("state") == "interrupted":
        return None, None
    cause = rec.get("end_cause") or rec.get("cause")
    explicit = rec.get("end_kind")
    if explicit in END_KINDS:
        return explicit, (str(cause) if cause else None)
    if cause:
        c = str(cause)
        if c in _END_EXPIRED or c.endswith("_stale") or c.endswith("_expired"):
            return "expired", c
        if c in _END_ENDED:
            return "ended", c
        return "rejected", c
    if rec.get("state") and rec.get("state") != "active":
        return "ended", None
    return None, None


def _kind(prev: tuple, cur: tuple) -> str:
    if cur[0] != prev[0]:
        if cur[0] == "interrupted":
            return "interrupted"
        return "invalidated" if cur[0] != "active" else "state_changed"
    # A new price clears the old proof; detection alone isn't a revalidation.
    if cur[6] != "detected" and cur[6:9] != prev[6:9]:
        return "revalidated"
    if cur[1] != prev[1]:
        return "profit_changed"
    return "state_changed"


def _event_view(rec: dict) -> dict:
    ev = rec.get("event")
    if isinstance(ev, dict) and ("home" in ev or "away" in ev):
        return ev
    return {"home": rec.get("home"), "away": rec.get("away"), "league": rec.get("league"),
            "sport": rec.get("sport"), "start": rec.get("start"), "live": rec.get("live"),
            "score": rec.get("score"), "clock": rec.get("clock")}


def _sport(rec: dict):
    ev = rec.get("event") if isinstance(rec.get("event"), dict) else {}
    return ev.get("sport") or rec.get("sport")


def _books(rec: dict) -> str:
    return "|" + "|".join(sorted({str(l.get("bookmaker")) for l in rec.get("legs") or () if l.get("bookmaker")})) + "|"


def _search(rec: dict) -> str:
    ev = _event_view(rec)
    return " ".join(str(x) for x in (ev.get("home"), ev.get("away"), ev.get("league"), ev.get("sport"),
                                     rec.get("market"), _market(rec), rec.get("label")) if x).lower()


def _econ_num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) \
        and v == v and abs(v) != float("inf") else None


def _econ_usable_basis(basis, worst) -> bool:
    # legs_only ignoruje nepokryté stavy (skutočná výplata 0) → nikdy € zisk;
    # full_win_floor s nulovou/nezistenou výplatou takisto nie je ekonomika.
    if basis == "legs_only":
        return False
    if basis == "full_win_floor":
        w = _econ_num(worst)
        return w is not None and w > 0
    return basis in ("market_outcomes", "cross_states")


def _econ_blocked(rec: dict, rv: dict) -> bool:
    """Snapshot nikdy nesmie niesť € ekonomiku, keď jeho vlastné polia hovoria,
    že identita je explicitne neplatná (v akomkoľvek stave, aj active),
    revalidácia je zneplatnená, alebo je vyhodnotenie preukázane
    nekompatibilné. Chýbajúce identity pole (None, historické riadky)
    samotné neblokuje. Rejected sa tu NEBLOKUJE celé — rieši ho
    `_econ_rejected` (nikdy guarantee, len prípadne podmienená €)."""
    if rec.get("settlement") == "incompatible" or rec.get("settlement_status") == "incompatible":
        return True
    if rv.get("status") == "invalidated":
        return True
    if rec.get("identity_verified") is False:
        return True
    return False


def _econ_rejected(rec: dict) -> bool:
    """Zamietnutý snapshot: explicitné `end_kind=rejected` (aj so stale
    state=active polom) alebo odvodené z príčiny producenta (`_end_kind`).
    Taký záznam nesmie byť na karte nikdy „kryté" — bez ohľadu na to, či
    identita chýba, je True alebo False (False navyše blokuje € celé cez
    `_econ_blocked`)."""
    return rec.get("end_kind") == "rejected" or _end_kind(rec)[0] == "rejected"


def _saved_economics(rec: dict) -> dict | None:
    """Skutočná uložená ekonomika snapshotu pre compact karty.

    Poradie pravdy (archívne hodnoty majú prednosť pred rekonštrukciou):
    (1) perzistovaná producer alokácia (Inspector `allocation`,
    `preliminary_allocation`, `revalidation.allocation` LEN pri stave
    confirmed/estimated) — profit_eur/total verbatim, legs_only a
    zero-floor full_win_floor sa odmietajú, preliminary alokácia nikdy nie
    je guarantee_safe; (2) inak jediný prepočet `allocation_presentation`
    as-allocated z perzistovaných nôh rec (kanonický trh+šport rec) — vždy
    preliminary=True, nikdy guarantee_safe, vyžaduje známy šport pri
    2-leg h2h (bez neho nemožno odlíšiť 2-way od 1X2).

    Blokované snapshoty (`_econ_blocked`: identity_verified=False v akomkoľvek
    stave — vrátane terminálneho prepisu po confirmed→rejected/invalid —,
    revalidation invalidated, settlement/settlement_status incompatible)
    nikdy € ekonomiku nenesú: nesprávne spárované ani zneplatnené nohy sa
    na karte nesmú tváriť ako kryté ani ako očakávaný zisk. Pôvodné
    pozorovania (nohy, profit %, vklady) ostávajú v histórii nedotknuté.
    Zamietnuté snapshoty (`_econ_rejected`: explicitné alebo odvodené
    end_kind=rejected) nikdy nie sú guarantee_safe — bez ohľadu na
    identitu (chýba / True / False). S platnými vsadenými nohami nesú
    LEN podmienenú (preliminary) ekonomiku z uložených vkladov; s
    explicitne neplatnou identitou alebo invalidáciou žiadnu € vôbec.
    Platná archivovaná história (vrátane expirovanej s overenou identitou)
    ostáva nedotknutá.

    Konflikt vnorená vs. top-level alokácia: ak je prítomná (valid)
    `revalidation.allocation` pri stave confirmed/estimated a súčasne
    valid top-level `allocation`, obe musia niesť rovnaké čísla
    (total/profit/worst/basis), inak žiadna ekonomika — karty nesmú
    miešať dve rôzne sady čísel. Inak None."""
    if not rec:
        return None
    rv = rec.get("revalidation")
    rv = rv if isinstance(rv, dict) else {}
    if _econ_blocked(rec, rv):
        return None
    rv_alloc = rv.get("allocation") if rv.get("status") in ("confirmed", "estimated") else None
    _top = rec.get("allocation")
    if (isinstance(rv_alloc, dict) and rv_alloc.get("valid") is True
            and isinstance(_top, dict) and _top.get("valid") is True):
        def _nums(a):
            return (_econ_num(a.get("total_stake")), _econ_num(a.get("profit_eur")),
                    _econ_num(a.get("worst_payout")), a.get("payout_basis"))
        if _nums(rv_alloc) != _nums(_top):
            return None
    alloc = src_kind = None
    for cand, kind in ((rec.get("allocation"), "allocation"),
                       (rec.get("preliminary_allocation"), "preliminary"),
                       (rv_alloc, "revalidation")):
        if isinstance(cand, dict) and cand.get("valid") is True:
            alloc, src_kind = cand, kind
            break
    if alloc is not None:
        total = _econ_num(alloc.get("total_stake"))
        profit = _econ_num(alloc.get("profit_eur"))
        worst = _econ_num(alloc.get("worst_payout"))
        if profit is None and worst is not None and total is not None:
            profit = round(worst - total, 2)
        basis = alloc.get("payout_basis")
        if total is not None and profit is not None and _econ_usable_basis(basis, worst):
            # Guarantee len z čistej top-level/nested confirmed cesty: stale
            # top-level guarantee pri rv≠confirmed (detected/refreshing/…)
            # nesmie na karte vyzerať ako kryté. Prelim/estimated nikdy.
            # Rejected NIKDY guarantee (identity chýba/True/False) — len
            # podmienená (preliminary) € z uložených vkladov, ak existuje.
            _rv_ok = rv.get("status") in (None, "", "confirmed") or src_kind == "preliminary"
            prelim = src_kind == "preliminary" or alloc.get("preliminary") is True \
                or rv.get("status") == "estimated" or alloc.get("guarantee_safe") is not True \
                or not _rv_ok or _econ_rejected(rec)
            alegs = [{"outcome": l.get("outcome"), "bookmaker": l.get("bookmaker"),
                      "price": _econ_num(l.get("price")), "stake": _econ_num(l.get("stake"))}
                     for l in (alloc.get("legs") or []) if isinstance(l, dict)]
            return {"basis": "allocation", "total_stake": total,
                    "expected_profit_eur": profit, "worst_payout": worst,
                    "profit_pct": _econ_num(alloc.get("profit_pct")),
                    "preliminary": prelim,
                    "guarantee_safe": alloc.get("guarantee_safe") is True and not prelim,
                    "payout_basis": basis, "legs": alegs}
    legs = rec.get("legs") or ()
    if len(legs) < 2:
        return None
    src = []
    for leg in legs:
        if not isinstance(leg, dict):
            return None
        price = _econ_num(leg.get("price"))
        stake = _econ_num(leg.get("stake"))
        if price is None or stake is None or price <= 0 or stake <= 0:
            return None
        row = {"outcome": leg.get("outcome"), "bookmaker": leg.get("bookmaker"),
               "price": price, "stake": stake}
        if leg.get("market"):
            row["market"] = leg.get("market")
        src.append(row)
    from ..arbitrage import allocation_presentation
    from ..markets import parse as _parse_market
    mk = _market(rec)
    ev = rec.get("event") if isinstance(rec.get("event"), dict) else {}
    sport = ev.get("sport") or rec.get("sport")
    parsed = _parse_market(mk) if mk else None
    if parsed is not None and parsed.family == "h2h" and parsed.period == "match" \
            and len(src) == 2 and not sport:
        return None
    out = allocation_presentation(src, None, market=mk or None, sport=sport,
                                  settlement=rec.get("settlement"), klass=rec.get("klass"))
    if not isinstance(out, dict) or out.get("valid") is not True:
        return None
    basis = out.get("payout_basis")
    if not _econ_usable_basis(basis, out.get("worst_payout")):
        return None
    total = _econ_num(out.get("total_stake"))
    profit = _econ_num(out.get("profit_eur"))
    if total is None or profit is None:
        return None
    legs_out = [{"outcome": l.get("outcome"), "bookmaker": l.get("bookmaker"),
                 "price": _econ_num(l.get("price")), "stake": _econ_num(l.get("stake"))}
                for l in (out.get("legs") or [])]
    return {"basis": "stakes", "total_stake": total,
            "expected_profit_eur": profit, "worst_payout": _econ_num(out.get("worst_payout")),
            "profit_pct": _econ_num(out.get("profit_pct")),
            "preliminary": True, "guarantee_safe": False, "payout_basis": basis,
            "legs": legs_out}


def _econ_legs_align(econ: dict | None, legs) -> bool:
    """€ ekonomika smie ísť na kartu len so sadou nôh, z ktorej pochádza:
    rovnaký počet a per-noha bookmaker+outcome+cena+vklad zhoda (1:1)."""
    if not econ:
        return True
    elegs = econ.get("legs")
    if not isinstance(elegs, list) or len(elegs) != len(legs):
        return False
    used = set()
    for leg in legs:
        if not isinstance(leg, dict):
            return False
        hit = None
        for i, el in enumerate(elegs):
            if i in used or not isinstance(el, dict):
                continue
            if (str(el.get("bookmaker") or "") == str(leg.get("bookmaker") or "")
                    and str(el.get("outcome") or "") == str(leg.get("outcome") or "")
                    and _econ_num(el.get("price")) == _econ_num(leg.get("price"))
                    and _econ_num(el.get("stake")) == _econ_num(leg.get("stake"))):
                hit = i
                break
        if hit is None:
            return False
        used.add(hit)
    return True


def _fresh_pair_proof(rec, rv, matched, since, completed) -> bool:
    """Čerstvosť pri kontrole je podmienka platnosti, čas pozorovania určuje zdroj."""
    from ..ingestion.contract import valid_price
    from ..ingestion.freshness import DEFAULT_PREMATCH_POLICY as policy
    from .revalidator import _proof_matches

    requested = _finite_ts(rv.get("requested_at"))
    if (not rec.get("key") or rv.get("opp_key") != rec["key"] or _live(rec)
            or not requested or not since <= requested <= completed):
        return False
    if "fingerprint" in rv:
        try:
            if not _proof_matches(rec, rv):
                return False
        except (KeyError, TypeError, AttributeError):
            return False
    profit = rv.get("confirmed_profit")
    if profit is None:
        profit = _profit(rec)
    forced = rv.get("force_fresh") or rec.get("pending_recheck") or policy.requires_high_roi_review(profit)
    for leg, proof, stamp in matched:
        cat = _finite_ts(proof.get("confirmed_at"))
        quote = _finite_ts(proof.get("quote_updated_at"))
        until = _finite_ts(proof.get("native_valid_until"))
        updated = _finite_ts(leg.get("updated"))
        if (not cat or not quote or not updated or not until or until <= completed
                or not valid_price(proof["price"]) or not leg.get("native_role")
                or leg["native_role"] != proof.get("native_role")
                or cat < since - policy.clock_ahead_sec or updated > quote
                or not max(cat, quote) <= stamp <= completed
                or completed - min(cat, quote) > policy.publish_age_limit(profit)):
            return False
        if proof.get("status") == "fresh_enough":
            # The store can receive a newer quote while the job is queued.
            if forced or policy.requires_fresh_confirmation(max(0.0, requested - cat), profit_pct=profit):
                return False
        elif proof.get("status") != "refreshed" or cat < requested:
            return False
    return True


def _last_pair_confirmation(rec: dict, previous) -> float | None:
    """Čas oboch výberov v tejto epizóde. `last` môže byť čas zneplatnenia."""
    legs = rec.get("legs") or ()
    if len(legs) != 2 or not all(isinstance(leg, dict) for leg in legs):
        return None
    identity = [(leg.get("bookmaker"), leg.get("outcome")) for leg in legs]
    if not all(book and side for book, side in identity) or identity[0][0] == identity[1][0]:
        return None
    old = _safe_decode(previous) if previous else {}
    prior = None
    if isinstance(old, dict) and identity == [
        (leg.get("bookmaker"), leg.get("outcome")) for leg in old.get("legs") or () if isinstance(leg, dict)
    ]:
        prior = _finite_ts(old.get("last_pair_confirmed_at"))
    seen = _finite_ts(rec.get("last_seen"))
    end = _finite_ts(rec.get("invalid_at"))
    rv = rec.get("revalidation")
    if isinstance(rv, dict):
        completed = _finite_ts(rv.get("completed_at"))
        since = _finite_ts(rec.get("active_since"))
        proofs = rv.get("legs")
        if (rv.get("status") != "confirmed" or rv.get("quotes_fresh") is not True
                or not since or _finite_ts(rv.get("episode_since")) != since
                or not completed or not seen or not since <= completed <= seen
                or (end and completed >= end)
                or any(k in rv and rv[k] != rec.get("key") for k in ("key", "opp_key"))
                or not isinstance(proofs, (tuple, list)) or len(proofs) != 2):
            return prior
        matched = []
        for leg in legs:
            # A different refreshed price cannot confirm this detected quote.
            # Price loss itself is classified from the terminal cause, separately.
            matches = [p for p in proofs if isinstance(p, dict) and leg.get("fixture")
                       and leg["fixture"] == p.get("fixture_id")
                       and all(leg.get(k) and leg[k] == p.get(k) for k in (
                           "bookmaker", "market_id", "selection_id", "source", "price", "outcome"))]
            if len(matches) != 1:
                return prior
            proof = matches[0]
            stamp = _finite_ts(proof.get("selection_confirmed_at"))
            if (not stamp or stamp > completed or proof.get("native_role") != leg.get("native_role")
                    or ("status" in proof and proof["status"] not in ("fresh_enough", "refreshed"))):
                return prior
            matched.append((leg, proof, stamp))
        observed = min(stamp for _, _, stamp in matched)
        # A cache hit can pass freshness without observing either selection
        # again. Even a mixed refresh supports only the earlier source stamp.
        if observed < since or (any("status" in proof for _, proof, _ in matched)
                                and not _fresh_pair_proof(rec, rv, matched, since, completed)):
            return prior
        return max(prior or 0, observed)
    stamps = [_finite_ts(leg.get("selection_confirmed_at", leg.get("confirmed_at"))) for leg in legs]
    if not seen or any(t is None or t > seen or (end and t >= end) for t in stamps):
        return prior
    return max(prior or 0, min(stamps))


def _list_summary(rec: dict, previous=None) -> dict:
    """Odľahčený list-view snapshot: udalosť + nohy s presným popisom stávky.

    Natívne `market_name`/`selection_name` (Inspector) majú prednosť; scanner
    ich nemá, tak sa popis odvodí z kanonického trhu cez notifier._label
    (napr. „Handicap v zápase: Domáci +29.5“) – história musí ukázať, na čo
    presne sa stavovalo, nie len `home`/`away`. Len chýbajúce polia sa plnia.
    """
    ev = _event_view(rec)
    market = _market(rec) or rec.get("market") or ""
    legs = []
    for leg in rec.get("legs") or ():
        mn = leg.get("market_name")
        sn = leg.get("selection_name")
        if not mn and not sn:
            try:
                sn = _market_leg_label(market, leg.get("outcome") or "", str(ev.get("sport") or ""),
                                       str(ev.get("home") or ""), str(ev.get("away") or ""))
            except Exception:
                sn = None
        bet_label = " › ".join(x for x in (mn, sn) if x) or leg.get("outcome")
        legs.append({"outcome": leg.get("outcome"), "bookmaker": leg.get("bookmaker"),
                     "price": leg.get("price"), "stake": leg.get("stake"),
                     "market_name": mn, "selection_name": sn, "bet_label": bet_label})
    out = {"event": dict(ev), "legs": legs, "market": rec.get("market"), "label": rec.get("label"),
           "live": rec.get("live") if rec.get("live") is not None else ev.get("live"),
           "settlement": rec.get("settlement") or "unknown",
           "last_pair_confirmed_at": _last_pair_confirmation(rec, previous),
           "censored": bool(rec.get("censored"))}
    if rec.get("settlement_tiers"):
        out["settlement_tiers"] = rec["settlement_tiers"]
    if rec.get("identity_verified") is not None:
        out["identity_verified"] = bool(rec.get("identity_verified"))
    # R10: Scanner revalidation outcome v summary (compact cesty bez blobu).
    # Staré summary bez tohto poľa ostávajú platné; čitateľ vidí len skutočne uložený verdikt.
    rv = rec.get("revalidation")
    if isinstance(rv, dict) and rv.get("status") is not None:
        out["revalidation"] = {"status": rv.get("status"), "cause": rv.get("cause"),
                               "completed_at": rv.get("completed_at"),
                               "post_refresh_legs": rv.get("post_refresh_legs")}
    return out


def _blob(obj) -> bytes:
    return zlib.compress(json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str).encode(), LEVEL)


def _interrupted_summary(previous, active_blob, key, since, last, ep_gk):
    """Pri prerušení obnov iba doložený čas výberov zo starej aktívnej snímky."""
    summary = _safe_decode(previous)
    if not isinstance(summary, dict) or not summary or "last_pair_confirmed_at" in summary:
        return previous
    active = _safe_decode(active_blob)
    if (not isinstance(active, dict) or active.get("state") != "active" or active.get("invalid_at")
            or active.get("identity_provisional") or active.get("key") != key
            or _finite_ts(active.get("active_since")) != since or _finite_ts(active.get("last_seen")) != last):
        return previous
    legs = active.get("legs")
    if (not isinstance(legs, list) or len(legs) != 2 or
            not all(isinstance(leg, dict) and all(leg.get(k) for k in _LEG_FIELDS) for leg in legs)
            or group_key(active) != ep_gk):
        return previous
    # A legacy callback time alone is insufficient. Require the complete
    # per-selection proof, or explicit source stamps on both native legs.
    rv = active.get("revalidation")
    if rv is None:
        if not all(_finite_ts(leg.get("selection_confirmed_at")) for leg in legs):
            return previous
    elif (not isinstance(rv, dict) or not isinstance(rv.get("legs"), list)
          or not all(isinstance(p, dict) and "status" in p for p in rv["legs"])):
        return previous
    observed = _last_pair_confirmation(active, None)
    if observed is None or not since < observed <= last:
        return previous
    return _blob({**summary, "last_pair_confirmed_at": observed})


_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, started REAL NOT NULL, ended REAL, updated REAL NOT NULL,
                                 data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS opps (lane TEXT NOT NULL, run TEXT NOT NULL, key TEXT NOT NULL, since REAL NOT NULL,
                                 last REAL NOT NULL, ended REAL, state TEXT NOT NULL, profile TEXT,
                                 profile_version INTEGER, profile_digest TEXT, config_revision INTEGER,
                                 input_seq INTEGER, input_digest TEXT, verified INTEGER NOT NULL,
                                 diagnostic INTEGER NOT NULL, profit REAL, best REAL, reason TEXT, data TEXT NOT NULL,
                                 PRIMARY KEY (lane, run, key, since));
CREATE INDEX IF NOT EXISTS opps_lane_last ON opps (lane, last);
CREATE INDEX IF NOT EXISTS opps_last ON opps (last);
"""

_EPISODES_TABLE = """
CREATE TABLE IF NOT EXISTS episodes (id INTEGER PRIMARY KEY AUTOINCREMENT, producer TEXT NOT NULL, lane TEXT NOT NULL,
                                     run TEXT NOT NULL, group_key TEXT NOT NULL, key TEXT NOT NULL, since REAL NOT NULL,
                                     started REAL NOT NULL, last REAL NOT NULL, ended REAL, state TEXT NOT NULL,
                                     origin TEXT NOT NULL, seen_count INTEGER NOT NULL DEFAULT 1, first_profit REAL,
                                     profit REAL, best REAL, reason TEXT, invalid_at REAL, sport TEXT, live INTEGER,
                                     books TEXT, search TEXT, first_data BLOB NOT NULL, latest_data BLOB NOT NULL, first_summary BLOB, latest_summary BLOB, end_kind TEXT, end_cause TEXT, fingerprint TEXT, publication_verified INTEGER, identity_verified INTEGER,
                                     detected_at REAL, verified_at REAL, confirmed_at REAL, prep_started_at REAL, prep_finished_at REAL, was_verified INTEGER DEFAULT 0, valid_verification_sec REAL DEFAULT 0.0,
                                     UNIQUE (producer, lane, run, key, since));
"""

# Independent identities across runs. Repeated sightings change state and last.
_LOOKUP_INDEXES = {
    "episodes_key_producer_lane": ("key", "producer", "lane"),
    # Context lookups constrain the lane. The cross-lane exclusion in
    # active_records() uses episodes_group_last (group_key, last) for the TTL.
    "episodes_lane_group_producer": ("lane", "group_key", "producer"),
}


def _create_lookup_index(con, name: str) -> None:
    columns = _LOOKUP_INDEXES[name]
    con.execute(f"CREATE INDEX {name} ON episodes ({', '.join(columns)})")


_SCHEMA2 = _EPISODES_TABLE + """
CREATE INDEX IF NOT EXISTS episodes_group_last ON episodes (group_key, last);
CREATE INDEX IF NOT EXISTS episodes_prod_lane_state_last ON episodes (producer, lane, state, last);
CREATE INDEX IF NOT EXISTS episodes_last ON episodes (last);
CREATE INDEX IF NOT EXISTS episodes_lane_run_key_span ON episodes (lane, run, key, since, last);
CREATE TABLE IF NOT EXISTS transitions (id INTEGER PRIMARY KEY AUTOINCREMENT, episode_id INTEGER NOT NULL,
                                        producer TEXT, lane TEXT, group_key TEXT, key TEXT, at REAL NOT NULL,
                                        kind TEXT NOT NULL, state TEXT, profit REAL, reason TEXT,
                                        censored INTEGER NOT NULL DEFAULT 0, verified INTEGER NOT NULL DEFAULT 0,
                                        provisional INTEGER NOT NULL DEFAULT 0, reval_status TEXT, reval_profit REAL,
                                        reval_at REAL, end_kind TEXT, end_cause TEXT, fingerprint TEXT, publication_verified INTEGER, identity_verified INTEGER, data BLOB NOT NULL);
CREATE INDEX IF NOT EXISTS transitions_episode_at ON transitions (episode_id, at, id);
CREATE INDEX IF NOT EXISTS transitions_group_at ON transitions (group_key, at);
CREATE TABLE IF NOT EXISTS history_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS history_replays (batch_id TEXT PRIMARY KEY, applied_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS episode_aliases (producer TEXT NOT NULL, lane TEXT NOT NULL, run TEXT NOT NULL,
                                            key TEXT NOT NULL, alias_since REAL NOT NULL, episode_id INTEGER NOT NULL,
                                            PRIMARY KEY (producer, lane, run, key, alias_since));
CREATE TABLE IF NOT EXISTS prep_sessions (prep_id TEXT PRIMARY KEY, group_key TEXT NOT NULL, key TEXT NOT NULL,
                                          episode_id INTEGER, episode_since REAL, books TEXT, sport TEXT,
                                          market_family TEXT, source TEXT NOT NULL DEFAULT 'prep_panel',
                                          status TEXT NOT NULL DEFAULT 'in_progress',
                                          verified_prep INTEGER NOT NULL DEFAULT 0,
                                          counted_as_sample INTEGER NOT NULL DEFAULT 0,
                                          prep_started_at REAL NOT NULL, prep_finished_at REAL, accepted_at REAL,
                                          prep_duration_sec REAL, failure_reason TEXT);
CREATE INDEX IF NOT EXISTS prep_sessions_group ON prep_sessions (group_key, prep_started_at);
CREATE INDEX IF NOT EXISTS prep_sessions_sample ON prep_sessions (counted_as_sample, verified_prep, prep_finished_at);
CREATE INDEX IF NOT EXISTS prep_sessions_episode ON prep_sessions (episode_id);
"""



def _derived_producer(lane: str) -> str:
    return "scanner" if lane == "scanner" else "inspector"


def _finite_ts(v) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0:
        return float(v)
    return None


def _finite_nonneg(v) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0:
        return float(v)
    return None


def _format_books_list(books) -> str | None:
    if not books:
        return None
    if isinstance(books, str):
        cleaned = [b.strip() for b in books.strip("|").split("|") if b.strip()]
    else:
        cleaned = [str(b).strip() for b in books if str(b or "").strip()]
    uniq = sorted(set(cleaned))
    return ("|" + "|".join(uniq) + "|") if uniq else None


def _policy_valid_age(profit_val, *, live: bool = False, max_age=None) -> float:
    """Strict PREMATCH confirmation max age (30s default, 15s for ROI >= 10%); zero TTL loosening."""
    if live:
        ma = _finite_ts(max_age)
        return ma if ma is not None else 15.0
    if isinstance(profit_val, (int, float)) and not isinstance(profit_val, bool) and math.isfinite(profit_val):
        if float(profit_val) >= 10.0:
            return 15.0
    return 30.0


def _merge_intervals(intervals: list[tuple[float, float]]) -> float:
    valid = sorted((a, b) for a, b in intervals if b > a)
    if not valid:
        return 0.0
    total = 0.0
    cur_a, cur_b = valid[0]
    for a, b in valid[1:]:
        if a <= cur_b:
            if b > cur_b:
                cur_b = b
        else:
            total += cur_b - cur_a
            cur_a, cur_b = a, b
    total += cur_b - cur_a
    return round(total, 3)


def _rec_verified_at(rec: dict, fallback_ts: float) -> float | None:
    ts = _finite_ts(rec.get("verified_at"))
    if ts is not None:
        return ts
    if rec.get("publication_verified") is True:
        return _finite_ts(fallback_ts)
    if rec.get("identity_verified") is True and rec.get("settlement") == "verified":
        return _finite_ts(fallback_ts)
    return None


def _rec_confirmed_at(rec: dict, fallback_ts: float) -> float | None:
    ts = _finite_ts(rec.get("confirmed_at"))
    if ts is not None:
        return ts
    rv = rec.get("revalidation")
    if isinstance(rv, dict) and rv.get("status") == "confirmed":
        leg_cats = [_finite_ts(l.get("confirmed_at")) for l in (rv.get("legs") or ()) if isinstance(l, dict)]
        leg_cats = [x for x in leg_cats if x is not None]
        if leg_cats:
            return min(leg_cats)
        comp = _finite_ts(rv.get("completed_at"))
        if comp is not None:
            return comp
        return _finite_ts(fallback_ts)
    if rec.get("publication_verified") is True:
        return _finite_ts(fallback_ts)
    return None


def _compute_episode_verification(ep_state: str, ep_since: float, ep_last: float, ep_ended,
                                  ep_live, ep_profit, transitions_rows: list[tuple],
                                  *, settlement_verified: bool = False, max_age=None) -> tuple[int, float, float | None]:
    """Compute (was_verified, valid_verification_sec, first_confirmed_at) from ordered transitions.

    Transitions tuple: (at, kind, state, profit, verified, reval_status, reval_profit, reval_at,
    publication_verified, identity_verified). Strictly enforces PREMATCH 30s / 15s (ROI>=10%) caps.
    """
    ep_end = float(ep_ended) if (ep_state != "active" and _finite_ts(ep_ended) is not None) else float(ep_last)
    was_verified = 0
    first_confirmed_at: float | None = None
    intervals: list[tuple[float, float]] = []
    # In reverse (at, id) order each stop belongs to a strictly later row.
    # A row can both start an interval and stop an earlier one.
    confirmed_stop = publication_stop = identity_stop = ep_end
    for row in reversed(transitions_rows):
        at, kind, st, prof, _ver, rstat, rprof, rat, pver, iver = row
        at_f = _finite_ts(at)
        t_start = None
        if at_f is not None and rstat == "confirmed":
            t_start = _finite_ts(rat) or at_f
            t_stop = confirmed_stop
            lim = _policy_valid_age(rprof if rprof is not None else (prof if prof is not None else ep_profit),
                                    live=False)
        elif at_f is not None and st == "active" and (
            pver == 1 or (bool(ep_live) and iver == 1 and settlement_verified)
        ):
            t_start = at_f
            t_stop = publication_stop if pver == 1 else identity_stop
            lim = _policy_valid_age(prof if prof is not None else ep_profit,
                                    live=bool(ep_live), max_age=max_age)
        if t_start is not None:
            was_verified = 1
            if first_confirmed_at is None or t_start < first_confirmed_at:
                first_confirmed_at = t_start
            t_end = min(t_stop, ep_end, t_start + lim)
            if t_end > t_start:
                intervals.append((t_start, t_end))

        # An invalid timestamp still masks any later stop, falling back to ep_end.
        stop_all = st != "active" or kind in ("invalidated", "interrupted")
        if stop_all or rstat == "invalidated":
            confirmed_stop = at_f or ep_end
        if stop_all or pver == 0:
            publication_stop = at_f or ep_end
        if stop_all or iver == 0:
            identity_stop = at_f or ep_end
    return was_verified, _merge_intervals(intervals), first_confirmed_at


def _span_sec(start, end) -> float | None:
    s, e = _finite_ts(start), _finite_ts(end)
    if s is None or e is None or e < s:
        return None
    return round(e - s, 3)


def _build_lifecycle(*, detected_at, verified_at, confirmed_at, prep_started_at, prep_finished_at,
                     ended_at, end_cause, end_kind, was_verified, valid_verification_sec) -> dict:
    return {
        "detected_at": detected_at,
        "verified_at": verified_at,
        "confirmed_at": confirmed_at,
        "prep_started_at": prep_started_at,
        "prep_finished_at": prep_finished_at,
        "ended_at": ended_at,
        "end_cause": end_cause,
        "end_kind": end_kind,
        "detect_to_verify_sec": _span_sec(detected_at, verified_at),
        "verify_to_confirm_sec": _span_sec(verified_at, confirmed_at),
        "confirm_to_end_sec": _span_sec(confirmed_at, ended_at),
        "prep_duration_sec": _span_sec(prep_started_at, prep_finished_at),
        "was_verified": bool(was_verified),
        "valid_verification_sec": round(max(0.0, float(valid_verification_sec or 0.0)), 3),
    }


def _build_return_info(gk: str, *, occurrence_count: int, first_seen_at, last_seen_at,
                       peak_roi_pct, verified_occurrence_count: int,
                       total_valid_verification_sec: float, cause_rows: list[tuple],
                       now: float | None = None) -> dict:
    occ = max(0, int(occurrence_count or 0))
    return_count = max(0, occ - 1)
    cause_counts: dict[str, int] = {}
    cause_latest: dict[str, float] = {}
    cause_kind: dict[str, str | None] = {}
    for raw_ec, raw_ek, raw_reason, cnt, latest_at in (cause_rows or ()):
        norm = _read_cause(raw_ec, raw_reason, raw_ek)
        if not norm:
            continue
        c = int(cnt or 0)
        if c <= 0:
            continue
        cause_counts[norm] = cause_counts.get(norm, 0) + c
        lat = float(latest_at or 0.0)
        if norm not in cause_latest or lat >= cause_latest[norm]:
            cause_latest[norm] = lat
            cause_kind[norm] = raw_ek
    dom_cause = None
    dom_count = 0
    dom_kind = None
    if cause_counts:
        dom_cause = min(
            cause_counts.keys(),
            key=lambda k: (-cause_counts[k], -cause_latest.get(k, 0.0), k),
        )
        dom_count = int(cause_counts[dom_cause])
        dom_kind = cause_kind.get(dom_cause)
    first_ts = _finite_ts(first_seen_at)
    last_ts = _finite_ts(last_seen_at)
    peak = (round(float(peak_roi_pct), 3)
            if isinstance(peak_roi_pct, (int, float)) and not isinstance(peak_roi_pct, bool)
            and math.isfinite(peak_roi_pct) else None)
    now_f = _finite_ts(now)
    ago = round(max(0.0, now_f - first_ts), 3) if (now_f is not None and first_ts is not None) else None
    return {
        "group_key": gk,
        "is_returning": return_count > 0,
        "occurrence_count": occ,
        "return_count": return_count,
        "first_seen_at": first_ts,
        "last_seen_at": last_ts,
        "first_seen_ago_sec": ago,
        "peak_roi_pct": peak,
        "verified_occurrence_count": int(verified_occurrence_count or 0),
        "total_valid_verification_sec": round(max(0.0, float(total_valid_verification_sec or 0.0)), 3),
        "dominant_end_cause": dom_cause,
        "dominant_end_cause_count": dom_count,
        "dominant_end_kind": dom_kind,
        "end_causes": dict(sorted(cause_counts.items(), key=lambda kv: (-kv[1], kv[0]))),
    }


class ArbHistory:
    def __init__(self, path: str, retain_days: float = 30.0, retain_mb: float = 256.0, min_free_mb: float = 0.0,
                 clock=time.time, producer: str = "inspector", timeout: float = 30.0,
                 defer_recovery: bool = False):
        self.path, self.retain_days, self.retain_mb, self.min_free_mb = path, retain_days, retain_mb, min_free_mb
        self.producer = producer or "inspector"
        self._clock = clock
        self._lock = threading.RLock()
        self._txn = threading.local()
        self._timeout = float(timeout)
        self._init_timeout = max(self._timeout, _INIT_MIN_TIMEOUT)
        self._write_gen = 0          # monotónna in-process generácia commitnutých zápisov (invalidácia cache)
        self._use_reader = False     # file DB vo WAL: krátke čítacie snapshoty bez RLock (viď _read_snapshot)
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._con = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=self._init_timeout)
        try:
            self._con.execute(f"PRAGMA busy_timeout = {max(1, int(round(self._init_timeout * 1000)))}")
            self._con.execute("PRAGMA synchronous=FULL")  # ACK v druhej DB nesmie prežiť commit archívu.
            cur_mode = None
            if path != ":memory:":
                try:
                    row_m = self._con.execute("PRAGMA journal_mode").fetchone()
                    cur_mode = str(row_m[0]).lower() if row_m and row_m[0] is not None else None
                except sqlite3.Error:
                    cur_mode = None
            if cur_mode != "wal":
                try:                      # pod cudzím BUSY init nesmie spadnúť; WAL je perzistentný po prvom nastavení
                    self._con.execute("PRAGMA auto_vacuum=INCREMENTAL")     # platí len pre nový súbor
                    self._con.execute("PRAGMA journal_mode=WAL")
                except sqlite3.OperationalError:
                    pass
                if path != ":memory:":
                    try:
                        row_m = self._con.execute("PRAGMA journal_mode").fetchone()
                        cur_mode = str(row_m[0]).lower() if row_m and row_m[0] is not None else None
                    except sqlite3.Error:
                        cur_mode = None
            # Krátke ro snapshoty len pre file DB vo WAL (init vyžiadal WAL; :memory:
            # zostáva na jedinom _con pod RLock – izolované inštancie by sa inak rozdelili).
            self._use_reader = (path != ":memory:") and (cur_mode == "wal")
            # Never build optional indexes on a running archive. Another opener
            # can create the schema between the first read and BEGIN IMMEDIATE.
            any_object = "SELECT 1 FROM main.sqlite_master LIMIT 1"
            if self._con.execute(any_object).fetchone() is None:
                def create_indexes():
                    if self._con.execute(any_object).fetchone() is None and (path == ":memory:" or self._disk_ok()):
                        self._con.execute(_EPISODES_TABLE)
                        for name in _LOOKUP_INDEXES:
                            _create_lookup_index(self._con, name)
                self._run_transaction(create_indexes)
            self._con.executescript(_SCHEMA)
            self._con.executescript(_SCHEMA2)
            def _alter(table: str, col: str, typ: str) -> bool:
                have = {r[1] for r in self._con.execute(f"PRAGMA table_info({table})").fetchall()}
                if col in have:
                    return False
                try:
                    self._con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
                except sqlite3.OperationalError as e:
                    if "duplicate column" not in str(e).lower():
                        raise          # súbežná inštancia stihla ALTER pred nami
                    return False       # stihla to druhá inštancia: nič nové sme nepridali
                return True
            added = []
            for col in ("first_summary", "latest_summary"):
                added.append(_alter("episodes", col, "BLOB"))
            for col in ("end_kind", "end_cause"):
                added.append(_alter("episodes", col, "TEXT"))
                added.append(_alter("transitions", col, "TEXT"))
            added.append(_alter("episodes", "fingerprint", "TEXT"))
            added.append(_alter("transitions", "fingerprint", "TEXT"))
            added.append(_alter("episodes", "publication_verified", "INTEGER"))
            added.append(_alter("episodes", "identity_verified", "INTEGER"))
            added.append(_alter("transitions", "publication_verified", "INTEGER"))
            added.append(_alter("transitions", "identity_verified", "INTEGER"))
            lifecycle_added = []
            for col, typ in (
                ("detected_at", "REAL"),
                ("verified_at", "REAL"),
                ("confirmed_at", "REAL"),
                ("prep_started_at", "REAL"),
                ("prep_finished_at", "REAL"),
                ("was_verified", "INTEGER DEFAULT 0"),
                ("valid_verification_sec", "REAL DEFAULT 0.0"),
            ):
                lifecycle_added.append(_alter("episodes", col, typ))
            self._con.execute("CREATE INDEX IF NOT EXISTS episodes_end_kind_last ON episodes (end_kind, last)")
            self._con.execute("CREATE INDEX IF NOT EXISTS episodes_lane_live_id ON episodes (lane, live, id)")
            self._con.execute(
                "CREATE INDEX IF NOT EXISTS transitions_episode_reval "
                "ON transitions (episode_id, at, id, reval_status, reval_at)"
            )
            self._backfill_summaries(added, lifecycle_added=lifecycle_added)
            self._pruned = 0.0
            self.written = self.skipped = self.errors = 0
            self.last_error: str | None = None
            self.disk_paused = False
            self.cleared: dict[str, float] = {}
            self._closed = False
            self._recovered = False
            if not defer_recovery:
                self._finish_interrupted()
            # Po dokončení init/migrácie vráť požadovaný runtime busy_timeout volajúceho.
            self._con.execute(f"PRAGMA busy_timeout = {max(0, int(round(self._timeout * 1000)))}")
        except BaseException:
            self._con.close()          # zlyhaný init nesmie nechať otvorené spojenie
            raise

    @property
    def _txn_depth(self) -> int:
        """Čítač WAL rozhoduje pred vstupom do RLock. Vnorenie platí len pre vlastné vlákno."""
        return getattr(self._txn, "depth", 0)

    @property
    def write_generation(self) -> int:
        """Monotonic counter bumped on every committed write transaction of this instance."""
        return self._write_gen

    def _run_transaction(self, body, *, immediate: bool = True):
        """Telo musí bežať priamo v chránenom try. Pri chybe SQL môže prerušenie
        v contextlib.__exit__ pred gen.throw() nechať generátor aj s nepotvrdeným
        receiptom visieť v tracebacku. Výsledok odovzdaj až po uvoľnení zámku."""
        with self._transaction(immediate=immediate, body=body) as result:
            return result

    @contextmanager
    def _transaction(self, *, immediate: bool = True, body=None):
        """Jediná transakčná hranica: zámok + BEGIN..COMMIT, rollback pri akejkoľvek výnimke
        (aj nesql) ešte pod zámkom — druhý thread nikdy nevstúpi do otvorenej transakcie.
        Vnorenie na tom istom vlákne sa pripojí k vonkajšej (bez vlastného BEGIN/COMMIT);
        vonkajšia rozhoduje. `immediate=False` = odložený BEGIN pre čítacie snapshoty.
        Blok bez `body` slúži na ručné skladanie transakcií; archív používa `_run_transaction`."""
        with self._lock:
            depth = self._txn_depth
            already_open = self._con.in_transaction
            try:
                if not depth:
                    self._con.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
                try:
                    self._txn.depth = depth + 1
                    if body is None:
                        yield
                    else:
                        result = body()
                finally:
                    # Len telo prijíma vnorené zápisy. Python setter by mohol
                    # doručiť KeyboardInterrupt ešte pred resetom a rollbackom.
                    self._txn.depth = depth
                if not depth:
                    self._con.execute("COMMIT")
                    if immediate:
                        self._write_gen += 1
            except BaseException:
                # Prerušený mohol byť aj prvý riadok finally. Inak by ďalšia
                # dávka po rollbacku zapisovala bez BEGIN, po jednom príkaze.
                self._txn.depth = depth
                # BEGIN sa mohol vykonať tesne pred prerušením návratu zo SQLite.
                if not depth and not already_open and self._con.in_transaction:
                    try:
                        self._con.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                raise
        if body is not None:
            yield result

    @contextmanager
    def _read_snapshot(self):
        """Krátky read-only snapshot pre jedno čítanie (iba compact cesta).

        File+WAL: nové ro spojenie na volanie v odloženej transakcii – zapisovateľ
        (rovnaká inštancia, iné vlákno) commitne súbežne pod WAL; snímka vidí jeden
        commitnutý okamih a nikdy nečaká na `_lock`. Payloady sa fetchujú vnútri,
        dekomprimujú/odvodzujú vonku. Spojenie žije len počas volania.
        `:memory:` / non-WAL / vnorené v transakcii toho istého vlákna: historická
        `_con` + `_lock` cesta (jedno zdieľané spojenie)."""
        if not self._use_reader or self._txn_depth:
            with self._lock:
                yield self._con
            return
        uri = "file:" + urllib.parse.quote(os.path.abspath(self.path)) + "?mode=ro"
        reader_timeout = max(self._timeout, _INIT_MIN_TIMEOUT)
        con = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=reader_timeout)
        try:
            con.execute(f"PRAGMA busy_timeout = {max(1, int(round(reader_timeout * 1000)))}")
            con.execute("BEGIN")
            try:
                yield con
            finally:
                try:
                    con.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
        finally:
            con.close()


    @staticmethod
    def _exact_int(v, name: str) -> int:
        """Celé číslo bez bool/float/str; mimo SQLite int64 rozsahu → chyba volajúceho (400)."""
        if isinstance(v, bool) or not isinstance(v, int) or v < 0 or v > 9223372036854775807:
            raise ValueError(name)
        return v
    def _transitions_max_id(self, con=None) -> int:
        row = (con or self._con).execute("SELECT COALESCE(MAX(id), 0) FROM transitions").fetchone()
        return int(row[0]) if row else 0

    def _history_gen(self, con=None) -> int:
        row = (con or self._con).execute(
            "SELECT CAST(value AS INTEGER) FROM history_meta WHERE key = 'history_gen'").fetchone()
        return int(row[0] or 0) if row else 0

    @staticmethod
    def _rev_encode(rev: int, gen: int = 0) -> str:
        return json.dumps(["rev", int(rev), int(gen)])

    @staticmethod
    def _rev_decode(raw: str) -> tuple[int, int]:
        """Watermark `["rev", N, gen]` (presne 3 prvky) nad transitions.id+generation po clear."""
        try:
            parts = json.loads(raw)
            if not isinstance(parts, list) or len(parts) != 3 or parts[0] != "rev":
                raise ValueError
            rev = ArbHistory._exact_int(parts[1], "rev_cursor")
            gen = ArbHistory._exact_int(parts[2], "rev_cursor")
        except ValueError as e:
            if str(e) == "rev_cursor":
                raise
            raise ValueError("rev_cursor")
        except Exception:
            raise ValueError("rev_cursor")
        return rev, gen
    def _backfill_summaries(self, added: list[bool] | None = None, *,
                            lifecycle_added: list[bool] | None = None) -> None:
        """Staršie epizódy po ALTER majú summary/end_kind NULL: doplní z first/latest_data (raz, lacno).
        Marker `backfill_v1` v history_meta: aktuálna DB bez diery preskočí BEGIN IMMEDIATE aj
        skeny (init pod cudzím writer lockom nezlyhá); stĺpec pridaný týmto initom (`added`) alebo
        NULL diera = pending. Dopĺňa aj transitions end_kind/end_cause/publication_verified +
        fingerprint, interrupted identity/publication, best sentinel (-1e9) z dôkazov a reconcile
        divergentných opps riadkov (a59e858) na kanonickú epizódu. Marker `backfill_v2` (aditívny,
        v tej istej transakcii): DB len s v1 na ňu spustí iba `_normalize_interrupted` — vyčistí
        stale end_kind/end_cause interrupted epizód/prechodov v stĺpcoch aj JSON bloboch, bez
        opakovania destruktívneho v1 reconcile/DELETE. Platné terminálne riadky ostávajú."""
        def _pending() -> bool:
            if any(added or ()):
                return True          # tento init pridal stĺpce (alebo downgrade ich dropol)
            # Marker + žiadny nový stĺpec = aktuálna schéma: BEZ skenov von (inak by
            # nede kódovateľné riadky s legitímnym NULL nútili write tx pri každom inite).
            return not self._con.execute(
                "SELECT 1 FROM history_meta WHERE key = 'backfill_v1'").fetchone()

        def _v2_pending() -> bool:
            return not self._con.execute(
                "SELECT 1 FROM history_meta WHERE key = 'backfill_v2'").fetchone()

        def _v3_pending() -> bool:
            return not self._con.execute(
                "SELECT 1 FROM history_meta WHERE key = 'backfill_scan_absent'").fetchone()

        def _lifecycle_pending() -> bool:
            if any(lifecycle_added or ()):
                return True
            return not self._con.execute(
                "SELECT 1 FROM history_meta WHERE key = 'backfill_lifecycle_v1'").fetchone()

        if not _pending():
            if _v2_pending():
                self._normalize_interrupted()
            if _v3_pending():
                self._run_transaction(self._backfill_scan_absent_body)
            if _lifecycle_pending():
                self._run_transaction(self._backfill_lifecycle_body)
            return

        def backfill():
            def _chunks(sql: str, key_col: str):
                # keyset po PK: trvalý archív nikdy celý v RAM, len jeden chunk blobov
                last_id = 0
                while True:
                    cur = self._con.execute(
                        f"SELECT * FROM ({sql}) WHERE {key_col} > ? ORDER BY {key_col} LIMIT 500", (last_id,))
                    rows = cur.fetchall()
                    if not rows:
                        return
                    yield rows
                    last_id = rows[-1][0] if key_col == "id" else None
            repair_ids: set[int] = set()
            for rows in _chunks(
                    "SELECT id, first_data, latest_data, state, best FROM episodes", "id"):
                for eid, first_blob, latest_blob, state, best in rows:
                    first = _safe_decode(first_blob)
                    latest = _safe_decode(latest_blob)
                    src = latest or first
                    if best == -1e9:
                        vals = [v for v in (src.get("best_profit"), src.get("profit"),
                                            first.get("best_profit"), first.get("profit")) if v is not None]
                        vals += [r[0] for r in self._con.execute(
                            "SELECT MAX(profit) FROM transitions WHERE episode_id = ?", (eid,)).fetchall()
                            if r[0] is not None]
                        best_new = max(vals) if vals else None
                    else:
                        best_new = best
                    if latest:
                        ek, ec = _end_kind(src)
                        self._con.execute(
                            "UPDATE episodes SET first_summary = COALESCE(first_summary, ?),"
                            " latest_summary = COALESCE(latest_summary, ?),"
                            " end_kind = COALESCE(end_kind, ?), end_cause = COALESCE(end_cause, ?),"
                            " fingerprint = ?,"
                            " identity_verified = COALESCE(identity_verified, ?),"
                            " publication_verified = COALESCE(publication_verified, ?),"
                            " best = ? WHERE id = ?",
                            (_blob(_list_summary(first)), _blob(_list_summary(latest)), ek, ec,
                             _fingerprint(src),
                             (1 if src.get("identity_verified") else 0),
                             (1 if _pub_verified(src) is True else
                              0 if _pub_verified(src) is False else None), best_new, eid))
                    else:
                        self._con.execute(
                            "UPDATE episodes SET first_summary = COALESCE(first_summary, ?),"
                            " latest_summary = COALESCE(latest_summary, ?), best = ? WHERE id = ?",
                            (_blob(_list_summary(first)), _blob(_list_summary(latest)), best_new, eid))
                    repair_ids.add(eid)
            # transitions: identity z existujúceho `verified` stĺpca (pre všetky riadky);
            # end_kind/end_cause/publication zo snapshotu len tam, kde chýbajú; fingerprint
            # sa pri jednorazovej migrácii prepočítava vždy z dekódovateľného snapshotu.
            # Bez snapshotu (nede kódovateľné) ostáva existujúci fingerprint nedotknutý.
            self._con.execute(
                "UPDATE transitions SET identity_verified = verified WHERE identity_verified IS NULL")
            for rows in _chunks(
                    "SELECT id, data FROM transitions", "id"):
                for tid, data in rows:
                    rec_t = _safe_decode(data)
                    if not rec_t:
                        continue
                    ek, ec = (None, None) if rec_t.get("state") == "interrupted" else _end_kind(rec_t)
                    pv = _pub_verified(rec_t)
                    self._con.execute(
                        "UPDATE transitions SET end_kind = COALESCE(end_kind, ?),"
                        " end_cause = COALESCE(end_cause, ?), fingerprint = ?,"
                        " publication_verified = COALESCE(publication_verified, ?) WHERE id = ?",
                        (ek, ec, _fingerprint(rec_t),
                         (1 if pv is True else 0 if pv is False else None), tid))
            # opps best sentinel (legacy rows bez epizódy): dôkaz len z vlastného blobu.
            cur = self._con.execute(
                "SELECT lane, run, key, since, data FROM opps WHERE best = -1e9 ORDER BY lane, run, key, since")
            while True:
                rows = cur.fetchmany(500)
                if not rows:
                    break
                for lane, run, key, since, data in rows:
                    rec_o = _safe_decode(data)
                    vals = [v for v in (rec_o.get("best_profit"), rec_o.get("profit")) if v is not None]
                    self._con.execute(
                        "UPDATE opps SET best = ? WHERE lane = ? AND run = ? AND key = ? AND since = ?",
                        (max(vals) if vals else None, lane, run, key, since))
            # Reconcile divergentných opps riadkov (a59e858 since-shift/regress): epizóda
            # je kanonická; opps projection sa zosynchronizuje na jej stĺpce + kanonický
            # latest blob (active_since = ep.since). Pokryté = [opps.since, opps.last]
            # ⊆ [ep.since, ep.last]; čiastočne pokrývajúce riadky a legacy bez epizódy
            # ostávajú nedotknuté. Diagnostic zachovávame z pokrytého riadku.
            # Bez bezpečnej kanonickej projekcie (latest_data nerozšifrovateľné/unsupported
            # producent, alebo kanonický opps riadok s jedinými čitateľnými data) sa nič
            # nemaže ani neprepisuje — divergentný riadok ostáva ako zachovateľný dôkaz.
            for rows in _chunks(
                    "SELECT id, producer, lane, run, key, since, last, ended, state, profit, best,"
                    " reason, latest_data, identity_verified FROM episodes", "id"):
                for (epid, prod, lane, run, key, esince, elast, eended, estate, eprofit, ebest,
                     ereason, eblob, ev) in rows:
                    newest = _safe_decode(eblob)
                    # Bezpečná projekcia vyžaduje súlad producenta s dráhou: epizóda
                    # producer='inspector', lane='scanner' (alebo naopak) je cudzia —
                    # DELETE/INSERT podľa (lane,run,key) by inak zmazal cudzí dôkaz.
                    safe = prod == _derived_producer(lane) and bool(newest)
                    canon_diag = None
                    canon_data = None
                    if safe:
                        canon_row = self._con.execute(
                            "SELECT diagnostic, data FROM opps WHERE lane = ? AND run = ? AND key = ? AND since = ?",
                            (lane, run, key, esince)).fetchone()
                        if canon_row:
                            canon_diag, canon_data = canon_row
                            # Kanonický riadok existuje: prepísať smie len latest, ktorý
                            # ho potvrdzuje (rovnaký active_since), alebo ak sú kanonické
                            # data nede kódovateľné (nič čitateľné sa nestratí). Inak je
                            # kanonický blob jediné čitateľné svedectvo — zachovať obe strany.
                            if _safe_decode(canon_data) and newest.get("active_since") != esince:
                                safe = False
                    if not safe:
                        continue                  # bez bezpečnej kanoniky: nič nemaž, nič neprepisuj
                    if newest.get("active_since") != esince:
                        newest["active_since"] = esince
                        eblob = _blob(newest)
                        self._con.execute("UPDATE episodes SET latest_data = ? WHERE id = ?", (eblob, epid))
                    diag_kept = 0
                    for osince, olast, odiag in self._con.execute(
                            "SELECT since, last, diagnostic FROM opps WHERE lane = ? AND run = ? AND key = ?",
                            (lane, run, key)).fetchall():
                        if not (esince <= osince and olast <= elast):
                            continue                  # mimo okna: cudzia/legacy história
                        if self._con.execute(
                                "SELECT 1 FROM episodes WHERE producer = ? AND lane = ? AND run = ? AND key = ?"
                                " AND since = ? AND id != ?", (prod, lane, run, key, osince, epid)).fetchone():
                            continue                  # kanonický riadok inej epizódy: nedotýkať sa
                        diag_kept = odiag or diag_kept
                        if osince != esince:
                            self._con.execute(
                                "DELETE FROM opps WHERE lane = ? AND run = ? AND key = ? AND since = ?",
                                (lane, run, key, osince))
                    if canon_diag is not None:
                        self._con.execute(
                            "UPDATE opps SET last = ?, ended = ?, state = ?, profit = ?, best = ?,"
                            " reason = ?, verified = COALESCE(?, verified), diagnostic = ?, data = ?"
                            " WHERE lane = ? AND run = ? AND key = ? AND since = ?",
                            (elast, eended, estate, eprofit, ebest, ereason,
                             None if ev is None else int(bool(ev)), canon_diag or diag_kept, eblob,
                             lane, run, key, esince))
                    else:
                        self._con.execute(
                            "INSERT INTO opps (lane, run, key, since, last, ended, state, verified,"
                            " diagnostic, profit, best, reason, data) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (lane, run, key, esince, elast, eended, estate,
                             0 if ev is None else int(bool(ev)), diag_kept, eprofit, ebest, ereason, eblob))
            self._normalize_interrupted(_own_txn=False)   # jedno telo; marker až po úspechu, v tejto tx
            self._con.execute(
                "INSERT OR IGNORE INTO history_meta (key, value) VALUES ('backfill_v1', '1')")
            self._con.execute(
                "INSERT OR IGNORE INTO history_meta (key, value) VALUES ('backfill_v2', '1')")
            self._backfill_scan_absent_body()
            self._backfill_lifecycle_body()

        self._run_transaction(backfill)

    def _backfill_lifecycle_body(self) -> None:
        """Strictly additive, non-destructive backfill of lifecycle timestamps & verification spans."""
        self._con.execute("UPDATE episodes SET detected_at = since WHERE detected_at IS NULL")
        last_id = 0
        while True:
            rows = self._con.execute(
                "SELECT id, since, last, ended, state, live, profit, identity_verified, publication_verified,"
                " verified_at, confirmed_at, latest_summary FROM episodes WHERE id > ? ORDER BY id LIMIT 500",
                (last_id,),
            ).fetchall()
            if not rows:
                break
            eids = [r[0] for r in rows]
            ph = ",".join("?" * len(eids))
            t_by_ep: dict[int, list[tuple]] = {e: [] for e in eids}
            for tr in self._con.execute(
                f"SELECT episode_id, at, kind, state, profit, verified, reval_status, reval_profit, reval_at,"
                f" publication_verified, identity_verified FROM transitions"
                f" WHERE episode_id IN ({ph}) ORDER BY episode_id, at ASC, id ASC",
                eids,
            ).fetchall():
                t_by_ep[tr[0]].append(tr[1:])
            for (eid, since, last, ended, state, live, profit, iver, pver,
                 cur_ver_at, cur_conf_at, latest_sum_blob) in rows:
                last_id = eid
                summary = _safe_decode(latest_sum_blob) if latest_sum_blob else {}
                sett_ok = summary.get("settlement") == "verified"
                trows = t_by_ep.get(eid) or []
                was_v, valid_sec, first_conf = _compute_episode_verification(
                    state, since, last, ended, live, profit, trows, settlement_verified=sett_ok,
                )
                if not was_v and pver == 1:
                    was_v = 1
                    lim = _policy_valid_age(profit, live=bool(live))
                    ep_end = float(ended) if (state != "active" and _finite_ts(ended) is not None) else float(last)
                    valid_sec = round(max(0.0, min(ep_end - float(since), lim)), 3)
                    first_conf = first_conf or since
                ver_at = cur_ver_at
                if ver_at is None:
                    if first_conf is not None:
                        ver_at = since if (iver == 1 and sett_ok) else first_conf
                    elif iver == 1 and sett_ok:
                        ver_at = since
                conf_at = cur_conf_at if cur_conf_at is not None else first_conf
                self._con.execute(
                    "UPDATE episodes SET detected_at = COALESCE(detected_at, ?),"
                    " verified_at = COALESCE(verified_at, ?), confirmed_at = COALESCE(confirmed_at, ?),"
                    " was_verified = MAX(COALESCE(was_verified, 0), ?),"
                    " valid_verification_sec = MAX(COALESCE(valid_verification_sec, 0.0), ?) WHERE id = ?",
                    (since, ver_at, conf_at, int(was_v), float(valid_sec), eid),
                )
        self._con.execute(
            "INSERT OR IGNORE INTO history_meta (key, value) VALUES ('backfill_lifecycle_v1', '1')")

    def _backfill_scan_absent_body(self) -> None:
        """Presný R8 backfill (77): len Inspector lane A + end_kind/type/reason/stav presne
        zhoda znaku. Prepíše IBA stĺpce end_cause (epizódy + prechody); blob ostáva
        byte-for-byte ('unknown' ostáva v source snapshot). Nematchujúce riadky nedotknuté."""
        self._con.execute(
            "UPDATE episodes SET end_cause = ? WHERE producer = 'inspector' AND lane = 'A'"
            " AND state = 'invalid' AND end_kind = 'ended' AND end_cause = 'unknown' AND reason = ?",
            (SCAN_ABSENT_CAUSE, _SCAN_ABSENT_REASON))
        self._con.execute(
            "UPDATE transitions SET end_cause = ? WHERE producer = 'inspector' AND lane = 'A'"
            " AND state = 'invalid' AND end_kind = 'ended' AND end_cause = 'unknown' AND reason = ?",
            (SCAN_ABSENT_CAUSE, _SCAN_ABSENT_REASON))

        self._con.execute(
            "INSERT OR IGNORE INTO history_meta (key, value) VALUES ('backfill_scan_absent', '1')")

    def _normalize_interrupted(self, *, _own_txn: bool = True) -> None:
        """Jediné normalizačné telo: interrupted epizódy/prechody nesmú niesť stale
        end_kind/end_cause ani v stĺpcoch, ani v dekódovanom JSON blobe. SQL stav je
        autoritatívny pre latest/interrupted riadky: strip vždy, keď SQL hovorí interrupted
        (bez ohľadu na blob state) — kanonická read projekcia v _ep_summary/_transitions/
        episode() robí to isté aj pre už-označený archív; opps.data ostáva byte-for-byte
        a projekcia je len čítacia v page(). Platné terminálne riadky ostávajú nedotknuté
        aj pri nekonzistentnom blobe; first_data (historický prvý snapshot) sa stripuje len
        keď sám hlási interrupted. Volajúci je vo vlastnej transakcii (`_own_txn=False` =
        v1 cesta na konci svojej transakcie, bez markeru)."""
        def _body() -> None:
            self._con.execute(
                "UPDATE episodes SET end_kind = NULL, end_cause = NULL"
                " WHERE state = 'interrupted' AND (end_kind IS NOT NULL OR end_cause IS NOT NULL)")
            self._con.execute(
                "UPDATE transitions SET end_kind = NULL, end_cause = NULL"
                " WHERE (kind = 'interrupted' OR state = 'interrupted')"
                " AND (end_kind IS NOT NULL OR end_cause IS NOT NULL)")
            def _strip_rows(sql: str, setcol: str, upd_col: str, *, blob_state=None) -> None:
                # keyset po id: jeden chunk blobov, nikdy celý archív v RAM
                last_id = 0
                while True:
                    rows = self._con.execute(sql, (last_id,)).fetchall()
                    if not rows:
                        return
                    for rid, blob in rows:
                        last_id = rid
                        rec = _safe_decode(blob)
                        if not rec or (blob_state is not None and rec.get("state") != blob_state):
                            continue      # nede kódovateľné / (first_data) nesúlad stavu
                        if any(k in rec for k in ("end_kind", "end_cause", "cause")):
                            self._con.execute(
                                f"UPDATE {upd_col} SET {setcol} = ? WHERE id = ?",
                                (_blob(_strip_end_fields(rec)), rid))
            _strip_rows("SELECT id, latest_data FROM episodes WHERE state = 'interrupted' AND id > ?"
                        " ORDER BY id LIMIT 500", "latest_data", "episodes")
            _strip_rows("SELECT id, first_data FROM episodes WHERE state = 'interrupted' AND id > ?"
                        " ORDER BY id LIMIT 500", "first_data", "episodes", blob_state="interrupted")
            _strip_rows("SELECT id, data FROM transitions"
                        " WHERE (kind = 'interrupted' OR state = 'interrupted') AND id > ?"
                        " ORDER BY id LIMIT 500", "data", "transitions")
            # opps.data sa na zápise NEprepisuje (byte-for-byte dôkaz); projekcia je čítacia v page()
        if _own_txn:
            def normalize():
                _body()
                self._con.execute(
                    "INSERT OR IGNORE INTO history_meta (key, value) VALUES ('backfill_v2', '1')")
            self._run_transaction(normalize)
        else:
            _body()


    def _lanes(self) -> tuple[str, ...]:
        if self.producer == "scanner":
            return ("scanner",)
        if self.producer == "inspector":
            return ("A", "B")
        return (self.producer,)

    def _finish_interrupted(self, *, force: bool = False) -> None:
        """Vlastný producent: aktívne výskyty = prerušené (stĺpce aj JSON). Historický JSON-repair
        sweep skorumpovaných riadkov beží len raz (`history_meta.json_repaired`); bežný reštart
        dotkne len aktívne riadky vlastných dráh (bounded). Chyba = rollback pod zámkom + raise,
        `_recovered` sa nastaví až po úspešnom COMMITe (retry na tom istom objekte funguje)."""
        if getattr(self, "_recovered", False) and not force:
            return                      # recovery sa robí presne raz (pozri defer_recovery);
                                        # force len pre receipt-based replay marker outboxu
        if force and self.producer == "inspector" and not self._disk_ok():
            # forced marker pod disk-guardom nesmie prerušiť epizódy: signalizuj retry,
            # aby outbox marker ostal pending a uplatnil sa až po uvoľnení miesta.
            raise _DiskGuardRetry("disk guard: forced recovery odložená")
        self._interrupt(None, _REASONS.get(self.producer, f"Producent {self.producer} sa reštartoval počas aktívneho výskytu"))
        self._recovered = True        # až po COMMITe; BUSY predtým = retry na tom istom objekte

    def episode_by_key_since(self, key: str, since, *, lane: str = "A") -> dict | None:
        """Race fallback pre feedback: presná epizóda (producer, lane, key, since),
        inak perzistovaný alias — rovnaký tvar ako episode(snapshots=True);
        nikdy interval-guess. Lane rozsah je povinný, lebo A aj B môžu niesť
        rovnaké (producer, key, since); bez filtra by tieň mohol presadiť
        nesprávny riadok. Alias rešpektuje rovnakú lane."""
        try:
            since = float(since)
        except (TypeError, ValueError):
            return None
        if since != since or since in (float("inf"), float("-inf")):
            return None
        eid = None
        with self._lock:
            row = self._con.execute(
                "SELECT id FROM episodes WHERE producer = ? AND lane = ? AND key = ? AND since = ?"
                " ORDER BY id DESC LIMIT 1",
                (self.producer, lane, key, since)).fetchone()
            if row is None:
                al = self._con.execute(
                    "SELECT episode_id FROM episode_aliases WHERE producer = ? AND lane = ? AND key = ?"
                    " AND alias_since = ? ORDER BY episode_id DESC LIMIT 1",
                    (self.producer, lane, key, since)).fetchone()
                if al is not None:
                    row = self._con.execute(
                        "SELECT id FROM episodes WHERE id = ? AND lane = ?", (al[0], lane)).fetchone()
            eid = row[0] if row is not None else None
        return self.episode(eid) if eid is not None else None

    def episode_meta(self, episode_id: int) -> tuple[str, float, str] | None:
        """(key, since, lane) epizódy bez dekóduvania BLOB snapshotov — len
        pre batch dohľadanie feedback identity (žiadny lock-contention na
        zlib dáta)."""
        try:
            eid = int(episode_id)
        except (TypeError, ValueError):
            return None
        with self._lock:
            row = self._con.execute(
                "SELECT key, since, lane FROM episodes WHERE id = ?", (eid,)).fetchone()
        return (str(row[0]), float(row[1]), str(row[2])) if row is not None else None

    def episode_alias_pairs(self, episode_id: int) -> list[tuple[str, float]]:
        """Všetky (key, alias_since) páry epizódy vrátane kanonického
        (key, since) — pre GET feedback dohľadanie votes zapísaných pod
        aliasovaným since. Len metadáta, žiadne dáta snapshotov."""
        try:
            eid = int(episode_id)
        except (TypeError, ValueError):
            return []
        with self._lock:
            head = self._con.execute(
                "SELECT key, since FROM episodes WHERE id = ?", (eid,)).fetchone()
            if head is None:
                return []
            pairs = [(str(head[0]), float(head[1]))]
            for k, s in self._con.execute(
                    "SELECT key, alias_since FROM episode_aliases WHERE episode_id = ?", (eid,)).fetchall():
                pairs.append((str(k), float(s)))
        return pairs

    def interrupt_run(self, run: str, reason: str) -> None:
        """Riadne zastavenie producenta: aktívne výskyty IBA behu `run` → interrupted (ended = last).
        Iné behy (aj novší proces) ostávajú nedotknuté; opakovanie = no-op (berie len state 'active').
        Volať až po dokázanom draine, inak by replay spoolu prerušený výskyt znovu oživil."""
        self._interrupt(run, reason)

    def _interrupt(self, only_run: str | None, reason: str) -> None:
        reason = reason or _REASONS.get(self.producer, "Producent sa reštartoval počas aktívneho výskytu")
        lanes = self._lanes()
        ph = ",".join("?" * len(lanes))
        run_sql_f, run_args = (" AND run = ?", [only_run]) if only_run is not None else ("", [])
        try:
            def interrupt():
                repaired: dict[tuple, bytes] = {}
                sweep_key = f"json_repaired:{self.producer}"   # per-producer: scanner sweep nesmie umlčať inspector
                sweep = only_run is None and not self._con.execute(
                    "SELECT 1 FROM history_meta WHERE key = ?", (sweep_key,)).fetchone()
                states = ("active", "interrupted", "invalid") if sweep else ("active",)
                if sweep:
                    self._con.execute(
                        "INSERT OR IGNORE INTO history_meta (key, value) VALUES (?, '1')", (sweep_key,))
                if self.producer == "inspector" and only_run is None:
                    run_sql = ("SELECT id, ended, updated, data FROM runs" if sweep
                               else "SELECT id, ended, updated, data FROM runs WHERE ended IS NULL")
                    for rid, ended, updated, data in self._con.execute(run_sql).fetchall():
                        try:
                            run = json.loads(data)
                        except Exception:
                            continue
                        want = ended if ended is not None else updated
                        if run.get("ended") != want or ended is None:
                            run["ended"] = want
                            self._con.execute(
                                "UPDATE runs SET ended = ?, data = ? WHERE id = ?",
                                (want, json.dumps(run, ensure_ascii=False, separators=(",", ":"), default=str), rid))
                run_states = ",".join("?" * len(states))
                for lane, run_id, key, since, last, ended, state, col_reason, data in self._con.execute(
                        f"SELECT lane, run, key, since, last, ended, state, reason, data FROM opps "
                        f"WHERE lane IN ({ph}) AND state IN ({run_states}){run_sql_f}",
                        list(lanes) + list(states) + run_args).fetchall():
                    rec = _safe_decode(data)
                    if not rec:
                        continue
                    new_state, new_ended, new_reason, changed = state, ended, col_reason, False
                    if state == "active":
                        new_state, new_ended, new_reason, changed = "interrupted", last, reason, True
                    elif rec.get("state") != state:
                        changed = True
                    if changed or rec.get("state") != new_state:
                        if new_state == "interrupted":
                            rec = _interrupted_rec(rec, new_ended, new_reason or reason)
                        else:
                            rec = {**rec, "state": new_state, "invalid_at": new_ended}
                            if new_reason:
                                rec["reason"] = new_reason
                        blob = zlib.compress(json.dumps(rec, ensure_ascii=False, separators=(",", ":"),
                                                         default=str).encode(), LEVEL)
                        self._con.execute(
                            "UPDATE opps SET state = ?, ended = ?, reason = ?, data = ? "
                            "WHERE lane = ? AND run = ? AND key = ? AND since = ?",
                            (new_state, new_ended, new_reason, blob, lane, run_id, key, since))
                        repaired[(lane, run_id, key, since)] = blob
                for (eid, lane, run_id, key, since, last, ep_gk, latest_blob, previous_summary) in self._con.execute(
                        "SELECT id, lane, run, key, since, last, group_key, latest_data, latest_summary FROM episodes "
                        f"WHERE producer = ? AND state = 'active'{run_sql_f}", [self.producer] + run_args).fetchall():
                    blob = repaired.get((lane, run_id, key, since))
                    if blob is None:
                        rec = _interrupted_rec(_safe_decode(latest_blob), last, reason)
                        blob = zlib.compress(json.dumps(rec, ensure_ascii=False, separators=(",", ":"),
                                                         default=str).encode(), LEVEL)
                    else:
                        rec = _interrupted_rec(_safe_decode(blob), last, reason)
                        blob = zlib.compress(json.dumps(rec, ensure_ascii=False, separators=(",", ":"),
                                                         default=str).encode(), LEVEL)
                    m = _meaningful(rec)
                    # Preserve explicit nulls. A recovery clock is never a quote.
                    summary = previous_summary or _blob(_list_summary(rec))
                    if self.producer == "inspector" and previous_summary:
                        summary = _interrupted_summary(previous_summary, latest_blob, key, since, last, ep_gk)
                    self._con.execute(
                        "UPDATE episodes SET state = 'interrupted', ended = ?, invalid_at = ?, reason = ?, latest_data = ?,"
                        " latest_summary = ?, end_kind = NULL, end_cause = NULL,"
                        " publication_verified = ?, identity_verified = ? WHERE id = ?",
                        (last, last, reason, blob, summary,
                         (None if _pub_verified(rec) is None else int(_pub_verified(rec))),
                         int(bool(rec.get("identity_verified"))), eid))
                    self._con.execute(
                        "INSERT INTO transitions (episode_id, producer, lane, group_key, key, at, kind, state,"
                        " profit, reason, censored, verified, provisional, reval_status, reval_profit, reval_at,"
                        " end_kind, end_cause, fingerprint, publication_verified, identity_verified, data)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (eid, self.producer, lane, ep_gk, key, last, "interrupted", m[0], m[1], m[2],
                         int(m[3]), int(m[4]), int(m[5]), m[6], m[7], m[8], None, None, m[11],
                         (None if m[12] is None else int(m[12])), int(m[4]), blob))
                if only_run is None:
                    self._import_legacy()

            self._run_transaction(interrupt)
        except sqlite3.Error as e:
            self.last_error = str(e)
            self.errors += 1
            log.exception("Oprava prerušenej histórie arbitráže zlyhala")
            raise

    def _import_legacy(self) -> None:
        """Len raz (`history_meta.legacy_imported`): legacy riadky opps bez epizódy → epizóda
        origin=legacy_import s jediným prechodom imported. Producent podľa dráhy (scanner nikdy ako
        Inspector). Prvý snapshot = jediný prežilší snapshot (opps.data)."""
        if self._con.execute("SELECT 1 FROM history_meta WHERE key = 'legacy_imported'").fetchone():
            return
        have = {(r[0], r[1], r[2], r[3], r[4]) for r in self._con.execute(
            "SELECT producer, lane, run, key, since FROM episodes").fetchall()}
        # Zachované divergentné opps riadky (reconcile bez bezpečnej kanoniky) sú
        # úzko vnorené v okne epizódy: [row.since, row.last] ⊆ [ep.since, ep.last]
        # pri rovnakej dráhe/behu/kľúči (nezávisle od uloženého producenta — import
        # producenta odvodzuje z dráhy). Len takéto riadky preskočiť; čiastočne
        # prekrývajúce riadky sú odlišný legacy záznam a importujú sa normálne.
        # Index episodes_lane_run_key_span + EXISTS: žiadny scan všetkých epizód.
        for (lane, run_id, key, since, last, ended, state, reason, profit, best, data) in self._con.execute(
                "SELECT lane, run, key, since, last, ended, state, reason, profit, best, data FROM opps").fetchall():
            ident = (_derived_producer(lane), lane, run_id, key, since)
            if ident in have:
                continue
            rec = _safe_decode(data)
            if not rec:
                continue
            # Plné vnorenie vrátane rovnakého since: kanonický riadok @ep.since
            # cudzej epizódy (identita have podľa producenta nesedí) nesmie vzniknúť
            # ako phantom legacy_import. Čiastočný presah (row.last > ep.last) ostáva
            # odlišným legacy záznamom — podmienka last >= ho nepustí cez.
            contained = self._con.execute(
                "SELECT 1 FROM episodes WHERE lane = ? AND run = ? AND key = ?"
                " AND since <= ? AND last >= ? LIMIT 1",
                (lane, run_id, key, since, last)).fetchone()
            if contained:
                continue                  # divergentný pozostatok cudzej epizódy: žiadny nový dôkaz
            # SQL stĺpce sú autoritatívne pred importom (aj cudzej dráhy): zarovnaj blob, inak by
            # Scanner importoval skorumpovaný active JSON a Inspector by neskôr videl rozpor.
            rec = {**rec, "state": state, "profit": profit if profit is not None else rec.get("profit"),
                   "reason": reason if reason is not None else rec.get("reason"),
                   "invalid_at": rec.get("invalid_at") if state == "active" else (ended if ended is not None else rec.get("invalid_at"))}
            if state == "interrupted":
                rec = _strip_end_fields(rec)   # SQL interrupted: blob nesmie niesť stale end_*
            blob = zlib.compress(json.dumps(rec, ensure_ascii=False, separators=(",", ":"),
                                            default=str).encode(), LEVEL)
            m = _meaningful(rec)
            summary = _blob(_list_summary(rec))
            ek, ec = _end_kind(rec)
            cur = self._con.execute(
                "INSERT INTO episodes (producer, lane, run, group_key, key, since, started, last, ended, state,"
                " origin, seen_count, first_profit, profit, best, reason, invalid_at, sport, live, books, search,"
                " first_data, latest_data, first_summary, latest_summary, end_kind, end_cause, fingerprint,"
                " publication_verified, identity_verified, detected_at, verified_at, confirmed_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (ident[0], lane, run_id, group_key(rec), key, since, since, last, ended, state, "legacy_import", 1,
                 profit, profit, best, reason, rec.get("invalid_at") if state != "active" else ended,
                 _sport(rec), _live(rec), _books(rec), _search(rec), blob, blob, summary, summary, ek, ec, m[11],
                 (None if m[12] is None else int(m[12])), int(m[4]),
                 since, _rec_verified_at(rec, since), _rec_confirmed_at(rec, last)))
            eid_new = cur.lastrowid
            self._con.execute(
                "INSERT INTO transitions (episode_id, producer, lane, group_key, key, at, kind, state, profit,"
                " reason, censored, verified, provisional, reval_status, reval_profit, reval_at, end_kind, end_cause, fingerprint, publication_verified, identity_verified, data)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (eid_new, ident[0], lane, group_key(rec), key, last, "imported", m[0], m[1], m[2],
                 int(m[3]), int(m[4]), int(m[5]), m[6], m[7], m[8], ek, ec, m[11],
                 (None if m[12] is None else int(m[12])), int(m[4]), blob))
            self._refresh_episode_verification(eid_new, state, since, last, ended, _live(rec), profit, rec)
            have.add(ident)
        self._con.execute("INSERT OR IGNORE INTO history_meta (key, value) VALUES ('legacy_imported', '1')")

    def _disk_ok(self) -> bool:
        if not self.min_free_mb:
            self.disk_paused = False
            return True
        try:
            ok = shutil.disk_usage(os.path.dirname(os.path.abspath(self.path))).free >= self.min_free_mb * 1024**2
        except OSError:
            ok = False
        self.disk_paused = not ok
        if not ok:
            self.last_error = f"disk: voľných menej ako {self.min_free_mb:g} MB"
        return ok

    def record(self, producer: str, lane: str, run: str, rec: dict, meta: dict | None = None) -> bool:
        """Zápis jedného záznamu inštancie viazanej na svojho producenta; chyba DB dávky sa propaguje
        (rollback, nič sa ticho nezahodí). Pod rezervou disku vráti False a počíta `skipped`."""
        if producer != self.producer:
            raise ValueError(f"ArbHistory je viazaná na producenta {self.producer!r}, nie {producer!r}")
        return self.write([(lane, run, rec, meta or _EMPTY_META)])

    def write(self, rows: list[tuple[str, str, dict, dict]], *, batch_id: str | None = None) -> bool:
        """rows = (dráha, beh, záznam príležitosti, meta) – meta: profil, revízie, vstup (všetko voliteľné).
        Celá dávka v jednej transakcii; pri DB chybe rollback a výnimka sa propaguje volajúcemu.
        `batch_id` (len replay spoolu): receipt `history_replays` v rovnakej transakcii — opakovaný
        replay je no-op. Vráti True, ak sa dávka práve aplikovala; False pri už aplikovanej (aj po
        disk-pause bežného zápisu; prázdna dávka nikdy receipt nevytvára)."""
        if not rows:
            return False
        if not self._disk_ok():
            self.skipped += len(rows)
            if self.producer == "scanner":
                raise OSError("disk_paused: história scanneru nedá zapísať, dávka patrí do spoolu")
            return False
        items = []
        for lane, run, rec, meta in rows:
            meta = meta or _EMPTY_META
            profile = meta.get("profile") or {}
            inp = meta.get("input") or {}
            state = rec.get("state") or "active"
            since = rec.get("active_since") or rec.get("first_seen") or self._clock()
            last = rec.get("last_seen") or since
            if state != "active":
                last = max(last, rec.get("invalid_at") or 0.0)   # invalidation nesmie mať starší čas než koniec
            profit = _profit(rec)
            best_cand = rec.get("best_profit") if rec.get("best_profit") is not None else profit
            items.append((lane, run, rec, meta, profile, inp, since, last, state, profit, best_cand))
        try:
            def apply_batch():
                if batch_id is not None:
                    if self._con.execute("SELECT 1 FROM history_replays WHERE batch_id = ?",
                                         (batch_id,)).fetchone():
                        return None
                    self._con.execute("INSERT INTO history_replays (batch_id, applied_at) VALUES (?, ?)",
                                      (batch_id, self._clock()))
                data = []
                for lane, run, rec, meta, profile, inp, since, last, state, profit, best_cand in items:
                    target = self._resolve_episode(lane, run, rec["key"], since, last)
                    if target is not None and target[4] != "active":
                        continue      # uzavretý cieľ je nemenný: žiadne neskoršie ceny ani posteriorné potvrdenie
                    if target is not None and last < target[2]:
                        own = target[1] == since or self._con.execute(
                            "SELECT 1 FROM episode_aliases WHERE producer = ? AND lane = ? AND run = ? AND key = ?"
                            " AND alias_since = ? AND episode_id = ?",
                            (self.producer, lane, run, rec["key"], since, target[0])).fetchone() is not None
                        if state == "active" or not own:
                            continue      # oneskorené/replay alebo cudzí výskyt: nič sa nesmie regresovať
                        # Koniec vlastného výskytu sa nezahodí: dráha počíta čas od začiatku výpočtu a revalidácia
                        # pri čítaní mohla epizódu medzitým posunúť. Uzavri ju v jej poslednom čase (bez regresie).
                        last = target[2]
                        rec = {**rec, "last_seen": last, "invalid_at": last}
                    if target is None and since > last:
                        continue      # malformed: since po last bez adoptovateľného cieľa nemôže začať epizódu
                    ep_best = target[3] if target is not None else None
                    best = best_cand if ep_best is None else (
                        best_cand if best_cand is not None and best_cand > ep_best else ep_best)
                    source_since = since
                    if target is not None and target[1] != since:
                        since = target[1]     # kanonický since adoptovanej epizódy na oboch projekciách
                        self._con.execute(
                            "INSERT OR IGNORE INTO episode_aliases (producer, lane, run, key, alias_since, episode_id)"
                            " VALUES (?, ?, ?, ?, ?, ?)",
                            (self.producer, lane, run, rec["key"], source_since, target[0]))
                    rec = {**rec, "active_since": since, "first_seen": since, "best_profit": best}
                    if state == "interrupted":
                        rec = _strip_end_fields(rec)   # blob+stĺpce nesmú niesť stale end_* zvyšky
                        if not rec.get("reason"):
                            rec = {**rec, "reason": _REASONS.get(self.producer, "Producent sa reštartoval počas aktívneho výskytu")}
                    blob = _blob({**rec, "score": (rec.get("match_confidence") or {}).get("score"),
                                  "meta": meta})
                    self._upsert_episode(lane, run, rec, since, last, state, profit, blob, best,
                                         target)
                    data.append((lane, run, rec["key"], since, last,
                                 rec.get("invalid_at") if state != "active" else None, state, profile.get("name"),
                                 profile.get("version"), profile.get("digest"), meta.get("config_revision"),
                                 inp.get("seq"), inp.get("digest"), int(bool(rec.get("identity_verified"))),
                                 int(bool(rec.get("identity_provisional"))), profit, best,
                                 rec.get("reason"), blob))
                if data:
                    self._con.executemany(
                        "INSERT INTO opps (lane, run, key, since, last, ended, state, profile, profile_version,"
                        " profile_digest, config_revision, input_seq, input_digest, verified, diagnostic, profit, best,"
                        " reason, data) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
                        " ON CONFLICT (lane, run, key, since) DO UPDATE SET last=excluded.last, ended=excluded.ended,"
                        " state=excluded.state, input_seq=excluded.input_seq, input_digest=excluded.input_digest,"
                        " verified=excluded.verified, profit=excluded.profit, best=excluded.best,"
                        " reason=excluded.reason, data=excluded.data WHERE excluded.last >= opps.last", data)
                return len(data)

            applied = self._run_transaction(apply_batch)
            if applied is None:
                return False
            self.written += applied
            self.last_error = None
            if applied:
                self.prune()
            return True
        except sqlite3.Error as e:
            self.errors += 1
            self.skipped += len(items)
            self.last_error = str(e)
            log.exception("História arbitráže sa nezapísala")
            raise

    def _resolve_episode(self, lane: str, run: str, key: str, since: float, last: float):
        """Cieľ (id, since, last, best, state, latest_summary): presný riadok; explicitný alias pozorovaný pri adopcii;
        uzavretá epizóda, ktorej interval [since,last] obsahuje prichádzajúci `since`; inak otvorená na adopciu.
        Uzavretý cieľ write() úplne ignoruje — nový výskyt vzniká až z vlastného nového since."""
        base = ("SELECT id, since, last, best, state, latest_summary FROM episodes"
                " WHERE producer = ? AND lane = ? AND run = ? AND key = ?")
        row = self._con.execute(base + " AND since = ?",
                                (self.producer, lane, run, key, since)).fetchone()
        if row is not None:
            return row
        alias = self._con.execute(
            "SELECT episode_id FROM episode_aliases WHERE producer = ? AND lane = ? AND run = ? AND key = ?"
            " AND alias_since = ?", (self.producer, lane, run, key, since)).fetchone()
        if alias is not None:
            row = self._con.execute(base + " AND id = ?",
                                    (self.producer, lane, run, key, alias[0])).fetchone()
            if row is not None:
                return row
        row = self._con.execute(
            base + " AND state != 'active' AND ? < last AND ? > since ORDER BY last DESC, id DESC LIMIT 1",
            (self.producer, lane, run, key, since, last)).fetchone()
        if row is not None:
            return row
        return self._con.execute(
            base + " AND state = 'active' ORDER BY since DESC LIMIT 1",
            (self.producer, lane, run, key)).fetchone()

    def _upsert_episode(self, lane: str, run: str, rec: dict, since: float, last: float, state: str,
                        profit, blob: bytes, best_cand=None, target=None) -> None:
        """Epizóda (producent, dráha, beh, kľúč, since): prvý snapshot nemenný; prechod len pri významnej zmene.
        `target` je už vyriešený riadok z write() (bez opakovaného lookupu); None = nová epizóda."""
        key, gk = rec["key"], group_key(rec)
        row = target
        m = _meaningful(rec)
        terminal = state != "active"
        invalid_at = rec.get("invalid_at") if terminal else None
        if row is None:
            summary = _blob(_list_summary(rec))
            ek, ec = _end_kind(rec)
            det_at = _finite_ts(rec.get("detected_at")) or since
            ver_at = _rec_verified_at(rec, last if terminal else since)
            conf_at = _rec_confirmed_at(rec, last)
            cur = self._con.execute(
                "INSERT INTO episodes (producer, lane, run, group_key, key, since, started, last, ended, state,"
                " origin, seen_count, first_profit, profit, best, reason, invalid_at, sport, live, books, search,"
                " first_data, latest_data, first_summary, latest_summary, end_kind, end_cause, fingerprint,"
                " publication_verified, identity_verified, detected_at, verified_at, confirmed_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (self.producer, lane, run, gk, key, since, since, last, invalid_at if terminal else None, state,
                 "live", 1, profit, profit, best_cand, rec.get("reason"), invalid_at,
                 _sport(rec), _live(rec), _books(rec), _search(rec), blob, blob, summary, summary,
                 ek if terminal else None, ec, m[11],
                 (None if m[12] is None else int(m[12])), int(m[4]),
                 det_at, ver_at, conf_at))
            eid_new = cur.lastrowid
            kind = "interrupted" if state == "interrupted" else "invalidated" if terminal else "appeared"
            self._insert_transition(eid_new, lane, gk, key, last, kind, m, blob)
            self._refresh_episode_verification(eid_new, state, since, last, invalid_at if terminal else None,
                                               _live(rec), profit, rec)
            return
        eid, ep_since, ep_last, _ep_best, _ep_state, previous_summary = row
        if last < ep_last:
            return           # oneskorené/replay: nemení ani epizódu, ani prechody
        prev = self._con.execute(
            "SELECT state, profit, reason, censored, verified, provisional, reval_status, reval_profit, reval_at,"
            " end_kind, end_cause, fingerprint, publication_verified FROM transitions WHERE episode_id = ? ORDER BY at DESC, id DESC LIMIT 1", (eid,)).fetchone()
        if prev is not None:
            prev_m = (prev[0], prev[1], prev[2], bool(prev[3]), bool(prev[4]), bool(prev[5]),
                      prev[6], prev[7], prev[8], prev[9], prev[10], prev[11],
                      None if prev[12] is None else bool(prev[12]))
            if prev_m != m:
                self._insert_transition(eid, lane, gk, key, last, _kind(prev_m, m), m, blob)
        ek, ec = _end_kind(rec)
        ver_at = _rec_verified_at(rec, last)
        conf_at = _rec_confirmed_at(rec, last)
        self._con.execute(
            "UPDATE episodes SET last = ?, ended = ?, state = ?, profit = ?,"
            " best = ?, reason = ?,"
            " invalid_at = ?, sport = ?, live = ?, books = ?, search = ?, latest_data = ?, latest_summary = ?,"
            " end_kind = ?, end_cause = ?, fingerprint = ?, publication_verified = ?, identity_verified = ?,"
            " detected_at = COALESCE(detected_at, ?), verified_at = COALESCE(verified_at, ?),"
            " confirmed_at = COALESCE(confirmed_at, ?),"
            " seen_count = seen_count + 1 WHERE id = ?",
            (last, invalid_at if terminal else None, state, profit, best_cand, rec.get("reason"),
             invalid_at, _sport(rec), _live(rec), _books(rec), _search(rec), blob,
             _blob(_list_summary(rec, previous_summary)), ek if terminal else None, ec, m[11],
             (None if m[12] is None else int(m[12])), int(m[4]),
             ep_since, ver_at, conf_at, eid))
        self._refresh_episode_verification(eid, state, ep_since, last, invalid_at if terminal else None,
                                           _live(rec), profit, rec)

    def _refresh_episode_verification(self, eid: int, state: str, since: float, last: float,
                                      ended, live, profit, rec: dict) -> None:
        """Update was_verified, valid_verification_sec and confirmed_at from episode transitions."""
        trows = self._con.execute(
            "SELECT at, kind, state, profit, verified, reval_status, reval_profit, reval_at,"
            " publication_verified, identity_verified FROM transitions"
            " WHERE episode_id = ? ORDER BY at ASC, id ASC",
            (eid,),
        ).fetchall()
        sett_ok = rec.get("settlement") == "verified"
        was_v, valid_sec, first_conf = _compute_episode_verification(
            state, since, last, ended, live, profit, trows,
            settlement_verified=sett_ok, max_age=rec.get("max_age"),
        )
        self._con.execute(
            "UPDATE episodes SET was_verified = MAX(COALESCE(was_verified, 0), ?),"
            " valid_verification_sec = MAX(COALESCE(valid_verification_sec, 0.0), ?),"
            " confirmed_at = COALESCE(confirmed_at, ?) WHERE id = ?",
            (int(was_v), float(valid_sec), first_conf, eid),
        )

    def _insert_transition(self, eid: int, lane: str, gk: str, key: str, at: float, kind: str, m: tuple,
                           blob: bytes) -> None:
        ek = m[9] if len(m) > 9 else None
        ec = m[10] if len(m) > 10 else None
        fp = m[11] if len(m) > 11 else None
        pv = m[12] if len(m) > 12 else None
        self._con.execute(
            "INSERT INTO transitions (episode_id, producer, lane, group_key, key, at, kind, state, profit, reason,"
            " censored, verified, provisional, reval_status, reval_profit, reval_at, end_kind, end_cause, fingerprint,"
            " publication_verified, identity_verified, data)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (eid, self.producer, lane, gk, key, at, kind, m[0], m[1], m[2], int(m[3]), int(m[4]), int(m[5]),
             m[6], m[7], m[8], ek, ec, fp, (None if pv is None else int(pv)), int(m[4]), blob))

    def terminal_exists(self, *, lane: str, run: str, key: str, since: float,
                        group_key: str, end_kind: str, end_cause: str) -> bool:
        """Exact durable evidence for one operator terminal.

        Identity is producer + lane + run + key + exact since, or a persisted
        episode_aliases row for that exact source since. This deliberately does
        NOT use _resolve_episode's closed-interval/active adoption fallbacks: a
        different episode, producer, run, or an unpersisted alias is not proof.
        Group/end_kind/end_cause must match the episode columns exactly.
        """
        exact = (self.producer, lane, run, key, float(since), group_key, end_kind, end_cause)
        with self._lock:
            row = self._con.execute(
                "SELECT 1 FROM episodes "
                "WHERE producer = ? AND lane = ? AND run = ? AND key = ? AND since = ? "
                "AND group_key = ? AND end_kind = ? AND end_cause = ? LIMIT 1",
                exact).fetchone()
            if row is not None:
                return True
            row = self._con.execute(
                "SELECT 1 FROM episode_aliases a "
                "JOIN episodes e ON e.id = a.episode_id "
                "WHERE a.producer = ? AND a.lane = ? AND a.run = ? AND a.key = ? "
                "AND a.alias_since = ? AND e.producer = a.producer "
                "AND e.lane = a.lane AND e.run = a.run AND e.key = a.key "
                "AND e.group_key = ? AND e.end_kind = ? AND e.end_cause = ? LIMIT 1",
                (self.producer, lane, run, key, float(since), group_key, end_kind, end_cause)).fetchone()
            return row is not None

    def save_run(self, run: dict) -> bool:
        if self.producer != "inspector":
            raise ValueError("runs ukladá len producent inspector")
        if not self._disk_ok():
            self.skipped += 1
            return False
        try:
            with self._lock:
                # Tento jediný zápis používa autocommit. Po neúspešnom ROLLBACK
                # ho pred cudzou transakciou nechráni BEGIN ako ostatné zápisy.
                if self._con.in_transaction and not self._txn_depth:
                    raise sqlite3.OperationalError("save_run: neukončená transakcia archívu")
                self._con.execute(
                    "INSERT INTO runs (id, started, ended, updated, data) VALUES (?,?,?,?,?) ON CONFLICT (id) DO "
                    "UPDATE SET ended=excluded.ended, updated=excluded.updated, data=excluded.data",
                    (run["id"], run["started"], run.get("ended"), run.get("updated", self._clock()),
                     json.dumps(run, ensure_ascii=False, separators=(",", ":"), default=str)))
            self.last_error = None
            return True
        except sqlite3.Error as e:
            self.errors += 1
            self.last_error = str(e)
            log.exception("Štatistika behu porovnania sa nezapísala")
            raise

    def prune(self, force: bool = False) -> None:
        """Permanentná história: retencia už nič nemaže (len drží rytmus volania kvôli kompatibilite)."""
        now = self._clock()
        if not force and now - self._pruned < PRUNE_SEC:
            return
        self._pruned = now

    def _size(self) -> int:
        pages = self._con.execute("PRAGMA page_count").fetchone()[0] - self._con.execute(
            "PRAGMA freelist_count").fetchone()[0]
        return pages * self._con.execute("PRAGMA page_size").fetchone()[0]

    def clear(self, lanes: list[str]) -> int:
        """Explicitné zmazanie operátorom: legacy `opps` danej dráhy + jej epizódy/prechody. Aktívne
        príležitosti výpočtu sa nedotkne (pri ďalšej zmene sa zapíšu znova). Raz importované legacy
        riadky sa po zmazaní `opps` neimportujú znova (sú preč aj zdrojové riadky)."""
        if not lanes:
            return 0
        ph = ",".join("?" * len(lanes))

        def delete_lanes():
            n = self._con.execute(f"DELETE FROM opps WHERE lane IN ({ph})", lanes).rowcount
            self._con.execute(f"DELETE FROM transitions WHERE lane IN ({ph})", lanes)
            self._con.execute(f"DELETE FROM episodes WHERE lane IN ({ph})", lanes)
            self._con.execute(f"DELETE FROM episode_aliases WHERE lane IN ({ph})", lanes)
            self._con.execute(
                "INSERT INTO history_meta (key, value) VALUES ('history_gen', '1')"
                " ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1")
            return n

        n = self._run_transaction(delete_lanes)
        for lane in lanes:
            self.cleared[lane] = self._clock()
        return n

    def page(self, lane: str, limit: int = 200, before: float | None = None, run: str | None = None) -> list[dict]:
        sql, args = "SELECT data, state FROM opps WHERE lane = ?", [lane]
        if before is not None:
            sql, args = sql + " AND last < ?", args + [before]
        if run:
            sql, args = sql + " AND run = ?", args + [run]
        sql += " ORDER BY last DESC LIMIT ?"
        with self._lock:
            rows = self._con.execute(sql, args + [max(1, min(limit, PAGE_MAX))]).fetchall()
        # SQL state autoritatívny; opps.data bajty ostávajú nedotknuté (len pohľad)
        return [_canon_read(r[1], _decode(r[0])) for r in rows]

    def runs(self, limit: int = 20) -> list[dict]:
        with self._lock:
            rows = self._con.execute("SELECT data FROM runs ORDER BY started DESC LIMIT ?",
                                     (max(1, min(limit, 200)),)).fetchall()
        return [json.loads(r[0]) for r in rows]

    def active_records(self, producer: str, lane: str, *, since_last: float,
                       exclude_producer: str | None = None, exclude_groups: set[str] | None = None) -> list[dict]:
        """Najnovších 200 aktívnych epizód v okne po vylúčení známych skupín."""
        sql = ("SELECT e.id, e.group_key, e.since, e.last, e.latest_data FROM episodes e"
               " WHERE e.producer = ? AND e.lane = ? AND e.state = 'active' AND e.last >= ?")
        args = [producer, lane, since_last]
        if exclude_producer is not None:
            # Aj zamietnutie v inej dráhe platí. Bez kandidátov sa poddotaz nespustí.
            sql += (" AND NOT EXISTS (SELECT 1 FROM episodes k WHERE k.group_key = e.group_key"
                    " AND k.producer = ? AND k.last >= ?)")
            args.extend((exclude_producer, since_last))
        if exclude_groups:
            # Jediný parameter aj pri veľkej dráhe v RAM.
            sql += " AND e.group_key NOT IN (SELECT value FROM json_each(?))"
            args.append(json.dumps(list(exclude_groups)))
        with self._read_snapshot() as con:
            rows = con.execute(sql + " ORDER BY e.last DESC LIMIT 200", args).fetchall()
        out = []
        for eid, gk, since, last, blob in rows:
            rec = _safe_decode(blob)
            if rec:
                out.append({"episode_id": eid, "group_key": gk, "since": since, "last_seen": last, "rec": rec})
        return out

    def recent_groups(self, producer: str, *, since_last: float) -> set[str]:
        """Skupiny, ktoré producent zaznamenal s `last >= since_last` (v akomkoľvek stave)."""
        with self._read_snapshot() as con:
            return {gk for (gk,) in con.execute(
                "SELECT DISTINCT group_key FROM episodes WHERE producer = ? AND last >= ?", (producer, since_last))}

    # ------------------------------------------------------------------ nové skupinové API

    def _filters(self, prefix: str, *, producer, lane, q, sport, bookmaker, run, group_key_, live, min_profit):
        conds, args = [], []
        if producer:
            conds.append(f"{prefix}producer = ?"); args.append(producer)
        if lane:
            conds.append(f"{prefix}lane = ?"); args.append(lane)
        if sport:
            conds.append(f"{prefix}sport = ?"); args.append(sport)
        if bookmaker:
            conds.append(f"{prefix}books LIKE ?"); args.append(f"%|{bookmaker}|%")
        if run:
            conds.append(f"{prefix}run = ?"); args.append(run)
        if group_key_:
            conds.append(f"{prefix}group_key = ?"); args.append(group_key_)
        if live is not None:
            conds.append(f"{prefix}live = ?"); args.append(1 if live in (True, 1, "1") else 0)
        if min_profit is not None:
            conds.append(f"{prefix}profit >= ?"); args.append(min_profit)
        if q:
            conds.append(f"({prefix}group_key LIKE ? OR {prefix}key LIKE ? OR {prefix}search LIKE ?)")
            args += [f"%{q}%", f"%{q}%", f"%{q.lower()}%"]
        return (" AND ".join(conds) if conds else "1 = 1"), args

    @staticmethod
    def _disc_pair(raw: str) -> tuple[int, str]:
        """Discovery kurzor `[disc:int64, group_key]` – presný int, žiadny float cast."""
        try:
            disc, key = json.loads(raw)
            if not isinstance(key, str):
                raise ValueError
            return ArbHistory._exact_int(disc, "cursor"), key
        except ValueError as e:
            if str(e) == "cursor":
                raise
            raise ValueError("cursor")
        except Exception:
            raise ValueError("cursor")

    @staticmethod
    def _legacy_pair(raw: str) -> tuple[float, str]:
        """Legacy `[glast, group_key]` pre noncompact MAX(last) režim (1615280 tvar)."""
        try:
            last, key = json.loads(raw)
            if isinstance(last, bool) or not isinstance(last, (int, float)) or not isinstance(key, str):
                raise ValueError
        except Exception:
            raise ValueError("cursor")
        return float(last), key

    @staticmethod
    def _disc_cursor(disc, gk: str) -> str:
        return json.dumps([int(disc), gk])

    @staticmethod
    def _legacy_cursor(glast, gk: str) -> str:
        return json.dumps([glast, gk])

    @staticmethod
    def _tagged_cursor(raw: str, tag: str) -> tuple:
        """Opekný kurzor `[tag, *ints]` (gep/recent): presné int64 prvky, inak ValueError.
        Dĺžku/obsah overí volajúci — cudzí tvar je chyba volajúceho (400), nikdy tichý reset."""
        try:
            parts = json.loads(raw)
            if not isinstance(parts, list) or not parts or parts[0] != tag:
                raise ValueError("cursor")
            return tuple(ArbHistory._exact_int(v, "cursor") for v in parts[1:])
        except ValueError as e:
            if str(e) == "cursor":
                raise
            raise ValueError("cursor")
        except Exception:
            raise ValueError("cursor")

    @staticmethod
    def _gep_cursor(last_id: int, head: int) -> str:
        return json.dumps(["gep", int(last_id), int(head)])

    @staticmethod
    def _recent_cursor(tid: int, head: int, gen: int) -> str:
        return json.dumps(["recent", int(tid), int(head), int(gen)])

    def episodes(self, *, producer: str | None = None, lane: str | None = None, state: str | None = None,
                 q: str | None = None, sport: str | None = None, bookmaker: str | None = None,
                 run: str | None = None, group_key: str | None = None, before: float | None = None,
                 cursor: str | None = None, limit: int = 200, min_profit: float | None = None,
                 live=None, end_kind: str | None = None, episodes_limit: int = 20,
                 compact: bool = False, rev_cursor: str | None = None) -> dict:
        """Režimy strany:
        compact (nový UI feed): poradie podľa globálneho discovery disc = MAX(episodes.id) bez
          filtrov (posledné archivovanie skupiny = najnovšia aktivita; pre live epizódy = poradie
          detekcie/zápisu, pre legacy_import = poradie jednorazového importu – since môže byť
          nemonotónne voči id a keyset by sa rozbil, preto id zostáva); kurzory [disc:int64, group_key] presný int;
          `before` odmietnuté (400); rev delta nad transitions.id, rows nesú sort_key=disc.
        noncompact (legacy 1615280): presná pôvodná cesta MAX(last) DESC, group_key ASC;
          kurzor [glast, group_key]; `before` = glast < before; rev_cursor je 400.
        Rozsah delta (explicitne): lossless LEN pre meaningful zmeny (_meaningful/_fingerprint
          rozdiel → nový transition riadok: vzhľad, stav/zisk/reason/reval/podpis nôh+alokácie,
          end_kind/cause, publication/identity, interrupted recovery). Nemenučné repeaty
          (rovnaký meaningful tuple) transition nezapisujú a delta ich NEHLÁSI – vedome mimo
          rozsahu (Main zamietol lossless pre nonmeaningful). Backdated/rovnaké `last` pri
          meaningful zmene nevadí (riadok s novým id vznikne pri zápise).
        `rev_cursor` = presne 3-prvkový `["rev", transitions_id, gen]`; 2-prvkový tvar je 400
        (generácia po clear sa musí vždy dokázať). Burst → truncated + watermark len po
        spotrebovaných; prázdny poll rev nezmení, total=None. Stará generácia → reset=true."""
        limit = max(1, min(int(limit or 200), PAGE_MAX))
        episodes_limit = 1 if compact else max(1, min(int(episodes_limit or 20), 100))
        if rev_cursor and (cursor or before is not None):
            raise ValueError("rev_cursor sa nedá kombinovať s cursor/before")
        if rev_cursor and not compact:
            raise ValueError("rev_cursor")
        if compact and before is not None:
            raise ValueError("before")
        rev_after, rev_gen = self._rev_decode(rev_cursor) if rev_cursor else (None, None)
        kw = dict(producer=producer, lane=lane, q=q, sport=sport, bookmaker=bookmaker, run=run,
                  group_key_=group_key, live=live, min_profit=min_profit)
        base, base_args = self._filters("", **kw)
        base2, base2_args = self._filters("e2.", **kw)
        state_sql, state_args = "", []
        if state:
            active = (f"EXISTS (SELECT 1 FROM episodes e2 WHERE e2.group_key = g.group_key AND ({base2})"
                      f" AND e2.state = 'active')")
            if state == "active":
                state_sql, state_args = f" AND {active}", list(base2_args)
            elif state == "terminated":       # História: skupiny bez práve aktívnej epizódy (aj prerušené)
                state_sql, state_args = f" AND NOT {active}", list(base2_args)
            else:
                state_sql = (f" AND NOT {active} AND (SELECT e2.state FROM episodes e2"
                             f" WHERE e2.group_key = g.group_key AND ({base2})"
                             f" ORDER BY e2.last DESC, e2.id DESC LIMIT 1) = ?")
                state_args = list(base2_args) + list(base2_args) + [state]
        active = (f"EXISTS (SELECT 1 FROM episodes e2 WHERE e2.group_key = g.group_key AND ({base2})"
                  f" AND e2.state = 'active')")
        ek_sql, ek_args = "", []
        if end_kind in ("expired", "ended", "rejected"):
            ek_sql = (f" AND NOT {active} AND (SELECT CASE WHEN e2.state = 'interrupted' THEN NULL ELSE e2.end_kind END FROM episodes e2"
                      f" WHERE e2.group_key = g.group_key AND ({base2})"
                      f" ORDER BY e2.last DESC, e2.id DESC LIMIT 1) = ?")
            ek_args = list(base2_args) + list(base2_args) + [end_kind]
        elif end_kind == "interrupted":
            ek_sql = (f" AND NOT {active} AND (SELECT e2.state FROM episodes e2"
                      f" WHERE e2.group_key = g.group_key AND ({base2})"
                      f" ORDER BY e2.last DESC, e2.id DESC LIMIT 1) = 'interrupted'")
            ek_args = list(base2_args) + list(base2_args)
        elif end_kind == "active":
            ek_sql, ek_args = f" AND {active}", list(base2_args)
        elif end_kind is not None:
            raise ValueError(f"end_kind: {end_kind!r}")
        cur_sql, cur_args = "", []
        if cursor:
            if compact:
                c_disc, c_key = self._disc_pair(cursor)
                cur_sql = " AND (g.disc < ? OR (g.disc = ? AND g.group_key > ?))"
                cur_args = [c_disc, c_disc, c_key]
            else:
                c_last, c_key = self._legacy_pair(cursor)
                cur_sql = " AND (g.glast < ? OR (g.glast = ? AND g.group_key > ?))"
                cur_args = [c_last, c_last, c_key]
        before_sql, before_args = (" AND g.glast < ?", [before]) if before is not None else ("", [])
        if not compact:
            def read_groups():
                legacy_sql = (f"SELECT group_key, MAX(last) AS glast FROM episodes WHERE {base} GROUP BY group_key")
                total = self._con.execute(
                    f"WITH g AS ({legacy_sql})"
                    f" SELECT COUNT(*) FROM g WHERE 1 = 1{before_sql}{state_sql}{ek_sql}",
                    base_args + before_args + state_args + ek_args).fetchone()[0]
                rows = self._con.execute(
                    f"WITH g AS ({legacy_sql})"
                    f" SELECT g.group_key, g.glast FROM g WHERE 1 = 1{cur_sql}{before_sql}{state_sql}{ek_sql}"
                    f" ORDER BY g.glast DESC, g.group_key ASC LIMIT ?",
                    base_args + cur_args + before_args + state_args + ek_args + [limit + 1]).fetchall()
                groups = rows[:limit]
                out = [self._group(gk, episodes_limit=episodes_limit, compact=False, **kw) for gk, _gl in groups]
                return rows, groups, out, total

            rows, groups, out, total = self._run_transaction(read_groups, immediate=False)
            next_cursor = next_before = None
            if len(rows) > limit and groups:
                next_cursor = self._legacy_cursor(groups[-1][1], groups[-1][0])
                next_before = groups[-1][1]
            return {"rows": out, "total": total, "next_cursor": next_cursor, "next_before": next_before,
                    "rev_cursor": None, "removed": [], "reset": False}
        # Compact iba: fetch v jednom snapshot (total+strana+skupiny), build
        # (zlib, súhrny, € v `_group_row`) až po snapshot – nikdy pod `_lock`.
        built = None
        with self._read_snapshot() as con:
            if rev_after is not None:
                snap = self._episodes_delta_fetch(con, rev_after, rev_gen, limit,
                                                 base, base_args, state_sql, state_args, ek_sql, ek_args)
                if snap.get("reset") or not snap.get("touch"):
                    return snap
                order = sorted(snap["matched"].items(), key=lambda kv: (-kv[1], kv[0]))
                raw = self._compact_fetch(con, [gk for gk, _d in order], kw)
                built = ("delta", snap, order, raw)
            else:
                # COUNT (total) aj keyset strane. disc = MAX(id) cez VŠETKY riadky
                # skupiny (globálne, ako delta) – kurzor drží aj pod filtrami.
                disc_all = "SELECT group_key, MAX(id) AS disc FROM episodes GROUP BY group_key"
                if base == "1 = 1" and not base_args:
                    # Bez base filtra je `gf` tá istá množina skupín ako `disc_all` a `glast` sa
                    # v compact režime nečíta: jeden agregát namiesto dvoch skenov + join,
                    # identická strana aj `total`. Gate je doslovný `_filters` sentinel, takže
                    # parameterless restriktívny predikát (napr. `live = 1` bez args) fast path
                    # nikdy nezapne; prázdne args držia zhodu s počtom placeholderov v `disc_all`.
                    disc_sql = disc_all
                else:
                    disc_sql = (f"SELECT gf.group_key, d.disc, gf.glast FROM"
                                f" (SELECT group_key, MAX(last) AS glast FROM episodes WHERE {base} GROUP BY group_key) gf"
                                f" JOIN ({disc_all}) d USING (group_key)")
                all_sql = (f"WITH g AS MATERIALIZED ({disc_sql}) SELECT"
                           f" (SELECT COUNT(*) FROM g WHERE 1 = 1{state_sql}{ek_sql}) AS total,"
                           f" g.group_key, g.disc FROM g"
                           f" WHERE 1 = 1{cur_sql}{state_sql}{ek_sql}"
                           f" ORDER BY g.disc DESC, g.group_key ASC LIMIT ?")
                rows = con.execute(all_sql,
                                   base_args + state_args + ek_args + cur_args + state_args + ek_args
                                   + [limit + 1]).fetchall()
                total = int(rows[0][0]) if rows else 0
                if not rows:
                    total = con.execute(
                        f"WITH g AS MATERIALIZED ({disc_sql})"
                        f" SELECT COUNT(*) FROM g WHERE 1 = 1{state_sql}{ek_sql}",
                        base_args + state_args + ek_args).fetchone()[0]
                groups = [(r[1], r[2]) for r in rows[:limit]]
                raw = self._compact_fetch(con, [gk for gk, _d in groups], kw)
                rev_now = self._transitions_max_id(con)
                gen_now = self._history_gen(con)
                next_cursor = None
                if len(rows) > limit and groups:
                    next_cursor = self._disc_cursor(groups[-1][1], groups[-1][0])
                built = ("page", (total, next_cursor, rev_now, gen_now), groups, raw)
        kind, payload, groups, raw = built
        if kind == "delta":
            snap, order = payload, groups
            res = {"total": None, "next_cursor": None, "next_before": None,
                   "rev_cursor": self._rev_encode(snap["new_rev"], snap["gen_now"]),
                   "removed": snap["removed"],
                   "rows": [self._group_row(gk, disc, raw[gk]) for gk, disc in order]}
            if snap["truncated"]:
                res["truncated"] = True
            return res
        total, next_cursor, rev_now, gen_now = payload
        return {"rows": [self._group_row(gk, disc, raw[gk]) for gk, disc in groups],
                "total": total, "next_cursor": next_cursor, "next_before": None,
                "rev_cursor": self._rev_encode(rev_now, gen_now), "removed": [], "reset": False}

    def _episodes_delta_fetch(self, con, rev_after: int, rev_gen: int | None, limit: int,
                              base: str, base_args: list, state_sql: str, state_args: list,
                              ek_sql: str, ek_args: list) -> dict:
        """Poll nad transitions.id (vnútri read snapshotu episodes()): vzostupný sweep nových
        transition riadkov, dedupe skupín, reevaluácia voči aktuálnym filtrom; disc skupiny
        je globálne MIN(episodes.id) (filter-nezávislé). Staršia generácia (po clear) → reset.
        Len fetch surových riadkov; payloady/decode robí volajúci mimo zámku."""
        gen_now = self._history_gen(con)
        if rev_gen is not None and rev_gen != gen_now:
            return {"rows": [], "total": None, "next_cursor": None, "next_before": None,
                    "rev_cursor": self._rev_encode(self._transitions_max_id(con), gen_now),
                    "removed": [], "reset": True}
        touch = con.execute(
            "SELECT id, group_key FROM transitions WHERE id > ? AND group_key IS NOT NULL"
            " ORDER BY id ASC LIMIT ?", (rev_after, limit + 1)).fetchall()
        if not touch:
            return {"rows": [], "total": None, "next_cursor": None, "next_before": None,
                    "rev_cursor": self._rev_encode(rev_after, gen_now), "removed": []}
        truncated = len(touch) > limit
        consumed = touch[:limit]
        seen: list[str] = []
        seen_set: set[str] = set()
        for _tid, gk in consumed:
            if gk not in seen_set:
                seen_set.add(gk)
                seen.append(gk)
        new_rev = int(consumed[-1][0])
        ph = ",".join("?" * len(seen))
        match_sql = (f"WITH d AS (SELECT group_key, MAX(id) AS disc FROM episodes"
                     f" WHERE group_key IN ({ph}) GROUP BY group_key),"
                     f" gf AS (SELECT group_key, MAX(last) AS glast FROM episodes"
                     f" WHERE group_key IN ({ph}) AND ({base}) GROUP BY group_key),"
                     f" g AS (SELECT gf.group_key, d.disc, gf.glast FROM gf JOIN d USING (group_key))"
                     f" SELECT g.group_key, g.disc FROM g WHERE g.group_key IN ({ph}){state_sql}{ek_sql}"
                     f" ORDER BY g.disc DESC, g.group_key ASC")
        matched = {r[0]: r[1] for r in con.execute(
            match_sql, seen + seen + base_args + seen + state_args + ek_args).fetchall()}
        removed = [gk for gk in seen if gk not in matched]
        return {"touch": touch, "seen": seen, "matched": matched, "removed": removed,
                "new_rev": new_rev, "gen_now": gen_now, "truncated": truncated}

    _EP_META_COLS = ("id, producer, lane, run, group_key, key, since, started, last, ended, state, origin, seen_count,"
                     " first_profit, profit, best, reason, invalid_at, sport, live, first_summary, latest_summary, end_kind, end_cause,"
                     " fingerprint, publication_verified, identity_verified,"
                     " detected_at, verified_at, confirmed_at, prep_started_at, prep_finished_at, was_verified, valid_verification_sec")
    _EP_META_N = 34
    _EP_COLS = _EP_META_COLS + ", first_data, latest_data"

    def _ep_summary(self, row, transitions: list[dict], *, snapshots: bool) -> dict:
        base = row[:20]
        (eid, producer, lane, run, gk, key, since, started, last, ended, state, origin, seen,
         first_profit, profit, best, reason, invalid_at, sport, live) = base
        if snapshots:
            first_blob, latest_blob = row[self._EP_META_N], row[self._EP_META_N + 1]
            first, latest = _safe_decode(first_blob), _safe_decode(latest_blob)
            # latest: SQL autoritatívne; first: strip len keď sám hlási interrupted (historický prvý snapshot)
            extras = {"first": _canon_blob_read(first.get("state"), first),
                      "latest": _canon_blob_read(state, latest)}
            market, market_key = latest.get("market") or first.get("market"), _market(latest or first)
        else:
            first_sum, latest_sum = _safe_decode(row[20]), _safe_decode(row[21])
            # Read-time enrichment: staré summary bez bet_label (scanner záznam)
            # doplníme z market+event; nové už bet_label nesú. Nikdy sa nezapisuje.
            for _sm in (first_sum, latest_sum):
                if isinstance(_sm, dict) and _sm.get("legs"):
                    for _leg in _sm["legs"]:
                        if isinstance(_leg, dict) and not _leg.get("bet_label"):
                            _ev = _sm.get("event") or {}
                            try:
                                from ..notifier import _label
                                _derived = _label(str(_sm.get("market") or ""), _leg.get("outcome") or "",
                                                  str(_ev.get("sport") or ""), str(_ev.get("home") or ""), str(_ev.get("away") or ""))
                            except Exception:
                                _derived = None
                            _leg["market_name"] = _leg.get("market_name")
                            _leg["selection_name"] = _leg.get("selection_name") or _derived
                            _leg["bet_label"] = " › ".join(x for x in (_leg.get("market_name"), _leg.get("selection_name")) if x) or _leg.get("outcome")
            extras = {"first": first_sum, "latest": latest_sum}
            market = latest_sum.get("market") or first_sum.get("market")
            market_key = str(market or "")
        end_kind_val = row[22] if state not in ("active", "interrupted") else None
        end_cause_val = (_read_cause(row[23], reason, row[22])
                         if state not in ("active", "interrupted") else None)
        det_at = row[27] if row[27] is not None else since
        lifecycle = _build_lifecycle(
            detected_at=det_at,
            verified_at=row[28],
            confirmed_at=row[29],
            prep_started_at=row[30],
            prep_finished_at=row[31],
            ended_at=ended if state != "active" else None,
            end_cause=end_cause_val,
            end_kind=end_kind_val,
            was_verified=bool(row[32]),
            valid_verification_sec=row[33],
        )
        return {"id": eid, "producer": producer, "lane": lane, "run": run, "group_key": gk, "key": key,
                "since": since, "started": started, "last_seen": last, "ended_at": ended, "state": state,
                "reason": reason, "invalid_at": invalid_at, "profit": profit, "best_profit": best,
                "first_profit": first_profit, "sport": sport,
                "live": bool(live) if live is not None else None,
                "end_kind": end_kind_val,
                "end_cause": end_cause_val,
                "settlement": (latest.get("settlement") if snapshots else
                               (latest_sum.get("settlement") or first_sum.get("settlement") or "unknown")),
                "publication_verified": (None if row[25] is None else bool(row[25])),
                "identity_verified": (None if row[26] is None else bool(row[26])),
                "market": market, "market_key": market_key,
                "origin": origin, "seen_count": seen, "transitions_count": len(transitions),
                "lifecycle": lifecycle,
                "transitions": transitions, **extras}

    def _transitions_count(self, episode_ids: list[int]) -> dict[int, int]:
        if not episode_ids:
            return {}
        ph = ",".join("?" * len(episode_ids))
        with self._lock:
            return {r[0]: int(r[1]) for r in self._con.execute(
                f"SELECT episode_id, COUNT(*) FROM transitions WHERE episode_id IN ({ph})"
                f" GROUP BY episode_id", episode_ids).fetchall()}

    def _transitions(self, episode_ids: list[int], *, with_data: bool) -> dict[int, list[dict]]:
        """Jeden dávkový dotaz pre všetky epizódy strany; bez `with_data` nikdy nečíta BLOB snapshoty
        a na epizódu berie len posledných 50 súhrnov (detail stránkuje kľúčom)."""
        if not episode_ids:
            return {}
        cols = ("episode_id, at, kind, state, profit, reason, censored, reval_status, reval_profit, reval_at,"
                " end_kind, end_cause, publication_verified, identity_verified, id" + (", data" if with_data else ""))
        ph = ",".join("?" * len(episode_ids))
        out: dict[int, list[dict]] = {e: [] for e in episode_ids}
        with self._lock:
            if with_data:
                rows = self._con.execute(
                    f"SELECT {cols} FROM transitions WHERE episode_id IN ({ph}) ORDER BY episode_id, at, id",
                    episode_ids).fetchall()
            else:
                rows = self._con.execute(
                    f"SELECT episode_id, at, kind, state, profit, reason, censored, reval_status,"
                    f" reval_profit, reval_at, end_kind, end_cause, publication_verified, identity_verified, _tid FROM ("
                    f"SELECT {cols}, id AS _tid, ROW_NUMBER() OVER (PARTITION BY episode_id"
                    f" ORDER BY at DESC, id DESC) AS rn FROM transitions WHERE episode_id IN ({ph}))"
                    f" WHERE rn <= 50 ORDER BY episode_id, at, _tid", episode_ids).fetchall()
        for r in rows:
            t = {"id": r[14], "at": r[1], "kind": r[2], "state": r[3], "profit": r[4], "reason": r[5],
                 "censored": bool(r[6]),
                 "revalidation": ({"status": r[7], "confirmed_profit": r[8], "completed_at": r[9]}
                                  if r[7] is not None else None),
                 "end_kind": None if r[2] == "interrupted" or r[3] == "interrupted" else r[10],
                 "end_cause": (None if r[2] == "interrupted" or r[3] == "interrupted"
                               else _read_cause(r[11], r[5], r[10])),
                 "publication_verified": (None if r[12] is None else bool(r[12])),
                 "identity_verified": (None if r[13] is None else bool(r[13]))}
            if with_data:
                t["data"] = _canon_blob_read("interrupted" if r[2] == "interrupted" or r[3] == "interrupted" else r[3],
                                        _safe_decode(r[15]))
                t["legs"] = t["data"].get("legs") or []
            out[r[0]].append(t)
        return out

    def _compact_fetch(self, con, gks: list[str], kw: dict) -> dict:
        """Fetch raw rows for a compact page in a fixed number of statements
        (no per-group queries, no payload decode here). Filters are exactly
        those of `_group(compact=True)`; `latest_data` is fetched only for
        the representative row (active-preferred, else newest by last)."""
        if not gks:
            return {}
        base, fargs = self._filters("", **kw)
        ph = ",".join("?" * len(gks))
        raw: dict[str, dict] = {g: {"agg": None, "eps": [], "sources": [], "trans_total": 0,
                                    "tcounts": {}, "blob": None, "causes": []} for g in gks}
        agg_rows = con.execute(
            f"SELECT group_key, COUNT(*), COALESCE(SUM(seen_count),0), MIN(since), MAX(best),"
            f" MAX(CASE WHEN state='active' THEN 1 ELSE 0 END), MAX(ended), MAX(last),"
            f" MAX(COALESCE(best, profit)),"
            f" COALESCE(SUM(CASE WHEN COALESCE(was_verified, 0) = 1 THEN 1 ELSE 0 END), 0),"
            f" COALESCE(SUM(COALESCE(valid_verification_sec, 0.0)), 0.0)"
            f" FROM episodes WHERE group_key IN ({ph}) AND ({base}) GROUP BY group_key",
            list(gks) + list(fargs)).fetchall()
        for r in agg_rows:
            raw[r[0]]["agg"] = r[1:]
        cause_rows = con.execute(
            f"SELECT group_key, end_cause, end_kind, reason, COUNT(*), MAX(last)"
            f" FROM episodes WHERE group_key IN ({ph}) AND ({base})"
            f" AND state NOT IN ('active', 'interrupted') AND end_cause IS NOT NULL AND end_cause != ''"
            f" GROUP BY group_key, end_cause, end_kind, reason",
            list(gks) + list(fargs)).fetchall()
        for cr in cause_rows:
            if cr[0] in raw:
                raw[cr[0]]["causes"].append(cr[1:])
        win_sql = (
            f"SELECT group_key, {self._EP_META_COLS}, latest_data,"
            f" ROW_NUMBER() OVER (PARTITION BY group_key ORDER BY last DESC, id DESC) AS rn_last,"
            f" ROW_NUMBER() OVER (PARTITION BY group_key ORDER BY since ASC, id ASC) AS rn_first,"
            f" ROW_NUMBER() OVER (PARTITION BY group_key ORDER BY (state='active') DESC, last DESC, id DESC) AS rn_rep"
            f" FROM episodes WHERE group_key IN ({ph}) AND ({base})"
        )
        win_rows = con.execute(win_sql, list(gks) + list(fargs)).fetchall()
        meta_n = self._EP_META_N
        first_profit: dict[str, object] = {}
        for r in win_rows:
            g = r[0]
            meta = r[1:1 + meta_n]
            blob = r[1 + meta_n]
            rn_first, rn_rep = r[1 + meta_n + 2], r[1 + meta_n + 3]
            if rn_first == 1:
                first_profit[g] = meta[13]
            if rn_rep == 1:
                raw[g]["eps"].append((meta, blob))
                raw[g]["blob"] = blob
        for g in raw:
            raw[g]["first_profit"] = first_profit.get(g)
        src_rows = con.execute(
            f"SELECT DISTINCT group_key, producer, lane FROM episodes"
            f" WHERE group_key IN ({ph}) AND ({base}) ORDER BY group_key, producer, lane",
            list(gks) + list(fargs)).fetchall()
        for g, pr, ln in src_rows:
            if g in raw:
                raw[g]["sources"].append((pr, ln))
        tt_rows = con.execute(
            f"SELECT t.group_key, COUNT(*) FROM transitions t"
            f" WHERE t.group_key IN ({ph}) AND EXISTS (SELECT 1 FROM episodes e"
            f" WHERE e.id = t.episode_id AND ({base})) GROUP BY t.group_key",
            list(gks) + list(fargs)).fetchall()
        for g, c in tt_rows:
            if g in raw:
                raw[g]["trans_total"] = int(c)
        all_ids = [m[0] for g in raw for m, _b in raw[g]["eps"]]
        if all_ids:
            ph2 = ",".join("?" * len(all_ids))
            trows = con.execute(
                f"SELECT episode_id, COUNT(*) FROM transitions WHERE episode_id IN ({ph2}) GROUP BY episode_id",
                all_ids).fetchall()
            by_ep = {m[0]: g for g in raw for m, _b in raw[g]["eps"]}
            for eid, cnt in trows:
                if eid in by_ep:
                    raw[by_ep[eid]]["tcounts"][eid] = int(cnt)
        return raw

    def _group_row(self, gk: str, disc, raw: dict) -> dict:
        """Pure compact builder: raw fetched rows -> group dict. No SQL, no
        lock; decompress + € derivation happen here (outside the snapshot)."""
        agg = raw.get("agg")
        eps = raw.get("eps") or []
        sources = raw.get("sources") or []
        trans_total = int(raw.get("trans_total") or 0)
        tcounts = raw.get("tcounts") or {}
        summaries = [self._ep_summary(meta, [], snapshots=False) for meta, _b in eps]
        for sm in summaries:
            sm["transitions_count"] = int(tcounts.get(sm["id"], 0))
        episodes_total = int(agg[0]) if agg else 0
        actives = [s for s in summaries if s["state"] == "active"]
        pool = actives or summaries
        latest = max(pool, key=lambda s: (s["last_seen"], s["id"])) if pool else None
        first = min(summaries, key=lambda s: (s["since"], s["id"])) if summaries else None
        active = bool(agg and agg[4]) if agg else any(s["state"] == "active" for s in summaries)
        ended_at = None
        if summaries and not active:
            ended_at = max((agg[5] or 0), (agg[6] or 0)) or max(
                (s["ended_at"] or s["last_seen"]) for s in summaries)
        latest_ep = latest["id"] if latest else None
        econ = None
        if latest_ep is not None:
            blob = raw.get("blob")
            rec = _safe_decode(blob) if blob is not None else {}
            econ = _saved_economics(rec)
            shown = (latest.get("latest") or {}).get("legs") or []
            if econ is not None and not _econ_legs_align(econ, shown):
                econ = None
            latest["economics"] = econ
        first_seen_val = (agg[2] if agg and agg[2] is not None else (first["since"] if first else None))
        last_seen_val = (agg[6] if agg and agg[6] is not None else (latest["last_seen"] if latest else None))
        peak_roi_val = (agg[7] if agg and len(agg) > 7 and agg[7] is not None
                        else (agg[3] if agg and agg[3] is not None
                              else (latest["best_profit"] if latest else None)))
        ver_occ_count = int(agg[8]) if agg and len(agg) > 8 and agg[8] is not None else 0
        total_ver_sec = float(agg[9]) if agg and len(agg) > 9 and agg[9] is not None else 0.0
        ret_info = _build_return_info(
            gk,
            occurrence_count=episodes_total,
            first_seen_at=first_seen_val,
            last_seen_at=last_seen_val,
            peak_roi_pct=peak_roi_val,
            verified_occurrence_count=ver_occ_count,
            total_valid_verification_sec=total_ver_sec,
            cause_rows=raw.get("causes") or [],
            now=self._clock(),
        )
        g = {"group_key": gk, "key": latest["key"] if latest else "",
             "state": "active" if active else (latest["state"] if latest else None), "active": active,
             "producers": sorted({p for p, _ in sources}),
             "lanes": sorted({l for _, l in sources}),
             "provenance": [{"producer": p, "lane": l} for p, l in sources],
             "sport": latest["sport"] if latest else None,
             "live": latest["live"] if latest else None,
             "event": (latest["latest"].get("event") if latest else None),
             "latest_episode_id": latest_ep,
             "market": latest["market"] if latest else None,
             "market_key": latest["market_key"] if latest else "",
             "label": latest["latest"].get("label") if latest else None,
             "profit": latest["profit"] if latest else None,
             "best_profit": (agg[3] if agg and agg[3] is not None else (latest["best_profit"] if latest else None)),
             "first_profit": (raw.get("first_profit") if raw.get("first_profit") is not None
                              else (first["first_profit"] if first else None)),
             "since": first_seen_val,
             "first_seen": first_seen_val,
             "episodes_next_cursor": None,
             "last_seen": latest["last_seen"] if latest else None,
             "ended_at": ended_at,
             "end_kind": latest["end_kind"] if latest and not active else None,
             "end_cause": latest["end_cause"] if latest and not active else None,
             "settlement": latest.get("settlement") if latest else None,
             "publication_verified": latest["publication_verified"] if latest else None,
             "identity_verified": latest["identity_verified"] if latest else None,
             "episode_count": episodes_total,
             "episodes_total": episodes_total,
             "episodes_truncated": False,
             "transitions_count": int(trans_total),
             "return_info": ret_info,
             "return_count": ret_info["return_count"],
             "is_returning": ret_info["is_returning"],
             "peak_roi_pct": ret_info["peak_roi_pct"],
             "verified_occurrence_count": ret_info["verified_occurrence_count"],
             "total_valid_verification_sec": ret_info["total_valid_verification_sec"],
             "dominant_end_cause": ret_info["dominant_end_cause"],
             "dominant_end_cause_count": ret_info["dominant_end_cause_count"],
             "economics": econ,
             "episodes": summaries}
        g["sort_key"] = int(disc)
        return g

    def _group_with_sort(self, gk: str, disc: int, episodes_limit: int, compact: bool, kw: dict) -> dict:
        g = self._group(gk, episodes_limit=episodes_limit, compact=compact, **kw)
        g["sort_key"] = int(disc)
        return g

    def _group(self, gk: str, *, producer=None, lane=None, q=None, sport=None, bookmaker=None,
               run=None, group_key_=None, live=None, min_profit=None, episodes_limit: int = 20, compact: bool = False) -> dict:
        base, fargs = self._filters("", producer=producer, lane=lane, q=q, sport=sport,
                                    bookmaker=bookmaker, run=run, group_key_=group_key_,
                                    live=live, min_profit=min_profit)
        with self._lock:
            agg = self._con.execute(
                f"SELECT COUNT(*), COALESCE(SUM(seen_count), 0), MIN(since),"
                f" MAX(best), MAX(CASE WHEN state = 'active' THEN 1 ELSE 0 END),"
                f" (SELECT first_profit FROM episodes WHERE group_key = ? AND ({base})"
                f"  ORDER BY since ASC, id ASC LIMIT 1),"
                f" MAX(ended), MAX(last),"
                f" MAX(COALESCE(best, profit)),"
                f" COALESCE(SUM(CASE WHEN COALESCE(was_verified, 0) = 1 THEN 1 ELSE 0 END), 0),"
                f" COALESCE(SUM(COALESCE(valid_verification_sec, 0.0)), 0.0)"
                f" FROM episodes WHERE group_key = ? AND ({base})", [gk] + fargs + [gk] + fargs).fetchone()
            cause_rows = self._con.execute(
                f"SELECT end_cause, end_kind, reason, COUNT(*), MAX(last)"
                f" FROM episodes WHERE group_key = ? AND ({base})"
                f" AND state NOT IN ('active', 'interrupted') AND end_cause IS NOT NULL AND end_cause != ''"
                f" GROUP BY end_cause, end_kind, reason",
                [gk] + fargs).fetchall()
            eps = self._con.execute(
                f"SELECT {self._EP_META_COLS} FROM episodes WHERE group_key = ? AND ({base})"
                f" ORDER BY last DESC, id DESC LIMIT ?", [gk] + fargs + [episodes_limit]).fetchall()
            if compact and episodes_limit == 1 and not any(r[10] == "active" for r in eps):
                act = self._con.execute(
                    f"SELECT {self._EP_META_COLS} FROM episodes WHERE group_key = ? AND ({base})"
                    f" AND state = 'active' ORDER BY last DESC, id DESC LIMIT 1", [gk] + fargs).fetchall()
                if act:
                    eps = act
            sources = self._con.execute(
                f"SELECT DISTINCT producer, lane FROM episodes WHERE group_key = ? AND ({base})"
                " ORDER BY producer, lane", [gk] + fargs).fetchall()
            trans_total = self._con.execute(
                f"SELECT COUNT(*) FROM transitions t WHERE EXISTS (SELECT 1 FROM episodes e"
                f" WHERE e.id = t.episode_id AND ({base})) AND t.group_key = ?",
                fargs + [gk]).fetchone()[0]
        trans = {} if compact else self._transitions([r[0] for r in eps], with_data=False)
        tcounts = self._transitions_count([r[0] for r in eps])
        summaries = sorted((self._ep_summary(r, trans.get(r[0], []), snapshots=False) for r in eps),
                           key=lambda s: (s["since"], s["id"]))
        for sm in summaries:
            sm["transitions_count"] = int(tcounts.get(sm["id"], len(sm["transitions"])))
        episodes_total = int(agg[0]) if agg else 0
        # Reprezentant skupiny: aktívna epizóda má prednosť pred terminálnou bez ohľadu na
        # `last` cudzieho producenta/lane (inak novší terminálny riadok lane B schová aktívnu
        # lane A cenu/profit v compact karte). Medzi aktívnymi / medzi terminálnymi rozhoduje
        # (last_seen, id) ako doteraz. Pre noncompact sa správanie nemení (latest podľa času).
        if compact:
            actives = [s for s in summaries if s["state"] == "active"]
            pool = actives or summaries
        else:
            pool = summaries
        latest = max(pool, key=lambda s: (s["last_seen"], s["id"])) if pool else None
        first = min(summaries, key=lambda s: (s["since"], s["id"])) if summaries else None
        active = bool(agg and agg[4]) if agg else any(s["state"] == "active" for s in summaries)
        ended_at = None
        if summaries and not active:
            ended_at = max((agg[6] or 0), (agg[7] or 0)) or max(
                (s["ended_at"] or s["last_seen"]) for s in summaries)
        latest_ep = latest["id"] if latest else None
        econ = None
        if compact and latest_ep is not None:
            # Compact karty: skutočná € ekonomika len z vybraných riadkov
            # strany (episodes_limit=1 → najviac jeden decode/skupinu, strana
            # má limit skupín ≤20 volajúceho). Plný snapshot sa nikdy
            # neposiela — len odvodené čísla `_saved_economics`.
            with self._lock:
                blob_row = self._con.execute(
                    "SELECT latest_data FROM episodes WHERE id = ?", (latest_ep,)).fetchone()
            rec = _safe_decode(blob_row[0]) if blob_row else {}
            econ = _saved_economics(rec)
            # Karta ukazuje nohy z latest súhrnu (detection set). Ak sa
            # revalidačná alokácia líši cenami/vkladmi, ekonomika patrí k
            # INEJ sade nôh → na kartu nepatrí (žiadne miešanie sad).
            shown = (latest.get("latest") or {}).get("legs") or []
            if econ is not None and not _econ_legs_align(econ, shown):
                econ = None
            latest["economics"] = econ
        first_seen_val = (agg[2] if agg and agg[2] is not None else (first["since"] if first else None))
        last_seen_val = (agg[7] if agg and agg[7] is not None else (latest["last_seen"] if latest else None))
        peak_roi_val = (agg[8] if agg and len(agg) > 8 and agg[8] is not None
                        else (agg[3] if agg and agg[3] is not None
                              else (latest["best_profit"] if latest else None)))
        ver_occ_count = int(agg[9]) if agg and len(agg) > 9 and agg[9] is not None else 0
        total_ver_sec = float(agg[10]) if agg and len(agg) > 10 and agg[10] is not None else 0.0
        ret_info = _build_return_info(
            gk,
            occurrence_count=episodes_total,
            first_seen_at=first_seen_val,
            last_seen_at=last_seen_val,
            peak_roi_pct=peak_roi_val,
            verified_occurrence_count=ver_occ_count,
            total_valid_verification_sec=total_ver_sec,
            cause_rows=cause_rows,
            now=self._clock(),
        )
        return {"group_key": gk, "key": latest["key"] if latest else "",
                "state": "active" if active else (latest["state"] if latest else None), "active": active,
                "producers": sorted({p for p, _ in sources}),
                "lanes": sorted({l for _, l in sources}),
                "provenance": [{"producer": p, "lane": l} for p, l in sources],
                "sport": latest["sport"] if latest else None,
                "live": latest["live"] if latest else None,
                "event": (latest["latest"].get("event") if latest else None),
                "latest_episode_id": latest_ep,
                "market": latest["market"] if latest else None,
                "market_key": latest["market_key"] if latest else "",
                "label": latest["latest"].get("label") if latest else None,
                "profit": latest["profit"] if latest else None,
                "best_profit": (agg[3] if agg and agg[3] is not None else (latest["best_profit"] if latest else None)),
                "first_profit": (agg[5] if agg and agg[5] is not None else (first["first_profit"] if first else None)),
                "since": first_seen_val,
                "first_seen": first_seen_val,
                "episodes_next_cursor": (None if compact else (json.dumps([eps[-1][8], eps[-1][0]])
                                         if eps and episodes_total > len(summaries) else None)),
                "last_seen": latest["last_seen"] if latest else None,
                "ended_at": ended_at,
                "end_kind": latest["end_kind"] if latest and not active else None,
                "end_cause": latest["end_cause"] if latest and not active else None,
                "settlement": latest.get("settlement") if latest else None,
                "publication_verified": latest["publication_verified"] if latest else None,
                "identity_verified": latest["identity_verified"] if latest else None,
                "episode_count": episodes_total,
                "episodes_total": episodes_total,
                "episodes_truncated": False if compact else episodes_total > len(summaries),
                "transitions_count": int(trans_total),
                "return_info": ret_info,
                "return_count": ret_info["return_count"],
                "is_returning": ret_info["is_returning"],
                "peak_roi_pct": ret_info["peak_roi_pct"],
                "verified_occurrence_count": ret_info["verified_occurrence_count"],
                "total_valid_verification_sec": ret_info["total_valid_verification_sec"],
                "dominant_end_cause": ret_info["dominant_end_cause"],
                "dominant_end_cause_count": ret_info["dominant_end_cause_count"],
                "economics": econ if compact else None,
                "episodes": summaries}

    def group_episodes(self, group_key: str, *, cursor: str | None = None, limit: int = 20,
                       producer: str | None = None, lane: str | None = None,
                       state: str | None = None, end_kind: str | None = None,
                       q: str | None = None, sport: str | None = None, bookmaker: str | None = None,
                       run: str | None = None, live=None, min_profit: float | None = None,
                       stable: bool = False) -> dict:
        """Stránkovanie epizód jednej skupiny od najnovšej.
        Legacy režim (default, zachovaný): ORDER BY last DESC, id DESC; kurzor `[last, id]`
          počiatočnej strany legacy listingu; zlý legacy kurzor sa ako predtým ignoruje.
        Stable režim (`stable=True`, alebo gep kurzor — tvar rozhoduje): ORDER BY id DESC
          (id je nemenný), kurzor `["gep", last_episode_id, head_id]` fixuje head prvej
          strany; neskoršie zápisy meniace `last` stránkovanie nikdy neposunú a nemonotónne
          `last` epizódy sa nestratia. Zlý gep kurzor alebo legacy kurzor v stable režime
          → ValueError (nikdy tichý reset na prvú stranu).
        HTTP kontrakt (/api/arb/history/group): bez `stable` a bez gep kurzora = legacy
          režim (pôvodný endpoint nedotknutý vrátane vloženého `episodes_next_cursor`).
          Nový /browse detail frontend volá od prvej strany `?stable=1` a gep `next_cursor`
          vracia bez stable parametra — tvar kurzora režim nesie, nikdy nemiešať [last,id]
          a gep v jednom walku.
        Vracia {"group_key", "episodes": [...najnovšie prvé...], "total", "next_cursor"}."""
        limit = max(1, min(int(limit or 20), 100))
        if end_kind not in (None, "expired", "ended", "rejected", "active", "interrupted"):
            raise ValueError(f"end_kind: {end_kind!r}")
        fbase, fargs = self._filters("", producer=producer, lane=lane, q=q, sport=sport,
                                     bookmaker=bookmaker, run=run, group_key_=None,
                                     live=live, min_profit=min_profit)
        conds, args = ["group_key = ?", f"({fbase})"], [group_key] + list(fargs)
        if state:
            conds.append("state = ?"); args.append(state)
        if end_kind == "active":
            conds.append("state = 'active'")
        elif end_kind == "interrupted":
            conds.append("state = 'interrupted'")
        elif end_kind:
            conds.append("state NOT IN ('active', 'interrupted') AND end_kind = ?"); args.append(end_kind)
        base = " AND ".join(conds)
        gep = None
        if cursor:
            try:
                parts = json.loads(cursor)
            except Exception:
                parts = None
            if isinstance(parts, list) and parts and parts[0] == "gep":
                gep = self._tagged_cursor(cursor, "gep")     # tvar/čítač strict → ValueError
                if len(gep) != 2:
                    raise ValueError("cursor")
        if gep is not None or stable:
            if cursor and gep is None:
                raise ValueError("cursor")                   # legacy kurzor v stable režime
            with self._read_snapshot() as con:
                head = gep[1] if gep else int(con.execute(
                    "SELECT COALESCE(MAX(id), 0) FROM episodes").fetchone()[0])
                cur_sql, cur_args = (" AND id < ? AND id <= ?", [gep[0], head]) if gep else (" AND id <= ?", [head])
                total = con.execute(
                    f"SELECT COUNT(*) FROM episodes WHERE {base} AND id <= ?", args + [head]).fetchone()[0]
                rows = con.execute(
                    f"SELECT {self._EP_META_COLS} FROM episodes WHERE {base}{cur_sql}"
                    f" ORDER BY id DESC LIMIT ?", args + cur_args + [limit + 1]).fetchall()
            next_cursor = self._gep_cursor(rows[limit - 1][0], head) if len(rows) > limit else None
        else:
            cur_sql, cur_args = "", []
            if cursor:
                try:
                    c_last, c_id = json.loads(cursor)
                    cur_sql, cur_args = " AND (last < ? OR (last = ? AND id < ?))", [c_last, c_last, c_id]
                except Exception:
                    cur_sql, cur_args = "", []               # legacy tolerancia ako predtým
            with self._lock:
                total = self._con.execute(
                    f"SELECT COUNT(*) FROM episodes WHERE {base}", args).fetchone()[0]
                rows = self._con.execute(
                    f"SELECT {self._EP_META_COLS} FROM episodes WHERE {base}{cur_sql}"
                    f" ORDER BY last DESC, id DESC LIMIT ?", args + cur_args + [limit + 1]).fetchall()
            next_cursor = json.dumps([rows[limit - 1][8], rows[limit - 1][0]]) if len(rows) > limit else None
        trans = self._transitions([r[0] for r in rows[:limit]], with_data=False)
        tcounts = self._transitions_count([r[0] for r in rows[:limit]])
        summaries = [self._ep_summary(r, trans.get(r[0], []), snapshots=False) for r in rows[:limit]]
        for sm in summaries:
            sm["transitions_count"] = int(tcounts.get(sm["id"], len(sm["transitions"])))
        ret_map = self.group_return_stats([group_key], producer=producer, lane=lane)
        return {"group_key": group_key, "episodes": summaries, "total": int(total),
                "next_cursor": next_cursor, "returned": len(summaries),
                "return_info": ret_map.get(group_key)}


    def recent_episodes(self, *, cursor: str | None = None, limit: int = 20,
                        producer: str | None = None, lane: str | None = None,
                        q: str | None = None, sport: str | None = None, bookmaker: str | None = None,
                        run: str | None = None, group_key: str | None = None, live=None,
                        min_profit: float | None = None) -> dict:
        """Najnovšie ukončené epizódy (aj prerušené), jedna epizóda = jeden riadok, obyčajný
        epizódový tvar (bez skupinových rollupov; aktívny peer skupiny do riadku nikdy netečie).
        Kotva = najnovší terminálny prechod epizódy (kind invalidated/interrupted, alebo imported
        terminálnej epizódy): jeho id/at je nemenný, aj keď epizóda vznikla dávno pred uzavretím.
        Poradie at DESC, id DESC; kurzor `["recent", tid, head, gen]` fixuje head (MAX transitions.id
        prvej strany) aj generáciu — neskoršie ukončenia stránkovanie nikdy neposunú. Filtre platia
        na epizódu (terminálna epizóda je zmrazená → dnešné stĺpce = hodnoty pri uzavretí)."""
        limit = max(1, min(int(limit or 20), PAGE_MAX))
        base, base_args = self._filters("e.", producer=producer, lane=lane, q=q, sport=sport,
                                        bookmaker=bookmaker, run=run, group_key_=group_key,
                                        live=live, min_profit=min_profit)
        cur_vals = self._tagged_cursor(cursor, "recent") if cursor else ()
        if cursor and len(cur_vals) != 3:
            raise ValueError("cursor")
        term = ("(t.kind IN ('invalidated', 'interrupted')"
                " OR (t.kind = 'imported' AND t.state != 'active'))")
        with self._read_snapshot() as con:
            gen_now = self._history_gen(con)
            if cursor and cur_vals[2] != gen_now:
                raise ValueError("cursor")          # generácia po clear sa musí vždy dokázať
            head, cur_args = (cur_vals[1], []) if cursor else (
                int(con.execute("SELECT COALESCE(MAX(id), 0) FROM transitions").fetchone()[0]), [])
            if cursor:
                row = con.execute("SELECT at FROM transitions WHERE id = ?", (cur_vals[0],)).fetchone()
                if row is None:
                    raise ValueError("cursor")
                cur_args = [row[0], row[0], cur_vals[0]]
            # Head bound applies INSIDE the MAX: an episode whose terminal
            # transition landed after the head must not leak its pre-head
            # state, and anti-join cost stays one pass over terminal rows.
            anchor = (f"SELECT MAX(t.id) AS tid, e.id AS eid FROM transitions t"
                      f" JOIN episodes e ON e.id = t.episode_id WHERE {term} AND t.id <= ?"
                      f" AND ({base}) GROUP BY e.id")
            # Only _read_snapshot's private mode=ro connection owns its TEMP
            # schema. Interrupted DDL on _con can roll back the caller's writes.
            # Check the snapshot's actual journal mode; it can change after init.
            materialize = (con is not self._con
                           and con.execute("PRAGMA main.journal_mode").fetchone()[0] == "wal")
            anchor_args = [head] + base_args
            if materialize:
                con.execute(f"CREATE TEMP TABLE recent_anchor AS {anchor}", anchor_args)
                source, anchor_args = "temp.recent_anchor", []
            else:
                source = f"({anchor})"
            total = con.execute(f"SELECT COUNT(*) FROM {source}", anchor_args).fetchone()[0]
            rows = con.execute(
                f"SELECT a.eid, a.tid, t.at AS tat FROM {source} a"
                f" JOIN transitions t ON t.id = a.tid"
                + (" WHERE (t.at < ? OR (t.at = ? AND a.tid < ?))" if cursor else "")
                + " ORDER BY t.at DESC, a.tid DESC LIMIT ?",
                anchor_args + cur_args + [limit + 1]).fetchall()
            if materialize:
                # On error _read_snapshot rolls back and closes the reader;
                # issuing another DROP during unwinding could mask the interrupt.
                con.execute("DROP TABLE temp.recent_anchor")
            eids = [r[0] for r in rows[:limit]]
            by_id: dict[int, tuple] = {}
            if eids:
                ph = ",".join("?" * len(eids))
                for r in con.execute(
                        f"SELECT {self._EP_META_COLS} FROM episodes WHERE id IN ({ph})", eids):
                    by_id[r[0]] = r
        ordered = [by_id[e] for e in eids if e in by_id]
        trans = self._transitions([r[0] for r in ordered], with_data=False)
        tcounts = self._transitions_count([r[0] for r in ordered])
        summaries = [self._ep_summary(r, trans.get(r[0], []), snapshots=False) for r in ordered]
        for sm in summaries:
            sm["transitions_count"] = int(tcounts.get(sm["id"], len(sm["transitions"])))
        next_cursor = (self._recent_cursor(rows[limit - 1][1], head, gen_now)
                       if len(rows) > limit and summaries else None)
        return {"rows": summaries, "total": int(total), "next_cursor": next_cursor, "returned": len(summaries)}

    def episode(self, episode_id: int, *, limit: int = 200, before_cursor: str | None = None) -> dict | None:
        """Detail epizódy: metadáta + prvá/posledná strana prechodov vrátane plných snapshotov,
        zoradených podľa času vzostupne. `before_cursor` = `next_cursor` predchádzajúcej strany
        (JSON pár `[at, id]` posledného vráteného prechodu); návrat obsahuje `transitions_total`,
        `next_cursor` a `returned`. Každá strana vrátane počtu a metadát číta jednu snímku."""
        limit = max(1, min(int(limit or 200), PAGE_MAX))
        # Zámok chráni spojenie iba v tomto procese. BEGIN drží snímku aj pri zápise Scannera.
        # Už otvorenú transakciu ukončí výlučne volajúci.
        with self._lock, (nullcontext() if self._con.in_transaction else self._transaction(immediate=False)):
            total = self._con.execute(
                "SELECT COUNT(*) FROM transitions WHERE episode_id = ?", (episode_id,)).fetchone()[0]
            row = self._con.execute(f"SELECT {self._EP_COLS} FROM episodes WHERE id = ?", (episode_id,)).fetchone()
            if row is None:
                return None
            cur_sql, cur_args = "", []
            if before_cursor:
                try:
                    c_at, c_id = json.loads(before_cursor)
                    cur_sql, cur_args = " AND (at > ? OR (at = ? AND id > ?))", [c_at, c_at, c_id]
                except Exception:
                    cur_sql, cur_args = "", []
            rows = self._con.execute(
                f"SELECT at, kind, state, profit, reason, censored, reval_status, reval_profit, reval_at,"
                f" end_kind, end_cause, publication_verified, identity_verified, data, id"
                f" FROM transitions WHERE episode_id = ?{cur_sql} ORDER BY at ASC, id ASC LIMIT ?",
                [episode_id] + cur_args + [limit + 1]).fetchall()
        transitions = []
        for r in rows[:limit]:
            transitions.append({"at": r[0], "kind": r[1], "state": r[2], "profit": r[3], "reason": r[4],
                                "censored": bool(r[5]),
                                "revalidation": ({"status": r[6], "confirmed_profit": r[7], "completed_at": r[8]}
                                                 if r[6] is not None else None),
                                "end_kind": None if r[1] == "interrupted" or r[2] == "interrupted" else r[9],
                                "end_cause": (None if r[1] == "interrupted" or r[2] == "interrupted"
                                              else _read_cause(r[10], r[4], r[9])),
                                "publication_verified": (None if r[11] is None else bool(r[11])),
                                "identity_verified": (None if r[12] is None else bool(r[12])),
                                "data": _canon_blob_read("interrupted" if r[1] == "interrupted" or r[2] == "interrupted" else r[2],
                                                  _safe_decode(r[13]))})
            transitions[-1]["legs"] = transitions[-1]["data"].get("legs") or []
            transitions[-1]["id"] = r[14]
        next_cursor = None
        if len(rows) > limit and transitions:
            last_row = rows[limit - 1]
            next_cursor = json.dumps([last_row[0], last_row[14]])
        out = self._ep_summary(row, transitions, snapshots=True)
        out.update({"transitions_total": total, "next_cursor": next_cursor, "returned": len(transitions)})
        return out

    # ------------------------------------------------------------------ prep lifecycle & smart returns

    def _resolve_prep_episode(self, con, *, key: str | None, episode_since: float | None,
                              group_key: str | None, episode_id: int | None):
        """Resolve matching episode tuple (id, group_key, key, since, books, sport) or None."""
        cols = "id, group_key, key, since, books, sport"
        if episode_id is not None:
            eid = self._exact_int(episode_id, "episode_id")
            row = con.execute(f"SELECT {cols} FROM episodes WHERE id = ? LIMIT 1", (eid,)).fetchone()
            if row is not None:
                return row
        ep_since = _finite_ts(episode_since) if episode_since is not None else None
        if key and ep_since is not None:
            row = con.execute(
                f"SELECT {cols} FROM episodes WHERE key = ? AND since = ?"
                f" ORDER BY (lane = 'A') DESC, (producer = 'inspector') DESC, id DESC LIMIT 1",
                (key, ep_since),
            ).fetchone()
            if row is not None:
                return row
            row = con.execute(
                f"SELECT e.id, e.group_key, e.key, e.since, e.books, e.sport FROM episode_aliases a"
                f" JOIN episodes e ON e.id = a.episode_id"
                f" WHERE a.key = ? AND a.alias_since = ?"
                f" ORDER BY (e.lane = 'A') DESC, (e.producer = 'inspector') DESC, e.id DESC LIMIT 1",
                (key, ep_since),
            ).fetchone()
            if row is not None:
                return row
        if key:
            row = con.execute(
                f"SELECT {cols} FROM episodes WHERE key = ?"
                f" ORDER BY (state = 'active') DESC, (lane = 'A') DESC, last DESC, id DESC LIMIT 1",
                (key,),
            ).fetchone()
            if row is not None:
                return row
        if group_key:
            row = con.execute(
                f"SELECT {cols} FROM episodes WHERE group_key = ?"
                f" ORDER BY (state = 'active') DESC, (lane = 'A') DESC, last DESC, id DESC LIMIT 1",
                (group_key,),
            ).fetchone()
            if row is not None:
                return row
        return None

    @staticmethod
    def _validate_prep_source(source: str | None, *, err_code: str) -> str:
        src = str(source if source is not None else "prep_panel").strip().lower()
        if not src:
            src = "prep_panel"
        if src in _ATTEMPT_SOURCES or src.startswith("attempt") or "/attempt" in src:
            raise ValueError(err_code)
        return src

    def record_prep_start(self, *, key: str | None = None, episode_since: float | None = None,
                          group_key: str | None = None, episode_id: int | None = None,
                          prep_id: str | None = None, sport: str | None = None,
                          market_family: str | None = None, books: list[str] | None = None,
                          source: str = "prep_panel", started_at: float | None = None) -> dict:
        """Persist start of a manual preparation session (strictly separate from /attempt)."""
        src = self._validate_prep_source(source, err_code="attempt_not_allowed_in_prep_lifecycle")
        k = str(key or "").strip()
        gk = str(group_key or "").strip()
        if not k and not gk and episode_id is None:
            raise ValueError("key_or_group_key_required")
        if started_at is not None:
            st_ts = _finite_ts(started_at)
            if st_ts is None:
                raise ValueError("invalid_started_at")
        else:
            st_ts = float(self._clock())
        if episode_since is not None and _finite_ts(episode_since) is None:
            raise ValueError("invalid_episode_since")
        pid = str(prep_id or "").strip() or f"prep_{uuid.uuid4().hex[:16]}"
        if not self._disk_ok():
            raise OSError(self.last_error or "disk_paused")

        def start():
            existing = self._con.execute(
                "SELECT prep_id, group_key, key, episode_id, episode_since, prep_started_at, status"
                " FROM prep_sessions WHERE prep_id = ?",
                (pid,),
            ).fetchone()
            if existing is not None:
                out = {
                    "ok": True,
                    "prep_id": existing[0],
                    "group_key": existing[1],
                    "key": existing[2],
                    "episode_id": existing[3],
                    "episode_since": existing[4],
                    "prep_started_at": existing[5],
                    "status": existing[6],
                }
            else:
                ep = self._resolve_prep_episode(
                    self._con, key=k or None, episode_since=episode_since,
                    group_key=gk or None, episode_id=episode_id,
                )
                ep_id = ep[0] if ep is not None else None
                res_gk = gk or (ep[1] if ep is not None else k)
                res_key = k or (ep[2] if ep is not None else res_gk)
                res_since = (_finite_ts(episode_since) if episode_since is not None
                             else (ep[3] if ep is not None else None))
                books_str = _format_books_list(books) or (ep[4] if ep is not None else None)
                sport_val = (str(sport).strip() if sport else None) or (ep[5] if ep is not None else None)
                mf_val = str(market_family).strip() if market_family else None
                self._con.execute(
                    "INSERT INTO prep_sessions (prep_id, group_key, key, episode_id, episode_since,"
                    " books, sport, market_family, source, status, verified_prep, counted_as_sample,"
                    " prep_started_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (pid, res_gk, res_key, ep_id, res_since, books_str, sport_val, mf_val,
                     src, "in_progress", 0, 0, st_ts),
                )
                if ep_id is not None:
                    self._con.execute(
                        "UPDATE episodes SET prep_started_at = COALESCE(prep_started_at, ?) WHERE id = ?",
                        (st_ts, ep_id),
                    )
                out = {
                    "ok": True,
                    "prep_id": pid,
                    "group_key": res_gk,
                    "key": res_key,
                    "episode_id": ep_id,
                    "episode_since": res_since,
                    "prep_started_at": st_ts,
                    "status": "in_progress",
                }
            return out

        out = self._run_transaction(start)
        out["prep_stats"] = self.prep_time_stats()
        return out

    def record_prep_finish(self, *, key: str | None = None, episode_since: float | None = None,
                           group_key: str | None = None, episode_id: int | None = None,
                           prep_id: str | None = None, status: str = "prepared",
                           verified_prep: bool = False, source: str = "prep_panel",
                           finished_at: float | None = None, duration_ms: float | None = None,
                           failure_reason: str | None = None, sport: str | None = None,
                           market_family: str | None = None, books: list[str] | None = None) -> dict:
        """Persist completion/termination of a manual prep session.

        Hard invariants:
        - `/attempt` events are rejected and NEVER counted as verified prep samples.
        - `status == 'prepared'` (Pripravený tiket) is strictly distinct from `status == 'accepted'`
          (Prijatá stávka). Only `status == 'prepared'`, `verified_prep is True`, `source == 'prep_panel'`
          with a real measured non-negative duration counts as a verified prep-time sample.
        - Transitioning an already-prepared session to `accepted` records `accepted_at` without
          overwriting `prep_duration_sec` or double-counting the sample.
        """
        src = self._validate_prep_source(source, err_code="attempt_not_verified_prep")
        st = str(status or "").strip().lower()
        if st not in _VALID_PREP_STATUSES:
            raise ValueError(f"invalid_prep_status: {status!r}")
        if not isinstance(verified_prep, bool):
            raise ValueError("invalid_verified_prep")
        explicit_fin = finished_at is not None
        if explicit_fin:
            fin_ts = _finite_ts(finished_at)
            if fin_ts is None:
                raise ValueError("invalid_finished_at")
        else:
            fin_ts = float(self._clock())
        dur_ms_val: float | None = None
        if duration_ms is not None:
            dur_ms_val = _finite_nonneg(duration_ms)
            if dur_ms_val is None or dur_ms_val > 3_600_000.0:
                raise ValueError("invalid_duration_ms")
        if episode_since is not None and _finite_ts(episode_since) is None:
            raise ValueError("invalid_episode_since")
        fail_str = str(failure_reason).strip()[:200] if failure_reason else None
        k = str(key or "").strip()
        gk = str(group_key or "").strip()
        requested_pid = str(prep_id or "").strip()
        if not self._disk_ok():
            raise OSError(self.last_error or "disk_paused")

        def finish():
            pid = requested_pid
            existing = None
            _sel = ("SELECT prep_id, group_key, key, episode_id, episode_since, books, sport, market_family,"
                    " source, status, verified_prep, counted_as_sample, prep_started_at, prep_finished_at,"
                    " accepted_at, prep_duration_sec FROM prep_sessions")
            if pid:
                existing = self._con.execute(f"{_sel} WHERE prep_id = ?", (pid,)).fetchone()
            elif k and episode_since is not None:
                existing = self._con.execute(
                    f"{_sel} WHERE key = ? AND episode_since = ? AND status = 'in_progress'"
                    " ORDER BY prep_started_at DESC LIMIT 1",
                    (k, float(episode_since)),
                ).fetchone()
            elif k:
                existing = self._con.execute(
                    f"{_sel} WHERE key = ? AND status = 'in_progress' ORDER BY prep_started_at DESC LIMIT 1",
                    (k,),
                ).fetchone()
            elif gk:
                existing = self._con.execute(
                    f"{_sel} WHERE group_key = ? AND status = 'in_progress' ORDER BY prep_started_at DESC LIMIT 1",
                    (gk,),
                ).fetchone()
            if existing is not None:
                (e_pid, e_gk, e_key, e_ep_id, e_since, _e_books, _e_sport, _e_mf,
                 e_src, _e_status, e_ver, e_counted, e_start, e_fin, e_acc, e_dur) = existing
                if e_counted == 1:
                    if st == "accepted":
                        acc_ts = e_acc if e_acc is not None else fin_ts
                        self._con.execute(
                            "UPDATE prep_sessions SET status = 'accepted', accepted_at = ? WHERE prep_id = ?",
                            (acc_ts, e_pid),
                        )
                        out = {
                            "ok": True, "prep_id": e_pid, "key": e_key, "group_key": e_gk,
                            "episode_id": e_ep_id, "status": "accepted",
                            "prep_started_at": e_start, "prep_finished_at": e_fin,
                            "accepted_at": acc_ts, "prep_duration_sec": e_dur,
                            "verified_prep": True, "counted_as_sample": False,
                        }
                    elif st == "prepared":
                        out = {
                            "ok": True, "prep_id": e_pid, "key": e_key, "group_key": e_gk,
                            "episode_id": e_ep_id, "status": "prepared",
                            "prep_started_at": e_start, "prep_finished_at": e_fin,
                            "accepted_at": e_acc, "prep_duration_sec": e_dur,
                            "verified_prep": True, "counted_as_sample": False,
                        }
                    else:
                        self._con.execute(
                            "UPDATE prep_sessions SET status = ?, failure_reason = COALESCE(?, failure_reason)"
                            " WHERE prep_id = ?",
                            (st, fail_str, e_pid),
                        )
                        out = {
                            "ok": True, "prep_id": e_pid, "key": e_key, "group_key": e_gk,
                            "episode_id": e_ep_id, "status": st,
                            "prep_started_at": e_start, "prep_finished_at": e_fin,
                            "accepted_at": e_acc, "prep_duration_sec": e_dur,
                            "verified_prep": bool(e_ver), "counted_as_sample": False,
                        }
                else:
                    if explicit_fin:
                        if fin_ts < float(e_start):
                            raise ValueError("finished_before_started")
                        dur_sec = round(fin_ts - float(e_start), 3)
                    elif dur_ms_val is not None:
                        dur_sec = round(dur_ms_val / 1000.0, 3)
                    else:
                        if fin_ts < float(e_start):
                            raise ValueError("finished_before_started")
                        dur_sec = round(fin_ts - float(e_start), 3)
                    is_ver = (st == "prepared" and verified_prep is True
                              and src == "prep_panel" and e_src == "prep_panel")
                    counted_now = bool(is_ver and dur_sec is not None and dur_sec >= 0.0)
                    prep_fin_ts = None if st == "accepted" else fin_ts
                    acc_ts = fin_ts if st == "accepted" else e_acc
                    self._con.execute(
                        "UPDATE prep_sessions SET status = ?, verified_prep = ?, counted_as_sample = ?,"
                        " prep_finished_at = ?, accepted_at = ?, prep_duration_sec = ?, failure_reason = ?"
                        " WHERE prep_id = ?",
                        (st, int(is_ver), int(counted_now), prep_fin_ts, acc_ts,
                         dur_sec if st != "accepted" else None, fail_str, e_pid),
                    )
                    if counted_now and e_ep_id is not None:
                        self._con.execute(
                            "UPDATE episodes SET prep_started_at = COALESCE(prep_started_at, ?),"
                            " prep_finished_at = COALESCE(prep_finished_at, ?) WHERE id = ?",
                            (e_start, prep_fin_ts, e_ep_id),
                        )
                    out = {
                        "ok": True, "prep_id": e_pid, "key": e_key, "group_key": e_gk,
                        "episode_id": e_ep_id, "status": st,
                        "prep_started_at": e_start, "prep_finished_at": prep_fin_ts,
                        "accepted_at": acc_ts,
                        "prep_duration_sec": dur_sec if st != "accepted" else None,
                        "verified_prep": bool(is_ver), "counted_as_sample": bool(counted_now),
                    }
            else:
                if not k and not gk and episode_id is None:
                    raise ValueError("key_or_group_key_required")
                pid = pid or f"prep_{uuid.uuid4().hex[:16]}"
                ep = self._resolve_prep_episode(
                    self._con, key=k or None, episode_since=episode_since,
                    group_key=gk or None, episode_id=episode_id,
                )
                ep_id = ep[0] if ep is not None else None
                res_gk = gk or (ep[1] if ep is not None else k)
                res_key = k or (ep[2] if ep is not None else res_gk)
                res_since = (_finite_ts(episode_since) if episode_since is not None
                             else (ep[3] if ep is not None else None))
                books_str = _format_books_list(books) or (ep[4] if ep is not None else None)
                sport_val = (str(sport).strip() if sport else None) or (ep[5] if ep is not None else None)
                mf_val = str(market_family).strip() if market_family else None
                dur_sec = round(dur_ms_val / 1000.0, 3) if dur_ms_val is not None else None
                st_ts = round(fin_ts - dur_sec, 3) if dur_sec is not None else fin_ts
                is_ver = (st == "prepared" and verified_prep is True and src == "prep_panel")
                counted_now = bool(is_ver and dur_sec is not None and dur_sec >= 0.0)
                prep_fin_ts = None if st == "accepted" else fin_ts
                acc_ts = fin_ts if st == "accepted" else None
                self._con.execute(
                    "INSERT INTO prep_sessions (prep_id, group_key, key, episode_id, episode_since,"
                    " books, sport, market_family, source, status, verified_prep, counted_as_sample,"
                    " prep_started_at, prep_finished_at, accepted_at, prep_duration_sec, failure_reason)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (pid, res_gk, res_key, ep_id, res_since, books_str, sport_val, mf_val,
                     src, st, int(is_ver), int(counted_now), st_ts, prep_fin_ts, acc_ts,
                     dur_sec if st != "accepted" else None, fail_str),
                )
                if counted_now and ep_id is not None:
                    self._con.execute(
                        "UPDATE episodes SET prep_started_at = COALESCE(prep_started_at, ?),"
                        " prep_finished_at = COALESCE(prep_finished_at, ?) WHERE id = ?",
                        (st_ts, prep_fin_ts, ep_id),
                    )
                out = {
                    "ok": True, "prep_id": pid, "key": res_key, "group_key": res_gk,
                    "episode_id": ep_id, "status": st,
                    "prep_started_at": st_ts, "prep_finished_at": prep_fin_ts,
                    "accepted_at": acc_ts,
                    "prep_duration_sec": dur_sec if st != "accepted" else None,
                    "verified_prep": bool(is_ver), "counted_as_sample": bool(counted_now),
                }
            return out

        out = self._run_transaction(finish)
        out["prep_stats"] = self.prep_time_stats()
        return out

    @staticmethod
    def _prep_stats_from_con(con, *, bookmaker: str | None = None, sport: str | None = None,
                             market_family: str | None = None, books: list[str] | None = None) -> dict:
        conds = [
            "counted_as_sample = 1",
            "verified_prep = 1",
            "source = 'prep_panel'",
            "prep_duration_sec IS NOT NULL",
            "prep_duration_sec >= 0",
        ]
        args: list = []
        if bookmaker:
            conds.append("books LIKE ?")
            args.append(f"%|{bookmaker}|%")
        if books:
            bstr = _format_books_list(books)
            if bstr:
                conds.append("books = ?")
                args.append(bstr)
        if sport:
            conds.append("sport = ?")
            args.append(str(sport))
        if market_family:
            conds.append("market_family = ?")
            args.append(str(market_family))
        rows = con.execute(
            f"SELECT prep_duration_sec FROM prep_sessions WHERE {' AND '.join(conds)}"
            " ORDER BY prep_duration_sec ASC",
            args,
        ).fetchall()
        durs = [float(r[0]) for r in rows if _finite_nonneg(r[0]) is not None]
        n = len(durs)
        insufficient = n < MIN_PREP_SAMPLES
        if insufficient:
            med = p75 = mn = mx = None
            label_sk = "Nedostatok meraní"
        else:
            med = round(float(statistics.median(durs)), 2)
            p75 = round(float(durs[math.ceil(0.75 * n) - 1]), 2)
            mn = round(float(durs[0]), 2)
            mx = round(float(durs[-1]), 2)
            label_sk = f"Medián prípravy {med:.1f} s ({n} meraní)"
        return {
            "sample_count": n,
            "min_samples_required": MIN_PREP_SAMPLES,
            "insufficient_samples": insufficient,
            "median_prep_sec": med,
            "p75_prep_sec": p75,
            "min_prep_sec": mn,
            "max_prep_sec": mx,
            "label_sk": label_sk,
            "filters": {
                "bookmaker": bookmaker or None,
                "sport": sport or None,
                "market_family": market_family or None,
                "books": sorted(set(books)) if books else None,
            },
        }

    def prep_time_stats(self, *, bookmaker: str | None = None, sport: str | None = None,
                        market_family: str | None = None, books: list[str] | None = None) -> dict:
        """Real measured median prep time across verified prep_panel completions (never /attempt)."""
        with self._read_snapshot() as con:
            return self._prep_stats_from_con(
                con, bookmaker=bookmaker, sport=sport, market_family=market_family, books=books,
            )

    @staticmethod
    def _group_return_stats_from_con(con, group_keys: list[str], *, producer: str | None = None,
                                     lane: str | None = None, now: float | None = None) -> dict[str, dict]:
        gks = list(dict.fromkeys(str(g) for g in group_keys if g))
        if not gks:
            return {}
        conds = ["1=1"]
        fargs: list = []
        if producer:
            conds.append("producer = ?")
            fargs.append(producer)
        if lane:
            conds.append("lane = ?")
            fargs.append(lane)
        base = " AND ".join(conds)
        out: dict[str, dict] = {}
        for i in range(0, len(gks), 500):
            chunk = gks[i:i + 500]
            ph = ",".join("?" * len(chunk))
            agg_rows = con.execute(
                f"SELECT group_key, COUNT(*), MIN(since), MAX(last), MAX(COALESCE(best, profit)),"
                f" COALESCE(SUM(CASE WHEN COALESCE(was_verified, 0) = 1 THEN 1 ELSE 0 END), 0),"
                f" COALESCE(SUM(COALESCE(valid_verification_sec, 0.0)), 0.0)"
                f" FROM episodes WHERE group_key IN ({ph}) AND ({base}) GROUP BY group_key",
                chunk + fargs,
            ).fetchall()
            causes_by_gk: dict[str, list[tuple]] = {}
            for cr in con.execute(
                f"SELECT group_key, end_cause, end_kind, reason, COUNT(*), MAX(last)"
                f" FROM episodes WHERE group_key IN ({ph}) AND ({base})"
                f" AND state NOT IN ('active', 'interrupted') AND end_cause IS NOT NULL AND end_cause != ''"
                f" GROUP BY group_key, end_cause, end_kind, reason",
                chunk + fargs,
            ).fetchall():
                causes_by_gk.setdefault(cr[0], []).append(cr[1:])
            for gk, occ, fseen, lseen, peak, vcnt, vsec in agg_rows:
                out[gk] = _build_return_info(
                    gk,
                    occurrence_count=occ,
                    first_seen_at=fseen,
                    last_seen_at=lseen,
                    peak_roi_pct=peak,
                    verified_occurrence_count=vcnt,
                    total_valid_verification_sec=vsec,
                    cause_rows=causes_by_gk.get(gk) or [],
                    now=now,
                )
        return out

    def group_return_stats(self, group_keys, *, producer: str | None = None,
                           lane: str | None = None, now: float | None = None) -> dict[str, dict]:
        """Batch SQL smart return / re-appearance statistics per group_key (zero blob decodes)."""
        now_val = float(now) if _finite_ts(now) is not None else float(self._clock())
        with self._read_snapshot() as con:
            return self._group_return_stats_from_con(
                con, list(group_keys or ()), producer=producer, lane=lane, now=now_val,
            )

    def active_episode_context(self, rows_meta: list[tuple[str, str, float]], *,
                               producer: str = "inspector", lane: str = "A",
                               now: float | None = None) -> dict:
        """Single read-snapshot batch fetch for ArbSearch.state(): return_stats + lifecycle + prep_stats."""
        now_val = float(now) if _finite_ts(now) is not None else float(self._clock())
        gks = list(dict.fromkeys(gk for gk, _k, _s in rows_meta if gk))
        keys = list(dict.fromkeys(k for _gk, k, _s in rows_meta if k))
        with self._read_snapshot() as con:
            return_stats = self._group_return_stats_from_con(
                con, gks, producer=producer, lane=lane, now=now_val,
            )
            prep_stats = self._prep_stats_from_con(con)
            persisted: dict[tuple[str, float], dict] = {}
            by_key_active: dict[str, dict] = {}
            for i in range(0, len(keys), 400):
                chunk = keys[i:i + 400]
                ph = ",".join("?" * len(chunk))
                ep_rows = con.execute(
                    f"SELECT id, group_key, key, since, last, ended, state, end_cause, end_kind,"
                    f" detected_at, verified_at, confirmed_at, prep_started_at, prep_finished_at,"
                    f" was_verified, valid_verification_sec"
                    f" FROM episodes WHERE producer = ? AND lane = ? AND key IN ({ph})"
                    f" ORDER BY last DESC, id DESC",
                    [producer, lane] + chunk,
                ).fetchall()
                for r in ep_rows:
                    info = {
                        "id": r[0], "group_key": r[1], "key": r[2], "since": r[3],
                        "last_seen": r[4], "ended_at": r[5], "state": r[6],
                        "end_cause": r[7], "end_kind": r[8],
                        "detected_at": r[9] if r[9] is not None else r[3],
                        "verified_at": r[10], "confirmed_at": r[11],
                        "prep_started_at": r[12], "prep_finished_at": r[13],
                        "was_verified": bool(r[14]),
                        "valid_verification_sec": round(max(0.0, float(r[15] or 0.0)), 3),
                    }
                    pair = (r[2], float(r[3]))
                    if pair not in persisted:
                        persisted[pair] = info
                    if r[6] == "active" and r[2] not in by_key_active:
                        by_key_active[r[2]] = info
        return {
            "return_stats": return_stats,
            "persisted_episodes": persisted,
            "active_by_key": by_key_active,
            "prep_stats": prep_stats,
        }

    def health(self) -> dict:
        """Viditeľný stav disku a chýb zápisu (bez tichých strát): `disk_paused`, počty a posledná chyba."""
        free_mb = None
        try:
            free_mb = round(shutil.disk_usage(os.path.dirname(os.path.abspath(self.path))).free / 1024**2, 1)
        except OSError:
            free_mb = None
        return {"producer": self.producer, "disk_paused": self.disk_paused,
                "min_free_mb": self.min_free_mb, "disk_free_mb": free_mb,
                "written": self.written, "skipped": self.skipped, "errors": self.errors,
                "last_error": self.last_error}

    def stats(self) -> dict:
        with self._lock:
            counts = dict(self._con.execute("SELECT lane, COUNT(*) FROM opps GROUP BY lane").fetchall())
            runs = self._con.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
            size = self._size()
            eps = dict(self._con.execute("SELECT producer, COUNT(*) FROM episodes GROUP BY producer").fetchall())
            transitions = self._con.execute("SELECT COUNT(*) FROM transitions").fetchone()[0]
        try:
            disk = os.path.getsize(self.path) + sum(os.path.getsize(self.path + s) for s in ("-wal", "-shm")
                                                    if os.path.exists(self.path + s))
        except OSError:
            disk = None
        out = {"path": self.path, "rows": counts, "runs": runs, "bytes_used": size, "bytes_on_disk": disk,
               "written": self.written, "skipped": self.skipped, "errors": self.errors, "cleared": self.cleared,
               "retain_days": self.retain_days, "retain_mb": self.retain_mb,
               "episodes": eps, "transitions": transitions}
        out.update(self.health())
        return out

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                self._con.close()
