"""Alternatívne generovanie kandidátov párovania – meranie dopadu, NIE predvolené správanie.

1) LIVE brána predpôn. V LIVE so skutočným začiatkom `merge_sources` posiela do `_decide` každú skupinu
   z ±1 15-min bloku; PREMATCH aj hypotézy berú len skupiny so spoločnou 4-znakovou predponou mena.
   Variant „brána okrem kotiev“ sa simuluje tak, že `_decide` pre LIVE pár s disjunktnými predponami vráti
   veto (kotvy sa vyhodnocujú pred `_decide`, ostanú). Meria sa čas resolve, počet takých volaní, koľko
   z nich skončilo spojením a – na syntetike so známou identitou (`scale_bench.TRUTH`) – presnosť/úplnosť
   párov oboch variantov. Na reálnych menách: zlaté páry (`match_eval curated`) a nahrané identity
   (dvojice rôznych stávkoviek ±15 min, ktoré `_decide` spojí, hoci predpony nezdieľajú).
2) Hypotézy na úrovni skupín: podiel `_hyp_scored` na resolve a koľko surových párov hypotéz pripadá
   na jednu dvojicu potvrdených skupín (horná hranica úspory pri hodnotení skupín namiesto zápasov).
   Variant „skupina“: tie isté bloky/predpony/`_ambiguity_reason`, ale nad identitou skupín (zakladateľ)
   namiesto surových zápasov. Porovnanie dvojíc skupín voči `TRUTH` (pravá = obe skupiny sú ten istý
   skutočný zápas, teda chýbajúce spojenie; falošná = rôzne zápasy): čo variant stratí a čo pridá.

  PYTHONHASHSEED=0 PYTHONPATH=. python tools/match_candidates.py --books 25,50 --scale 0.25

Beží len lokálne nad syntetikou a nahrávkami v repozitári; žiadna sieť.
"""
from __future__ import annotations

import argparse
import itertools
import json
import os
import sys
import time
from collections import Counter
from math import comb

sys.path.insert(0, os.path.dirname(__file__))
import scale_bench as sb                                  # noqa: E402

from surebet import matcher                               # noqa: E402
from surebet.match_eval import curated_gold, event_from_identity, read_jsonl   # noqa: E402

_decide0, _hyp0 = matcher._decide, matcher._hyp_scored


def _disjoint(a, b) -> bool:
    v = matcher._v2(None)
    return matcher._prefixes(a.home, a.away, v).isdisjoint(matcher._prefixes(b.home, b.away, v))


def _gated(stats: Counter | None):
    def decide(a, b, threshold, time_tol, v2):
        live = a.live and b.live and b.start_real
        if live and _disjoint(a, b):
            if stats is not None:
                rel, _ = _decide0(a, b, threshold, time_tol, v2)
                stats["disjoint"] += 1
                stats["disjoint_match"] += rel in ("same", "swapped")
                if rel in ("same", "swapped"):
                    stats["disjoint_match_true" if sb.TRUTH.get(a.id) == sb.TRUTH.get(b.id) else
                          "disjoint_match_false"] += 1
                return _decide0(a, b, threshold, time_tol, v2)
            return None, ("veto", "names")
        if live and stats is not None:
            stats["shared"] += 1
        return _decide0(a, b, threshold, time_tol, v2)
    return decide


def _quality(res, sources) -> dict:
    """Páry v potvrdených skupinách vs skutočná identita (rôzne stávkovky toho istého zápasu)."""
    total = Counter(sb.TRUTH[e.id] for s in sources for e in s)
    truth_pairs = sum(comb(n, 2) for n in total.values())
    tp = fp = 0
    for g in res.confirmed:
        c = Counter(sb.TRUTH[m] for m in g.members)
        same = sum(comb(n, 2) for n in c.values())
        tp += same
        fp += comb(len(g.members), 2) - same
    return {"tp": tp, "fp": fp, "fn": truth_pairs - tp, "precision": round(tp / max(1, tp + fp), 5),
            "recall": round(tp / max(1, truth_pairs), 5)}


def live_gate(books: int, scale: float) -> dict:
    sources = sb.gen(books, 42, scale, live=True)
    t0 = time.perf_counter()
    ref = matcher.resolve(sources)
    t_ref = time.perf_counter() - t0
    stats: Counter = Counter()
    matcher._decide = _gated(stats)
    try:
        matcher.resolve(sources)
    finally:
        matcher._decide = _decide0
    matcher._decide = _gated(None)
    try:
        t0 = time.perf_counter()
        gated = matcher.resolve(sources)
        t_gate = time.perf_counter() - t0
    finally:
        matcher._decide = _decide0
    groups = lambda r: {tuple(sorted(g.members)) for g in r.confirmed}
    prov = lambda r: {tuple(sorted(p.members)) for p in r.provisional}
    return {"books": books, "reps": sum(map(len, sources)), "resolve_s": round(t_ref, 3),
            "gated_resolve_s": round(t_gate, 3), "live_decide_calls": stats["shared"] + stats["disjoint"],
            **{k: stats[k] for k in ("disjoint", "disjoint_match", "disjoint_match_true", "disjoint_match_false")},
            "groups_changed": len(groups(ref) ^ groups(gated)), "provisional_changed": len(prov(ref) ^ prov(gated)),
            "quality_current": _quality(ref, sources), "quality_gated": _quality(gated, sources)}


def hyp_share(books: int, scale: float, live: bool) -> dict:
    sources = sb.gen(books, 42, scale, live=live)
    spent = {"hyp": 0.0}
    out = {}

    def hyp(sources_, threshold, time_tol, v2, trace, merged, ov=None):
        t0 = time.perf_counter()
        scored = _hyp0(sources_, threshold, time_tol, v2, trace, merged, ov)
        spent["hyp"] += time.perf_counter() - t0
        out["scored"] = scored
        out["merged"] = merged
        return scored
    matcher._hyp_scored = hyp
    try:
        t0 = time.perf_counter()
        matcher.resolve(sources)
        total = time.perf_counter() - t0
    finally:
        matcher._hyp_scored = _hyp0
    group = {m: i for i, g in enumerate(out["merged"]) for m in g.members}
    pairs = {tuple(sorted((group.get(x[1], x[1]), group.get(x[2], x[2])))) for x in out["scored"]}
    return {"books": books, "live": live, "resolve_s": round(total, 3), "hyp_scored_s": round(spent["hyp"], 3),
            "raw_hypotheses": len(out["scored"]), "group_pairs": len(pairs)}


def _truth(g) -> str:
    return Counter(sb.TRUTH[m] for m in g.members).most_common(1)[0][0]


def group_hyp(books: int, scale: float, live: bool) -> dict:
    """Hypotézy nad skupinami (identita zakladateľa) vs dnešné nad surovými zápasmi – dvojice skupín."""
    from dataclasses import replace
    sources = sb.gen(books, 42, scale, live=live)
    out = {}

    def hyp(sources_, threshold, time_tol, v2, trace, merged, ov=None):
        t0 = time.perf_counter()
        out["scored"] = _hyp0(sources_, threshold, time_tol, v2, trace, merged, ov)
        out["raw_s"] = time.perf_counter() - t0
        out["merged"], out["args"] = merged, (threshold, time_tol, v2)
        return out["scored"]
    matcher._hyp_scored = hyp
    try:
        matcher.resolve(sources)
    finally:
        matcher._hyp_scored = _hyp0
    merged = out["merged"]
    group = {m: i for i, g in enumerate(merged) for m in g.members}
    raw = {tuple(sorted((group[x[1]], group[x[2]]))) for x in out["scored"]}
    # každá skupina ako vlastný „zdroj“ (inak by sa preskočili skupiny založené tou istou knihou); bez trace
    alias = [replace(g, id=f"G{i}:{g.id}") for i, g in enumerate(merged)]
    t0 = time.perf_counter()
    scored = _hyp0([[g] for g in alias], *out["args"], {}, [], None)
    grp_s = time.perf_counter() - t0
    gpair = {tuple(sorted((int(x[1][1:].split(":")[0]), int(x[2][1:].split(":")[0])))) for x in scored}
    truth = [_truth(g) for g in merged]
    true = lambda p: truth[p[0]] == truth[p[1]]
    cnt = lambda s: {"pairs": len(s), "true": sum(map(true, s)), "false": sum(not true(p) for p in s)}
    return {"books": books, "live": live, "raw_hyp_s": round(out["raw_s"], 3), "group_hyp_s": round(grp_s, 3),
            "raw_hypotheses": len(out["scored"]), "group_hypotheses": len(scored),
            "raw": cnt(raw), "group": cnt(gpair), "lost": cnt(raw - gpair), "added": cnt(gpair - raw)}


def real_names() -> dict:
    """Zlaté páry a nahrané identity: spojenie, ktoré by brána predpôn nepustila."""
    ids, pairs = curated_gold()
    by = {f"{r['bookmaker']}:{r['fixture_id']}": event_from_identity(r) for r in ids}
    pos = [(by[p["a"]], by[p["b"]]) for p in pairs if p["label"] in ("same", "same_swapped")]
    gold = [f"{a.home} – {a.away} | {b.home} – {b.away}" for a, b in pos if _disjoint(a, b)]
    rec = [event_from_identity(r, i) for i, r in enumerate(read_jsonl("/tmp/mcand/identities.jsonl"))] \
        if os.path.exists("/tmp/mcand/identities.jsonl") else []
    hits, n = [], 0
    for a, b in itertools.combinations(rec, 2):
        if a.id.split(":")[0] == b.id.split(":")[0] or a.sport != b.sport \
                or abs((a.start - b.start).total_seconds()) > 900:
            continue
        n += 1
        if _disjoint(a, b) and _decide0(a, b, .8, matcher.timedelta(minutes=15), None)[0] in ("same", "swapped"):
            hits.append(f"{a.id}: {a.home} – {a.away} | {b.id}: {b.home} – {b.away}")
    return {"gold_positive_pairs": len(pos), "gold_disjoint": gold, "recorded_pairs_checked": n,
            "recorded_disjoint_matches": hits}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--books", default="25,50")
    ap.add_argument("--scale", type=float, default=0.25)
    ap.add_argument("--json")
    a = ap.parse_args(argv)
    rep = {"real_names": real_names(), "live_gate": [], "hypotheses": []}
    print(json.dumps(rep["real_names"], ensure_ascii=False, indent=1))
    for n in [int(x) for x in a.books.split(",")]:
        g = live_gate(n, a.scale)
        rep["live_gate"].append(g)
        print(json.dumps(g))
        for live in (False, True):
            h = hyp_share(n, a.scale, live)
            rep["hypotheses"].append(h)
            print(json.dumps(h))
            g = group_hyp(n, a.scale, live)
            rep.setdefault("group_level", []).append(g)
            print(json.dumps(g))
    if a.json:
        json.dump(rep, open(a.json, "w"), ensure_ascii=False, indent=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
