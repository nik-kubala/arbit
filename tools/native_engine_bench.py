#!/usr/bin/env python3
"""Offline A/B scanner engine nad natívnymi záznamami; produkčné API sa nepoužíva."""
from __future__ import annotations

import argparse
import gc
import json
import time
from dataclasses import replace
from pathlib import Path
from statistics import median

from remote_deployment_bench import workload
from scale_bench import NOW, _rss_mib, _rss_now_mib, cycle
from surebet.incremental import ArbMemo
from surebet.incremental_match import MatchMemo
from surebet.ingestion import bridge
from surebet.ingestion.contract import Batch, DELTA, Health, SNAPSHOT
from surebet.ingestion.store import APPLIED, OddsStore


def bench(book: str, engine: str, small: bool, cycles: int, gc_full_every: int) -> dict:
    clock = [NOW]
    store = OddsStore(clock=lambda: clock[0])
    t, cpu = time.perf_counter(), time.process_time()
    (bookmaker, recorded, _), = workload(book, small)
    fixtures = tuple(
        replace(fx, start=NOW + 3600 + i * 60, confirmed_at=NOW, observed_at=NOW, max_age=90,
                markets=tuple(replace(m, confirmed_at=NOW, observed_at=NOW, max_age=90) for m in fx.markets))
        for i, fx in enumerate(recorded)
    )
    del recorded
    coverage = [len(fixtures), sum(len(fx.markets) for fx in fixtures),
                sum(len(m.selections) for fx in fixtures for m in fx.markets)]
    corpus = {fx.id: fx for fx in fixtures}
    health = Health(True, "connected", ttl=15)
    assert store.apply(Batch(bookmaker, "prematch", "one", 1, SNAPSHOT, NOW, health, fixtures=fixtures)).status == APPLIED
    setup = {"wall_ms": round((time.perf_counter() - t) * 1000, 1),
             "cpu_ms": round((time.process_time() - cpu) * 1000, 1), "rss_mib": _rss_now_mib()}
    del fixtures
    inc = engine != "full"
    arb, match = (ArbMemo(check_every=50), MatchMemo(check_every=20)) if inc else (None, None)
    old_threshold = gc.get_threshold()
    if gc_full_every:
        gc.set_threshold(*old_threshold[:2], 1_000_000)
    rows, epoch, seq = [], "one", 1
    transitions = ("cold", "idle", "heartbeat", "price", "disconnect", "resync", "identity")
    full_gc_start = full_gc_ms = 0.0
    full_gc_count = full_gc_collected = 0

    def gc_probe(phase, info):
        nonlocal full_gc_start, full_gc_ms, full_gc_count, full_gc_collected
        if info["generation"] == 2:
            if phase == "start":
                full_gc_start = time.perf_counter()
            else:
                full_gc_ms += (time.perf_counter() - full_gc_start) * 1000
                full_gc_count += 1
                full_gc_collected += info["collected"]

    gc.callbacks.append(gc_probe)
    try:
        for i in range(cycles):
            # Zmrazené hodiny: expirácia zdroja pri výpadku, ale ceny v 300 cykloch nevyprázdnia vzorku.
            action = transitions[i] if i < len(transitions) else "price" if i % 7 == 0 else "steady"
            clock[0] += 20 if action == "disconnect" else (1 if 0 < i < len(transitions) else .2 if i else 0)
            now = clock[0]
            if action == "resync":
                epoch, seq = "two", 1
                assert store.apply(Batch(bookmaker, "prematch", epoch, seq, SNAPSHOT, now, health,
                                         fixtures=tuple(corpus.values()))).status == APPLIED
            elif action in ("heartbeat", "price", "identity"):
                seq += 1
                # Reálne selekcie a semantics zachované; zmeny nad fixture dátami sú kontrolované.
                sample = list(corpus.values())[::max(1, len(corpus) // 25)]
                confirmed = ()
                changed = []
                if action == "heartbeat":
                    confirmed = tuple((fx.id, now) for fx in sample)
                else:
                    for fx in sample:
                        if action == "identity":
                            fx = replace(fx, home=f"{fx.home} revised") if fx.home else fx
                        elif fx.markets:
                            m = fx.markets[0]
                            m = replace(m, confirmed_at=now, observed_at=now,
                                        selections=tuple(replace(s, price=s.price + .01) if s.offered else s
                                                         for s in m.selections))
                            fx = replace(fx, markets=(m, *fx.markets[1:]))
                        changed.append(fx)
                        corpus[fx.id] = fx
                assert store.apply(Batch(bookmaker, "prematch", epoch, seq, DELTA, now, health,
                                         fixtures=tuple(changed), confirmed=confirmed, after=seq-1)).status == APPLIED
            elif i > 6:
                action = "steady"
                # Prázdna dávka predlžuje iba platnosť zdroja, nie ceny.
                assert store.apply(Batch(bookmaker, "prematch", epoch, seq, DELTA, now, health,
                                         after=seq)).status == APPLIED
            full_gc_ms = 0.0
            full_gc_count = full_gc_collected = 0
            start, cpu = time.perf_counter(), time.process_time()
            events, report = bridge.export(store, bookmaker, False, now)
            bridge_ms = (time.perf_counter() - start) * 1000
            times, result = cycle([events], False, None, 0, arb, now, diff=engine == "diff", match=match)
            if gc_full_every and (i + 1) % gc_full_every == 0:
                gc.collect()
            scan_cpu_ms = (time.process_time() - cpu) * 1000
            scan_wall_ms = (time.perf_counter() - start) * 1000
            if engine == "diff":
                assert result["equal_full"] and result["equal_resolve"], (action, result)
            if action == "disconnect":
                assert not events and report.fixture_rejections["source_unusable"]
            rows.append({"action": action, "bridge_ms": round(bridge_ms, 1), "cpu_ms": round(scan_cpu_ms, 1),
                         "wall_ms": round(scan_wall_ms, 1), "full_gc_ms": round(full_gc_ms, 1),
                         "full_gc_count": full_gc_count, "full_gc_collected": full_gc_collected, "times_ms": times,
                         "events": len(events), "quotes": report.quotes, "digest": result,
                         "rss_mib": _rss_now_mib(), "peak_mib": _rss_mib()})
        assert rows[0]["events"] > 0 and (arb is None or rows[0]["digest"]["memo"]["misses"] > 0)
    finally:
        gc.callbacks.remove(gc_probe)
        if gc_full_every:
            gc.set_threshold(*old_threshold)
    return {"bookmaker": bookmaker, "engine": engine, "coverage": coverage,
            "setup": setup, "gc_full_every": gc_full_every, "cycles": rows,
            "fallbacks": None if arb is None else {
                "arb_exceptions": arb.failures, "arb_mismatches": arb.mismatches, "arb_limit": arb.evictions,
                "match": sum(r["digest"]["match"]["fallbacks"] for r in rows),
                "match_mismatches": match.mismatches, "match_limit": match.evictions}}


def compare(full: dict, inc: dict) -> None:
    assert full["bookmaker"] == inc["bookmaker"] and full["coverage"] == inc["coverage"]
    assert len(full["cycles"]) == len(inc["cycles"])
    for a, b in zip(full["cycles"], inc["cycles"]):
        assert (a["action"], a["events"], a["quotes"]) == (b["action"], b["events"], b["quotes"])
        d = {k: v for k, v in b["digest"].items() if k not in {"memo", "match", "equal_full", "equal_resolve"}}
        assert a["digest"] == d, (a["action"], a["digest"], d)
    print(f"{full['bookmaker']} – {len(full['cycles'])} cyklov, zhodné dáta a výsledky")
    for label in dict.fromkeys(r["action"] for r in full["cycles"]):
        a, b = ([r for r in run["cycles"] if r["action"] == label] for run in (full, inc))
        for metric in ("cpu_ms", "wall_ms", "rss_mib"):
            print(f"{label} ({len(a)}) {metric}: {median(r[metric] for r in a):.1f} → "
                  f"{median(r[metric] for r in b):.1f}")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--book", choices=("fortuna", "tipos"))
    p.add_argument("--engine", choices=("full", "inc", "diff"), default="diff")
    p.add_argument("--cycles", type=int, default=12)
    p.add_argument("--small", action="store_true")
    p.add_argument("--gc-full-every", type=int, default=0)
    p.add_argument("--compare", nargs=2)
    p.add_argument("--out", type=Path)
    args = p.parse_args()
    if args.compare:
        a, b = args.compare
        with open(a) as f, open(b) as g:
            compare(json.load(f), json.load(g))
    elif args.book and args.cycles >= 7 and args.gc_full_every >= 0:
        data = json.dumps(bench(args.book, args.engine, args.small, args.cycles, args.gc_full_every))
        if args.out is None:
            print(data)
        else:
            args.out.write_text(data + "\n")
    else:
        p.error("--book a --cycles >= 7, alebo --compare FULL JSON INC JSON")
