"""Merateľné pokrytie zo zaznamenaných dát – podklad pre COVERAGE.md stávkovky.

Zaznamenané odpovede prejdú tou istou cestou ako za behu (kontrakt -> store -> most), takže čísla
hovoria, čo by sa naozaj zozbieralo, čo z toho pozná arbitráž a čo sa s akým dôvodom vyradilo.
Balík stávkovky dáva dáta funkciou `tests.recorded() -> [(popis, [contract.Fixture])]`;
`python -m surebet.ingestion evidence <kľúč>` z nich vypíše tabuľky.
"""
from __future__ import annotations

import re
from collections import Counter
from typing import Iterable

from . import bridge, coverage
from .contract import SNAPSHOT, Batch, Fixture, Health
from .store import APPLIED, OddsStore

_LINE = re.compile(r"_[+-]?\d+(?:\.\d+)?$")


def summarize(bookmaker: str, label: str, fixtures: Iterable[Fixture], now: float | None = None) -> dict:
    """`now` predvolene = najnovšie potvrdenie v dátach (záznam sa hodnotí v čase, keď vznikol)."""
    fixtures = tuple(fixtures)
    if not fixtures:
        return {"label": label, "fixtures": 0, "error": "záznam neobsahuje žiadny zápas"}
    now = max(f.confirmed_at for f in fixtures) if now is None else now
    store = OddsStore(clock=lambda: now)
    res = store.apply(Batch(bookmaker, label, "evidence", 1, SNAPSHOT, now, Health(True, "recorded", (), 3600.0),
                            fixtures=fixtures))
    if res.status != APPLIED:
        return {"label": label, "fixtures": len(fixtures), "error": f"{res.status}: {res.detail}"}
    view = store.sources(bookmaker, now)[0]
    cov = coverage.measure(view, now)
    kept = view.fixtures
    types, classified_types = set(), set()
    for f in kept:
        for m in f.markets:
            t = (f.sport_raw, m.type_id or m.name)
            types.add(t)
            if m.semantics is not None:
                classified_types.add(t)
    out = {
        "label": label, "fixtures": len(kept), "live_fixtures": sum(1 for f in kept if f.live),
        "sports": {s: v["sport"] for s, v in cov["by_sport"].items()},
        "competitions": cov["collected"]["competitions"], "markets": cov["collected"]["markets"],
        "market_types": len(types), "selections": cov["collected"]["selections"],
        "offered": cov["collected"]["offered"], "classified_markets": cov["classified_markets"],
        "classified_types": len(classified_types), "partial_fixtures": cov["partial_fixtures"],
        "market_shortfall": cov["market_shortfall"],
        "store_rejected": {k: v for k, v in view.counters.items() if k.startswith("rejected") and v},
        "store_rejects": [list(r) for r in view.rejects],
        "events": 0, "engine_markets": 0, "quotes": 0, "engine_keys": Counter(),
        "fixture_rejections": Counter(), "market_rejections": Counter(), "unmapped_sports": Counter(),
        "unclassified": Counter(), "unclassified_examples": {}, "unsupported": Counter(),
    }
    for live in (False, True):
        events, rep = bridge.export(store, bookmaker, live, now)
        out["events"] += rep.events
        out["engine_markets"] += rep.markets_exported
        out["quotes"] += rep.quotes
        for ev in events:
            out["engine_keys"].update(_LINE.sub("", key) for key in ev.markets)
        for name in ("fixture_rejections", "market_rejections", "unmapped_sports", "unsupported"):
            out[name].update(getattr(rep, name))
        for row, n in rep.unclassified.items():        # „typ | názov | poznámka“ -> počet trhov na typ
            type_id, name, note = (row.split(" | ", 2) + ["", ""])[:3]
            key = type_id if type_id != "-" else name
            out["unclassified"][key] += n
            out["unclassified_examples"].setdefault(key, f"{name} – {note}")
    bridge._STATIC.pop((bookmaker, False), None)      # jednorazový store: nenechať po sebe pamäť mosta
    bridge._STATIC.pop((bookmaker, True), None)
    return out


def _counts(c: dict, top: int | None = None) -> str:
    items = sorted(c.items(), key=lambda kv: (-kv[1], kv[0]))[:top]
    return ", ".join(f"`{k}` {v}" for k, v in items) or "–"


def markdown(rows: list[dict], top: int = 12) -> str:
    head = ("| Záznam | Zápasy (live) | Športy | Súťaže | Trhy | Typy trhov | Výbery (v ponuke) | "
            "Trhy so sémantikou (typy) | Do arbitráže: zápasy / trhy / kurzy |\n|---|---|---|---|---|---|---|---|---|")
    lines, details = [head], []
    for r in rows:
        if r.get("error"):
            lines.append(f"| {r['label']} | {r['fixtures']} | chyba: {r['error']} | | | | | | |")
            continue
        lines.append(f"| {r['label']} | {r['fixtures']} ({r['live_fixtures']}) | {len(r['sports'])} | "
                     f"{r['competitions']} | {r['markets']} | {r['market_types']} | "
                     f"{r['selections']} ({r['offered']}) | {r['classified_markets']} ({r['classified_types']}) | "
                     f"{r['events']} / {r['engine_markets']} / {r['quotes']} |")
        sports = ", ".join(f"`{s}` → {v or 'NEZMAPOVANÝ'}" for s, v in r["sports"].items())
        d = [f"### {r['label']}", "",
             f"- Športy (natívny → scanner): {sports}",
             f"- Kľúče trhov v arbitráži: {_counts(r['engine_keys'])}",
             f"- Vyradené zápasy: {_counts(r['fixture_rejections'])}",
             f"- Vyradené trhy: {_counts(r['market_rejections'])}"]
        if r["unsupported"]:
            d.append(f"- So sémantikou, ale scanner ich neporovnáva: {_counts(r['unsupported'], top)}")
        if r["unclassified"]:
            rows_ = sorted(r["unclassified"].items(), key=lambda kv: (-kv[1], kv[0]))
            shown = ", ".join(f"`{k}` {n}× ({r['unclassified_examples'][k]})" for k, n in rows_[:top])
            d.append(f"- Trhy bez sémantiky: {len(rows_)} typov; najčastejšie (typ, počet, príklad – dôvod): {shown}")
        if r["partial_fixtures"]:
            d.append(f"- Zápasy len s čiastočným zoznamom trhov: {r['partial_fixtures']}")
        if r["market_shortfall"]:
            d.append(f"- Menej trhov, než stávkovka uvádza: {r['market_shortfall']}")
        if r["store_rejected"]:
            d.append(f"- Odmietnuté kontraktom: {r['store_rejected']}; príklady: {r['store_rejects'][:3]}")
        details.append("\n".join(d))
    return "\n".join(lines) + "\n\n" + "\n\n".join(details) + "\n"
