"""Hybrid v tieni: z rovnakých dát ako ostrý sken spočíta aj hybrid (PulseScore + Chrome) a porovná výsledok.

Ostrý sken sa nemení (Fortuna/DOXXbet idú z Chrome) a nič sa neposiela. Zdroje `ps-fortuna-sk:` a `ps-doxxbet-sk:`
sa z ostrého skenu vyberú a použijú len tu. Výsledok: riadok v `hybrid_shadow.jsonl` raz za HYBRID_SHADOW_EVERY_SEC
a súhrn v logu/paneli (`/api/hybrid-shadow`).
"""
from __future__ import annotations

import json
import logging
import statistics
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config

log = logging.getLogger("surebet.hybrid_shadow")
FILE = Path("hybrid_shadow.jsonl")
PREFIXES = ("ps-fortuna-sk:", "ps-doxxbet-sk:")
BOOKS = ("FortunaSK", "DOXXbet", "TipsportCZ")
_LAST = {"at": 0.0, "row": None}


def split(sources):
    """(ostré zdroje bez tieňových udalostí, zoznam tieňových udalostí). Dĺžka a poradie zoznamov sa nemení."""
    shadow = []
    kept = []
    for src in sources:
        keep = []
        for ev in src:
            (shadow if str(ev.id).startswith(PREFIXES) else keep).append(ev)
        kept.append(keep)
    return kept, shadow


def _ages(events, now):
    """book -> [vek najčerstvejšieho kurzu v sekundách pre každý zápas]."""
    out = {b: [] for b in BOOKS}
    for ev in events:
        newest = {}
        for outs in ev.markets.values():
            for qs in outs.values():
                for q in qs:
                    if q.bookmaker in out and q.updated:
                        newest[q.bookmaker] = max(newest.get(q.bookmaker, 0), q.updated)
        for b, t in newest.items():
            out[b].append(max(0.0, now - t))
    return out


def _stat(vals):
    if not vals:
        return {"events": 0}
    v = sorted(vals)
    return {"events": len(v), "med": round(statistics.median(v), 1), "p90": round(v[int(0.9 * (len(v) - 1))], 1)}


def _sb(sb, now):
    return {"event": f"{sb.event.home} – {sb.event.away}", "sport": sb.event.sport, "market": sb.market,
            "profit": round(sb.profit_pct, 2),
            "legs": [{"book": l.bookmaker, "out": l.outcome, "price": l.price,
                      "age": round(now - l.updated) if l.updated else None} for l in sb.legs]}


def run(prod_events, pair_sources, shadow_events, find, now=None, force=False, priority=None):
    """find(events) -> zoznam surebetov (rovnaké nastavenia ako ostrý sken). Vráti riadok porovnania alebo None."""
    from .hybrid import apply
    from .matcher import merge_sources
    now = time.time() if now is None else now
    if not force and now - _LAST["at"] < config.HYBRID_SHADOW_EVERY_SEC:
        return None
    _LAST["at"] = now
    horizon = datetime.now(timezone.utc) + timedelta(hours=config.MAX_HOURS_AHEAD) if config.MAX_HOURS_AHEAD else None
    sh_in = [e for e in shadow_events if horizon is None or e.start <= horizon]
    events = merge_sources(list(pair_sources) + [sh_in])
    # Tieň vytvára aj skutočné žiadosti na čerstvý Tipsport (rovnaké limity ako hybrid; raz za cyklus až minútový rozpočet),
    # inak by sa zlepšenie Tipsportu nedalo zmerať. Plán pre Chrome a štatistiky hybridu sa nemenia.
    counts = apply(events, now=now, dry=True, requests=True, priority=priority, per_scan=config.HYBRID_TIPSPORT_PER_MIN)
    t0 = datetime.now(timezone.utc)
    events = [e for e in events if e.start > t0 and (horizon is None or e.start <= horizon)]
    prod = {sb.key: sb for sb in find(prod_events)}
    hyb = {sb.key: sb for sb in find(events)}
    row = {
        "ts": round(now), "prod_events": len(prod_events), "hybrid_events": len(events),
        "prod": len(prod), "hybrid": len(hyb), "origins": counts,
        "only_hybrid": [_sb(hyb[k], now) for k in list(hyb.keys() - prod.keys())[:10]],
        "only_prod": [_sb(prod[k], now) for k in list(prod.keys() - hyb.keys())[:10]],
        "age_prod": {b: _stat(v) for b, v in _ages(prod_events, now).items()},
        "age_hybrid": {b: _stat(v) for b, v in _ages(events, now).items()},
    }
    _LAST["row"] = row
    try:
        with FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError as e:
        log.warning("hybrid_shadow.jsonl: %s", e)
    return row


def last():
    return _LAST["row"]


def summary(hours=6.0, path=FILE):
    """Súhrn zo súboru: koľko surebetov by hybrid našiel navyše/menej a aký je vek kurzov."""
    rows = []
    if Path(path).exists():
        lim = time.time() - hours * 3600
        for line in Path(path).read_text(encoding="utf-8").splitlines()[-5000:]:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("ts", 0) >= lim:
                rows.append(r)
    extra, missing = {}, {}
    for r in rows:
        for sb in r.get("only_hybrid", []):
            extra[(sb["event"], sb["market"])] = max(extra.get((sb["event"], sb["market"]), 0), sb["profit"])
        for sb in r.get("only_prod", []):
            missing[(sb["event"], sb["market"])] = max(missing.get((sb["event"], sb["market"]), 0), sb["profit"])
    def med(key, book, f):
        v = [r[key][book][f] for r in rows if r.get(key, {}).get(book, {}).get(f) is not None]
        return round(statistics.median(v), 1) if v else None
    return {
        "hours": hours, "samples": len(rows),
        "avg_prod": round(statistics.mean([r["prod"] for r in rows]), 2) if rows else None,
        "avg_hybrid": round(statistics.mean([r["hybrid"] for r in rows]), 2) if rows else None,
        "unique_only_hybrid": len(extra), "unique_only_prod": len(missing),
        "only_hybrid_top": sorted(([k[0], k[1], v] for k, v in extra.items()), key=lambda x: -x[2])[:15],
        "only_prod_top": sorted(([k[0], k[1], v] for k, v in missing.items()), key=lambda x: -x[2])[:15],
        "age_med_prod": {b: med("age_prod", b, "med") for b in BOOKS},
        "age_med_hybrid": {b: med("age_hybrid", b, "med") for b in BOOKS},
        "age_p90_prod": {b: med("age_prod", b, "p90") for b in BOOKS},
        "age_p90_hybrid": {b: med("age_hybrid", b, "p90") for b in BOOKS},
        "origins_last": rows[-1]["origins"] if rows else None,
    }
