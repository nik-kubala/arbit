#!/usr/bin/env python3
"""Offline find_split and ArbSearch classification benchmarks; no collectors, brokers or network.

Takes fixture construction, serialization and profiling out of timed samples.
Run the same script from each checkout root. Use --expect for an output hash guard.
"""
from __future__ import annotations

import argparse
import cProfile
import gc
import hashlib
import json
import math
import os
from pathlib import Path
import pstats
import random
import statistics
import sys
import time
import tracemalloc
from datetime import datetime, timezone

if __name__ == "__main__":
    root = Path.cwd()
    if not (root / "surebet/arbitrage.py").is_file():
        raise SystemExit("run from a surebet repository root")
    sys.path.insert(0, str(root))

from surebet import _native_accel, arbitrage  # noqa: E402
from surebet.models import Event, SnapshotMarkets  # noqa: E402
from surebet.incremental import ArbMemo  # noqa: E402

NOW = 1_798_000_000.0
BOOKS = ("FortunaSK", "NikeSK", "TipsportSK", "Tipos", "MonacoBetSK", "Synottip", "Stake")
MARKETS = (
    ("h2h", ("home", "draw", "away"), (2.65, 3.12, 2.98)),
    ("btts", ("yes", "no"), (1.84, 1.94)),
    ("totals_2.5", ("over", "under"), (1.88, 1.91)),
    ("totals_3.5", ("over", "under"), (2.86, 1.43)),
    ("ah_-0.5", ("home", "away"), (2.64, 1.47)),
)
SLOTS_END = (NOW + 300, NOW - .001, NOW + 300, NOW)
SLOTS_AT = (NOW - 3, NOW - 301, NOW - 31, NOW - 30)


def corpus(size: int, seed: int, mode: str):
    """Seven compact per-source snapshots per fixture; some stale, missing and tied quotes."""
    rng = random.Random(seed)
    start = datetime.fromtimestamp(NOW + 3600, tz=timezone.utc)
    events = []
    digest = hashlib.sha256(json.dumps([seed, size, NOW, BOOKS, SLOTS_END, SLOTS_AT]).encode())
    selections = 0
    for i in range(size):
        joined = None
        for b, book in enumerate(BOOKS):
            data = {}
            for m, (market, roles, bases) in enumerate(MARKETS):
                rows = []
                for j, (role, base) in enumerate(zip(roles, bases)):
                    if (i * 13 + b * 3 + j + m) % 97 == 0:
                        continue
                    p = round(base * rng.uniform(.965, 1.018), 2)
                    if i % 23 == 0 and b == j and m == 0:
                        p = round(base * 1.105, 2)
                    if i % 17 == 0 and b == j and m == 1:
                        p = 2.07
                    if i % 31 == 0 and b == j and m == 2:
                        p = 2.009
                    if i % 41 == 0 and m == 0 and b == 2:
                        p = (5.0, 3.0, 1.45)[j]
                    slot = rng.choice((1, 2, 3)) if rng.randrange(20) == 0 else 0
                    rows.append((role, p, slot, str(m), f"{m}:{j}"))
                if rows:
                    data[market] = rows
                    selections += len(rows)
            digest.update(json.dumps([i, book, data], separators=(",", ":")).encode())
            token = ("lab", b, i)
            fixture = f"synthetic-{i}-{b}"
            snap = SnapshotMarkets.native(data, NOW + 600, (book, "prematch", fixture, token, i),
                                          SLOTS_END, SLOTS_AT, meta=(book, None, fixture, "prematch", token))
            joined = snap if joined is None else joined.join(snap, False)
        markets = joined if mode == "snapshot" else joined.mutable()
        events.append(Event(str(i), "soccer", "lab", f"h-{i}", f"a-{i}", start, markets))
    return events, selections, digest.hexdigest()


def output_digest(pair):
    def item(sb):
        legs = []
        for l in sb.legs:
            q = l.quote
            key = arbitrage.leg_market(sb.market, l.outcome)
            src = sb.event.markets[key][l.outcome]
            index = next((i for i, x in enumerate(src) if x is q), None)
            if index is None:
                raise AssertionError("detached leg quote")
            legs.append((l.outcome, l.bookmaker, l.price, l.stake, l.link, l.updated, l.slip, l.where,
                         q.ref, q.trace, q.continuity, q.expires, index))
        return (sb.event.id, sb.market, sb.profit_pct, sb.total_stake, sb.klass, sb.settlement,
                sb.basis, sb.reasons, sb.risks, sb.assumptions, sb.identity_verified,
                sb.identity_valid_until, sb.key, getattr(sb, 'sb_shadow', None), legs)
    primary, secondary, invalid = pair
    rows = ([[item(sb) for sb in group] for group in (primary, secondary)], invalid)
    payload = json.dumps(rows, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def metrics(samples):
    return {"p50_ms": round(statistics.median(samples), 3),
            "p95_ms": round(sorted(samples)[math.ceil(.95 * len(samples)) - 1], 3),
            "samples_ms": [round(x, 3) for x in samples]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--events", type=int, default=1800)
    parser.add_argument("--seed", type=int, default=210219)
    parser.add_argument("--warmup", type=int, default=2)
    parser.add_argument("--runs", type=int, default=21)
    parser.add_argument("--mode", choices=("snapshot", "mutable"), default="snapshot")
    parser.add_argument("--pipeline", choices=("split", "cold", "warm"), default="split",
                        help="find_split or pre-merged ArbSearch classification with a new/reused ArbMemo")
    parser.add_argument("--native", choices=("off", "on"), default="off")
    parser.add_argument("--expect", help="base output SHA-256; a mismatch fails the run")
    parser.add_argument("--profile", action="store_true")
    args = parser.parse_args()
    if min(args.runs, args.events) < 1 or args.warmup < 0:
        parser.error("runs and events must be positive; warmup cannot be negative")
    enabled = _native_accel.set_override(args.native)
    _native_accel.reset_stats()
    if enabled != (args.native == "on"):
        parser.error("requested native mode unavailable; refusing a labelled fallback")
    events, n_quotes, inp = corpus(args.events, args.seed, args.mode)

    family = {b: arbitrage.book_family(b) for b in BOOKS}
    warm = ArbMemo() if args.pipeline == "warm" else None
    if warm is not None and not args.warmup:
        parser.error("warm mode needs at least one priming cycle")

    def cycle():
        if args.pipeline == "split":
            primary, near = arbitrage.find_split(events, total_stake=25.0, main_min=1.0, near_min=-.5,
                                                 max_age_sec=30.0, round_to=1.0, now=NOW)
            return primary, near, {}
        # The same pure-CPU stage as Inspector Lane.compute after resolve_verified.
        # Deliberately excludes identity matching, alternatives, dispatch and persistence.
        memo = warm if warm is not None else ArbMemo()
        ops = arbitrage.classify_opportunities(events, total_stake=25.0, min_profit=1.0,
                                               family=family.__getitem__, max_age_sec=30.0,
                                               round_to=1.0, now=NOW, engine=memo)
        memo.sweep()
        if memo.failures or memo.mismatches or memo.evictions:
            raise AssertionError("memo failed, mismatched or evicted")
        return ops.confirmed, ops.provisional, dict(ops.invalid)

    expected = args.expect
    wall, cpu = [], []
    for r in range(args.warmup + args.runs):
        gc.collect()
        t0, c0 = time.perf_counter_ns(), time.process_time_ns()
        out = cycle()
        c1, t1 = time.process_time_ns(), time.perf_counter_ns()
        observed = output_digest(out)
        if expected is not None and observed != expected:
            raise AssertionError(f"output changed on run {r}: {observed} != {expected}")
        expected = observed
        n_main, n_near = map(len, out[:2])
        invalid = out[2]
        del out
        if r >= args.warmup:
            wall.append((t1 - t0) / 1e6)
            cpu.append((c1 - c0) / 1e6)
    report = {"python": sys.version.split()[0], "mode": args.mode, "native": args.native,
              "hashseed": os.environ.get("PYTHONHASHSEED"), "seed": args.seed, "events": args.events,
              "books": len(BOOKS), "selections": n_quotes, "pipeline": args.pipeline,
              "counts": ({"main": n_main, "near": n_near} if args.pipeline == "split" else
                         {"confirmed": n_main, "provisional": n_near, "invalid": invalid}),
              "input_sha256": inp, "output_sha256": expected, "warmup": args.warmup,
              "runs": args.runs, "wall": metrics(wall), "cpu": metrics(cpu)}
    if warm is not None:
        if not warm.hits:
            raise AssertionError("warm benchmark did not hit the memo")
        report["warm_memo_including_warmup"] = {"hits": warm.hits, "misses": warm.misses}
    if args.profile:
        pr = cProfile.Profile()
        out = pr.runcall(cycle)
        if output_digest(out) != expected:
            raise AssertionError("profile output changed")
        del out
        stats = pstats.Stats(pr).stats
        report["top_self_time"] = [
            {"name": f"{Path(p).name}:{line}:{name}", "calls": value[1],
             "self_ms": round(value[2] * 1000, 3)}
            for (p, line, name), value in sorted(stats.items(), key=lambda it: -it[1][2])[:12]
        ]
        gc.collect()
        tracemalloc.start()
        out = cycle()
        report["traced_current_bytes"], report["traced_peak_bytes"] = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        if output_digest(out) != expected:
            raise AssertionError("traced output changed")
    if args.native == "on":
        status = _native_accel.status()
        report["kernel_calls"] = status["calls"]
        report["kernel_fallbacks"] = status["fallbacks"]
        if not status["total_calls"] or status["panics"] or not status["enabled"]:
            raise AssertionError("no native kernel call, deactivation or native panic")
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
