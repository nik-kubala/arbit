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

Phases: warmup snapshot, staggered refresh deltas, churn (drop old, add new
with unique IDs, additions included in Batch.fixtures), expiry (sim clock
advances past max_age -> drop_source -> fresh snapshot with reset bases).

Correctness: streaming SHA-256 per fixture over canonical state including
simulated confirmed_at/observed_at (deterministic sim clock, not wall-clock).
Parity is checked at EVERY cycle across all runs and variants. Wall-clock
timestamps are excluded. Single-variant runs do not claim cross-allocator
parity.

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
import resource
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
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
            if "glibc" in libc:
                return True
            if libc:
                return False
        except Exception:
            pass
        # Try ldd as fallback
        try:
            r = subprocess.run(["ldd", "--version"], capture_output=True,
                               text=True, timeout=5)
            out = (r.stdout + r.stderr).lower()
            if "glibc" in out or "gnu libc" in out:
                return True
            if "musl" in out:
                return False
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
            lines = (r.stderr or r.stdout or "").strip().splitlines()
            return False, lines[-1] if lines else f"rc={r.returncode}"
        return True, "ok"
    except subprocess.TimeoutExpired:
        return False, "timeout"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def probe_variants() -> list[dict[str, Any]]:
    """Classify each variant. Fail closed: unknown libc -> glibc variants N/A."""
    glibc = _detect_glibc()
    results = []
    for key, spec in VARIANTS.items():
        entry: dict[str, Any] = {"variant": key, "label": spec["label"]}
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


def store_checksum(store: Any, bookmaker: str, source: str) -> str:
    """Streaming SHA-256 of store state. O(1) extra memory per fixture."""
    src = store._sources.get((bookmaker, source))
    h = hashlib.sha256()
    if src is None:
        h.update(b"empty")
        return h.hexdigest()
    for fid in sorted(src.entries.keys()):
        _feed_fixture(h, src.entries[fid].fixture)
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
                capture_output=True, text=True, timeout=5,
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

def _process_book_cycle(
    book: str,
    store: Any,
    current_ids: list[str],
    fixture_by_id: dict[str, Any],
    rng: random.Random,
    clock_t: float,
    cycle: int,
    is_warmup: bool,
    mutation_rate: float,
    seed: int,
    vector_basises: dict[tuple[str, str], dict],
    reader_cursor: dict[str, tuple[str, int | None]],
) -> dict[str, Any]:
    """Process one bookmaker for one cycle. Returns cycle stats.

    Churn protocol:
    1. Drop old subset FIRST via Batch.removed
    2. Mutate only surviving fixtures
    3. Generate additions with deterministic unique IDs
    4. Include additions in Batch.fixtures (not just local list)
    5. Confirm only IDs that exist in the store
    """
    from surebet.ingestion.contract import (
        DELTA, SNAPSHOT, Batch, Coverage, Health,
    )
    from surebet.ingestion.store import APPLIED
    from surebet.ingestion import vectors

    health = Health(True, "connected", ttl=HEALTH_TTL_SEC)
    stats: dict[str, Any] = {"book": book, "added": 0, "removed": 0,
                              "mutated": 0, "confirmed": 0}

    # Check if store needs a snapshot (fresh store, after drop_source, or gap)
    src = store._sources.get((book, "prematch"))
    needs_snapshot = (cycle == 0) or (src is None) or (src.gap is not None)

    if needs_snapshot:
        # SNAPSHOT with full current inventory
        fxs = tuple(fixture_by_id[fid] for fid in current_ids)
        batch = Batch(book, "prematch", "bench-e1", cycle + 1, SNAPSHOT, clock_t,
                      health, fixtures=fxs,
                      coverage=Coverage({"fixtures": len(fxs)}, {}, True))
        stats["mutated"] = len(fxs)
    else:
        removed_ids: list[str] = []
        added_fxs: list[Any] = []
        added_ids: set[str] = set()

        # --- Churn: drop old subset FIRST (every 5th measured cycle) ---
        if cycle % 5 == 0 and not is_warmup and len(current_ids) > 10:
            n_remove = max(1, len(current_ids) // 50)
            removed_ids = list(current_ids[:n_remove])
            # Mutate in-place so caller sees the change
            del current_ids[:n_remove]
            for fid in removed_ids:
                fixture_by_id.pop(fid, None)
            stats["removed"] = len(removed_ids)

            # --- Additions with deterministic unique IDs (thread-safe) ---
            add_rng = random.Random(f"{seed}:churn:{book}:{cycle}")
            for i in range(n_remove):
                uid = f"churn:{book}:{cycle}:{i:04d}"
                fx = _gen_fixture(add_rng, book, uid, clock_t)
                fixture_by_id[fx.id] = fx
                current_ids.append(fx.id)
                added_fxs.append(fx)
                added_ids.add(fx.id)
            stats["added"] = len(added_fxs)

        # --- Staggered refresh: mutate ONLY pre-existing survivors ---
        # Newly added IDs are EXCLUDED from changed/confirmed this cycle.
        changed_fxs: list[Any] = []
        confirmed: list[tuple[str, float]] = []
        for fid in current_ids:
            if fid in added_ids:
                continue  # Skip newly added – they go only into Batch.fixtures
            fx = fixture_by_id.get(fid)
            if fx is None:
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

        # Additions go into Batch.fixtures alongside mutations
        all_fixtures = tuple(changed_fxs) + tuple(added_fxs)

        batch = Batch(
            book, "prematch", "bench-e1", cycle + 1, DELTA, clock_t,
            health, after=cycle, fixtures=all_fixtures,
            confirmed=tuple(confirmed), removed=tuple(removed_ids),
            coverage=Coverage({"fixtures": len(current_ids)}, {}, True),
        )

    # --- Wire encode (producer side) ---
    basis_key = (book, "producer")
    basis = vector_basises.get(basis_key, {})
    encoded_chunks = list(vectors.encode(batch, basis))
    vector_basises[basis_key] = basis

    # --- Wire decode (consumer side) ---
    decode_key = (book, "consumer")
    decode_basis = vector_basises.get(decode_key, {})
    header = json.loads(encoded_chunks[0].rstrip(b"\n"))
    rows = []
    for chunk in encoded_chunks[1:]:
        line = chunk.rstrip(b"\n")
        if line == b"null":
            break
        rows.append(json.loads(line))
    decoded = vectors.decode(header, iter(rows), decode_basis)
    vector_basises[decode_key] = decode_basis

    # --- Store apply ---
    applied = store.apply(decoded)
    if applied.status != APPLIED:
        raise RuntimeError(f"apply failed {book} cycle {cycle}: {applied}")

    # --- Export via real after cursor ---
    epoch, after = reader_cursor.get(book, (store.id, None))
    changes_batch = store.changes(book, "prematch", epoch, after)
    if changes_batch is not None:
        # Reset vector bases on SNAPSHOT (new epoch or cursor reset)
        if changes_batch.kind == SNAPSHOT:
            vector_basises.pop((book, "export"), None)
            vector_basises.pop((book, "export_decode"), None)
        export_basis = vector_basises.get((book, "export"), {})
        export_chunks = list(vectors.encode(changes_batch, export_basis))
        vector_basises[(book, "export")] = export_basis

        ed_basis = vector_basises.get((book, "export_decode"), {})
        eh = json.loads(export_chunks[0].rstrip(b"\n"))
        erows = []
        for chunk in export_chunks[1:]:
            line = chunk.rstrip(b"\n")
            if line == b"null":
                break
            erows.append(json.loads(line))
        vectors.decode(eh, iter(erows), ed_basis)
        vector_basises[(book, "export_decode")] = ed_basis

        # Update reader cursor to the real position
        reader_cursor[book] = (changes_batch.epoch, changes_batch.seq)

    # --- Assert actual store inventory matches expected (ID sets, not just sizes) ---
    src = store._sources.get((book, "prematch"))
    actual_ids = set(src.entries.keys()) if src else set()
    expected_ids = set(current_ids)
    stats["store_count"] = len(actual_ids)
    stats["expected_count"] = len(expected_ids)
    stats["inventory_match"] = actual_ids == expected_ids
    if actual_ids != expected_ids:
        stats["missing_in_store"] = sorted(expected_ids - actual_ids)[:10]
        stats["extra_in_store"] = sorted(actual_ids - expected_ids)[:10]

    return stats


def run_worker(variant: str, n_per_book: int, cycles: int, warmup_cycles: int,
               seed: int, mutation_rate: float, parallel_lanes: int,
               expiry_cycle: int) -> dict[str, Any]:
    """Execute benchmark workload. Runs inside fresh subprocess."""
    from surebet.ingestion.store import OddsStore

    result: dict[str, Any] = {
        "variant": variant, "pid": os.getpid(),
        "python": sys.version, "platform": sys.platform,
        "env": {k: os.environ.get(k) for k in ("PYTHONMALLOC", "MALLOC_ARENA_MAX")},
        "config": {"n_per_book": n_per_book, "cycles": cycles,
                   "warmup_cycles": warmup_cycles, "seed": seed,
                   "mutation_rate": mutation_rate,
                   "parallel_lanes": parallel_lanes,
                   "expiry_cycle": expiry_cycle},
        "cycles_data": [], "checksums": {}, "error": None,
    }

    try:
        inventory = generate_inventory(n_per_book, seed)
        result["checksums"]["inventory"] = inventory_checksum(inventory)
        result["inventory_counts"] = {
            "fixtures": sum(len(v) for v in inventory.values()),
            "markets": sum(len(f.markets) for v in inventory.values() for f in v),
            "quotes": sum(len(m.selections) for v in inventory.values()
                          for f in v for m in f.markets),
        }

        # Release the generation-time inventory; workers build their own state.
        # This ensures RSS reflects steady-state, not generation peak.
        del inventory

        clock_t = T0

        class Clock:
            def __call__(self) -> float:
                return clock_t

        clock = Clock()
        stores: dict[str, OddsStore] = {b: OddsStore(clock=clock) for b in BOOKMAKERS}

        # Per-book mutable state
        current_ids: dict[str, list[str]] = {}
        fixture_by_id: dict[str, dict[str, Any]] = {}
        for book in BOOKMAKERS:
            rng = random.Random(f"{seed}:book:{book}")
            ids = []
            fbd: dict[str, Any] = {}
            for i in range(n_per_book):
                fx = _gen_fixture(rng, book, f"init:{i:06d}", T0)
                ids.append(fx.id)
                fbd[fx.id] = fx
            current_ids[book] = ids
            fixture_by_id[book] = fbd

        mut_rngs = {b: random.Random(f"{seed}:mut:{b}") for b in BOOKMAKERS}
        vector_basises: dict[tuple[str, str], dict] = {}
        reader_cursor: dict[str, tuple[str, int | None]] = {}

        total_cycles = warmup_cycles + cycles
        rss_working_series: list[float | None] = []
        rss_peak_series: list[float | None] = []
        rss_after_drop: float | None = None

        # Reuse one ThreadPoolExecutor for the whole run (no per-cycle startup)
        pool: ThreadPoolExecutor | None = None
        if parallel_lanes > 1:
            pool = ThreadPoolExecutor(max_workers=parallel_lanes)

        try:
            for c in range(total_cycles):
                is_warmup = c < warmup_cycles
                if c > 0:
                    clock_t += CYCLE_STEP_SEC

                # --- Real expiry: advance sim clock past max_age, drop source ---
                if c == expiry_cycle and c > 0:
                    clock_t += FIXTURE_MAX_AGE_SEC + 10.0  # push past expiry

                    # Clear ALL references before sampling RSS after drop
                    for book in BOOKMAKERS:
                        stores[book].drop_source(book, "prematch")
                    stores.clear()
                    for key in list(vector_basises.keys()):
                        vector_basises.pop(key, None)
                    reader_cursor.clear()
                    # Explicitly release fixture references
                    for book in BOOKMAKERS:
                        fixture_by_id[book].clear()
                        current_ids[book].clear()

                    # Sample RSS after drop, BEFORE repopulation
                    rss_after_drop = _current_rss_mib()

                    # Re-create stores with fresh state
                    stores = {b: OddsStore(clock=clock) for b in BOOKMAKERS}
                    # Re-generate inventory at new time
                    for book in BOOKMAKERS:
                        rng = random.Random(f"{seed}:book:{book}:exp")
                        ids = []
                        fbd: dict[str, Any] = {}
                        for i in range(n_per_book):
                            fx = _gen_fixture(rng, book, f"exp:{i:06d}", clock_t)
                            ids.append(fx.id)
                            fbd[fx.id] = fx
                        current_ids[book] = ids
                        fixture_by_id[book] = fbd
                    # Force snapshot on next cycle
                    for book in BOOKMAKERS:
                        reader_cursor[book] = (stores[book].id, None)

                cycle_w0 = time.perf_counter()
                cycle_c0 = time.process_time()

                cycle_stats: list[dict[str, Any]] = []

                if pool is not None:
                    # Independent lanes in threads – each store has its own lock.
                    # Results collected in deterministic BOOKMAKERS order.
                    futures = []
                    for book in BOOKMAKERS:
                        futures.append(pool.submit(
                            _process_book_cycle,
                            book, stores[book], current_ids[book],
                            fixture_by_id[book], mut_rngs[book], clock_t,
                            c, is_warmup, mutation_rate, seed,
                            vector_basises, reader_cursor,
                        ))
                    for f in futures:
                        cycle_stats.append(f.result())
                else:
                    for book in BOOKMAKERS:
                        cycle_stats.append(_process_book_cycle(
                            book, stores[book], current_ids[book],
                            fixture_by_id[book], mut_rngs[book], clock_t,
                            c, is_warmup, mutation_rate, seed,
                            vector_basises, reader_cursor,
                        ))

                cycle_wall_ms = (time.perf_counter() - cycle_w0) * 1000.0
                cycle_cpu_ms = (time.process_time() - cycle_c0) * 1000.0

                rss_working = _current_rss_mib()
                rss_peak = _peak_rss_mib(rss_working)
                rss_working_series.append(rss_working)
                rss_peak_series.append(rss_peak)

                # Per-cycle checksum across all stores
                cycle_checksums = {
                    b: store_checksum(stores[b], b, "prematch") for b in BOOKMAKERS
                }
                h = hashlib.sha256()
                for b in sorted(cycle_checksums.keys()):
                    h.update(b.encode())
                    h.update(cycle_checksums[b].encode())
                combined = h.hexdigest()

                all_match = all(s.get("inventory_match", False) for s in cycle_stats)

                entry: dict[str, Any] = {
                    "cycle": c,
                    "kind": "warmup" if is_warmup else "measured",
                    "wall_ms": round(cycle_wall_ms, 3),
                    "cpu_ms": round(cycle_cpu_ms, 3),
                    "rss_working_mib": rss_working,
                    "rss_peak_mib": rss_peak,
                    "checksum": combined,
                    "inventory_match": all_match,
                    "store_counts": {s["book"]: s.get("store_count", -1)
                                     for s in cycle_stats},
                }
                if c == expiry_cycle and rss_after_drop is not None:
                    entry["rss_after_drop_mib"] = rss_after_drop
                result["cycles_data"].append(entry)
        finally:
            if pool is not None:
                pool.shutdown(wait=True)

        # Final checksums
        result["checksums"]["final_stores"] = {
            b: store_checksum(stores[b], b, "prematch") for b in BOOKMAKERS
        }
        h = hashlib.sha256()
        for b in sorted(result["checksums"]["final_stores"].keys()):
            h.update(b.encode())
            h.update(result["checksums"]["final_stores"][b].encode())
        result["checksums"]["final_combined"] = h.hexdigest()

        # Aggregate measured cycles only
        measured = [d for d in result["cycles_data"] if d["kind"] == "measured"]
        if measured:
            walls = [d["wall_ms"] for d in measured]
            cpus = [d["cpu_ms"] for d in measured]
            working_vals = [d["rss_working_mib"] for d in measured
                            if d["rss_working_mib"] is not None]
            peak_vals = [d["rss_peak_mib"] for d in measured
                         if d["rss_peak_mib"] is not None]
            result["aggregate"] = {
                "wall_p50_ms": round(_percentile(walls, 0.50), 3),
                "wall_p95_ms": round(_percentile(walls, 0.95), 3),
                "wall_p99_ms": round(_percentile(walls, 0.99), 3),
                "wall_mean_ms": round(sum(walls) / len(walls), 3),
                "cpu_mean_ms": round(sum(cpus) / len(cpus), 3),
                "cpu_total_ms": round(sum(cpus), 3),
                "rss_working_final_mib": (working_vals[-1]
                                          if working_vals else None),
                "rss_working_mean_mib": (round(sum(working_vals) / len(working_vals), 2)
                                         if working_vals else None),
                "rss_peak_mib": max(peak_vals) if peak_vals else None,
                "measured_cycles": len(measured),
                "all_inventory_match": all(
                    d.get("inventory_match", False) for d in measured
                ),
            }
        result["rss_working_series"] = rss_working_series
        result["rss_peak_series"] = rss_peak_series
        if rss_after_drop is not None:
            result["rss_after_drop_mib"] = rss_after_drop

    except Exception as e:
        result["error"] = f"{type(e).__name__}: {e}"

    return result


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------

def _validate_worker_result(r: Any, expected_cycles: int,
                            expected_total_cycles: int | None = None,
                            expected_variant: str | None = None) -> str | None:
    """Validate worker JSON result. Returns error description or None.

    Never raises – malformed input yields a clean error string.
    """
    if not isinstance(r, dict):
        return f"result is not a dict: {type(r).__name__}"
    if r.get("error"):
        return f"worker error: {r['error']}"

    # Variant check
    if expected_variant is not None:
        if r.get("variant") != expected_variant:
            return (f"variant mismatch: expected {expected_variant!r}, "
                    f"got {r.get('variant')!r}")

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
    seen_indexes: set[int] = set()
    last_checksum: str | None = None
    measured_count = 0
    for i, d in enumerate(cycles_data):
        if not isinstance(d, dict):
            return f"cycle entry {i} is not a dict: {type(d).__name__}"
        ci = d.get("cycle")
        if not isinstance(ci, int):
            return f"cycle entry {i} has non-int cycle index: {ci!r}"
        if ci in seen_indexes:
            return f"duplicate cycle index: {ci}"
        seen_indexes.add(ci)
        cs = d.get("checksum")
        if not isinstance(cs, str) or not cs:
            return f"empty or missing checksum at cycle {ci}"
        last_checksum = cs
        if d.get("kind") == "measured":
            measured_count += 1
        if not d.get("inventory_match", False):
            return f"inventory mismatch at cycle {ci}"

    # Cycle indexes must be sequential from 0
    expected_indexes = set(range(len(cycles_data)))
    if seen_indexes != expected_indexes:
        missing = sorted(expected_indexes - seen_indexes)
        extra = sorted(seen_indexes - expected_indexes)
        parts = []
        if missing:
            parts.append(f"missing indexes {missing}")
        if extra:
            parts.append(f"unexpected indexes {extra}")
        return f"non-sequential cycle indexes: {', '.join(parts)}"

    if measured_count == 0:
        return "zero measured cycles"
    if measured_count != expected_cycles:
        return (f"measured cycle count mismatch: expected {expected_cycles}, "
                f"got {measured_count}")
    if expected_total_cycles is not None:
        if len(cycles_data) != expected_total_cycles:
            return (f"total cycle count mismatch: expected {expected_total_cycles}, "
                    f"got {len(cycles_data)}")

    if not isinstance(r.get("aggregate"), dict):
        return "missing or invalid aggregate"

    # Final checksum must match last cycle checksum
    if last_checksum is not None and final != last_checksum:
        return (f"final_combined ({final[:16]}...) does not match "
                f"last cycle checksum ({last_checksum[:16]}...)")

    return None


def run_orchestrator(n_per_book: int, cycles: int, warmup_cycles: int,
                     runs: int, seed: int, mutation_rate: float,
                     parallel_lanes: int, expiry_cycle: int,
                     json_out: str | None,
                     variants_filter: list[str] | None) -> int:
    probes = probe_variants()
    applicable = [p for p in probes
                  if not variants_filter or p["variant"] in variants_filter]

    print(f"Platform: {sys.platform} {platform.machine()}", file=sys.stderr)
    print(f"Python: {sys.version.split()[0]}", file=sys.stderr)
    glibc = _detect_glibc()
    print(f"glibc: {glibc}", file=sys.stderr)
    for p in probes:
        print(f"  {p['variant']:20s} {p['status']:20s} {p.get('reason', '')}",
              file=sys.stderr)

    runnable = [p for p in applicable if p["status"] == "applicable"]
    if not runnable:
        print("ERROR: No applicable variants.", file=sys.stderr)
        return 1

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
                    capture_output=True, text=True, timeout=600,
                )
                if r.returncode != 0:
                    all_results.append({
                        "variant": variant, "run": run_idx,
                        "error": f"rc={r.returncode}: {r.stderr[-300:]}",
                    })
                    print(f"  ERROR: {r.stderr[-200:]}", file=sys.stderr)
                    continue
                worker_json = None
                for line in reversed(r.stdout.strip().splitlines()):
                    try:
                        worker_json = json.loads(line)
                        break
                    except json.JSONDecodeError:
                        continue
                if worker_json is None:
                    all_results.append({
                        "variant": variant, "run": run_idx,
                        "error": "no JSON output",
                    })
                    continue
                err = _validate_worker_result(
                    worker_json, cycles,
                    expected_total_cycles=warmup_cycles + cycles,
                    expected_variant=variant,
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

    # --- Correctness gate ---
    gate_errors: list[str] = []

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

    # 4. Don't claim cross-allocator parity for single variant
    successful_variants = set()
    for r in all_results:
        if not r.get("error"):
            successful_variants.add(r["variant"])
    cross_allocator = len(successful_variants) > 1

    parity_ok = len(gate_errors) == 0

    summary: dict[str, Any] = {
        "benchmark": "allocator_comparison",
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "platform": sys.platform, "machine": platform.machine(),
        "python": sys.version, "glibc_detected": glibc,
        "config": {"n_per_book": n_per_book, "cycles": cycles,
                   "warmup_cycles": warmup_cycles, "runs": runs,
                   "seed": seed, "mutation_rate": mutation_rate,
                   "parallel_lanes": parallel_lanes,
                   "expiry_cycle": expiry_cycle},
        "probes": probes, "results": all_results,
        "parity": {
            "all_identical": parity_ok,
            "cross_allocator": cross_allocator,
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
            p95s = [r["aggregate"]["wall_p95_ms"] for r in vr
                    if "aggregate" in r and r["aggregate"].get("wall_p95_ms") is not None]
            peaks = [r["aggregate"]["rss_peak_mib"] for r in vr
                     if "aggregate" in r and r["aggregate"].get("rss_peak_mib") is not None]
            works = [r["aggregate"]["rss_working_final_mib"] for r in vr
                     if "aggregate" in r and r["aggregate"].get("rss_working_final_mib") is not None]
            entry["wall_p95_ms_mean"] = round(sum(p95s) / len(p95s), 3) if p95s else None
            entry["rss_peak_mib_mean"] = round(sum(peaks) / len(peaks), 2) if peaks else None
            entry["rss_working_mib_mean"] = round(sum(works) / len(works), 2) if works else None
        comparison.append(entry)
    summary["comparison"] = comparison

    output_json = json.dumps(summary, indent=2, ensure_ascii=False, default=str)
    if json_out:
        Path(json_out).write_text(output_json + "\n", encoding="utf-8")
        print(f"JSON written to {json_out}", file=sys.stderr)

    # Human-readable summary
    print("\n=== Allocator Comparison ===")
    print(f"{sys.platform} {platform.machine()}  Python {sys.version.split()[0]}  "
          f"glibc={glibc}")
    print(f"Config: {n_per_book}/book, {cycles}c+{warmup_cycles}w, "
          f"{runs} runs, seed={seed}, lanes={parallel_lanes}")
    print()
    hdr = f"{'Variant':<20s} {'Status':<18s} {'p95 ms':>10s} {'RSS work':>10s} {'RSS peak':>10s} {'Runs':>5s}"
    print(hdr)
    print("-" * len(hdr))
    for c in comparison:
        p95 = f"{c['wall_p95_ms_mean']:.1f}" if c.get("wall_p95_ms_mean") else "-"
        work = f"{c['rss_working_mib_mean']:.1f}" if c.get("rss_working_mib_mean") else "-"
        peak = f"{c['rss_peak_mib_mean']:.1f}" if c.get("rss_peak_mib_mean") else "-"
        print(f"{c['variant']:<20s} {c['status']:<18s} {p95:>10s} {work:>10s} {peak:>10s} {c['runs_ok']:>5d}")
    print()
    if parity_ok:
        scope = "cross-allocator" if cross_allocator else "single-variant (repeatability only)"
        print(f"PARITY: OK ({scope}) – {len(cycle_checksum_map)} cycles verified")
    else:
        print(f"PARITY: FAIL – {len(gate_errors)} error(s)")
        for e in gate_errors[:10]:
            print(f"  {e}")

    if not json_out:
        print("\n" + output_json)

    return 0 if parity_ok else 2


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _validate_args(args: argparse.Namespace) -> str | None:
    """Validate CLI arguments. Returns error message or None if valid."""
    if args.n_per_book <= 0:
        return f"--n-per-book must be positive, got {args.n_per_book}"
    if args.cycles <= 0:
        return f"--cycles must be positive, got {args.cycles}"
    if args.warmup_cycles < 0:
        return f"--warmup-cycles must be non-negative, got {args.warmup_cycles}"
    if args.runs <= 0:
        return f"--runs must be positive, got {args.runs}"
    if args.parallel_lanes <= 0:
        return f"--parallel-lanes must be positive, got {args.parallel_lanes}"
    if args.expiry_cycle < 0:
        return f"--expiry-cycle must be non-negative, got {args.expiry_cycle}"
    if args.expiry_cycle > 0 and args.expiry_cycle >= args.warmup_cycles + args.cycles:
        return (f"--expiry-cycle ({args.expiry_cycle}) must be within "
                f"total cycles ({args.warmup_cycles + args.cycles})")
    mr = args.mutation_rate
    if not math.isfinite(mr) or mr < 0.0 or mr > 1.0:
        return f"--mutation-rate must be finite and in [0, 1], got {mr}"
    return None


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Offline allocator comparison for PREMATCH ingestion")
    ap.add_argument("--worker", action="store_true", help="Worker mode (internal)")
    ap.add_argument("--variant", default="default", choices=list(VARIANTS.keys()))
    ap.add_argument("--n-per-book", type=int, default=200)
    ap.add_argument("--cycles", type=int, default=30)
    ap.add_argument("--warmup-cycles", type=int, default=5)
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--mutation-rate", type=float, default=0.10)
    ap.add_argument("--parallel-lanes", type=int, default=1,
                    help="ThreadPoolExecutor lanes for independent stores")
    ap.add_argument("--expiry-cycle", type=int, default=20,
                    help="Cycle at which sim clock jumps past max_age and "
                         "sources are dropped (0=never)")
    ap.add_argument("--json", dest="json_out", default=None)
    ap.add_argument("--variants", nargs="*", default=None,
                    choices=list(VARIANTS.keys()))
    args = ap.parse_args()

    err = _validate_args(args)
    if err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 1

    if args.worker:
        result = run_worker(
            args.variant, args.n_per_book, args.cycles,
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
