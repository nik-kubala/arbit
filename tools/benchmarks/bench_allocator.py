#!/usr/bin/env python3
"""Offline, deterministic allocator comparison for the PREMATCH ingestion path.

Audience: developers / agent telemetry. Not a user-facing UI.

Variants (fresh subprocess, sanitized env each):
  A  default    – platform default allocator
  B  arena2     – glibc MALLOC_ARENA_MAX=2 (Linux/glibc only)
  C  malloc+a2  – PYTHONMALLOC=malloc + MALLOC_ARENA_MAX=2 (Linux/glibc only)
  D  mimalloc   – PYTHONMALLOC=mimalloc (only if the build accepts it)

Real code path, no network/SSH:
  synthetic batches -> vectors.encode -> vectors.decode -> OddsStore.apply
  -> OddsStore.changes (real after cursor) -> vectors encode/decode round-trip.

Phases: initial snapshot, staggered refresh deltas with churn, stale
confirmation + drop_source, recovery snapshot on the original reader cursor.
Timing percentiles include only post-warmup deltas.

Correctness: streaming SHA-256 per fixture over canonical state including
simulated confirmed_at/observed_at (deterministic sim clock, not wall-clock).
Parity is checked at EVERY cycle across all runs and variants. Wall-clock
timestamps are excluded. Matching outputs across requested environments
do not establish that the active allocators differ.

RSS: current working set (from /proc/self/statm on Linux, ps on Darwin)
and peak high-water mark (rusage ru_maxrss) reported separately. Missing
RSS source yields null, never 0 or -1.

Usage:
  python3 tools/benchmarks/bench_allocator.py --cycles 30 --runs 3 --json /tmp/a.json
  python3 tools/benchmarks/bench_allocator.py --parallel-lanes 4  # multi-threaded
  python3 tools/benchmarks/bench_allocator.py --worker --variant default
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import platform
import random
import re
import resource
import subprocess
import sys
import sysconfig
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from itertools import islice
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# ---------------------------------------------------------------------------
# Variants and platform probing
# ---------------------------------------------------------------------------

VARIANTS: dict[str, dict[str, Any]] = {
    "default": {"label": "A: default", "env": {}, "glibc_only": False},
    "arena2": {"label": "B: glibc MALLOC_ARENA_MAX=2",
               "env": {"MALLOC_ARENA_MAX": "2"}, "glibc_only": True},
    "malloc_arena2": {"label": "C: PYTHONMALLOC=malloc + MALLOC_ARENA_MAX=2",
                      "env": {"PYTHONMALLOC": "malloc", "MALLOC_ARENA_MAX": "2"},
                      "glibc_only": True},
    "mimalloc": {"label": "D: PYTHONMALLOC=mimalloc",
                 "env": {"PYTHONMALLOC": "mimalloc"}, "glibc_only": False},
}

# Synthetic bookmaker identifiers – deliberately not real bookmaker names.
BOOKMAKERS = tuple(f"book-{chr(ord('a') + i)}" for i in range(5))
SPORTS = ("soccer", "tennis", "icehockey", "basketball")

T0 = 1_893_456_000.0       # Fixed deterministic sim epoch (2030-01-01 UTC)
CYCLE_STEP_SEC = 3.0
FIXTURE_MAX_AGE_SEC = 180.0
HEALTH_TTL_SEC = 120.0


def _sanitized_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Minimal env for subprocesses. No production config, no secrets."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/local/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "PYTHONPATH": str(REPO_ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PHASE_B_LIVE_EXECUTION": "0",
        "live_enabled": "0",
    }
    tmpdir = os.environ.get("TMPDIR")
    if tmpdir and len(tmpdir) < 80:
        env["TMPDIR"] = tmpdir
    if extra:
        env.update(extra)
    return env


def _detect_glibc() -> bool | None:
    """True/False if libc is known, None if unknown (fail closed)."""
    if sys.platform == "darwin":
        return False
    if sys.platform.startswith("linux"):
        try:
            libc, _ = platform.libc_ver()
            if libc == "glibc":
                return True
            if libc:
                return False
        except Exception:
            pass
        # Try ldd as fallback
        try:
            r = subprocess.run(["ldd", "--version"], capture_output=True,
                               env=_sanitized_env(), text=True, timeout=5)
            out = (r.stdout + r.stderr).lower()
            if "musl" in out:
                return False
            if r.returncode == 0 and ("glibc" in out or "gnu libc" in out):
                return True
        except Exception:
            pass
        return None  # unknown -> fail closed
    return False


def _probe_env(env: dict[str, str]) -> tuple[bool, str]:
    """Probe if a variant env is accepted by a fresh sanitized subprocess."""
    try:
        r = subprocess.run(
            [sys.executable, "-c", "import sys; sys.exit(0)"],
            env=_sanitized_env(env), capture_output=True, text=True, timeout=15,
        )
        if r.returncode != 0:
            return False, f"interpreter exited rc={r.returncode}"
        return True, "ok"
    except subprocess.TimeoutExpired:
        return False, "timeout"
    except (OSError, ValueError):
        return False, "interpreter probe failed"


def probe_variants(variants_filter: list[str] | None = None) -> list[dict[str, Any]]:
    """Classify each variant. Fail closed: unknown libc -> glibc variants N/A."""
    glibc = _detect_glibc()
    results = []
    for key, spec in VARIANTS.items():
        entry: dict[str, Any] = {"variant": key, "label": spec["label"], "glibc_detected": glibc}
        if variants_filter is not None and key not in variants_filter:
            entry.update(status="filtered_out", reason="not selected")
            results.append(entry)
            continue
        if spec["glibc_only"]:
            if glibc is None:
                entry["status"] = "not_applicable"
                entry["reason"] = "libc unknown; cannot confirm glibc (fail closed)"
                results.append(entry)
                continue
            if not glibc:
                entry["status"] = "not_applicable"
                entry["reason"] = "glibc-only setting; platform libc is not glibc"
                results.append(entry)
                continue
        ok, detail = _probe_env(spec["env"])
        entry["status"] = "applicable" if ok else "not_supported"
        entry["reason"] = detail
        results.append(entry)
    return results


def _allocator_env() -> dict[str, str | None]:
    """Observe only known settings. Never echo arbitrary inherited values."""
    env = {}
    for key, allowed in (("PYTHONMALLOC", ("malloc", "mimalloc")), ("MALLOC_ARENA_MAX", ("2",))):
        value = os.environ.get(key)
        env[key] = value if value is None or value in allowed else "other"
    return env


def _runtime(variant: str, env: dict, max_threads: int) -> dict[str, Any]:
    # A free-threaded build may have re-enabled the GIL at runtime. Neither
    # an accepted PYTHONMALLOC nor a glibc build proves the active allocator.
    free_threaded = None
    if sys.implementation.name == "cpython":
        flag = sysconfig.get_config_var("Py_GIL_DISABLED")
        if sys.version_info < (3, 13) or flag in (0, "0"):
            free_threaded = False
        elif flag in (1, "1"):
            free_threaded = True
    requested = VARIANTS[variant]["env"]
    return {
        "requested_env": requested.copy(),
        "env_matches_request": env == {k: requested.get(k) for k in ("PYTHONMALLOC", "MALLOC_ARENA_MAX")},
        "effective_allocator": None,
        "effective_arena_max": None,
        "free_threaded_build": free_threaded,
        "gil_enabled": True if free_threaded is False else None,
        "max_threads_used_per_cycle": max_threads,
    }


# ---------------------------------------------------------------------------
# Deterministic synthetic data
# ---------------------------------------------------------------------------

SYL = ("bo", "ra", "ka", "mi", "ta", "lo", "ve", "zu", "ne", "pa",
       "du", "ke", "si", "ga", "ha", "ju", "le", "mo", "na", "ti")
TEAM_SUFFIX = ("", " FC", " United", " City", " SK", " 1905")


def _make_team(rng: random.Random) -> str:
    core = "".join(rng.choice(SYL) for _ in range(rng.choice((2, 2, 3)))).title()
    return core + rng.choice(TEAM_SUFFIX)


def _gen_market(rng: random.Random, fid: str, midx: int, now: float) -> Any:
    from surebet.ingestion.contract import (
        BTTS, DOUBLE_CHANCE, DRAW_NO_BET, HANDICAP, MATCH, OPEN, REGULATION,
        TOTALS, WINNER, Market, Selection, Semantics,
    )
    mid = f"{fid}:m{midx}"
    kind = midx % 6
    if kind == 0:
        sem = Semantics(WINNER, 3, MATCH, REGULATION)
        roles, label, base = ("home", "draw", "away"), "Match Result 1X2", 2.5
    elif kind == 1:
        sem = Semantics(DOUBLE_CHANCE, 3, MATCH, REGULATION)
        roles, label, base = ("1X", "12", "X2"), "Double Chance", 1.5
    elif kind == 2:
        sem = Semantics(TOTALS, 2, MATCH, REGULATION, "goals", 2.5)
        roles, label, base = ("over", "under"), "Total Goals 2.5", 2.0
    elif kind == 3:
        sem = Semantics(HANDICAP, 2, MATCH, REGULATION, "goals", -0.5)
        roles, label, base = ("home", "away"), "Asian Handicap -0.5", 2.1
    elif kind == 4:
        sem = Semantics(BTTS, 2, MATCH, REGULATION)
        roles, label, base = ("yes", "no"), "Both Teams To Score", 1.9
    else:
        sem = Semantics(DRAW_NO_BET, 2, MATCH, REGULATION)
        roles, label, base = ("home", "away"), "Draw No Bet", 2.3

    sels = []
    for sidx, role in enumerate(roles):
        price = max(1.02, round(base * rng.uniform(0.92, 1.08), 2))
        status = OPEN
        if rng.random() < 0.01:
            status, price = "suspended", None
        sels.append(Selection(id=f"{mid}:s{sidx}", name=role,
                              price=price, status=status, role=role))
    status = OPEN if rng.random() > 0.015 else "suspended"
    return Market(id=mid, name=label, selections=tuple(sels),
                  type_id=f"t:{kind}", status=status, semantics=sem,
                  observed_at=now, transport="rest", confirmed_at=now,
                  max_age=FIXTURE_MAX_AGE_SEC)


def _gen_fixture(rng: random.Random, book: str, unique_id: str, now: float) -> Any:
    from surebet.ingestion.contract import OPEN, Fixture
    sport = rng.choice(SPORTS)
    home, away = _make_team(rng), _make_team(rng)
    while away == home:
        away = _make_team(rng)
    fid = f"{book}:{unique_id}"
    n_markets = rng.randint(8, 20)
    markets = tuple(_gen_market(rng, fid, m, now) for m in range(n_markets))
    start = T0 + 3600.0 + 900.0 * rng.randrange(4, 7 * 24 * 4)
    return Fixture(
        id=fid, name=f"{home} - {away}", sport_raw=sport,
        confirmed_at=now, max_age=FIXTURE_MAX_AGE_SEC, markets=markets,
        sport=sport, competition=f"League {rng.randrange(12)}",
        competition_id=f"comp:{sport}:{rng.randrange(12)}",
        home=home, away=away, start=start, live=False, status=OPEN,
        complete=True, declared_markets=len(markets), observed_at=now,
        url=f"https://example.invalid/{book}/{unique_id}",
        refs={"sr": f"sr:{unique_id}"} if rng.random() < 0.7 else {},
    )


def generate_inventory(n_per_book: int, seed: int) -> dict[str, list[Any]]:
    """Fixed deterministic initial inventory. IDs are unique per book."""
    result: dict[str, list[Any]] = {}
    for book in BOOKMAKERS:
        rng = random.Random(f"{seed}:book:{book}")
        result[book] = [
            _gen_fixture(rng, book, f"init:{i:06d}", T0)
            for i in range(n_per_book)
        ]
    return result


# ---------------------------------------------------------------------------
# Streaming checksum – no large intermediate copies
# ---------------------------------------------------------------------------

def _feed_fixture(h: Any, fx: Any) -> None:
    """Update hash with one fixture's canonical state.

    Includes simulated confirmed_at/observed_at (deterministic sim clock).
    Excludes wall-clock timestamps. Streams field-by-field to avoid
    building large intermediate structures.
    """
    h.update(fx.id.encode())
    h.update(fx.name.encode())
    h.update((fx.sport or "").encode())
    h.update((fx.competition_id or "").encode())
    h.update((fx.home or "").encode())
    h.update((fx.away or "").encode())
    h.update(repr(fx.start).encode())
    h.update(repr(fx.live).encode())
    h.update(fx.status.encode())
    h.update(repr(fx.complete).encode())
    # Simulated timestamps – deterministic, part of simulation state
    h.update(repr(fx.confirmed_at).encode())
    h.update(repr(fx.observed_at).encode())
    h.update(repr(fx.max_age).encode())
    for k, v in sorted(fx.refs.items()):
        h.update(k.encode())
        h.update(v.encode())
    h.update(repr(len(fx.markets)).encode())
    for m in fx.markets:
        h.update(m.id.encode())
        h.update(m.name.encode())
        h.update((m.type_id or "").encode())
        h.update(m.status.encode())
        if m.semantics is not None:
            s = m.semantics
            h.update(s.family.encode())
            h.update(repr(s.way).encode())
            h.update(s.period.encode())
            h.update(s.scope.encode())
            h.update(repr(s.unit).encode())
            h.update(repr(s.line).encode())
            h.update(repr(s.side).encode())
        else:
            h.update(b"no-sem")
        # Simulated market timestamps
        h.update(repr(m.observed_at).encode())
        h.update(repr(m.confirmed_at).encode())
        h.update(repr(len(m.selections)).encode())
        for sel in m.selections:
            h.update(sel.id.encode())
            h.update(sel.name.encode())
            h.update(repr(sel.price).encode())
            h.update(sel.status.encode())
            h.update(repr(sel.role).encode())
            h.update(repr(sel.offered).encode())


def _store_fixtures(store: Any, bookmaker: str, source: str) -> tuple | None:
    return next((view.fixtures for view in store.sources(bookmaker) if view.source == source), None)


def store_checksum(store: Any, bookmaker: str, source: str) -> str:
    """Hash the public source view in stable fixture order."""
    fixtures = _store_fixtures(store, bookmaker, source)
    h = hashlib.sha256()
    if fixtures is None:
        h.update(b"empty")
        return h.hexdigest()
    for fx in sorted(fixtures, key=lambda f: f.id):
        _feed_fixture(h, fx)
    return h.hexdigest()


def inventory_checksum(inventory: dict[str, list[Any]]) -> str:
    """Streaming SHA-256 of generated inventory."""
    h = hashlib.sha256()
    for book in sorted(inventory.keys()):
        h.update(book.encode())
        for fx in inventory[book]:
            _feed_fixture(h, fx)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# RSS measurement – working set vs high watermark, null when unavailable
# ---------------------------------------------------------------------------

def _current_rss_mib() -> float | None:
    """Current RSS in MiB. Returns None if no reliable source exists."""
    # Linux: /proc/self/statm (pages) or /proc/self/status (VmRSS kB)
    if sys.platform.startswith("linux"):
        try:
            with open("/proc/self/statm") as f:
                pages = int(f.read().split()[1])  # resident pages
            return round(pages * os.sysconf("SC_PAGE_SIZE") / (1024 * 1024), 2)
        except (OSError, ValueError, IndexError):
            pass
        try:
            with open("/proc/self/status") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        return round(int(line.split()[1]) / 1024, 2)
        except (OSError, ValueError, IndexError):
            pass
        return None
    # Darwin: ps
    if sys.platform == "darwin":
        try:
            out = subprocess.run(
                ["ps", "-o", "rss=", "-p", str(os.getpid())],
                env=_sanitized_env(), capture_output=True, text=True, timeout=5,
            ).stdout
            val = out.strip()
            return round(int(val) / 1024, 2) if val else None
        except Exception:
            return None
    return None


def _peak_rss_mib(working_mib: float | None = None) -> float | None:
    """Peak RSS high-water mark. Uses max(working, ru_maxrss) because kernel
    counters are batched and ru_maxrss can lag behind current working RSS.
    Returns None if no source is available."""
    rusage_peak: float | None = None
    try:
        r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        if r > 0:
            divisor = (1024 * 1024) if sys.platform == "darwin" else 1024
            rusage_peak = round(r / divisor, 2)
    except Exception:
        pass
    if working_mib is not None and rusage_peak is not None:
        return max(working_mib, rusage_peak)
    return working_mib if working_mib is not None else rusage_peak


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    if len(s) == 1:
        return s[0]
    k = (len(s) - 1) * p
    lo, hi = math.floor(k), math.ceil(k)
    if lo == hi:
        return s[lo]
    return s[lo] * (hi - k) + s[hi] * (k - lo)


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------

_ERROR_TYPES = (MemoryError, OSError, ValueError, TypeError, RuntimeError,
                LookupError, AssertionError, ImportError, Exception)
_FAILURES = ("health_recovery_failed", "stale_confirmation_failed", "continuity_not_reset",
             "drop_failed", "producer_continuity", "batch_rejected", "reader_continuity",
             "incomplete_export")
_DIAGNOSTIC = re.compile(
    r"(?:setup|inventory|aggregate|(?:cycle|expiry|checksum) [0-9]{1,9}): (?:"
    + "|".join(_FAILURES + tuple(t.__name__ for t in _ERROR_TYPES)) + ")"
)


def _safe_error(message: Any) -> str:
    """Only our bounded failure codes can cross the worker boundary."""
    if isinstance(message, str) and _DIAGNOSTIC.fullmatch(message):
        return message
    return "worker failure"


@dataclass
class _Lane:
    """Owned by one book. A cycle joins every task before changing the clock."""
    book: str
    store: Any
    fixtures: dict[str, Any]
    rng: random.Random
    producer: dict = field(default_factory=dict)
    consumer: dict = field(default_factory=dict)
    export: dict = field(default_factory=dict)
    reader: dict = field(default_factory=dict)
    cursor: tuple[str | None, int | None] = (None, None)
    epoch: str = "bench-e1"

    def expire(self, now: float) -> None:
        """Exercise stale confirmation *before* drop destroys the old entries."""
        from surebet.ingestion.contract import Batch, DELTA, Health
        from surebet.ingestion.store import APPLIED

        book, store = self.book, self.store
        epoch, seq = store.cursor(book, "prematch")
        # The clock jump also expired source health. Restore health alone,
        # then observe a single expired fixture via an independent delta cursor.
        health = Health(True, "connected", ttl=HEALTH_TTL_SEC)
        resume = Batch(book, "prematch", epoch, seq + 1, DELTA, now, health, after=seq)
        if store.apply(resume).status != APPLIED:
            raise RuntimeError("health_recovery_failed")
        baseline = store.changes(book, "prematch", *self.cursor)
        fid = next(iter(self.fixtures))
        confirmation = replace(resume, seq=seq + 2, after=seq + 1, confirmed=((fid, now),))
        if store.apply(confirmation).status != APPLIED:
            raise RuntimeError("stale_confirmation_failed")
        delta = store.changes(book, "prematch", baseline.epoch, baseline.seq)
        if (delta.kind != DELTA or delta.removed != (fid,)
                or len(delta.fixtures) != 1 or delta.fixtures[0].id != fid
                or delta.fixtures[0].confirmed_at != now):
            raise RuntimeError("continuity_not_reset")
        if not store.drop_source(book, "prematch") or not store.needs_snapshot(book, "prematch"):
            raise RuntimeError("drop_failed")
        self.fixtures.clear()
        self.producer.clear()
        self.consumer.clear()
        self.export.clear()
        self.reader.clear()
        self.epoch = "bench-e2"
        # Preserve the store AND the original reader cursor. Its old revision
        # must force a snapshot when this source is recreated.


def _roundtrip(batch: Any, send: dict, receive: dict) -> Any:
    """Stream fixture rows. vectors.encode itself has no HTTP null terminator."""
    from surebet.ingestion import vectors

    chunks = iter(vectors.encode(batch, send))
    return vectors.decode(json.loads(next(chunks)), map(json.loads, chunks), receive)


def _process_book_cycle(
    lane: _Lane,
    clock_t: float,
    cycle: int,
    kind: str,
    mutation_rate: float,
    seed: int,
) -> dict[str, Any]:
    """Run one source through producer, store and reader; return only scalar stats."""
    from surebet.ingestion.contract import (
        DELTA, SNAPSHOT, Batch, Coverage, Health,
    )
    from surebet.ingestion.store import APPLIED
    book, store, fixture_by_id, rng = lane.book, lane.store, lane.fixtures, lane.rng
    health = Health(True, "connected", ttl=HEALTH_TTL_SEC)
    stats: dict[str, Any] = {"book": book, "thread": threading.get_ident(),
                              "snapshot_fixtures": 0, "added": 0, "removed": 0,
                              "mutated": 0, "confirmed": 0}

    # A gap outside the planned snapshots would contaminate steady-state timing.
    needs_snapshot = store.needs_snapshot(book, "prematch")
    if needs_snapshot != (kind in ("initial", "recovery")):
        raise RuntimeError("producer_continuity")

    if needs_snapshot:
        # SNAPSHOT with full current inventory
        fxs = tuple(fixture_by_id.values())
        batch = Batch(book, "prematch", lane.epoch, cycle + 1, SNAPSHOT, clock_t,
                      health, fixtures=fxs,
                      coverage=Coverage({"fixtures": len(fxs)}, {}, True))
        stats["snapshot_fixtures"] = len(fxs)
    else:
        removed_ids: list[str] = []
        added_fxs: list[Any] = []
        added_ids: set[str] = set()

        # Churn on absolute multiples of five that fall on measured deltas.
        if cycle % 5 == 0 and kind == "measured" and len(fixture_by_id) > 10:
            n_remove = max(1, len(fixture_by_id) // 50)
            removed_ids = list(islice(fixture_by_id, n_remove))
            for fid in removed_ids:
                fixture_by_id.pop(fid, None)
            stats["removed"] = len(removed_ids)

            add_rng = random.Random(f"{seed}:churn:{book}:{cycle}")
            for i in range(n_remove):
                uid = f"churn:{book}:{cycle}:{i:04d}"
                fx = _gen_fixture(add_rng, book, uid, clock_t)
                fixture_by_id[fx.id] = fx
                added_fxs.append(fx)
                added_ids.add(fx.id)
            stats["added"] = len(added_fxs)

        # New fixtures go into the batch exactly once, with no confirmation.
        changed_fxs: list[Any] = []
        confirmed: list[tuple[str, float]] = []
        for fid, fx in fixture_by_id.items():
            if fid in added_ids:
                continue
            r = rng.random()
            if r < mutation_rate:
                new_markets = list(fx.markets)
                n_pick = min(len(new_markets), rng.randint(2, 5))
                for mi in rng.sample(range(len(new_markets)), n_pick):
                    m = new_markets[mi]
                    new_sels = tuple(
                        replace(s, price=max(1.02, round(
                            (s.price or 2.0) * rng.uniform(0.95, 1.05), 2)))
                        if s.price is not None else s
                        for s in m.selections
                    )
                    new_markets[mi] = replace(
                        m, selections=new_sels,
                        observed_at=clock_t, confirmed_at=clock_t,
                    )
                new_fx = replace(fx, markets=tuple(new_markets),
                                 confirmed_at=clock_t, observed_at=clock_t)
                fixture_by_id[fid] = new_fx
                changed_fxs.append(new_fx)
                stats["mutated"] += 1
            elif r < mutation_rate + 0.15:
                # Heartbeat: confirm only IDs that exist in store
                confirmed.append((fid, clock_t))
                stats["confirmed"] += 1

        all_fixtures = tuple(changed_fxs) + tuple(added_fxs)

        batch = Batch(
            book, "prematch", lane.epoch, cycle + 1, DELTA, clock_t,
            health, after=cycle, fixtures=all_fixtures,
            confirmed=tuple(confirmed), removed=tuple(removed_ids),
            coverage=Coverage({"fixtures": len(fixture_by_id)}, {}, True),
        )

    decoded = _roundtrip(batch, lane.producer, lane.consumer)
    applied = store.apply(decoded)
    if applied.status != APPLIED:
        raise RuntimeError("batch_rejected")

    # --- Export via real after cursor ---
    changes = store.changes(book, "prematch", *lane.cursor)
    if changes is None or changes.kind != batch.kind:
        raise RuntimeError("reader_continuity")
    exported = _roundtrip(changes, lane.export, lane.reader)
    if (exported.kind != changes.kind or exported.removed != changes.removed
            or exported.confirmed != changes.confirmed or len(exported.fixtures) != len(changes.fixtures)
            or any(a.id != b.id for a, b in zip(exported.fixtures, changes.fixtures))):
        raise RuntimeError("incomplete_export")
    lane.cursor = (exported.epoch, exported.seq)

    # --- Assert actual store inventory matches expected (ID sets, not just sizes) ---
    actual_ids = {f.id for f in _store_fixtures(store, book, "prematch")}
    expected_ids = fixture_by_id.keys()
    stats["store_count"] = len(actual_ids)
    stats["inventory_match"] = actual_ids == expected_ids
    return stats


def _cycle_kind(cycle: int, warmup_cycles: int, expiry_cycle: int) -> str:
    if cycle == 0:
        return "initial"
    if cycle == expiry_cycle:
        return "recovery"
    return "warmup" if cycle < warmup_cycles else "measured"


def run_worker(variant: str, n_per_book: int, cycles: int, warmup_cycles: int,
               seed: int, mutation_rate: float, parallel_lanes: int,
               expiry_cycle: int) -> dict[str, Any]:
    """Execute benchmark workload. Runs inside fresh subprocess."""
    config = dict(n_per_book=n_per_book, cycles=cycles, warmup_cycles=warmup_cycles,
                  seed=seed, mutation_rate=mutation_rate, parallel_lanes=parallel_lanes,
                  expiry_cycle=expiry_cycle)
    error = _validate_args(argparse.Namespace(**config, runs=1, variants=[variant]))
    if error:
        return {"error": error}
    result: dict[str, Any] = {
        "variant": variant, "pid": os.getpid(),
        "python": platform.python_version(), "platform": sys.platform,
        "env": _allocator_env(),
        "config": config,
        "cycles_data": [], "checksums": {}, "error": None,
    }

    stage = "setup"
    try:
        from surebet.ingestion.store import OddsStore

        stage = "inventory"
        inventory = generate_inventory(n_per_book, seed)
        result["checksums"]["inventory"] = inventory_checksum(inventory)
        result["inventory_counts"] = {
            "fixtures": sum(len(v) for v in inventory.values()),
            "markets": sum(len(f.markets) for v in inventory.values() for f in v),
            "quotes": sum(len(m.selections) for v in inventory.values()
                          for f in v for m in f.markets),
        }

        clock_t = T0
        lanes = [
            _Lane(book, OddsStore(clock=lambda: clock_t), {fx.id: fx for fx in fixtures},
                  random.Random(f"{seed}:mut:{book}"))
            for book, fixtures in inventory.items()
        ]
        del inventory

        total_cycles = warmup_cycles + cycles
        rss_working_series: list[float | None] = []
        rss_peak_series: list[float | None] = []
        rss_after_drop: float | None = None
        expiry_wall_ms = expiry_cpu_ms = None

        # Reuse one ThreadPoolExecutor for the whole run (no per-cycle startup)
        pool: ThreadPoolExecutor | None = None
        if parallel_lanes > 1:
            pool = ThreadPoolExecutor(max_workers=parallel_lanes)

        try:
            for c in range(total_cycles):
                kind = _cycle_kind(c, warmup_cycles, expiry_cycle)
                if c > 0:
                    clock_t += CYCLE_STEP_SEC

                # --- Real expiry: advance sim clock past max_age, drop source ---
                if kind == "recovery":
                    stage = f"expiry {c}"
                    clock_t += FIXTURE_MAX_AGE_SEC + 10.0
                    expiry_w0, expiry_c0 = time.perf_counter(), time.process_time()
                    for lane in lanes:
                        lane.expire(clock_t)
                    expiry_wall_ms = round((time.perf_counter() - expiry_w0) * 1000, 3)
                    expiry_cpu_ms = round((time.process_time() - expiry_c0) * 1000, 3)
                    rss_after_drop = _current_rss_mib()

                stage = f"cycle {c}"
                cycle_w0 = time.perf_counter()
                cycle_c0 = time.process_time()
                if kind == "recovery":
                    for lane in lanes:
                        rng = random.Random(f"{seed}:book:{lane.book}:exp")
                        for i in range(n_per_book):
                            fx = _gen_fixture(rng, lane.book, f"exp:{i:06d}", clock_t)
                            lane.fixtures[fx.id] = fx
                        del fx

                args = (clock_t, c, kind, mutation_rate, seed)
                if pool is None:
                    cycle_stats = [_process_book_cycle(lane, *args) for lane in lanes]
                else:
                    futures = [pool.submit(_process_book_cycle, lane, *args) for lane in lanes]
                    cycle_stats = [f.result() for f in futures]

                cycle_wall_ms = (time.perf_counter() - cycle_w0) * 1000.0
                cycle_cpu_ms = (time.process_time() - cycle_c0) * 1000.0

                rss_working = _current_rss_mib()
                rss_peak = _peak_rss_mib(rss_working)
                rss_working_series.append(rss_working)
                rss_peak_series.append(rss_peak)

                # Per-cycle checksum across all stores
                stage = f"checksum {c}"
                cycle_checksums = {
                    lane.book: store_checksum(lane.store, lane.book, "prematch") for lane in lanes
                }
                h = hashlib.sha256()
                for b in sorted(cycle_checksums.keys()):
                    h.update(b.encode())
                    h.update(cycle_checksums[b].encode())
                combined = h.hexdigest()

                all_match = all(s.get("inventory_match", False) for s in cycle_stats)

                entry: dict[str, Any] = {
                    "cycle": c,
                    "kind": kind,
                    "threads_used": len({s["thread"] for s in cycle_stats}),
                    "work": {key: sum(s[key] for s in cycle_stats)
                             for key in ("snapshot_fixtures", "added", "removed", "mutated", "confirmed")},
                    "wall_ms": round(cycle_wall_ms, 3),
                    "cpu_ms": round(cycle_cpu_ms, 3),
                    "rss_working_mib": rss_working,
                    "rss_peak_mib": rss_peak,
                    "checksum": combined,
                    "inventory_match": all_match,
                    "store_counts": {s["book"]: s.get("store_count", -1)
                                     for s in cycle_stats},
                }
                if kind == "recovery":
                    entry["rss_after_drop_mib"] = rss_after_drop
                    entry["expiry_wall_ms"] = expiry_wall_ms
                    entry["expiry_cpu_ms"] = expiry_cpu_ms
                result["cycles_data"].append(entry)
        finally:
            if pool is not None:
                pool.shutdown(wait=True)

        stage = "aggregate"
        result["checksums"]["final_stores"] = cycle_checksums
        result["checksums"]["final_combined"] = combined
        rows = result["cycles_data"]
        result["runtime"] = _runtime(variant, result["env"], max(d["threads_used"] for d in rows))
        measured = [d for d in rows if d["kind"] == "measured"]
        recovery = rows[expiry_cycle] if expiry_cycle else {}
        walls = [d["wall_ms"] for d in measured]
        cpus = [d["cpu_ms"] for d in measured]
        working = [d["rss_working_mib"] for d in measured if d["rss_working_mib"] is not None]
        result["aggregate"] = {
            **{f"wall_p{p}_ms": round(_percentile(walls, p / 100), 3) if walls else None
               for p in (50, 95, 99)},
            "wall_mean_ms": round(sum(walls) / len(walls), 3) if walls else None,
            "cpu_mean_ms": round(sum(cpus) / len(cpus), 3) if cpus else None,
            "cpu_total_ms": round(sum(cpus), 3),
            "expiry_wall_ms": expiry_wall_ms,
            "expiry_cpu_ms": expiry_cpu_ms,
            "recovery_wall_ms": recovery.get("wall_ms"),
            "recovery_cpu_ms": recovery.get("cpu_ms"),
            "rss_before_drop_mib": rss_working_series[expiry_cycle - 1] if expiry_cycle else None,
            "rss_after_drop_mib": rss_after_drop,
            "rss_recovery_mib": recovery.get("rss_working_mib"),
            "rss_working_final_mib": rss_working_series[-1],
            "rss_working_mean_mib": round(sum(working) / len(working), 2) if working else None,
            "rss_peak_mib": max((v for v in rss_peak_series if v is not None), default=None),
            "measured_cycles": len(measured),
            "all_inventory_match": all(d["inventory_match"] for d in rows),
        }
        result["rss_working_series"] = rss_working_series
        result["rss_peak_series"] = rss_peak_series
        result["rss_after_drop_mib"] = rss_after_drop

    except Exception as exc:
        category = next(t.__name__ for t in _ERROR_TYPES if isinstance(exc, t))
        if type(exc) is RuntimeError and exc.args and type(exc.args[0]) is str and exc.args[0] in _FAILURES:
            category = exc.args[0]
        return {"variant": variant, "error": _safe_error(f"{stage}: {category}")}

    return result


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------

def _valid_metric(value: Any) -> bool:
    # Bound before any conversion to float (JSON can carry enormous integers).
    return type(value) in (int, float) and 0 <= value <= 1e15


_STEADY_METRICS = ("wall_p50_ms", "wall_p95_ms", "wall_p99_ms", "wall_mean_ms",
                   "cpu_mean_ms", "cpu_total_ms")
_RECOVERY_METRICS = ("expiry_wall_ms", "expiry_cpu_ms", "recovery_wall_ms", "recovery_cpu_ms")
_RSS_METRICS = ("rss_before_drop_mib", "rss_after_drop_mib", "rss_recovery_mib",
                "rss_working_final_mib", "rss_working_mean_mib", "rss_peak_mib")


def _valid_metrics(record: dict) -> bool:
    for key, value in record.items():
        if not isinstance(key, str) or not key.endswith(("_ms", "_mib")):
            continue
        if value is None and (key.endswith("_mib") or key in _RECOVERY_METRICS):
            continue
        if not _valid_metric(value):
            return False
    return True


def _validate_worker_result(r: Any, expected_cycles: int,
                            expected_total_cycles: int | None = None,
                            expected_variant: str | None = None,
                            expected_config: dict | None = None) -> str | None:
    """Validate worker JSON result. Returns error description or None.

    Never raises – malformed input yields a clean error string.
    """
    if not isinstance(r, dict):
        return f"result is not a dict: {type(r).__name__}"
    if r.get("error") is not None:
        return f"worker error: {_safe_error(r['error'])}"

    # Variant check
    if expected_variant is not None and r.get("variant") != expected_variant:
        return "variant mismatch"
    if expected_config is not None and r.get("config") != expected_config:
        return "worker config mismatch"

    # Checksums
    checksums = r.get("checksums")
    if not isinstance(checksums, dict):
        return "missing or invalid checksums"
    final = checksums.get("final_combined")
    if not isinstance(final, str) or not final:
        return "missing or empty final_combined checksum"

    # Cycles data
    cycles_data = r.get("cycles_data")
    if not isinstance(cycles_data, list):
        return "missing or invalid cycles_data"
    if len(cycles_data) == 0:
        return "zero cycles recorded"

    # Validate each cycle entry
    last_checksum: str | None = None
    measured_count = 0
    for i, d in enumerate(cycles_data):
        if not isinstance(d, dict):
            return f"cycle entry {i} is not a dict: {type(d).__name__}"
        ci = d.get("cycle")
        if type(ci) is not int:
            return f"cycle entry {i} has non-int cycle index"
        if 0 <= ci < i:
            return f"duplicate cycle index at entry {i}"
        if ci != i:
            return f"non-sequential cycle indexes at entry {i}"
        cs = d.get("checksum")
        if not isinstance(cs, str) or not cs:
            return f"empty or missing checksum at cycle {ci}"
        last_checksum = cs
        if d.get("kind") == "measured":
            measured_count += 1
        elif d.get("kind") not in ("warmup", "initial", "recovery"):
            return f"invalid kind at cycle {ci}"
        if d.get("inventory_match") is not True:
            return f"inventory mismatch at cycle {ci}"
        if not _valid_metrics(d):
            return f"invalid metric at cycle {ci}"
        if expected_config is not None or "threads_used" in d:
            threads = d.get("threads_used")
            limit = len(BOOKMAKERS)
            if expected_config is not None:
                limit = min(limit, expected_config["parallel_lanes"])
            if type(threads) is not int or not 1 <= threads <= limit:
                return f"invalid thread count at cycle {ci}"
        if expected_config is not None:
            if d["kind"] != _cycle_kind(i, expected_config["warmup_cycles"], expected_config["expiry_cycle"]):
                return f"phase mismatch at cycle {ci}"
            if not re.fullmatch("[a-f0-9]{64}", cs):
                return f"invalid checksum at cycle {ci}"
            if "wall_ms" not in d or "cpu_ms" not in d:
                return f"missing timing at cycle {ci}"

    if measured_count == 0:
        return "zero measured cycles"
    if measured_count != expected_cycles:
        return (f"measured cycle count mismatch: expected {expected_cycles}, "
                f"got {measured_count}")
    if expected_total_cycles is not None:
        if len(cycles_data) != expected_total_cycles:
            return (f"total cycle count mismatch: expected {expected_total_cycles}, "
                    f"got {len(cycles_data)}")

    aggregate = r.get("aggregate")
    if not isinstance(aggregate, dict) or "wall_p95_ms" not in aggregate or not _valid_metrics(aggregate):
        return "missing or invalid aggregate"
    if expected_config is not None or "measured_cycles" in aggregate:
        if type(aggregate.get("measured_cycles")) is not int or aggregate["measured_cycles"] != measured_count:
            return "aggregate count mismatch"
    if expected_config is not None or "all_inventory_match" in aggregate:
        if aggregate.get("all_inventory_match") is not True:
            return "aggregate inventory mismatch"
    if expected_config is not None:
        if not all(k in aggregate for k in _STEADY_METRICS + _RSS_METRICS + _RECOVERY_METRICS):
            return "incomplete aggregate"
        if any((aggregate[k] is not None) != bool(expected_config["expiry_cycle"]) for k in _RECOVERY_METRICS):
            return "recovery metric mismatch"
        env = r.get("env")
        runtime = r.get("runtime")
        if (not isinstance(env, dict) or not isinstance(runtime, dict)
                or runtime.get("env_matches_request") is not True):
            return "missing or mismatched worker environment"
        max_threads = max(d["threads_used"] for d in cycles_data)
        variant = r.get("variant")
        if not isinstance(variant, str) or variant not in VARIANTS:
            return "invalid worker variant"
        if runtime != _runtime(variant, env, max_threads):
            return "worker runtime mismatch"

    # Final checksum must match last cycle checksum
    if last_checksum is not None and final != last_checksum:
        return "final_combined does not match last cycle checksum"

    return None


def run_orchestrator(n_per_book: int, cycles: int, warmup_cycles: int,
                     runs: int, seed: int, mutation_rate: float,
                     parallel_lanes: int, expiry_cycle: int,
                     json_out: str | Path | None,
                     variants_filter: list[str] | None) -> int:
    config = dict(n_per_book=n_per_book, cycles=cycles, warmup_cycles=warmup_cycles,
                  seed=seed, mutation_rate=mutation_rate, parallel_lanes=parallel_lanes,
                  expiry_cycle=expiry_cycle)
    error = _validate_args(argparse.Namespace(**config, runs=runs, variants=variants_filter))
    if json_out is not None and (not isinstance(json_out, (str, Path)) or not json_out or "\0" in str(json_out)):
        error = "--json requires a valid path or -"
    if error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    probes = probe_variants(variants_filter)

    print(f"Platform: {sys.platform} {platform.machine()}", file=sys.stderr)
    print(f"Python: {platform.python_version()}", file=sys.stderr)
    glibc = probes[0]["glibc_detected"]
    print(f"glibc: {glibc}", file=sys.stderr)
    for p in probes:
        print(f"  {p['variant']:20s} {p['status']:20s} {p.get('reason', '')}",
              file=sys.stderr)

    runnable = [p for p in probes if p["status"] == "applicable"]
    steady_cycles = _steady_count(cycles, warmup_cycles, expiry_cycle)

    all_results: list[dict[str, Any]] = []
    for probe in runnable:
        variant = probe["variant"]
        variant_env = VARIANTS[variant]["env"]
        for run_idx in range(runs):
            print(f"Running {variant} (run {run_idx + 1}/{runs})...",
                  file=sys.stderr)
            cmd = [
                sys.executable, "-B", str(Path(__file__).resolve()),
                "--worker", "--variant", variant,
                "--n-per-book", str(n_per_book),
                "--cycles", str(cycles),
                "--warmup-cycles", str(warmup_cycles),
                "--seed", str(seed),
                "--mutation-rate", str(mutation_rate),
                "--parallel-lanes", str(parallel_lanes),
                "--expiry-cycle", str(expiry_cycle),
            ]
            try:
                r = subprocess.run(
                    cmd, env=_sanitized_env(variant_env),
                    capture_output=True, text=True, errors="replace", timeout=600,
                )
                try:
                    worker_json = json.loads(r.stdout)
                except (TypeError, ValueError, RecursionError):
                    worker_json = None
                if r.returncode != 0:
                    message = worker_json.get("error") if isinstance(worker_json, dict) else None
                    diagnostic = f"rc={r.returncode}: {_safe_error(message)}"
                    all_results.append({
                        "variant": variant, "run": run_idx,
                        "error": diagnostic,
                    })
                    print(f"  ERROR: {diagnostic}", file=sys.stderr)
                    continue
                if worker_json is None:
                    all_results.append({
                        "variant": variant, "run": run_idx,
                        "error": "no JSON output",
                    })
                    continue
                err = _validate_worker_result(
                    worker_json, steady_cycles,
                    expected_total_cycles=warmup_cycles + cycles,
                    expected_variant=variant, expected_config=config,
                )
                if err:
                    print(f"  INVALID: {err}", file=sys.stderr)
                    all_results.append({
                        "variant": variant, "run": run_idx, "error": err,
                    })
                    continue
                worker_json["run"] = run_idx
                all_results.append(worker_json)
                agg = worker_json.get("aggregate", {})
                print(f"  p95={agg.get('wall_p95_ms')}ms "
                      f"rss_work={agg.get('rss_working_final_mib')}MiB "
                      f"rss_peak={agg.get('rss_peak_mib')}MiB",
                      file=sys.stderr)
            except subprocess.TimeoutExpired:
                all_results.append({
                    "variant": variant, "run": run_idx, "error": "timeout",
                })
            except OSError:
                all_results.append({
                    "variant": variant, "run": run_idx, "error": "worker launch failed",
                })

    # --- Correctness gate ---
    gate_errors: list[str] = []
    if not runnable:
        gate_errors.append("No applicable variants")

    # 1. Any worker failure invalidates the run
    for r in all_results:
        if r.get("error"):
            gate_errors.append(f"{r['variant']} run {r.get('run')}: {r['error']}")

    # 2. Missing runs: each applicable variant must have exactly `runs` successes
    for probe in runnable:
        v = probe["variant"]
        ok_runs = [r for r in all_results
                   if r.get("variant") == v and not r.get("error")]
        if not ok_runs:
            gate_errors.append(f"{v}: zero successful runs")
        elif len(ok_runs) < runs:
            gate_errors.append(
                f"{v}: missing runs – expected {runs}, got {len(ok_runs)}")

    # 3. Parity at EVERY cycle across all successful runs
    # Collect per-cycle checksums from all successful results
    cycle_checksum_map: dict[int, dict[str, str]] = {}
    for r in all_results:
        if r.get("error"):
            continue
        v = r["variant"]
        for d in r.get("cycles_data", []):
            c = d["cycle"]
            cs = d["checksum"]
            cycle_checksum_map.setdefault(c, {})
            key = f"{v}:run{r.get('run')}"
            if key in cycle_checksum_map[c]:
                if cycle_checksum_map[c][key] != cs:
                    gate_errors.append(
                        f"cycle {c}: checksum mismatch within {key}")
            cycle_checksum_map[c][key] = cs

    # Check cross-run/cross-variant parity at each cycle
    for c, checksums in sorted(cycle_checksum_map.items()):
        unique = set(checksums.values())
        if len(unique) > 1:
            gate_errors.append(
                f"cycle {c}: {len(unique)} distinct checksums across runs/variants")

    successful_variants = {r["variant"] for r in all_results if not r.get("error")}
    parity_ok = not gate_errors
    cross_variant = parity_ok and len(successful_variants) > 1

    summary: dict[str, Any] = {
        "benchmark": "allocator_comparison",
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "platform": sys.platform, "machine": platform.machine(),
        "python": platform.python_version(), "glibc_detected": glibc,
        "config": {**config, "runs": runs, "variants_filter": variants_filter},
        "probes": probes, "results": all_results,
        "parity": {
            "all_identical": parity_ok,
            "cross_variant": cross_variant,
            "cross_allocator": False,  # no public attestation of distinct active allocators
            "successful_variants": sorted(successful_variants),
            "gate_errors": gate_errors,
            "cycle_checksum_count": len(cycle_checksum_map),
        },
    }

    # Comparison table
    comparison = []
    for probe in probes:
        v = probe["variant"]
        vr = [r for r in all_results
              if r.get("variant") == v and not r.get("error")]
        entry: dict[str, Any] = {
            "variant": v, "label": probe["label"],
            "status": probe["status"], "reason": probe.get("reason", ""),
            "runs_ok": len(vr),
        }
        if vr:
            for key in _STEADY_METRICS + _RECOVERY_METRICS + _RSS_METRICS:
                values = [r["aggregate"][key] for r in vr if r["aggregate"][key] is not None]
                digits = 2 if key.endswith("_mib") else 3
                entry[key + "_mean"] = round(sum(values) / len(values), digits) if values else None
            entry["rss_working_mib_mean"] = entry["rss_working_final_mib_mean"]
            entry["threads_used"] = sorted({r["runtime"]["max_threads_used_per_cycle"] for r in vr})
        comparison.append(entry)
    summary["comparison"] = comparison

    output_json = json.dumps(summary, indent=2, ensure_ascii=False)
    if json_out and json_out != "-":
        try:
            Path(json_out).write_text(output_json + "\n", encoding="utf-8")
        except (OSError, ValueError):
            print("ERROR: cannot write JSON report", file=sys.stderr)
            return 1
        out = sys.stdout
    else:
        print(output_json)
        out = sys.stderr

    # Human-readable summary
    print(f"\n{n_per_book}/book, {steady_cycles} steady deltas, {warmup_cycles} warmup slots, "
          f"expiry={expiry_cycle}, {runs} runs, seed={seed}, requested lanes={parallel_lanes}", file=out)
    print("Means across runs; time in ms, RSS in MiB. Active allocator unverified.", file=out)
    columns = {"p95": "wall_p95_ms", "p99": "wall_p99_ms", "CPU": "cpu_mean_ms",
               "Recovery": "recovery_wall_ms", "RSS end": "rss_working_final_mib",
               "RSS peak": "rss_peak_mib", "RSS drop": "rss_after_drop_mib"}
    print(f"{'Variant':<16} {'Status':<16}" + "".join(f"{k:>10}" for k in columns) + "  Runs", file=out)
    for c in comparison:
        metrics = (c.get(k + "_mean") for k in columns.values())
        values = "".join(f"{v:10.2f}" if v is not None else f"{'-':>10}" for v in metrics)
        print(f"{c['variant']:<16} {c['status']:<16}{values} {c['runs_ok']:>5}", file=out)
    if parity_ok:
        scope = "cross-variant" if cross_variant else "repeatability" if runs > 1 else "single run, integrity only"
        print(f"PARITY: OK ({scope}) – {len(cycle_checksum_map)} cycles verified", file=out)
    else:
        print(f"PARITY: FAIL – {len(gate_errors)} error(s)", file=out)
        for e in gate_errors[:10]:
            print(f"  {e}", file=out)

    return 0 if parity_ok else 2 if runnable else 1


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _steady_count(cycles: int, warmup: int, expiry: int) -> int:
    return cycles - int(warmup == 0) - int(expiry > 0 and expiry >= warmup)


def _validate_args(args: argparse.Namespace) -> str | None:
    """Shared gate for CLI and direct Python calls, before any work."""
    for key in ("n_per_book", "cycles", "warmup_cycles", "runs", "parallel_lanes", "expiry_cycle"):
        minimum = 0 if key in ("warmup_cycles", "expiry_cycle") else 1
        value = getattr(args, key)
        if type(value) is not int or value < minimum:
            return f"--{key.replace('_', '-')} must be an integer >= {minimum}"
    if type(getattr(args, "seed", 42)) is not int:
        return "--seed must be an integer"
    variants = getattr(args, "variants", None)
    if variants is not None and (
        not isinstance(variants, list) or not variants
        or any(not isinstance(v, str) or v not in VARIANTS for v in variants)
        or len(variants) != len(set(variants))
    ):
        return "--variants requires unique, known variants"
    if args.expiry_cycle > 0 and args.expiry_cycle >= args.warmup_cycles + args.cycles:
        return (f"--expiry-cycle ({args.expiry_cycle}) must be within "
                f"total cycles ({args.warmup_cycles + args.cycles})")
    if _steady_count(args.cycles, args.warmup_cycles, args.expiry_cycle) < 1:
        return "--cycles must leave at least one post-warmup delta"
    mr = args.mutation_rate
    if type(mr) not in (int, float) or not 0 <= mr <= 1:
        return "--mutation-rate must be finite and in [0, 1]"
    return None


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Offline allocator comparison for PREMATCH ingestion",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument("--worker", action="store_true", help="Worker mode (internal)")
    ap.add_argument("--variant", choices=list(VARIANTS), help="Worker label only")
    ap.add_argument("--n-per-book", type=int, default=200, help="Fixtures per synthetic source")
    ap.add_argument("--cycles", type=int, default=30, help="Post-warmup slots, including any snapshots")
    ap.add_argument("--warmup-cycles", type=int, default=5, help="Initial slots excluded from steady timings")
    ap.add_argument("--runs", type=int, default=3, help="Fresh processes per variant")
    ap.add_argument("--seed", type=int, default=42, help="Deterministic inventory and mutation seed")
    ap.add_argument("--mutation-rate", type=float, default=0.10, help="Probability per surviving fixture")
    ap.add_argument("--parallel-lanes", type=int, default=1,
                    help="ThreadPoolExecutor lanes for independent stores")
    ap.add_argument("--expiry-cycle", type=int,
                    help="Absolute index including warmup; 0=never, automatic: 20 if it fits")
    ap.add_argument("--json", dest="json_out", help="Report path, otherwise JSON on stdout")
    ap.add_argument("--variants", nargs="+", choices=list(VARIANTS), help="Select variants to probe and run")
    args = ap.parse_args()

    if (args.variant and not args.worker) or (args.worker and args.variants):
        ap.error("use --variants for the comparison and --variant only with --worker")
    if args.expiry_cycle is None:
        fits = args.cycles + args.warmup_cycles > 20 and _steady_count(args.cycles, args.warmup_cycles, 20) > 0
        args.expiry_cycle = 20 if fits else 0
    err = _validate_args(args)
    if err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 1

    if args.worker:
        result = run_worker(
            args.variant or "default", args.n_per_book, args.cycles,
            args.warmup_cycles, args.seed, args.mutation_rate,
            args.parallel_lanes, args.expiry_cycle,
        )
        print(json.dumps(result, ensure_ascii=False, default=str))
        return 0 if result.get("error") is None else 1

    return run_orchestrator(
        args.n_per_book, args.cycles, args.warmup_cycles,
        args.runs, args.seed, args.mutation_rate,
        args.parallel_lanes, args.expiry_cycle,
        args.json_out, args.variants,
    )


if __name__ == "__main__":
    sys.exit(main())
