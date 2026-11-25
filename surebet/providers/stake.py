"""Stake (stake.com) – prematch kurzy z vlastného zberača (tools/bet365-cdp/stake.mjs), 13. 11. 2026.

Stránka Stake má GraphQL (POST /_api/v1/graphql). Zberač ho volá z otvorenej karty stake.com a posiela už skrátený JSON:

  {"sport": "soccer", "path": "<kategória>/<turnaj>", "light": false, "rows": <počet riadkov fixtureList>,
   "fx": [{"slug": "47005898-moldova-kazakhstan", "start": <ms>, "h": "Moldova", "a": "Kazakhstan",
           "m": [[<číslo trhu>, "hcp=-0.5", [[<číslo výberu>, 2.34], [1715, 1.51]]], ...]}]}

`rows` je surový počet riadkov odpovede `fixtureList(limit: 50)` pred filtrovaním zberača; chýba pri
starom zberači a vtedy sa odrezaná stránka za úplnú snímku nepovažuje.

light = true: len zoznam zápasov turnaja (mená a časy, bez kurzov) – slúži na zistenie, ktoré turnaje má zmysel čítať naplno
(len tie, kde sú zápasy aj u slovenských stávkoviek). Trhy sú šablóny Betradar (rovnaké čísla pre všetky zápasy);
výbery sa čítajú podľa čísla (4 / 5 = domáci / hostia), NIE podľa názvu – názvy tímov vo výberoch sa môžu líšiť od zoznamu.
Kurzy sú desatinné (nezávislé od meny účtu) – o peniaze sa nestaráme tu, ale pri tipe (poplatky za prevod, suma v USD).
"""
from __future__ import annotations

import math
import re
from collections import Counter
from datetime import datetime, timedelta, timezone

from ..ingestion.contract import (BTTS, DOUBLE_CHANCE, DRAW_NO_BET, HANDICAP, MATCH, NOT_APPLICABLE, OVERTIME,
                                  REGULATION, TOTALS, WINNER, Semantics)
from ..ingestion.semantics import engine_market
from ..models import Event, Quote

BOOK = "Stake"
LINK = "https://stake.com/sports/{sport}/{path}/{slug}"
SPORTS = {"soccer": "soccer", "ice-hockey": "icehockey", "tennis": "tennis", "volleyball": "volleyball"}
MAX_FX = 200

_X12 = {1: "home", 2: "draw", 3: "away"}
_DC = {9: "1X", 10: "12", 11: "X2"}
_HA = {4: "home", 5: "away"}
_OU = {12: "over", 13: "under"}
_AH = {1714: "home", 1715: "away"}
_YN = {74: "yes", 76: "no"}
WANTED_TPL = {
    "soccer": {1, 10, 11, 29, 18, 16, 19, 20, 60, 68},
    "icehockey": {406, 1, 412, 410},
    "tennis": {186, 202},
    "volleyball": {186, 202, 314, 188, 238},
}


def _spec(s: str) -> dict:
    out = {}
    for part in (s or "").split("|"):
        k, _, v = part.partition("=")
        if k:
            out[k] = v
    return out


def _num(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _map(outs: list, names: dict) -> dict:
    """[[id, kurz], …] -> {výsledok: kurz}; neznámy alebo opakovaný výber = trh sa nepoužije."""
    res = {}
    for oid, p in outs:
        o = names.get(oid)
        if o is None or o in res or p is None:
            return {}
        res[o] = p
    return res


# Významy, ktoré scanner neporovnáva, sa nezverejňujú, ale POČÍTAJÚ (WP3.1/K6): dôvod -> počet.
UNMAPPED: Counter = Counter()


def _key(sem: Semantics, sport: str, tpl: int) -> str | None:
    """Kľúč z engine_market; None = význam scanner neporovnáva (započíta sa, aby nič nezmizlo)."""
    got, why = engine_market(sport, sem)
    if got is None:
        UNMAPPED[f"{sport}|{why} | tpl {tpl}"] += 1
        return None
    return got


def market_of(sport: str, tpl: int, spec: str, outs: list):
    """(kľúč trhu, {výsledok: kurz}) alebo None. Kľúč vzniká z významu cez engine_market
    (WP3.1); len čiary .5, lebo engine nepripustí push(refund) čiaru."""
    sp = _spec(spec)
    sem = None
    if sport == "soccer":
        if tpl == 1:
            sem = Semantics(WINNER, 3, MATCH, REGULATION)
        elif tpl == 60:
            sem = Semantics(WINNER, 3, "half1", REGULATION)
        elif tpl == 10:
            sem = Semantics(DOUBLE_CHANCE, 3, MATCH, REGULATION)
        elif tpl == 11:
            sem = Semantics(DRAW_NO_BET, 2, MATCH, REGULATION)
        elif tpl == 29:
            sem = Semantics(BTTS, 2, MATCH, REGULATION)
        elif tpl in (18, 68, 19, 20):
            sem = Semantics(TOTALS, 2, "half1" if tpl == 68 else MATCH, REGULATION, "goals",
                             _num(sp.get("total")),
                             "home" if tpl == 19 else "away" if tpl == 20 else None)
        elif tpl == 16:
            sem = Semantics(HANDICAP, 2, MATCH, REGULATION, "goals", _num(sp.get("hcp")))
    elif sport == "icehockey":
        if tpl == 406:
            sem = Semantics(WINNER, 2, MATCH, OVERTIME)    # víťaz vrátane predĺženia a nájazdov
        elif tpl == 1:
            sem = Semantics(WINNER, 3, MATCH, REGULATION)  # 1X2 v riadnom čase
        elif tpl == 412:
            sem = Semantics(TOTALS, 2, MATCH, OVERTIME, "goals", _num(sp.get("total")))
        elif tpl == 410:
            sem = Semantics(HANDICAP, 2, MATCH, OVERTIME, "goals", _num(sp.get("hcp")))
    elif sport in ("tennis", "volleyball"):
        if tpl == 186:
            sem = Semantics(WINNER, 2, MATCH, NOT_APPLICABLE)
        elif tpl == 202 and sp.get("setnr") == "1":
            sem = Semantics(WINNER, 2, "set1", NOT_APPLICABLE)
        elif sport == "volleyball":
            if tpl == 314:
                sem = Semantics(TOTALS, 2, MATCH, NOT_APPLICABLE, "sets", _num(sp.get("total")))
            elif tpl == 188:
                sem = Semantics(HANDICAP, 2, MATCH, NOT_APPLICABLE, "sets", _num(sp.get("hcp")))
            elif tpl == 238:
                sem = Semantics(TOTALS, 2, MATCH, NOT_APPLICABLE, "points", _num(sp.get("total")))
    if sem is None:
        # šablóna mimo zoznamu WANTED_TPL/známych významov – započíta sa, nevydá sa (K6)
        UNMAPPED[f"{sport}|tpl {tpl} bez významu"] += 1
        return None
    key = _key(sem, sport, tpl)
    if key is None:
        return None
    # výbery podľa významu: pre každú rodinu/cestu tabuľka čísel výberov Stake/Betradar
    names = {(WINNER, 3): _X12, (WINNER, 2): _HA, (DOUBLE_CHANCE, 3): _DC, (DRAW_NO_BET, 2): _HA,
             (BTTS, 2): _YN, (TOTALS, 2): _OU, (HANDICAP, 2): _AH}[(sem.family, sem.way)]
    return key, _map(outs, names)


def _need(key: str, sport: str) -> set:
    if key in ("h2h", "1h_h2h", "h2h_regtime"):
        return {"home", "away"} if key == "h2h" and sport != "soccer" else {"home", "draw", "away"}
    if key == "dc":
        return {"1X", "X2", "12"}
    if key in ("dnb", "set1_h2h") or "ah_" in key:
        return {"home", "away"}
    if key == "btts":
        return {"yes", "no"}
    if "totals_" in key:
        return {"over", "under"}
    return set()


# ------------------------------------------------------------------ uloženie (server) a čítanie

def compact(url: str, data):
    """Skontroluje a skráti odpoveď zberača (nič cudzie sa neukladá). Neplatný tvar = None."""
    if not isinstance(data, dict) or SPORTS.get(data.get("sport")) is None or not isinstance(data.get("fx"), list):
        return None
    path = data.get("path")
    if not isinstance(path, str) or not re.fullmatch(r"[a-z0-9-]{1,80}/[a-z0-9-]{1,120}", path):
        return None
    keep = WANTED_TPL[SPORTS[data["sport"]]]
    fx = []
    for f in data["fx"][:MAX_FX]:
        if not isinstance(f, dict):
            continue
        slug, h, a, st = f.get("slug"), f.get("h"), f.get("a"), _num(f.get("start"))
        if not (isinstance(slug, str) and re.fullmatch(r"[0-9a-z-]{1,160}", slug) and isinstance(h, str)
                and isinstance(a, str) and st and 0 < len(h) < 80 and 0 < len(a) < 80):
            continue
        ms = []
        if not data.get("light"):
            for m in f.get("m") or []:
                try:
                    tpl, spec, outs = int(m[0]), str(m[1])[:60], [[int(o[0]), _num(o[1])] for o in m[2]][:8]
                except (TypeError, ValueError, IndexError):
                    continue
                if tpl in keep and all(p and 1.0 < p < 1000 for _, p in outs):
                    ms.append([tpl, spec, outs])
        fx.append({"slug": slug, "start": st, "h": h, "a": a, "m": ms})
    out = {"sport": data["sport"], "path": path, "light": bool(data.get("light")), "fx": fx}
    total = data.get("rows")                       # surový počet riadkov stránky; bez neho sa snímka nenahrádza
    if isinstance(total, int) and not isinstance(total, bool) and total >= 0:
        out["rows"] = total
    return out


def safe_body(body):
    """Do súboru ide len „šport|turnaj|ľahký/plný“ – nikdy celé telo požiadavky."""
    return body if isinstance(body, str) and re.fullmatch(r"[a-z0-9|/-]{1,260}", body) else None


# turnaj -> ľahký zoznam zápasov (Event bez kurzov); plní ho parse(), číta targets()
INDEX: dict[str, list[Event]] = {}


def parse(caps: list[dict]) -> list[Event]:
    """Zápasy s kurzami z plných odpovedí (najnovšia odpoveď na turnaj); ľahké zoznamy len naplnia INDEX."""
    best: dict[tuple, dict] = {}
    light: dict[tuple, dict] = {}
    for c in caps:
        d, ts = c.get("data"), c.get("ts")
        if not isinstance(d, dict) or not isinstance(ts, (int, float)) or not isinstance(d.get("fx"), list):
            continue
        tgt = light if d.get("light") else best
        key = (d.get("sport"), d.get("path"))
        if key not in tgt or ts > tgt[key]["ts"]:
            tgt[key] = {"ts": ts, "d": d}
    idx: dict[str, list[Event]] = {}
    for (sp, path), v in light.items():
        sport = SPORTS.get(sp)
        if not sport:
            continue
        evs = []
        for f in v["d"]["fx"]:
            try:
                evs.append(Event(f"stake:{f['slug']}", sport, path, f["h"], f["a"],
                                 datetime.fromtimestamp(f["start"] / 1000, tz=timezone.utc)))
            except (KeyError, TypeError, ValueError, OverflowError, OSError):
                continue
        idx[f"{sp}|{path}"] = evs
    INDEX.clear()
    INDEX.update(idx)
    out = []
    for (sp, path), v in best.items():
        sport = SPORTS.get(sp)
        if not sport:
            continue
        for f in v["d"]["fx"]:
            try:
                start = datetime.fromtimestamp(f["start"] / 1000, tz=timezone.utc)
            except (KeyError, TypeError, ValueError, OverflowError, OSError):
                continue
            ev = Event(f"stake:{f['slug']}", sport, path, f["h"], f["a"], start)
            link = LINK.format(sport=sp, path=path, slug=f["slug"])
            ref = f"{sp}|{path}|{f['slug']}"
            for tpl, spec, outs in f.get("m") or []:
                r = market_of(sport, tpl, spec, outs)
                if not r or not r[1]:
                    continue
                key, prices = r
                if set(prices) != _need(key, sport) or key in ev.markets:
                    continue
                for o, p in prices.items():
                    ev.add_quote(key, o, Quote(BOOK, float(p), link, v["ts"], None, ref, origin="chrome"))
            if ev.markets:
                out.append(ev)
    return out


def targets(events: list, max_events: int = 4000) -> list[str]:
    """Turnaje Stake („šport|kategória/turnaj“), kde je zápas zhodný so zápasom aspoň jednej SK stávkovky (podľa INDEX),
    zoradené podľa najbližšieho zápasu. Plné kurzy sa čítajú len pre ne."""
    from ..matcher import same_event
    by_sport: dict[str, list] = {}
    for ref, evs in INDEX.items():
        for e in evs:
            by_sport.setdefault(e.sport, []).append((ref, e))
    found: dict[str, datetime] = {}
    for ev in events[:max_events]:
        if not any(q.bookmaker != BOOK for outs in ev.markets.values() for qs in outs.values() for q in qs):
            continue
        for ref, e in by_sport.get(ev.sport, ()):
            if abs((e.start - ev.start).total_seconds()) > 3 * 3600 or (ref in found and found[ref] <= ev.start):
                continue
            try:
                hit = same_event(ev, e, 0.8, timedelta(minutes=15))
            except Exception:  # noqa: BLE001
                hit = None
            if hit:
                found[ref] = ev.start
    return [r for r, _ in sorted(found.items(), key=lambda x: x[1])]
