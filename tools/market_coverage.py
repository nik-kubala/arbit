"""Pokrytie trhov všetkých adaptérov zo zaznamenaných dát (rovnaké vstupy pred a po zmene mapovania).

Každý riadok `tests.recorded()` balíka prejde izolovane tou istou cestou ako `python -m surebet.ingestion
evidence` (store -> most). Výstup sčíta zápasy / trhy / výbery na troch úrovniach (zozbierané ->
so sémantikou -> do arbitráže), dôvody vyradenia, podporované športy a rodiny kľúčov a krížové skupiny
(šport, význam trhu bez čiary), ktoré emitujú aspoň dve rodiny stávkoviek, so stavom pravidiel
vyhodnotenia (`settlement.settlement_status`).

Porovnanie pred/po na tých istých vstupoch (baseline rozbalený z gitu, nástroj z tejto vetvy):

    git archive 4cb6851 | tar -x -C /tmp/mc-base
    PYTHONPATH=/tmp/mc-base venv/bin/python tools/market_coverage.py --json /tmp/before.json
    PYTHONPATH=$PWD venv/bin/python tools/market_coverage.py --json /tmp/after.json --before /tmp/before.json
"""
from __future__ import annotations

import argparse
import importlib
import itertools
import json
import re
import sys
from collections import Counter, defaultdict

from surebet import settlement
from surebet.ingestion import bridge, registry
from surebet.ingestion.contract import SNAPSHOT, Batch, Health
from surebet.ingestion.store import APPLIED, OddsStore

_LINE = re.compile(r"_[+-]?\d+(?:\.\d+)?(?=&|$)")


def _rows(key: str):
    tests = importlib.import_module(f"{registry.PACKAGE}.{key}.tests")
    return tests.recorded()


def measure(key: str) -> dict:
    info = registry.infos()[key]
    out = {"bookmaker": info.bookmaker, "family": info.family, "rows": 0,
           "collected": Counter(), "classified": Counter(), "exported": Counter(),
           "fixture_rejections": Counter(), "market_rejections": Counter(), "unsupported": Counter(),
           "unclassified_types": Counter(), "sports": Counter(), "keys": defaultdict(Counter), "errors": []}
    for label, fixtures in _rows(key):
        fixtures = tuple(fixtures)
        if not fixtures:
            continue
        now = max(f.confirmed_at for f in fixtures)
        store = OddsStore(clock=lambda: now)
        res = store.apply(Batch(info.bookmaker, label, "coverage", 1, SNAPSHOT, now,
                                Health(True, "recorded", (), 3600.0), fixtures=fixtures))
        if res.status != APPLIED:
            out["errors"].append(f"{label}: {res.status} {res.detail}")
            continue
        out["rows"] += 1
        for f in store.sources(info.bookmaker, now)[0].fixtures:
            out["collected"]["events"] += 1
            classified = [m for m in f.markets if m.semantics is not None]
            out["collected"]["markets"] += len(f.markets)
            out["collected"]["outcomes"] += sum(len(m.selections) for m in f.markets)
            out["classified"]["events"] += bool(classified)
            out["classified"]["markets"] += len(classified)
            out["classified"]["outcomes"] += sum(len(m.selections) for m in classified)
        for live in (False, True):
            events, rep = bridge.export(store, info.bookmaker, live, now)
            out["exported"]["events"] += rep.events
            out["exported"]["markets"] += rep.markets_exported
            out["exported"]["outcomes"] += rep.quotes
            for name in ("fixture_rejections", "market_rejections", "unsupported"):
                out[name].update(getattr(rep, name))
            for row, n in rep.unclassified.items():
                type_id, name = (row.split(" | ", 2) + [""])[:2]
                out["unclassified_types"][type_id if type_id != "-" else name] += n
            for ev in events:
                out["sports"][ev.sport] += 1
                for mk in ev.markets:
                    out["keys"][ev.sport][_LINE.sub("", mk)] += 1
        bridge._STATIC.pop((info.bookmaker, False), None)
        bridge._STATIC.pop((info.bookmaker, True), None)
    out["keys"] = {s: dict(c) for s, c in out["keys"].items()}
    return out


def cross_groups(books: dict[str, dict]) -> list[dict]:
    """(šport, kľúč bez čiary) emitovaný aspoň dvoma rodinami stávkoviek + stav pravidiel každej dvojice."""
    by = defaultdict(set)
    for b in books.values():
        for sport, keys in b["keys"].items():
            for k in keys:
                by[(sport, k)].add(b["family"])
    out = []
    for (sport, key), fams in sorted(by.items()):
        if len(fams) < 2:
            continue
        pairs = {"+".join(p): settlement.settlement_status(key, sport, p)[0]
                 for p in itertools.combinations(sorted(fams), 2)}
        out.append({"sport": sport, "key": key, "families": sorted(fams), "pairs": pairs})
    return out


def _fmt(c: Counter, top: int = 8) -> str:
    return ", ".join(f"`{k}` {v}" for k, v in sorted(c.items(), key=lambda kv: (-kv[1], kv[0]))[:top]) or "–"


def markdown(books: dict[str, dict], groups: list[dict], before: dict | None) -> str:
    def cell(key, level, what):
        now = books[key][level].get(what, 0)
        if before is None or key not in before["books"]:
            return str(now)
        was = before["books"][key][level].get(what, 0)
        return f"{was} → {now}" if was != now else str(now)

    lines = ["| Stávkovka | Riadky | Zozbierané zápasy / trhy / výbery | So sémantikou zápasy / trhy / výbery | "
             "Do arbitráže zápasy / trhy / kurzy | Športy | Rodiny kľúčov |", "|---|---|---|---|---|---|---|"]
    for key, b in books.items():
        fams = {k for keys in b["keys"].values() for k in keys}
        sports_was = fams_was = ""
        if before and key in before["books"]:
            ob = before["books"][key]
            sports_was = f"{len(ob['sports'])} → " if len(ob["sports"]) != len(b["sports"]) else ""
            old = {(s, k) for s, keys in ob["keys"].items() for k in keys}
            new = {(s, k) for s, keys in b["keys"].items() for k in keys}
            fams_was = f"{len(old)} → " if old != new else ""
        lvl = lambda level: " / ".join(cell(key, level, w) for w in ("events", "markets", "outcomes"))
        lines.append(f"| {b['bookmaker']} | {b['rows']} | {lvl('collected')} | {lvl('classified')} | {lvl('exported')} | "
                     f"{sports_was}{len(b['sports'])} | {fams_was}{len({(s, k) for s, ks in b['keys'].items() for k in ks})} |")
    lines.append("")
    for key, b in books.items():
        lines += [f"### {b['bookmaker']}", "",
                  f"- Športy v arbitráži: {_fmt(Counter(b['sports']), 20)}",
                  f"- Vyradené zápasy: {_fmt(Counter(b['fixture_rejections']))}",
                  f"- Vyradené trhy: {_fmt(Counter(b['market_rejections']))}",
                  f"- Najčastejšie typy bez sémantiky: {_fmt(Counter(b['unclassified_types']), 10)}",
                  f"- So sémantikou, scanner neporovnáva: {_fmt(Counter(b['unsupported']), 6)}", ""]
        if before and key in before["books"]:
            old = {(s, k) for s, keys in before["books"][key]["keys"].items() for k in keys}
            new = sorted({(s, k) for s, keys in b["keys"].items() for k in keys} - old)
            gone = sorted(old - {(s, k) for s, keys in b["keys"].items() for k in keys})
            lines.append(f"- Nové (šport, rodina kľúča): {', '.join(f'{s}:`{k}`' for s, k in new) or '–'}")
            if gone:
                lines.append(f"- Zmiznuté (šport, rodina kľúča): {', '.join(f'{s}:`{k}`' for s, k in gone)}")
            lines.append("")
    lines += ["### Krížové skupiny (šport, význam bez čiary) z ≥ 2 rodín stávkoviek", "",
              "| Šport | Kľúč | Rodiny | Stav pravidiel dvojíc |", "|---|---|---|---|"]
    old_groups = {(g["sport"], g["key"]) for g in before["groups"]} if before else set()
    for g in groups:
        mark = " (nová)" if before and (g["sport"], g["key"]) not in old_groups else ""
        st = Counter(g["pairs"].values())
        lines.append(f"| {g['sport']} | `{g['key']}`{mark} | {', '.join(g['families'])} | "
                     f"{', '.join(f'{k} {v}' for k, v in sorted(st.items()))} |")
    lines.append(f"\nKrížové skupiny: {len(old_groups)} → {len(groups)}" if before else f"\nKrížové skupiny: {len(groups)}")
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--keys", default="", help="len tieto adaptéry (čiarky); predvolene všetky")
    ap.add_argument("--json", help="uložiť výsledok ako JSON")
    ap.add_argument("--before", help="JSON z behu na baseline – tabuľka ukáže zmeny")
    a = ap.parse_args(argv)
    keys = [k for k in (a.keys.split(",") if a.keys else sorted(registry.infos())) if k]
    books = {k: measure(k) for k in keys}
    groups = cross_groups(books)
    before = json.load(open(a.before, encoding="utf-8")) if a.before else None
    if a.json:
        with open(a.json, "w", encoding="utf-8") as fh:
            json.dump({"books": books, "groups": groups}, fh, ensure_ascii=False, indent=1, default=dict)
    print(markdown(books, groups, before))
    return 1 if any(b["errors"] for b in books.values()) else 0


if __name__ == "__main__":
    sys.exit(main())
