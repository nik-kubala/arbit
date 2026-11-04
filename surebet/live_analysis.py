"""Vyhodnotenie live výskumu (live_research.jsonl): ako dlho live surebety vydržia a čo to ovplyvňuje.

    python -m surebet.live_analysis [súbor]      # textová správa

Epizóda = ten istý surebet (kľúč) v skenoch za sebou; medzera > GAP_SEC = surebet skončil.
"Dá sa vsadiť" = vydržal aspoň BETTABLE_SEC (čas na otvorenie oboch stávkoviek a zadanie vkladu).
Prečo skončil = ktorý kurz sa pri ďalšom zázname toho istého zápasu a trhu zmenil.
"""
from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path

GAP_SEC = 9
BETTABLE_SEC = 20


def load(path: str | Path) -> list[dict]:
    rows = []
    for p in (Path(str(path).replace(".jsonl", ".old.jsonl")), Path(path)):
        if p.exists():
            with p.open(encoding="utf-8") as fh:
                for line in fh:
                    try:
                        rows.append(json.loads(line))
                    except json.JSONDecodeError:
                        pass
    rows.sort(key=lambda r: r["t"])
    return rows


def episodes(rows: list[dict]) -> list[dict]:
    by_key: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_key[r["k"]].append(r)
    # všetky záznamy toho istého zápasu+trhu (aj s inou kombináciou stávkoviek) – na zistenie, čo sa zmenilo
    by_em: dict[tuple, list[dict]] = defaultdict(list)
    for r in rows:
        by_em[(r["ev"], r["mk"])].append(r)
    out = []
    for key, rs in by_key.items():
        cur = [rs[0]]
        for r in rs[1:] + [None]:
            if r is not None and r["t"] - cur[-1]["t"] <= GAP_SEC:
                cur.append(r)
                continue
            first, last = cur[0], cur[-1]
            ep = {"key": key, "ev": first["ev"], "sp": first["sp"], "mk": first["mk"],
                  "start": first["t"], "dur": last["t"] - first["t"], "n": len(cur),
                  "p0": first["p"], "pmax": max(x["p"] for x in cur), "since": first.get("since"),
                  "sc": first.get("sc"), "end": _end_reason(last, by_em[(first["ev"], first["mk"])])}
            for book, _o, _price, age in first["legs"]:
                if age is not None:
                    ep[f"age_{book}"] = max(age, ep.get(f"age_{book}", 0))
            out.append(ep)
            if r is not None:
                cur = [r]
    return out


def _end_reason(last: dict, same: list[dict]) -> str:
    nxt = next((x for x in same if last["t"] < x["t"] <= last["t"] + GAP_SEC), None)
    if nxt is None:
        return "zmizol (zisk < −1 % / kurz pozastavený)"
    if nxt.get("sc") != last.get("sc"):
        return "zmena skóre"
    old = {(b, o): p for b, o, p, _ in last["legs"]}
    changed = set()
    for b, o, p, _ in nxt["legs"]:
        if (b, o) in old and abs(old[(b, o)] - p) > 1e-9:
            changed.add(b)
    if not changed:
        return "iná kombinácia stávkoviek"
    return "zmenil sa kurz: " + " + ".join(sorted(changed))


def _bucket(v, edges, unknown="neznáme"):
    if v is None:
        return unknown
    for lo, hi in zip(edges, edges[1:]):
        if lo <= v < hi:
            return f"{lo}–{hi if hi < 1e8 else '∞'}"
    return f"{edges[-1]}+"


def _table(title, eps, fn, order=None):
    groups: dict[str, list] = defaultdict(list)
    for e in eps:
        groups[fn(e)].append(e)
    lines = [f"\n{title}", f"  {'skupina':22s} {'počet':>6s} {'medián s':>9s} {'≥' + str(BETTABLE_SEC) + ' s':>7s}"]
    keys = order or sorted(groups)
    for g in keys:
        if g not in groups:
            continue
        d = sorted(e["dur"] for e in groups[g])
        ok = sum(1 for x in d if x >= BETTABLE_SEC) / len(d) * 100
        lines.append(f"  {g:22s} {len(d):6d} {d[len(d) // 2]:9.0f} {ok:6.0f} %")
    return lines


def report(path: str | Path = "live_research.jsonl") -> str:
    rows = load(path)
    if not rows:
        return "Zatiaľ žiadne live dáta. Počkaj, kým budú bežať live zápasy (napr. večer Liga majstrov)."
    eps = [e for e in episodes(rows) if e["p0"] >= 0]           # len skutočné surebety (zisk ≥ 0)
    hours = (rows[-1]["t"] - rows[0]["t"]) / 3600
    lines = [f"Live výskum: {len(rows)} záznamov za {hours:.1f} h, {len(eps)} surebetov (zisk ≥ 0 %)",
             f"„Dá sa vsadiť“ = vydržal aspoň {BETTABLE_SEC} s (stĺpec ≥{BETTABLE_SEC} s)."]
    if not eps:
        return "\n".join(lines)
    prof = [0, 1.5, 3, 5, 8, 1e9]
    lines += _table("Podľa zisku (%)", eps, lambda e: _bucket(e["p0"], prof),
                    [_bucket(x, prof) for x in (0.1, 2, 4, 6, 9)])
    age = [0, 10, 15, 20, 30, 1e9]
    lines += _table("Podľa veku kurzu Tipsportu (s)", eps, lambda e: _bucket(e.get("age_TipsportCZ"), age),
                    [_bucket(x, age) for x in (1, 12, 17, 25, 40)] + ["neznáme"])
    since = [0, 30, 60, 120, 300, 1e9]
    lines += _table("Podľa času od zmeny skóre (s)", eps, lambda e: _bucket(e.get("since"), since),
                    [_bucket(x, since) for x in (1, 40, 90, 200, 400)] + ["neznáme"])
    lines += _table("Podľa športu", eps, lambda e: e["sp"])
    lines += _table("Podľa trhu", eps, lambda e: e["mk"])
    ends = defaultdict(int)
    for e in eps:
        ends[e["end"]] += 1
    lines.append("\nPrečo surebet skončil")
    for k, v in sorted(ends.items(), key=lambda x: -x[1]):
        lines.append(f"  {k:42s} {v:6d}  ({v / len(eps) * 100:.0f} %)")
    top = sorted(eps, key=lambda e: -e["dur"])[:10]
    lines.append("\nNajdlhšie surebety")
    for e in top:
        lines.append(f"  {e['dur']:5.0f} s  {e['p0']:5.2f} %  {e['ev']} · {e['mk']} · Tipsport kurz "
                     f"{e.get('age_TipsportCZ', '?')} s · od skóre {e.get('since')} s")
    return "\n".join(lines)


if __name__ == "__main__":
    print(report(sys.argv[1] if len(sys.argv) > 1 else "live_research.jsonl"))
