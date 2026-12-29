"""Offline PREMATCH: z dočasného adresára so zhodným skriptom pre obe revízie:

PYTHONHASHSEED=0 PYTHONPATH=<revízia> SUREBET_NATIVE_ACCEL=off python <skript> [--expect SHA256]

Zápasy Tipos a DOXXbet sú z rôznych hodín 17. 11. 2026. Zjednotíme čas potvrdenia
a pri škálovaní rozlíšime kópie spojitosťou. Zmena ceny a výpadok sú simulované.
Čas meriame iba pre find_split, obe klasifikácie a sweep, bez prípravy a kontrol.
"""
import argparse
import gc
import hashlib
import statistics
import time
import tracemalloc
from dataclasses import replace

from surebet import _native_accel, arbitrage, matcher
from surebet.bookmakers.doxxbet import tests as doxx
from surebet.bookmakers.tipos import tests as tipos
from surebet.incremental import ArbMemo
from surebet.ingestion import bridge
from surebet.models import SnapshotMarkets
from tools.benchmarks.bench_r21_search import output_digest

NOW = 1794920807.


def pairs():
    sources = []
    for book, captures in ((tipos.INFO.bookmaker, tipos.recorded()), (doxx.INFO.bookmaker, doxx.recorded())):
        events = []
        for name, rows in captures:
            if not (name.startswith("events_") or name == "offers-prematch"):
                continue
            for fx in rows:
                report = bridge.Report(book, False, fx.confirmed_at)
                ev = bridge._event(fx, "prematch", book, fx.confirmed_at, report, cache=({}, {}),
                                   token=(book, 1, len(events)), revision=(book, fx.id))
                if ev is not None:
                    events.append(ev)
        sources.append(events)
    return [ev for ev in matcher.resolve(sources).confirmed if len(ev.members) == 2]


def replay(events, copies, change_every):
    base, changed = [], []
    for i in range(copies):
        for ev in events:
            parts = []
            for src, swapped in ev.markets._flat_parts():
                assert not swapped
                n = len(src._slot_updates)
                book, _, fid, source, token = src._meta
                meta = (book, None, fid, source, (book, i, token[2]))
                parts.append(SnapshotMarkets.native(src._data, NOW + 60, (i, fid),
                                                    (NOW + 60,) * n, (NOW,) * n, meta))
            a, b = parts
            e = replace(ev, id=f"{i}:{ev.id}", markets=a.join(b, False))
            base.append(e)
            if (len(base) - 1) % change_every == 0:
                data = dict(b._data)
                market = next(m for m in data if m in a._data)
                first, *rest = data[market]
                data[market] = [(first[0], first[1] * 1.5, *first[2:]), *rest]
                other = SnapshotMarkets.native(data, NOW + 60, (i, "change", e.id),
                                               b._slot_expiries, b._slot_updates, b._meta)
                e = replace(e, markets=a.join(other, False))
            changed.append(e)
    return base, changed


def scan(events, memo, now=NOW):
    kw = dict(max_age_sec=30., round_to=1., now=now, engine=memo)
    main, near = arbitrage.find_split(events, 100., 1., -1.5, **kw)
    normal = arbitrage.classify_opportunities(events, confirmed_raw=main, **kw)
    quiet = arbitrage.classify_opportunities(events, exclude=[doxx.INFO.bookmaker.lower()], count_stale=False, **kw)
    if memo is not None:
        memo.sweep()
        assert not memo.failures and not memo.mismatches
    return (main, near, {}), (normal.confirmed, normal.provisional, normal.invalid), (
        quiet.confirmed, quiet.provisional, quiet.invalid)


def lifecycle(base, changed, digest):
    """Kontroluj aj obsah pamäte po strate zdroja, expirácii, návrate a prekročení stropu."""
    memo = ArbMemo()
    one_source = [replace(e, markets=e.markets._flat_parts()[0][0]) for e in base]
    for events, dt in ((base, 0), (changed, 0), (changed, 30), (changed, 31), (base[:2], 0),
                       (one_source, 0), (base, 0), ([], 0), (changed, 0), (base, 0)):
        if memo.gen == 9:  # V poslednom kroku si zmena ceny vynúti evikciu a plný prepočet.
            memo.max_entries = memo.size + len(memo.sigs) + len(memo.memo)
        got = scan(events, memo, NOW + dt)
        ref = scan(events, None, NOW + dt)
        assert got == ref
        for actual, expected in zip(got, ref):
            actual_hash = output_digest(actual)
            assert actual_hash == output_digest(expected)
            digest.update(actual_hash.encode())
        assert memo._unit_gen.keys() == memo._unit_val.keys()
        for table in (memo.memo, memo._unit_val):
            for item in sorted(map(repr, table.items())):
                digest.update(item.encode())
        digest.update(str((memo.size, memo.revision, memo.evictions, memo.unit_hits, memo.unit_misses)).encode())
    assert memo.evictions
    print("lifecycle scans/evictions", memo.gen, memo.evictions)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--copies", type=int, default=32)
    p.add_argument("--runs", type=int, default=21)
    p.add_argument("--change-every", type=int, default=10, help="zmeň jeden kurz v každom N-tom zápase")
    p.add_argument("--expect")
    args = p.parse_args()
    if not __debug__ or min(args.runs, args.copies, args.change_every) < 1:
        p.error("use positive counts and run without -O")
    data = pairs()
    base, changed = replay(data, args.copies, args.change_every)
    print("native", _native_accel.ENABLED, "pairs", len(data), "events", len(base),
          "markets", sum(len(e.markets) for e in base))
    partial = base[:len(base) * 9 // 10]
    states = [base, changed, partial]
    refs = [scan(es, None) for es in states]
    assert refs[1][0][0] and refs[1][0][1]
    print("changed main/near", *(len(x) for x in refs[1][0][:2]))
    digest = hashlib.sha256()
    hashes = [tuple(map(output_digest, ref)) for ref in refs]
    for row in hashes:
        digest.update("".join(row).encode())
    for label, sequence in (("warm", [0]), ("prices", [1, 0]), ("drop", [2, 0])):
        memo = ArbMemo()
        scan(base, memo)
        cpu, wall = [], []
        for i in range(2 + args.runs):
            elapsed = spent = 0
            for j in sequence:
                t, c = time.perf_counter_ns(), time.process_time_ns()
                got = scan(states[j], memo)
                spent += time.process_time_ns() - c
                elapsed += time.perf_counter_ns() - t
                assert got == refs[j] and not memo.evictions
                assert tuple(map(output_digest, got)) == hashes[j]
                digest.update(str((memo.gen, memo.size, len(memo.sigs), len(memo.memo), len(memo._unit_val),
                                   memo.hits, memo.misses, memo.unit_hits, memo.unit_misses)).encode())
            if i >= 2:
                cpu.append(spent / 1e6 / len(sequence))
                wall.append(elapsed / 1e6 / len(sequence))
        print(label, "median ms CPU/wall", round(statistics.median(cpu), 3), round(statistics.median(wall), 3))
    lifecycle(*replay(data, 1, args.change_every), digest)
    print("output + cache", digest.hexdigest())
    if args.expect and args.expect != digest.hexdigest():
        raise AssertionError("different results or cache lifetime")
    del memo
    gc.collect()
    tracemalloc.start()
    memo = ArbMemo()
    scan(base, memo)
    scan(base, memo)
    retained = tracemalloc.get_traced_memory()[0]
    scan(changed, memo)
    print("units", len(memo._unit_val), "warm/peak MiB", round(retained / 2**20, 2),
          round(tracemalloc.get_traced_memory()[1] / 2**20, 2))


if __name__ == "__main__":
    main()
