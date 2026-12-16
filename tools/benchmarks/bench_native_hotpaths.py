#!/usr/bin/env python3
"""Deterministic, offline, production-scale hot-path benchmark for surebet-scanner.

Measures BOTH end-to-end realistic PREMATCH cycles AND isolated compute/export hot-path
workloads at production scale (~1,200 events, ~400,000 quotes across 7 bookmakers) with
fixed deterministic seeds and zero external network/IO dependencies.

Designed for clean before/after comparisons of zero-dependency native acceleration
controlled via the ``SUREBET_NATIVE_ACCEL`` environment variable.

Metrics captured per workload:
  - Wall time (median / min / max ms) across warmup + timed runs
  - CPU time via ``time.process_time`` (median / min / max ms)
  - Honest Python GC pauses via ``gc.callbacks`` (never mutates ``gc.set_threshold``):
    pause counts (total, gen0/gen1/gen2), total pause ms, max single pause ms, % wall
  - Isolated ``tracemalloc`` pass (runs after timed passes so tracing never distorts
    timing or GC): peak MiB, current MiB, live allocation block count, top sites
  - Optional ``--profile`` pass using ``cProfile``: top hotspots sorted by both
    ``tottime`` and ``cumtime`` (function, file:line, calls, ms, % share)
  - Deterministic SHA-256 output equivalence digest per workload

Usage:
  python3 tools/benchmarks/bench_native_hotpaths.py --profile
  SUREBET_NATIVE_ACCEL=0 python3 tools/benchmarks/bench_native_hotpaths.py --json /tmp/before.json
  SUREBET_NATIVE_ACCEL=1 python3 tools/benchmarks/bench_native_hotpaths.py --json /tmp/after.json
  python3 tools/benchmarks/bench_native_hotpaths.py --scale 0.25 --runs 3 --only iso_allocation_solver,iso_arb_search_full
"""
from __future__ import annotations

import argparse
import cProfile
import gc
import hashlib
import json
import logging
import math
import os
import pstats
import random
import resource
import shutil
import statistics
import sys
import tempfile
import time
import tracemalloc
from contextlib import ExitStack
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable
from unittest.mock import patch

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import bench_inspector as bi  # noqa: E402
from surebet import arbitrage, config, match_profiles, matcher  # noqa: E402
from surebet.identity import exact_name  # noqa: E402
from surebet.incremental import ArbMemo  # noqa: E402
from surebet.ingestion import bridge, registry, vectors  # noqa: E402
from surebet.ingestion.contract import Batch, Coverage, DELTA, Health, SNAPSHOT  # noqa: E402
from surebet.ingestion.store import APPLIED, OddsStore  # noqa: E402
from surebet.inspector import allocation as al  # noqa: E402
from surebet.inspector.arb import ArbSearch  # noqa: E402
from surebet.inspector.arb_history import ArbHistory  # noqa: E402
from surebet.inspector.compare import ShadowGuard  # noqa: E402
from surebet.inspector.hub import Endpoint, Hub  # noqa: E402
from surebet.inspector.revalidator import ArbRevalidator  # noqa: E402
from surebet.match_store import MatchStore, evidence_snapshot  # noqa: E402
from surebet.models import Event, Quote  # noqa: E402
from surebet.server.collection_guard import Sample  # noqa: E402

BASE_EVENTS = 1200

WORKLOAD_ORDER = (
    "e2e_inspector_cold",
    "e2e_inspector_warm",
    "e2e_gateway_oddsstore",
    "iso_arb_search_full",
    "iso_arb_alt_and_stakes",
    "iso_allocation_solver",
    "iso_snapshot_arb_memo",
    "iso_oddsstore_validate_export",
)


def _sha256_json(obj: Any) -> str:
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _rel_path(filename: str) -> str:
    try:
        return str(Path(filename).resolve().relative_to(REPO_ROOT))
    except Exception:
        return filename


def _peak_rss_mib() -> float:
    r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(r / (1024 * 1024 if sys.platform == "darwin" else 1024), 2)


def _clean_env_preserving_native() -> dict[str, str]:
    """Strip host-specific runtime config paths while ALWAYS preserving SUREBET_NATIVE_ACCEL."""
    strip = {
        "SUREBET_BOOKMAKERS_CONFIG",
        "SUREBET_OWNER_STAKE_FILE",
        "SUREBET_ARB_HISTORY_DB",
        "SUREBET_SITE_STATES_FILE",
    }
    return {k: v for k, v in os.environ.items() if k not in strip}


def _extract_cprofile(pr: cProfile.Profile, top_n: int) -> dict[str, Any]:
    stats = pstats.Stats(pr)
    total_tt = stats.total_tt or 1e-12
    max_ct = max((ct for (_cc, _nc, _tt, ct, _callers) in stats.stats.values()), default=total_tt)
    cum_base = max(total_tt, max_ct, 1e-12)
    total_calls = stats.total_calls
    prim_calls = stats.prim_calls

    def _rows(sort_key: str) -> list[dict[str, Any]]:
        entries = []
        for (fname, lineno, func), (cc, nc, tt, ct, _callers) in stats.stats.items():
            entries.append(
                {
                    "function": func,
                    "file": f"{_rel_path(fname)}:{lineno}",
                    "calls": nc,
                    "prim_calls": cc,
                    "tottime_ms": round(tt * 1000.0, 3),
                    "tottime_pct": round(100.0 * tt / total_tt, 2),
                    "cumtime_ms": round(ct * 1000.0, 3),
                    "cumtime_pct": round(100.0 * ct / cum_base, 2),
                }
            )
        key_name = "tottime_ms" if sort_key == "tottime" else "cumtime_ms"
        entries.sort(key=lambda r: (r[key_name], r["tottime_ms"]), reverse=True)
        return entries[:top_n]

    return {
        "total_time_ms": round(total_tt * 1000.0, 2),
        "cum_base_ms": round(cum_base * 1000.0, 2),
        "total_calls": total_calls,
        "prim_calls": prim_calls,
        "by_tottime": _rows("tottime"),
        "by_cumtime": _rows("cumtime"),
    }


def _measure_tracemalloc(fn: Callable[[], Any], top_n: int = 8) -> dict[str, Any]:
    gc.collect()
    tracemalloc.start(1)
    try:
        blocks_before = sys.getallocatedblocks()
        fn()
        blocks_after = sys.getallocatedblocks()
        cur_b, peak_b = tracemalloc.get_traced_memory()
        snap = tracemalloc.take_snapshot()
    finally:
        tracemalloc.stop()
    stats = snap.statistics("lineno")
    live_blocks = sum(st.count for st in stats)
    live_bytes = sum(st.size for st in stats)
    top_sites = []
    for st in stats[:top_n]:
        frame = st.traceback[0]
        top_sites.append(
            {
                "site": f"{_rel_path(frame.filename)}:{frame.lineno}",
                "size_kib": round(st.size / 1024.0, 1),
                "count": st.count,
            }
        )
    return {
        "current_mib": round(cur_b / (1024 * 1024), 2),
        "peak_mib": round(peak_b / (1024 * 1024), 2),
        "live_blocks": live_blocks,
        "live_mib": round(live_bytes / (1024 * 1024), 2),
        "net_py_blocks": blocks_after - blocks_before,
        "top_sites": top_sites,
    }


def _run_timed(
    name: str,
    category: str,
    description: str,
    *,
    warmup: int,
    runs: int,
    step_fn: Callable[[int, bool], dict[str, Any]],
    tracemalloc_fn: Callable[[], Any] | None,
    profile_fn: Callable[[], Any] | None,
    do_tracemalloc: bool,
    do_profile: bool,
    profile_top: int,
    expect_identical_runs: bool = False,
    extra_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run warmup + timed runs with wall/CPU/GC telemetry, then isolated tracemalloc & cProfile."""
    for w in range(warmup):
        step_fn(w, True)

    wall_runs: list[float] = []
    cpu_runs: list[float] = []
    gc_mon = bi.GCMonitor()
    per_run_gc: list[dict[str, Any]] = []
    digests: list[str] = []
    phase_samples: list[dict[str, Any]] = []
    last_details: dict[str, Any] = {}

    with gc_mon:
        for r in range(runs):
            gc_mon.reset_window()
            w0, c0 = time.perf_counter(), time.process_time()
            info = step_fn(r, False)
            w_ms = (time.perf_counter() - w0) * 1000.0
            c_ms = (time.process_time() - c0) * 1000.0
            gc_snap = gc_mon.snapshot()
            wall_runs.append(w_ms)
            cpu_runs.append(c_ms)
            per_run_gc.append(gc_snap)
            if "digest" in info:
                digests.append(str(info["digest"]))
            if "phases_wall_ms" in info:
                phase_samples.append(info["phases_wall_ms"])
            last_details = {k: v for k, v in info.items() if k not in ("digest", "phases_wall_ms")}

    if expect_identical_runs and len(set(digests)) > 1:
        raise RuntimeError(f"Non-deterministic digests across runs in {name}: {digests}")

    total_wall = sum(wall_runs)
    gen0 = sum(g["pauses_by_gen"]["gen0"] for g in per_run_gc)
    gen1 = sum(g["pauses_by_gen"]["gen1"] for g in per_run_gc)
    gen2 = sum(g["pauses_by_gen"]["gen2"] for g in per_run_gc)
    total_gc_ms = sum(g["total_pause_ms"] for g in per_run_gc)
    max_gc_ms = max((g["max_single_pause_ms"] for g in per_run_gc), default=0.0)
    total_collected = sum(sum(g["collected_by_gen"].values()) for g in per_run_gc)

    phases_summary: dict[str, float] | None = None
    if phase_samples:
        phases_summary = {
            ph: round(statistics.median([s[ph] for s in phase_samples]), 2)
            for ph in phase_samples[0]
        }

    tm_result = _measure_tracemalloc(tracemalloc_fn) if (do_tracemalloc and tracemalloc_fn is not None) else None

    prof_result = None
    if do_profile and profile_fn is not None:
        pr = cProfile.Profile()
        pr.enable()
        profile_fn()
        pr.disable()
        prof_result = _extract_cprofile(pr, profile_top)

    return {
        "name": name,
        "category": category,
        "description": description,
        "runs": runs,
        "warmup": warmup,
        "wall_ms": {
            "median": round(statistics.median(wall_runs), 3),
            "min": round(min(wall_runs), 3),
            "max": round(max(wall_runs), 3),
            "runs": [round(x, 3) for x in wall_runs],
        },
        "cpu_ms": {
            "median": round(statistics.median(cpu_runs), 3),
            "min": round(min(cpu_runs), 3),
            "max": round(max(cpu_runs), 3),
            "runs": [round(x, 3) for x in cpu_runs],
        },
        "gc": {
            "pauses_total": gen0 + gen1 + gen2,
            "pauses_per_run": round((gen0 + gen1 + gen2) / max(1, runs), 2),
            "gen0": gen0,
            "gen1": gen1,
            "gen2": gen2,
            "total_pause_ms": round(total_gc_ms, 3),
            "pause_ms_per_run": round(total_gc_ms / max(1, runs), 3),
            "max_single_pause_ms": round(max_gc_ms, 3),
            "pct_wall": round((100.0 * total_gc_ms / total_wall) if total_wall > 0 else 0.0, 2),
            "collected_objects": total_collected,
        },
        "tracemalloc": tm_result,
        "phases_median_wall_ms": phases_summary,
        "equivalence_sha256": _sha256_json(digests),
        "details": {**(extra_meta or {}), **last_details},
        "cprofile": prof_result,
    }


# ---------------------------------------------------------------------------
# Shared fixture / registry / merged-event preparation (outside timed windows)
# ---------------------------------------------------------------------------

def _build_master_registry(tmpdir: str, verified_bindings: list[tuple[str, str, str, str, str]]) -> str:
    reg_path = os.path.join(tmpdir, "master_registry.sqlite3")
    ms = MatchStore(reg_path)
    try:
        for kind, bk, sport, native, canonical in verified_bindings:
            ms.record_verified_binding(
                kind, bk, "prematch", sport, native, canonical,
                provenance="Offline synthetic benchmark fixture", author="bench",
            )
    finally:
        ms.close()
    return reg_path


def _create_inspector_env(tmpdir: str, master_reg: str, clock: bi.Clock):
    reg_path = os.path.join(tmpdir, "match_registry.sqlite3")
    shutil.copy2(master_reg, reg_path)
    hist_dir = os.path.join(tmpdir, "history")
    arb_db = os.path.join(tmpdir, "arb_history.sqlite3")
    os.makedirs(hist_dir, exist_ok=True)

    all_infos = registry.infos()
    enabled = {all_infos[bi.BOOKMAKER_KEYS[bk]].bookmaker: all_infos[bi.BOOKMAKER_KEYS[bk]] for bk in bi.BOOKMAKERS}
    ep = Endpoint("http://127.0.0.1:0", "offline-bench")
    ep.reachable = True
    ep.listed = {(bk, "prematch") for bk in bi.BOOKMAKERS}
    hub = Hub([ep], enabled, clock=clock, history_dir=hist_dir, retain_days=30.0, retain_mb=10240.0, min_free_mb=0)
    for bk in bi.BOOKMAKERS:
        hub._owner[(bk, "prematch")] = ep
    arb_hist = ArbHistory(arb_db, retain_days=30.0, retain_mb=10240.0, min_free_mb=0, clock=clock)
    calm = Sample(32 * 1024 * 1024, 0.0, 0.0, 7)
    guard = ShadowGuard(sampler=lambda: calm, rss=lambda: 500.0, clock=clock)
    reval = ArbRevalidator(hub, clock=clock, auto_enabled=False)
    profiles = match_profiles.ProfileStore(None, clock)
    arb = ArbSearch(
        hub, clock, profiles=profiles, history=arb_hist, guard=guard,
        revalidator=reval, registry_path=reg_path,
    )
    arb.params = {"min_profit": 1.0, "stake": 100.0}
    reval.min_profit_pct = 1.0
    reval._total_stake = 100.0
    return reg_path, hub, arb_hist, reval, arb


def _prepare_arbitrage_dataset(
    fixtures_by_book: dict[str, list],
    tmpdir: str,
    seed: int,
) -> tuple[list[Event], list[Event], dict[str, int]]:
    """Build production-scale merged multi-bookmaker events with realistic surebets + near-arbs.

    Returns (mutable_events, snapshot_events, stats).
    """
    store = OddsStore(clock=lambda: bi.T0, identity_index=True)
    for bk in bi.BOOKMAKERS:
        fxs = tuple(fixtures_by_book[bk])
        batch = Batch(bk, "prematch", "arb-e1", 1, SNAPSHOT, bi.T0,
                      Health(True, "connected", ttl=120.0), fixtures=fxs)
        assert store.apply(batch).status == APPLIED

    exports = []
    all_bindings: set[tuple[str, str, str, str, str]] = set()
    for bk in bi.BOOKMAKERS:
        evs, _rep = bridge.export(store, bk, False, bi.T0)
        exports.append(evs)
        for ev in evs:
            if not ev.home.startswith("Excl"):
                all_bindings.add(("competition", bk, ev.sport, ev.competition_id or "", ev.competition_id or ""))
                all_bindings.add(("participant", bk, ev.sport, exact_name(ev.home), exact_name(ev.home)))
                all_bindings.add(("participant", bk, ev.sport, exact_name(ev.away), exact_name(ev.away)))

    reg_path = os.path.join(tmpdir, "arb_iso_reg.sqlite3")
    ms = MatchStore(reg_path)
    try:
        for k, b, sp, n, c in sorted(all_bindings):
            ms.record_verified_binding(k, b, "prematch", sp, n, c, provenance="bench", author="bench")
    finally:
        ms.close()

    with patch.object(config, "MATCH_STORE_FILE", reg_path):
        evid = evidence_snapshot(now=bi.T0)
        resolved = matcher.resolve_verified(exports, evidence=evid)

    multi = [e for e in resolved.confirmed if len(e.members) >= 2]
    rng = random.Random(seed + 777)

    # Inject deterministic realistic surebets (2-way, 3-way, duplicate-bookmaker 3-way, cross-line)
    # into detached mutable copies so every branch of arbitrage.py (including calc_stakes & alternative) runs.
    mutable_events: list[Event] = []
    injected = {"3way_dup": 0, "3way": 0, "2way_totals": 0, "2way_ah": 0, "cross_line": 0}
    total_quotes = 0
    total_markets = 0

    for idx, e in enumerate(multi):
        e2 = matcher._copy(e)
        e2.detach_markets()
        if idx % 10 == 0 and "h2h" in e2.markets:
            outs = e2.markets["h2h"]
            if len(outs) == 3 and all(len(qs) >= 3 for qs in outs.values()):
                b0 = outs["home"][0].bookmaker
                outs["home"][0] = Quote(b0, round(outs["home"][0].price * 1.13, 2),
                                        updated=bi.T0, expires=bi.T0 + 180.0, ref=outs["home"][0].ref,
                                        trace=outs["home"][0].trace, continuity=outs["home"][0].continuity)
                for j, q in enumerate(outs["draw"]):
                    if q.bookmaker == b0:
                        outs["draw"][j] = Quote(b0, round(q.price * 1.13, 2),
                                                updated=bi.T0, expires=bi.T0 + 180.0, ref=q.ref,
                                                trace=q.trace, continuity=q.continuity)
                ql = outs["away"][-1]
                outs["away"][-1] = Quote(ql.bookmaker, round(ql.price * 1.11, 2),
                                         updated=bi.T0, expires=bi.T0 + 180.0, ref=ql.ref,
                                         trace=ql.trace, continuity=ql.continuity)
                injected["3way_dup"] += 1
        elif idx % 11 == 0 and "h2h" in e2.markets:
            outs = e2.markets["h2h"]
            if len(outs) == 3 and all(len(qs) >= 2 for qs in outs.values()):
                for side_i, side in enumerate(("home", "draw", "away")):
                    q = outs[side][side_i % len(outs[side])]
                    outs[side][side_i % len(outs[side])] = Quote(
                        q.bookmaker, round(q.price * 1.10, 2), updated=bi.T0, expires=bi.T0 + 180.0,
                        ref=q.ref, trace=q.trace, continuity=q.continuity,
                    )
                injected["3way"] += 1
        elif idx % 8 == 0 and "totals_2.5" in e2.markets:
            outs = e2.markets["totals_2.5"]
            if len(outs.get("over", ())) >= 2 and len(outs.get("under", ())) >= 2:
                q0, q1 = outs["over"][0], outs["under"][-1]
                outs["over"][0] = Quote(q0.bookmaker, round(q0.price * 1.09, 2), updated=bi.T0,
                                        expires=bi.T0 + 180.0, ref=q0.ref, trace=q0.trace, continuity=q0.continuity)
                outs["under"][-1] = Quote(q1.bookmaker, round(q1.price * 1.09, 2), updated=bi.T0,
                                          expires=bi.T0 + 180.0, ref=q1.ref, trace=q1.trace, continuity=q1.continuity)
                injected["2way_totals"] += 1
        elif idx % 9 == 0 and "ah_-0.5" in e2.markets:
            outs = e2.markets["ah_-0.5"]
            if len(outs.get("home", ())) >= 2 and len(outs.get("away", ())) >= 2:
                q0, q1 = outs["home"][0], outs["away"][-1]
                outs["home"][0] = Quote(q0.bookmaker, round(q0.price * 1.09, 2), updated=bi.T0,
                                        expires=bi.T0 + 180.0, ref=q0.ref, trace=q0.trace, continuity=q0.continuity)
                outs["away"][-1] = Quote(q1.bookmaker, round(q1.price * 1.09, 2), updated=bi.T0,
                                         expires=bi.T0 + 180.0, ref=q1.ref, trace=q1.trace, continuity=q1.continuity)
                injected["2way_ah"] += 1
        elif idx % 17 == 0 and "totals_2.0" in e2.markets and "totals_2.5" in e2.markets:
            # Cross-line totals pair (over 2.0 vs under 2.5 covers every integer goal count!)
            o2 = e2.markets["totals_2.0"].get("over", ())
            u25 = e2.markets["totals_2.5"].get("under", ())
            if len(o2) >= 2 and len(u25) >= 2:
                q0, q1 = o2[0], u25[-1]
                e2.markets["totals_2.0"]["over"][0] = Quote(
                    q0.bookmaker, round(q0.price * 1.14, 2), updated=bi.T0, expires=bi.T0 + 180.0,
                    ref=q0.ref, trace=q0.trace, continuity=q0.continuity,
                )
                e2.markets["totals_2.5"]["under"][-1] = Quote(
                    q1.bookmaker, round(q1.price * 1.12, 2), updated=bi.T0, expires=bi.T0 + 180.0,
                    ref=q1.ref, trace=q1.trace, continuity=q1.continuity,
                )
                injected["cross_line"] += 1
        # Keep deterministic rng usage consistent
        _ = rng.random()
        mutable_events.append(e2)
        total_markets += len(e2.markets)
        total_quotes += sum(len(qs) for outs in e2.markets.values() for qs in outs.values())

    stats = {
        "multi_events": len(mutable_events),
        "markets": total_markets,
        "quotes": total_quotes,
        **{f"injected_{k}": v for k, v in injected.items()},
    }
    return mutable_events, resolved.confirmed, stats


# ---------------------------------------------------------------------------
# Workload runners
# ---------------------------------------------------------------------------

def bench_e2e_inspector_cold(
    fixtures_by_book: dict[str, list],
    master_reg: str,
    wl_counts: dict[str, int],
    *,
    warmup: int,
    runs: int,
    do_tracemalloc: bool,
    do_profile: bool,
    profile_top: int,
) -> dict[str, Any]:
    clean_env = _clean_env_preserving_native()
    cold_runs = max(1, min(runs, 3))

    def _execute_one(capture_phases: bool = True) -> dict[str, Any]:
        clock = bi.Clock(bi.T0)
        with tempfile.TemporaryDirectory(prefix="bench-nat-cold-") as tmpdir:
            with ExitStack() as stack:
                stack.enter_context(patch.dict(os.environ, clean_env, clear=True))
                reg_path, hub, arb_hist, reval, arb = _create_inspector_env(tmpdir, master_reg, clock)
                stack.enter_context(patch.object(config, "MATCH_STORE_FILE", reg_path))
                stack.enter_context(patch.object(config, "MIN_PROFIT", 1.0))
                stack.enter_context(patch.object(config, "MAX_PROFIT", float("inf")))
                stack.enter_context(patch.object(config, "STAKE_ROUND", 1.0))
                stack.enter_context(patch.object(config, "TOTAL_STAKE", 100.0))
                stack.enter_context(patch.object(config, "MAX_ODDS_AGE_MIN", 0.0))
                stack.enter_context(patch.object(config, "SETTLEMENT_ENFORCED", []))
                logging.getLogger("surebet.inspector.timing").setLevel(logging.WARNING)
                prof = bi.PhaseProfiler() if capture_phases else None
                if prof is not None:
                    prof.install(arb)
                try:
                    t0 = time.perf_counter()
                    for bk in bi.BOOKMAKERS:
                        ln = hub.lane(bk)
                        fxs = tuple(fixtures_by_book[bk])
                        batch = Batch(
                            bk, "prematch", "bench-e1", 1, SNAPSHOT, clock.t,
                            Health(True, "connected", ttl=bi.HEALTH_TTL_SEC),
                            fixtures=fxs,
                            coverage=Coverage({"fixtures": len(fxs)}, {}, True),
                        )
                        applied = hub._apply(ln, batch, len(fxs) * 2048)
                        if applied.status != APPLIED:
                            raise RuntimeError(f"Cold snapshot apply failed: {bk} {applied}")
                    if prof is not None:
                        prof.add("ingest", (time.perf_counter() - t0) * 1000.0, 0.0)
                    ft0 = time.perf_counter()
                    hub.flush()
                    if prof is not None:
                        prof.add("history", (time.perf_counter() - ft0) * 1000.0, 0.0)
                    arb.run_once()
                    total_w = (time.perf_counter() - t0) * 1000.0
                    exported = sum(
                        v for k, v in (arb.last_counts.get("events") or {}).items() if k.endswith("/prematch")
                    )
                    if prof is not None:
                        measured = sum(prof.wall[k] for k in bi.PhaseProfiler.PHASES if k != "other")
                        prof.wall["other"] = max(0.0, total_w - measured)
                        digest = bi._cycle_digest(arb, prof, exported)
                        return {
                            "digest": digest["sha256"],
                            "phases_wall_ms": {k: round(prof.wall[k], 2) for k in bi.PhaseProfiler.PHASES},
                            "active_opps": digest["active_opportunity_count"],
                            "verified_groups": digest["verified_match_groups"],
                            "diag_groups": digest["diagnostic_match_groups"],
                            "exported_events": exported,
                        }
                    return {"exported_events": exported}
                finally:
                    if prof is not None:
                        prof.close()
                    reval.close(wait=False)
                    arb_hist.close()
                    hub.close()

    def _step(_i: int, _is_warm: bool) -> dict[str, Any]:
        return _execute_one(capture_phases=True)

    return _run_timed(
        "e2e_inspector_cold",
        "end_to_end",
        "Full Inspector PREMATCH cold snapshot ingest + resolve/bridge + match + arb_search + apply",
        warmup=min(warmup, 1),
        runs=cold_runs,
        step_fn=_step,
        tracemalloc_fn=lambda: _execute_one(capture_phases=False),
        profile_fn=lambda: _execute_one(capture_phases=False),
        do_tracemalloc=do_tracemalloc,
        do_profile=do_profile,
        profile_top=profile_top,
        expect_identical_runs=True,
        extra_meta={"events": wl_counts["events"], "fixtures": wl_counts["fixtures"],
                    "markets": wl_counts["markets"], "quotes": wl_counts["quotes"]},
    )


def bench_e2e_inspector_warm(
    fixtures_by_book: dict[str, list],
    master_reg: str,
    wl_counts: dict[str, int],
    *,
    seed: int,
    mutation_rate: float,
    warmup: int,
    runs: int,
    do_tracemalloc: bool,
    do_profile: bool,
    profile_top: int,
) -> dict[str, Any]:
    clean_env = _clean_env_preserving_native()
    # Pre-generate deterministic delta batches OUTSIDE timed cycles so mutate_cycle never enters timing or cProfile.
    total_warm_needed = warmup + runs + (1 if do_tracemalloc else 0) + (1 if do_profile else 0)
    work_fxs = {bk: list(rows) for bk, rows in fixtures_by_book.items()}
    mut_rng = random.Random(seed + 1337)
    delta_batches: list[dict[str, Batch]] = []
    t_cur = bi.T0
    for c in range(1, total_warm_needed + 1):
        t_cur += bi.CYCLE_STEP_SEC
        changed_map, conf_map, mconf_map, _mut = bi.mutate_cycle(work_fxs, mut_rng, mutation_rate, t_cur, c)
        per_bk: dict[str, Batch] = {}
        for bk in bi.BOOKMAKERS:
            fxs = changed_map[bk]
            per_bk[bk] = Batch(
                bk, "prematch", "bench-e1", c + 1, DELTA, t_cur,
                Health(True, "connected", ttl=bi.HEALTH_TTL_SEC),
                after=c, fixtures=fxs, confirmed=conf_map[bk], market_confirmed=mconf_map[bk],
                coverage=Coverage({"fixtures": len(work_fxs[bk])}, {}, True),
            )
        delta_batches.append(per_bk)

    clock = bi.Clock(bi.T0)
    with tempfile.TemporaryDirectory(prefix="bench-nat-warm-") as tmpdir:
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, clean_env, clear=True))
            reg_path, hub, arb_hist, reval, arb = _create_inspector_env(tmpdir, master_reg, clock)
            stack.enter_context(patch.object(config, "MATCH_STORE_FILE", reg_path))
            stack.enter_context(patch.object(config, "MIN_PROFIT", 1.0))
            stack.enter_context(patch.object(config, "MAX_PROFIT", float("inf")))
            stack.enter_context(patch.object(config, "STAKE_ROUND", 1.0))
            stack.enter_context(patch.object(config, "TOTAL_STAKE", 100.0))
            stack.enter_context(patch.object(config, "MAX_ODDS_AGE_MIN", 0.0))
            stack.enter_context(patch.object(config, "SETTLEMENT_ENFORCED", []))
            logging.getLogger("surebet.inspector.timing").setLevel(logging.WARNING)
            prof = bi.PhaseProfiler()
            prof.install(arb)
            try:
                # Prime with cold cycle
                for bk in bi.BOOKMAKERS:
                    ln = hub.lane(bk)
                    fxs = tuple(fixtures_by_book[bk])
                    batch = Batch(
                        bk, "prematch", "bench-e1", 1, SNAPSHOT, clock.t,
                        Health(True, "connected", ttl=bi.HEALTH_TTL_SEC),
                        fixtures=fxs, coverage=Coverage({"fixtures": len(fxs)}, {}, True),
                    )
                    assert hub._apply(ln, batch, len(fxs) * 2048).status == APPLIED
                hub.flush()
                arb.run_once()

                cursor = [0]

                def _run_one_delta(capture_phases: bool) -> dict[str, Any]:
                    idx = cursor[0]
                    cursor[0] += 1
                    per_bk = delta_batches[idx]
                    clock.t = next(iter(per_bk.values())).at
                    if capture_phases:
                        prof.reset()
                    t0 = time.perf_counter()
                    for bk in bi.BOOKMAKERS:
                        ln = hub.lane(bk)
                        b = per_bk[bk]
                        applied = hub._apply(ln, b, len(b.fixtures) * 2048)
                        if applied.status != APPLIED:
                            raise RuntimeError(f"Warm delta apply failed: {bk} {applied}")
                    if capture_phases:
                        prof.add("ingest", (time.perf_counter() - t0) * 1000.0, 0.0)
                    ft0 = time.perf_counter()
                    hub.flush()
                    if capture_phases:
                        prof.add("history", (time.perf_counter() - ft0) * 1000.0, 0.0)
                    arb.run_once()
                    total_w = (time.perf_counter() - t0) * 1000.0
                    exported = sum(
                        v for k, v in (arb.last_counts.get("events") or {}).items() if k.endswith("/prematch")
                    )
                    if capture_phases:
                        measured = sum(prof.wall[k] for k in bi.PhaseProfiler.PHASES if k != "other")
                        prof.wall["other"] = max(0.0, total_w - measured)
                        digest = bi._cycle_digest(arb, prof, exported)
                        return {
                            "digest": digest["sha256"],
                            "phases_wall_ms": {k: round(prof.wall[k], 2) for k in bi.PhaseProfiler.PHASES},
                            "active_opps": digest["active_opportunity_count"],
                            "verified_groups": digest["verified_match_groups"],
                            "diag_groups": digest["diagnostic_match_groups"],
                            "exported_events": exported,
                        }
                    return {"exported_events": exported}

                def _step(_i: int, _is_warm: bool) -> dict[str, Any]:
                    return _run_one_delta(capture_phases=True)

                def _tm_fn():
                    prof.close()
                    return _run_one_delta(capture_phases=False)

                def _prof_fn():
                    prof.close()
                    return _run_one_delta(capture_phases=False)

                return _run_timed(
                    "e2e_inspector_warm",
                    "end_to_end",
                    f"Steady-state Inspector warm delta cycle ({mutation_rate:.1%} mutation + heartbeats + arb_search)",
                    warmup=warmup,
                    runs=runs,
                    step_fn=_step,
                    tracemalloc_fn=_tm_fn,
                    profile_fn=_prof_fn,
                    do_tracemalloc=do_tracemalloc,
                    do_profile=do_profile,
                    profile_top=profile_top,
                    extra_meta={"events": wl_counts["events"], "quotes": wl_counts["quotes"],
                                "mutation_rate": mutation_rate},
                )
            finally:
                prof.close()
                reval.close(wait=False)
                arb_hist.close()
                hub.close()


def bench_e2e_gateway_oddsstore(
    fixtures_by_book: dict[str, list],
    wl_counts: dict[str, int],
    *,
    seed: int,
    mutation_rate: float,
    warmup: int,
    runs: int,
    do_tracemalloc: bool,
    do_profile: bool,
    profile_top: int,
) -> dict[str, Any]:
    """Gateway + OddsStore warm delta ingest, identity indexing, wire vector export, and bridge export."""
    total_cycles = warmup + runs + (1 if do_tracemalloc else 0) + (1 if do_profile else 0)
    work_fxs = {bk: list(rows) for bk, rows in fixtures_by_book.items()}
    mut_rng = random.Random(seed + 2027)
    delta_batches: list[dict[str, Batch]] = []
    t_cur = bi.T0
    for c in range(1, total_cycles + 1):
        t_cur += bi.CYCLE_STEP_SEC
        changed_map, conf_map, mconf_map, _ = bi.mutate_cycle(work_fxs, mut_rng, mutation_rate, t_cur, c)
        per_bk = {}
        for bk in bi.BOOKMAKERS:
            fxs = changed_map[bk]
            per_bk[bk] = Batch(
                bk, "prematch", "gw-e1", c + 1, DELTA, t_cur,
                Health(True, "connected", ttl=bi.HEALTH_TTL_SEC),
                after=c, fixtures=fxs, confirmed=conf_map[bk], market_confirmed=mconf_map[bk],
                coverage=Coverage({"fixtures": len(work_fxs[bk])}, {}, True),
            )
        delta_batches.append(per_bk)

    # Sample deterministic identity lookup queries (500 fixtures from FortunaSK / TipsportSK)
    lookup_queries = []
    for fx in fixtures_by_book["FortunaSK"][:500]:
        refs = tuple(str(v) for v in fx.refs.values())
        names = (
            ("participant", exact_name(fx.home or "")),
            ("participant", exact_name(fx.away or "")),
        )
        lookup_queries.append((fx.sport, False, fx.start, refs, (("FortunaSK", fx.id),), names))

    clock = bi.Clock(bi.T0)
    store = OddsStore(clock=clock, identity_index=True)
    basis_by_book: dict[str, dict] = {bk: {} for bk in bi.BOOKMAKERS}
    cursors: dict[str, tuple[str, int]] = {}
    bridge._STATIC.clear()

    # Prime with initial SNAPSHOT + initial wire vector encode + initial bridge export
    for bk in bi.BOOKMAKERS:
        fxs = tuple(fixtures_by_book[bk])
        b = Batch(bk, "prematch", "gw-e1", 1, SNAPSHOT, clock.t,
                  Health(True, "connected", ttl=bi.HEALTH_TTL_SEC), fixtures=fxs)
        assert store.apply(b).status == APPLIED
        ch = store.changes(bk, "prematch", now=clock.t, market_level=True)
        for _ in vectors.encode(ch, basis_by_book[bk]):
            pass
        cursors[bk] = (ch.epoch, ch.seq)
        bridge.export(store, bk, False, clock.t)

    cycle_idx = [0]

    def _run_one() -> dict[str, Any]:
        idx = cycle_idx[0]
        cycle_idx[0] += 1
        per_bk = delta_batches[idx]
        now = next(iter(per_bk.values())).at
        clock.t = now

        wire_bytes = 0
        wire_fixtures = 0
        exported_events = 0
        exported_quotes = 0
        for bk in bi.BOOKMAKERS:
            assert store.apply(per_bk[bk]).status == APPLIED
            ep, aft = cursors[bk]
            ch = store.changes(bk, "prematch", epoch=ep, after=aft, now=now, market_level=True)
            assert ch is not None
            cursors[bk] = (ch.epoch, ch.seq)
            wire_fixtures += len(ch.fixtures)
            for chunk in vectors.encode(ch, basis_by_book[bk]):
                wire_bytes += len(chunk)
            evs, rep = bridge.export(store, bk, False, now)
            exported_events += len(evs)
            exported_quotes += rep.quotes

        cand_hits = 0
        for sp, lv, st, refs, nids, names in lookup_queries:
            cand_hits += len(store.identity_candidates(sp, lv, st, refs, now, native_ids=nids, names=names))

        sig = _sha256_json([wire_bytes, wire_fixtures, exported_events, exported_quotes, cand_hits])
        return {
            "digest": sig,
            "wire_kib": round(wire_bytes / 1024.0, 1),
            "wire_fixtures": wire_fixtures,
            "exported_events": exported_events,
            "exported_quotes": exported_quotes,
            "identity_candidate_hits": cand_hits,
        }

    return _run_timed(
        "e2e_gateway_oddsstore",
        "end_to_end",
        "Gateway/OddsStore delta apply + changes/vectors.encode + bridge.export + 500 identity_candidates",
        warmup=warmup,
        runs=runs,
        step_fn=lambda _i, _w: _run_one(),
        tracemalloc_fn=_run_one,
        profile_fn=_run_one,
        do_tracemalloc=do_tracemalloc,
        do_profile=do_profile,
        profile_top=profile_top,
        extra_meta={"fixtures": wl_counts["fixtures"], "quotes": wl_counts["quotes"], "lookups": len(lookup_queries)},
    )


def bench_iso_arb_search_full(
    mutable_events: list[Event],
    arb_stats: dict[str, int],
    *,
    warmup: int,
    runs: int,
    do_tracemalloc: bool,
    do_profile: bool,
    profile_top: int,
) -> tuple[dict[str, Any], list]:
    """Isolated pure arbitrage search (find_split over ~1,150 multi-bookmaker events, no ArbMemo)."""
    captured_main: list = []

    def _run_one() -> dict[str, Any]:
        main, near = arbitrage.find_split(
            mutable_events,
            total_stake=100.0,
            main_min=1.0,
            near_min=-0.5,
            round_to=1.0,
            now=bi.T0,
        )
        if not captured_main:
            captured_main.extend(main)
        rows = [
            (
                sb.event.id,
                sb.market,
                round(sb.profit_pct, 4),
                round(sb.total_stake, 2),
                [(l.outcome, l.bookmaker, round(l.price, 4), round(l.stake, 2)) for l in sb.legs],
            )
            for sb in main
        ]
        near_rows = [(sb.event.id, sb.market, round(sb.profit_pct, 4)) for sb in near]
        return {
            "digest": _sha256_json([rows, near_rows]),
            "main_surebets": len(main),
            "near_surebets": len(near),
        }

    res = _run_timed(
        "iso_arb_search_full",
        "isolated",
        "Pure arbitrage.find_split (2-way/3-way, _line_pairs O(K^2), _axis_covers DP, calc_stakes)",
        warmup=warmup,
        runs=runs,
        step_fn=lambda _i, _w: _run_one(),
        tracemalloc_fn=_run_one,
        profile_fn=_run_one,
        do_tracemalloc=do_tracemalloc,
        do_profile=do_profile,
        profile_top=profile_top,
        expect_identical_runs=True,
        extra_meta=arb_stats,
    )
    return res, captured_main


def bench_iso_arb_alt_and_stakes(
    main_surebets: list,
    *,
    seed: int,
    scale: float,
    warmup: int,
    runs: int,
    do_tracemalloc: bool,
    do_profile: bool,
    profile_top: int,
) -> dict[str, Any]:
    """Isolated arbitrage.alternative() discovery + arbitrage.calc_stakes() rounding grid."""
    rng = random.Random(seed + 3031)
    n_cs = max(200, int(round(2000 * scale)))
    cs_cases: list[tuple[list[float], float, float]] = []
    # Mix of 2-way, 3-way, and 4-way profitable combinations across realistic odds & rounding steps
    stakes_choices = (25.0, 100.0, 250.0, 500.0, 1000.0)
    round_choices = (0.0, 0.5, 1.0, 5.0)
    for i in range(n_cs):
        ways = (2, 2, 3, 3, 4)[i % 5]
        # Construct guaranteed-profitable odds with inverse sum in [0.88, 0.992]
        raw = [rng.uniform(0.10, 0.85) for _ in range(ways)]
        inv_target = rng.uniform(0.88, 0.992)
        s = sum(raw)
        prices = [max(1.02, round(1.0 / (r / s * inv_target), 2)) for r in raw]
        # Re-check profit after rounding prices
        if sum(1.0 / p for p in prices) >= 0.995:
            prices[0] = round(prices[0] * 1.05, 2)
        cs_cases.append((prices, stakes_choices[i % len(stakes_choices)], round_choices[i % len(round_choices)]))

    alt_repeats = 5 if len(main_surebets) <= 200 else 2

    def _run_one() -> dict[str, Any]:
        alt_rows = []
        alt_hits = 0
        for rep_i in range(alt_repeats):
            for sb in main_surebets:
                alt = arbitrage.alternative(sb, total_stake=100.0, round_to=1.0, now=bi.T0)
                if alt is not None:
                    alt_hits += 1
                    if rep_i == 0:
                        alt_rows.append((
                            alt.event.id, alt.market, round(alt.profit_pct, 4),
                            [(l.outcome, l.bookmaker, round(l.price, 4), round(l.stake, 2)) for l in alt.legs],
                        ))
        cs_acc = []
        for prices, tot, rt in cs_cases:
            p_pct, stks = arbitrage.calc_stakes(prices, tot, rt)
            cs_acc.append((round(p_pct, 6), stks))
        return {
            "digest": _sha256_json([alt_rows, cs_acc[:200], len(cs_acc), round(sum(x[0] for x in cs_acc), 4)]),
            "alt_calls": len(main_surebets) * alt_repeats,
            "alt_hits": alt_hits,
            "calc_stakes_calls": len(cs_cases),
        }

    return _run_timed(
        "iso_arb_alt_and_stakes",
        "isolated",
        "arbitrage.alternative() (2/3-way + dup-book combo search) + calc_stakes() rounding cliffs",
        warmup=warmup,
        runs=runs,
        step_fn=lambda _i, _w: _run_one(),
        tracemalloc_fn=_run_one,
        profile_fn=_run_one,
        do_tracemalloc=do_tracemalloc,
        do_profile=do_profile,
        profile_top=profile_top,
        expect_identical_runs=True,
    )


def bench_iso_allocation_solver(
    *,
    scale: float,
    warmup: int,
    runs: int,
    do_tracemalloc: bool,
    do_profile: bool,
    profile_top: int,
) -> dict[str, Any]:
    """Isolated BetTracker exact minor-unit stake allocation solver (allocation.py)."""
    def _row(prices, outcomes, books, market, sport):
        return {
            "canonical_market": market, "settlement": "verified", "klass": "confirmed",
            "event": {"sport": sport},
            "legs": [
                {"price": p, "bookmaker": b, "outcome": o, "market": market,
                 "source": "prematch", "fixture": "f1", "market_id": "m1", "selection_id": o}
                for p, o, b in zip(prices, outcomes, books)
            ],
        }

    def _acc(i, *, step=1, stake_min=100, stake_max=200000, preferred=1, min_roi_bp=100,
             partial_loss_max=200000, max_minor=200000):
        return {
            "id": f"acc{i}", "book": f"book{i}", "eligible": True, "max_minor": max_minor,
            "rules": {
                "stake_min": stake_min, "stake_max": stake_max, "step": step,
                "preferred_step": preferred, "odds_min": "1.01", "odds_max": "1000",
                "min_roi_bp": min_roi_bp, "partial_loss_max": partial_loss_max,
                "payout_verified": True, "turnover_week": 10**9,
            },
        }

    # Scale budgets cleanly when --scale < 1.0, keep full realistic budgets at --scale 1.0
    b_mult = max(0.2, min(scale, 2.0))

    def _b(v: int) -> int:
        return max(2000, int(round(v * b_mult / 100.0)) * 100)

    alloc_cases = [
        ("2way_100eur_s1", _row((2.15, 2.02), ("home", "away"), ("FortunaSK", "TipsportSK"), "ah_-0.5", "soccer"),
         [_acc(0), _acc(1)], _b(10000), 1.0, None),
        ("2way_250eur_s1", _row((2.08, 2.12), ("over", "under"), ("FortunaSK", "Stake"), "totals_2.5", "soccer"),
         [_acc(0), _acc(1)], _b(25000), 1.0, None),
        ("2way_500eur_s1", _row((2.15, 2.02), ("home", "away"), ("FortunaSK", "TipsportSK"), "ah_-0.5", "soccer"),
         [_acc(0), _acc(1)], _b(50000), 1.0, None),
        ("2way_500eur_cap_plim", _row((1.65, 2.85), ("over", "under"), ("FortunaSK", "Tipos"), "totals_1.5", "soccer"),
         [_acc(0, stake_max=_b(30000), partial_loss_max=_b(28000)), _acc(1, partial_loss_max=_b(28000))],
         _b(50000), 1.0, None),
        ("2way_500eur_hetero_step", _row((2.40, 1.85), ("yes", "no"), ("NikeSK", "Synottip"), "btts", "soccer"),
         [_acc(0, step=10, preferred=100), _acc(1, step=25, preferred=500)], _b(50000), 1.0, None),
        ("3way_100eur_s1", _row((3.45, 3.60, 2.85), ("home", "draw", "away"),
                                ("FortunaSK", "TipsportSK", "Stake"), "h2h", "soccer"),
         [_acc(0), _acc(1), _acc(2)], _b(10000), 1.0, None),
        ("3way_250eur_s1", _row((3.45, 3.60, 2.85), ("home", "draw", "away"),
                                ("FortunaSK", "TipsportSK", "Stake"), "h2h", "soccer"),
         [_acc(0), _acc(1), _acc(2)], _b(25000), 1.0, None),
        ("3way_500eur_s1", _row((3.45, 3.60, 2.85), ("home", "draw", "away"),
                                ("FortunaSK", "TipsportSK", "Stake"), "h2h", "soccer"),
         [_acc(0), _acc(1), _acc(2)], _b(50000), 1.0, None),
        ("3way_250eur_forced_plim", _row((2.95, 3.70, 3.15), ("home", "draw", "away"),
                                         ("FortunaSK", "Tipos", "Stake"), "h2h", "soccer"),
         [_acc(0, partial_loss_max=_b(17000)), _acc(1, partial_loss_max=_b(17000)), _acc(2, partial_loss_max=_b(17000))],
         _b(25000), 1.0, [2, 0, 1]),
        ("3way_200eur_asymmetric", _row((1.25, 8.50, 14.00), ("home", "draw", "away"),
                                        ("FortunaSK", "TipsportSK", "Stake"), "h2h", "soccer"),
         [_acc(0), _acc(1), _acc(2)], _b(20000), 1.0, None),
    ]
    # Direct 4-leg _solve_grid case (axis-cover style)
    fr4 = [Fraction("4.10"), Fraction("4.90"), Fraction("4.75"), Fraction("4.20")]
    grid4 = ([1, 3, 2, 5], [100, 90, 100, 100], [_b(2000), _b(2000), _b(2000), _b(2000)],
             _b(6000), 100, _b(4500), [3, 1, 0, 2])

    hist_sample = {
        "acc0": {"failure_rate": 0.12, "p95_verdict_us": 250_000, "price_changes": 2, "free_limit_minor": 80_000},
        "acc1": {"failure_rate": 0.04, "p95_verdict_us": 120_000, "price_changes": 1, "free_limit_minor": 120_000},
        "acc2": {"failure_rate": 0.08, "p95_verdict_us": 180_000, "price_changes": 0, "free_limit_minor": 95_000},
    }

    def _run_one() -> dict[str, Any]:
        sig_rows = []
        total_variants = 0
        for label, row, accs, budget, min_p, order in alloc_cases:
            res = al.allocate(row, accs, budget, 1_000_000, min_profit_pct=min_p, order=order, history=hist_sample)
            total_variants += len(res["variants"])
            sig_rows.append((
                label,
                res["search_limit"],
                res["expired"],
                [
                    (v["grids"], v["stakes_minor"], v["total_minor"], v["worst_minor"],
                     v["payouts_minor"], v["sequence"])
                    for v in res["variants"]
                ],
            ))
        best4, err4 = al._solve_grid(fr4, *grid4, time.monotonic() + 30.0)
        sig_rows.append(("4way_grid", err4, None if best4 is None else (best4[1], best4[2])))
        return {
            "digest": _sha256_json(sig_rows),
            "cases": len(alloc_cases) + 1,
            "total_variants": total_variants,
        }

    return _run_timed(
        "iso_allocation_solver",
        "isolated",
        "allocation.allocate() + _solve_grid() exact Fraction minor-unit grid search (2/3/4-way)",
        warmup=warmup,
        runs=runs,
        step_fn=lambda _i, _w: _run_one(),
        tracemalloc_fn=_run_one,
        profile_fn=_run_one,
        do_tracemalloc=do_tracemalloc,
        do_profile=do_profile,
        profile_top=profile_top,
        expect_identical_runs=True,
    )


def bench_iso_snapshot_arb_memo(
    fixtures_by_book: dict[str, list],
    master_reg: str,
    *,
    seed: int,
    mutation_rate: float,
    warmup: int,
    runs: int,
    do_tracemalloc: bool,
    do_profile: bool,
    profile_top: int,
) -> dict[str, Any]:
    """Isolated SnapshotMarkets._build + ArbMemo._signatures (_native_signatures) + incremental find_surebets."""
    total_cycles = warmup + runs + (1 if do_tracemalloc else 0) + (1 if do_profile else 0)
    work_fxs = {bk: list(rows) for bk, rows in fixtures_by_book.items()}
    mut_rng = random.Random(seed + 4049)

    with patch.object(config, "MATCH_STORE_FILE", master_reg):
        evid = evidence_snapshot(now=bi.T0)

    clock = bi.Clock(bi.T0)
    store = OddsStore(clock=clock, identity_index=True)
    bridge._STATIC.clear()
    for bk in bi.BOOKMAKERS:
        fxs = tuple(work_fxs[bk])
        assert store.apply(Batch(bk, "prematch", "am-e1", 1, SNAPSHOT, clock.t,
                                 Health(True, "connected", ttl=120.0), fixtures=fxs)).status == APPLIED

    # Pre-resolve cycle 0 (cold) and all warm mutated event lists OUTSIDE the timed window!
    from surebet.incremental_match import MatchMemo as _MM
    mm = _MM()

    def _export_and_resolve(now: float) -> list[Event]:
        exports = [bridge.export(store, bk, False, now)[0] for bk in bi.BOOKMAKERS]
        return matcher.resolve_verified(exports, evidence=evid, memo=mm).confirmed

    cold_events = _export_and_resolve(bi.T0)
    warm_event_sets: list[tuple[float, list[Event]]] = []
    t_cur = bi.T0
    for c in range(1, total_cycles + 1):
        t_cur += bi.CYCLE_STEP_SEC
        clock.t = t_cur
        changed_map, conf_map, mconf_map, _ = bi.mutate_cycle(work_fxs, mut_rng, mutation_rate, t_cur, c)
        for bk in bi.BOOKMAKERS:
            b = Batch(bk, "prematch", "am-e1", c + 1, DELTA, t_cur,
                      Health(True, "connected", ttl=120.0), after=c,
                      fixtures=changed_map[bk], confirmed=conf_map[bk], market_confirmed=mconf_map[bk])
            assert store.apply(b).status == APPLIED
        warm_event_sets.append((t_cur, _export_and_resolve(t_cur)))

    memo = ArbMemo()
    # Prime ArbMemo on cold_events
    cold_sigs = memo.signatures(cold_events, bi.T0, None)
    memo.find_surebets(cold_events, 100.0, 1.0, round_to=1.0, now=bi.T0, sigs=cold_sigs)
    memo.sweep()

    cursor = [0]

    def _run_one() -> dict[str, Any]:
        idx = cursor[0]
        cursor[0] += 1
        now, evs = warm_event_sets[idx]
        hits_before, misses_before = memo.hits, memo.misses
        sig_h_before, sig_m_before = memo.sig_hits, memo.sig_misses
        sigs = memo.signatures(evs, now, None)
        found = memo.find_surebets(evs, 100.0, 1.0, round_to=1.0, now=now, sigs=sigs)
        memo.sweep()
        rows = [(sb.event.id, sb.market, round(sb.profit_pct, 4)) for sb in found]
        return {
            "digest": _sha256_json([rows, memo.hits - hits_before, memo.misses - misses_before]),
            "events": len(evs),
            "event_hits": memo.hits - hits_before,
            "event_misses": memo.misses - misses_before,
            "sig_hits": memo.sig_hits - sig_h_before,
            "sig_misses": memo.sig_misses - sig_m_before,
            "found": len(found),
        }

    return _run_timed(
        "iso_snapshot_arb_memo",
        "isolated",
        "SnapshotMarkets._build + ArbMemo._signatures (_native_signatures) + incremental find_surebets",
        warmup=warmup,
        runs=runs,
        step_fn=lambda _i, _w: _run_one(),
        tracemalloc_fn=_run_one,
        profile_fn=_run_one,
        do_tracemalloc=do_tracemalloc,
        do_profile=do_profile,
        profile_top=profile_top,
    )


def bench_iso_oddsstore_validate_export(
    fixtures_by_book: dict[str, list],
    wl_counts: dict[str, int],
    *,
    warmup: int,
    runs: int,
    do_tracemalloc: bool,
    do_profile: bool,
    profile_top: int,
) -> dict[str, Any]:
    """Isolated cold OddsStore SNAPSHOT apply (bad_markets + identity_index) + cold bridge.export."""
    batches = [
        Batch(bk, "prematch", "iso-e1", 1, SNAPSHOT, bi.T0,
              Health(True, "connected", ttl=bi.HEALTH_TTL_SEC), fixtures=tuple(fixtures_by_book[bk]))
        for bk in bi.BOOKMAKERS
    ]

    def _run_one() -> dict[str, Any]:
        store = OddsStore(clock=lambda: bi.T0, identity_index=True)
        bridge._STATIC.clear()
        for b in batches:
            assert store.apply(b).status == APPLIED
        ev_cnt = 0
        q_cnt = 0
        m_cnt = 0
        for bk in bi.BOOKMAKERS:
            evs, rep = bridge.export(store, bk, False, bi.T0)
            ev_cnt += len(evs)
            q_cnt += rep.quotes
            m_cnt += rep.markets_exported
        return {
            "digest": _sha256_json([ev_cnt, m_cnt, q_cnt, len(store._identity or {})]),
            "exported_events": ev_cnt,
            "exported_markets": m_cnt,
            "exported_quotes": q_cnt,
            "identity_index_buckets": len(store._identity or {}),
        }

    return _run_timed(
        "iso_oddsstore_validate_export",
        "isolated",
        "Cold OddsStore.apply (bad_markets/market_problems + identity_index) + cold bridge.export",
        warmup=min(warmup, 1),
        runs=max(1, min(runs, 3)),
        step_fn=lambda _i, _w: _run_one(),
        tracemalloc_fn=_run_one,
        profile_fn=_run_one,
        do_tracemalloc=do_tracemalloc,
        do_profile=do_profile,
        profile_top=profile_top,
        expect_identical_runs=True,
        extra_meta={"fixtures": wl_counts["fixtures"], "markets": wl_counts["markets"], "quotes": wl_counts["quotes"]},
    )


# ---------------------------------------------------------------------------
# Output formatting
# ---------------------------------------------------------------------------

def _print_summary(report: dict[str, Any]) -> None:
    meta = report["meta"]
    wl = report["workload"]
    print("=" * 124)
    print(
        f"SUREBET NATIVE HOT-PATH BENCHMARK | SUREBET_NATIVE_ACCEL={meta['native_accel_env']} | "
        f"scale={meta['scale']} events={wl['events']} fixtures={wl['fixtures']} "
        f"markets={wl['markets']} quotes={wl['quotes']} seed={meta['seed']}"
    )
    print(
        f"Python={meta['python']} | Platform={meta['platform']} | "
        f"gc_threshold={tuple(meta['gc_threshold'])} | Peak RSS={meta['peak_rss_mib']:.2f} MiB"
    )
    print("=" * 124)
    hdr = (
        f"{'Workload':<30} {'Cat':<8} {'Wall med/min/max (ms)':>25} {'CPU med (ms)':>13} "
        f"{'GC cnt(g2)':>11} {'GC tot/max (ms)':>17} {'GC%':>6} {'TM peak/cur (MiB)':>18} {'TM blks':>9}"
    )
    print(hdr)
    print("-" * len(hdr))
    for w in report["workloads"]:
        wm = w["wall_ms"]
        cm = w["cpu_ms"]
        g = w["gc"]
        tm = w["tracemalloc"]
        w_str = f"{wm['median']:.1f} / {wm['min']:.1f} / {wm['max']:.1f}"
        gc_cnt = f"{g['pauses_total']}({g['gen2']})"
        gc_ms = f"{g['total_pause_ms']:.1f} / {g['max_single_pause_ms']:.1f}"
        tm_str = f"{tm['peak_mib']:.1f} / {tm['current_mib']:.1f}" if tm else "n/a"
        tm_blk = f"{tm['live_blocks']}" if tm else "n/a"
        cat = "E2E" if w["category"] == "end_to_end" else "ISO"
        print(
            f"{w['name']:<30} {cat:<8} {w_str:>25} {cm['median']:>13.1f} "
            f"{gc_cnt:>11} {gc_ms:>17} {g['pct_wall']:>5.1f}% {tm_str:>18} {tm_blk:>9}"
        )
    print("-" * len(hdr))

    # Print E2E phase breakdown & equivalence hashes
    for w in report["workloads"]:
        line = f"  [{w['name']}] sha256={w['equivalence_sha256'][:16]}..."
        if w.get("phases_median_wall_ms"):
            ph = " ".join(f"{k}={v:.1f}ms" for k, v in w["phases_median_wall_ms"].items())
            line += f" | phases: {ph}"
        if w.get("details"):
            det = ", ".join(
                f"{k}={v}" for k, v in w["details"].items()
                if k in ("active_opps", "verified_groups", "main_surebets", "near_surebets",
                         "alt_calls", "alt_hits", "calc_stakes_calls", "cases", "total_variants",
                         "event_hits", "event_misses", "wire_kib", "exported_quotes")
            )
            if det:
                line += f" | {det}"
        print(line)

    # Print cProfile tables if enabled
    profiled = [w for w in report["workloads"] if w.get("cprofile")]
    if profiled:
        print("\n" + "=" * 124)
        print("CPROFILE HOTSPOTS (separate profiled pass per workload)")
        print("=" * 124)
        for w in profiled:
            cp = w["cprofile"]
            print(
                f"\n--- {w['name']} (total={cp['total_time_ms']:.1f} ms, calls={cp['total_calls']:,}) ---"
            )
            print("  [Top by tottime]")
            print(f"  {'Function':<34} {'File:Line':<46} {'Calls':>10} {'Tot(ms)':>9} {'Tot%':>6} {'Cum(ms)':>9} {'Cum%':>6}")
            for row in cp["by_tottime"]:
                print(
                    f"  {row['function'][:33]:<34} {row['file'][:45]:<46} {row['calls']:>10,} "
                    f"{row['tottime_ms']:>9.2f} {row['tottime_pct']:>5.1f}% {row['cumtime_ms']:>9.2f} {row['cumtime_pct']:>5.1f}%"
                )
            print("  [Top by cumtime]")
            print(f"  {'Function':<34} {'File:Line':<46} {'Calls':>10} {'Tot(ms)':>9} {'Tot%':>6} {'Cum(ms)':>9} {'Cum%':>6}")
            for row in cp["by_cumtime"]:
                print(
                    f"  {row['function'][:33]:<34} {row['file'][:45]:<46} {row['calls']:>10,} "
                    f"{row['tottime_ms']:>9.2f} {row['tottime_pct']:>5.1f}% {row['cumtime_ms']:>9.2f} {row['cumtime_pct']:>5.1f}%"
                )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scale", type=float, default=1.0,
                    help="Workload scale factor (1.0 = ~1,200 events / ~400k quotes across 7 bookmakers)")
    ap.add_argument("--runs", type=int, default=5,
                    help="Timed runs per workload (default: 5; heavy cold workloads cap at min(runs, 3))")
    ap.add_argument("--warmup", type=int, default=1, help="Warmup runs per workload (default: 1)")
    ap.add_argument("--seed", type=int, default=42, help="Fixed deterministic PRNG seed (default: 42)")
    ap.add_argument("--mutation-rate", type=float, default=0.075,
                    help="Fraction of fixtures mutated per warm cycle (default: 0.075)")
    ap.add_argument("--profile", action="store_true",
                    help="Run isolated cProfile pass per workload and print top tottime & cumtime hotspots")
    ap.add_argument("--profile-top", type=int, default=12,
                    help="Number of top cProfile entries per sort order (default: 12)")
    ap.add_argument("--no-tracemalloc", action="store_true",
                    help="Skip isolated tracemalloc memory & allocation count pass")
    ap.add_argument("--only", type=str, default="",
                    help=f"Comma-separated subset of workloads from: {','.join(WORKLOAD_ORDER)}")
    ap.add_argument("--json", dest="json_path", default="",
                    help="Write structured JSON report to <path> (or '-' for stdout)")
    args = ap.parse_args(argv)

    if args.scale <= 0:
        ap.error("--scale must be > 0")
    if args.runs < 1:
        ap.error("--runs must be >= 1")
    if args.warmup < 0:
        ap.error("--warmup must be >= 0")

    selected = list(WORKLOAD_ORDER)
    if args.only.strip():
        wanted = [x.strip() for x in args.only.split(",") if x.strip()]
        bad = [x for x in wanted if x not in WORKLOAD_ORDER]
        if bad:
            ap.error(f"Unknown workload(s): {bad}. Valid: {', '.join(WORKLOAD_ORDER)}")
        selected = wanted

    assert gc.get_threshold(), "Python GC must remain enabled"
    gc_threshold_before = list(gc.get_threshold())
    native_accel_env = os.environ.get("SUREBET_NATIVE_ACCEL", "<unset>")

    n_events = max(40, int(round(BASE_EVENTS * args.scale)))
    t_gen0 = time.perf_counter()
    fixtures_by_book, verified_bindings, wl_counts = bi.generate_workload(n_events, args.seed)
    gen_ms = round((time.perf_counter() - t_gen0) * 1000.0, 1)

    do_tm = not args.no_tracemalloc
    results: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="bench-native-master-") as master_tmp:
        need_reg = any(w in selected for w in ("e2e_inspector_cold", "e2e_inspector_warm", "iso_snapshot_arb_memo"))
        master_reg = _build_master_registry(master_tmp, verified_bindings) if need_reg else ""

        need_arb = any(w in selected for w in ("iso_arb_search_full", "iso_arb_alt_and_stakes"))
        mutable_events: list[Event] = []
        arb_stats: dict[str, int] = {}
        if need_arb:
            mutable_events, _snap_evs, arb_stats = _prepare_arbitrage_dataset(
                fixtures_by_book, master_tmp, args.seed
            )

        main_surebets: list = []

        for wname in selected:
            if wname == "e2e_inspector_cold":
                results.append(bench_e2e_inspector_cold(
                    fixtures_by_book, master_reg, wl_counts,
                    warmup=args.warmup, runs=args.runs,
                    do_tracemalloc=do_tm, do_profile=args.profile, profile_top=args.profile_top,
                ))
            elif wname == "e2e_inspector_warm":
                results.append(bench_e2e_inspector_warm(
                    fixtures_by_book, master_reg, wl_counts,
                    seed=args.seed, mutation_rate=args.mutation_rate,
                    warmup=args.warmup, runs=args.runs,
                    do_tracemalloc=do_tm, do_profile=args.profile, profile_top=args.profile_top,
                ))
            elif wname == "e2e_gateway_oddsstore":
                results.append(bench_e2e_gateway_oddsstore(
                    fixtures_by_book, wl_counts,
                    seed=args.seed, mutation_rate=args.mutation_rate,
                    warmup=args.warmup, runs=args.runs,
                    do_tracemalloc=do_tm, do_profile=args.profile, profile_top=args.profile_top,
                ))
            elif wname == "iso_arb_search_full":
                res, main_surebets = bench_iso_arb_search_full(
                    mutable_events, arb_stats,
                    warmup=args.warmup, runs=args.runs,
                    do_tracemalloc=do_tm, do_profile=args.profile, profile_top=args.profile_top,
                )
                results.append(res)
            elif wname == "iso_arb_alt_and_stakes":
                if not main_surebets:
                    main_surebets, _ = arbitrage.find_split(
                        mutable_events, total_stake=100.0, main_min=1.0, near_min=-0.5, round_to=1.0, now=bi.T0
                    )
                results.append(bench_iso_arb_alt_and_stakes(
                    main_surebets, seed=args.seed, scale=args.scale,
                    warmup=args.warmup, runs=args.runs,
                    do_tracemalloc=do_tm, do_profile=args.profile, profile_top=args.profile_top,
                ))
            elif wname == "iso_allocation_solver":
                results.append(bench_iso_allocation_solver(
                    scale=args.scale, warmup=args.warmup, runs=args.runs,
                    do_tracemalloc=do_tm, do_profile=args.profile, profile_top=args.profile_top,
                ))
            elif wname == "iso_snapshot_arb_memo":
                results.append(bench_iso_snapshot_arb_memo(
                    fixtures_by_book, master_reg,
                    seed=args.seed, mutation_rate=args.mutation_rate,
                    warmup=args.warmup, runs=args.runs,
                    do_tracemalloc=do_tm, do_profile=args.profile, profile_top=args.profile_top,
                ))
            elif wname == "iso_oddsstore_validate_export":
                results.append(bench_iso_oddsstore_validate_export(
                    fixtures_by_book, wl_counts,
                    warmup=args.warmup, runs=args.runs,
                    do_tracemalloc=do_tm, do_profile=args.profile, profile_top=args.profile_top,
                ))

    assert list(gc.get_threshold()) == gc_threshold_before, "GC thresholds must remain unmodified"

    report = {
        "meta": {
            "script": "tools/benchmarks/bench_native_hotpaths.py",
            "native_accel_env": native_accel_env,
            "python": sys.version.split()[0],
            "platform": sys.platform,
            "scale": args.scale,
            "seed": args.seed,
            "runs": args.runs,
            "warmup": args.warmup,
            "mutation_rate": args.mutation_rate,
            "gc_threshold": gc_threshold_before,
            "workload_gen_ms": gen_ms,
            "peak_rss_mib": _peak_rss_mib(),
            "bookmakers": list(bi.BOOKMAKERS),
        },
        "workload": wl_counts,
        "workloads": results,
    }

    if args.json_path == "-":
        print(json.dumps(report, indent=2))
    else:
        _print_summary(report)
        if args.json_path:
            out = Path(args.json_path)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
