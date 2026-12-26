#!/usr/bin/env python3
"""Offline, deterministic allocator comparison for the PREMATCH ingestion path.

Audience: developers / agent telemetry. Not a user-facing UI.

Compares memory allocator variants in fresh subprocesses with sanitized env:
  A  default    – platform default (pymalloc or mimalloc, depending on build)
  B  arena2     – glibc MALLOC_ARENA_MAX=2 (Linux/glibc only; N/A on Darwin)
  C  malloc+a2  – PYTHONMALLOC=malloc + MALLOC_ARENA_MAX=2 (Linux/glibc only)
  D  mimalloc   – PYTHONMALLOC=mimalloc (only if supported AND differs from default)

The workload exercises the real production code path without network/SSH:
  synthetic deterministic PREMATCH batches -> vectors.encode (wire format)
  -> vectors.decode (reader side) -> OddsStore.apply (store update)
  -> OddsStore.changes (export cursor) -> vectors.encode/decode round-trip.

Phases: warmup snapshot, staggered refresh deltas, churn (add/remove),
expiry/drop (max_age exceeded), repeated cycles. Fixed inventory size.

Measures per cycle: wall_ms, cpu_ms, rss_current_mib, rss_peak_mib.
Aggregates: p50/p95/p99 wall, mean CPU, RSS time series, peak RSS.
Correctness: SHA-256 checksum of canonical store state (excludes wall-clock
timestamps; includes fixture/market/selection identity, prices, statuses,
freshness flags). All variants must produce identical checksums.

Usage:
  python3 tools/benchmarks/bench_allocator.py                           # full run
  python3 tools/benchmarks/bench_allocator.py --cycles 20 --runs 3      # custom
  python3 tools/benchmarks/bench_allocator.py --json /tmp/alloc.json    # JSON out
  python3 tools/benchmarks/bench_allocator.py --worker --variant default # single worker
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
from dataclasses import replace
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# ---------------------------------------------------------------------------
# Variant definitions and platform probing
# ---------------------------------------------------------------------------

VARIANTS: dict[str, dict[str, Any]] = {
    "default": {
        "label": "A: default (pymalloc/platform)",
        "env": {},
        "glibc_only": False,
    },
    "arena2": {
        "label": "B: glibc MALLOC_ARENA_MAX=2",
        "env": {"MALLOC_ARENA_MAX": "2"},
        "glibc_only": True,
    },
    "malloc_arena2": {
        "label": "C: PYTHONMALLOC=malloc + MALLOC_ARENA_MAX=2",
        "env": {"PYTHONMALLOC": "malloc", "MALLOC_ARENA_MAX": "2"},
        "glibc_only": True,
    },
    "mimalloc": {
        "label": "D: PYTHONMALLOC=mimalloc",
        "env": {"PYTHONMALLOC": "mimalloc"},
        "glibc_only": False,
    },
}


def _detect_glibc() -> bool:
    """True if the platform uses glibc (Linux). Darwin uses libSystem, not glibc."""
    if sys.platform == "darwin":
        return False
    if sys.platform.startswith("linux"):
        try:
            libc, _ = platform.libc_ver()
            return "glibc" in libc
        except Exception:
            return True  # Linux default assumption; probe subprocess will confirm
    return False


def _probe_env(env: dict[str, str]) -> tuple[bool, str]:
    """Probe if a variant's env is accepted by a fresh Python subprocess.

    Returns (ok, detail). An invalid PYTHONMALLOC causes a fatal startup error.
    MALLOC_ARENA_MAX is silently ignored on non-glibc platforms, so we must
    not rely on the subprocess accepting it – we gate on _detect_glibc().
    """
    clean = {k: v for k, v in os.environ.items() if k not in (
        "PYTHONMALLOC", "MALLOC_ARENA_MAX", "PYTHONPATH", "PYTHONHOME",
    )}
    clean.update(env)
    clean["PYTHONPATH"] = str(REPO_ROOT)
    try:
        r = subprocess.run(
            [sys.executable, "-c", "import sys; sys.exit(0)"],
            env=clean, capture_output=True, text=True, timeout=15,
        )
        if r.returncode != 0:
            err = (r.stderr or r.stdout or "").strip().splitlines()
            return False, err[-1] if err else f"rc={r.returncode}"
        return True, "ok"
    except subprocess.TimeoutExpired:
        return False, "timeout"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def probe_variants() -> list[dict[str, Any]]:
    """Determine which variants are applicable on this platform.

    Never mislabels: glibc-only variants on Darwin are 'not_applicable',
    not 'tested'. mimalloc is 'not_supported' if the subprocess rejects it,
    or 'same_as_default' if the default build already uses mimalloc.
    """
    has_glibc = _detect_glibc()
    results = []
    for key, spec in VARIANTS.items():
        entry: dict[str, Any] = {"variant": key, "label": spec["label"]}
        if spec["glibc_only"] and not has_glibc:
            entry["status"] = "not_applicable"
            entry["reason"] = "glibc-only setting; platform is not glibc (Darwin/libSystem)"
            results.append(entry)
            continue
        ok, detail = _probe_env(spec["env"])
        if not ok:
            entry["status"] = "not_supported"
            entry["reason"] = detail
            results.append(entry)
            continue
        entry["status"] = "applicable"
        entry["reason"] = detail
        results.append(entry)
    # Detect if mimalloc is already the default (python.org macOS 3.13+ builds)
    # by comparing default vs explicit mimalloc on a tiny allocation probe.
    mimalloc_entry = next((e for e in results if e["variant"] == "mimalloc"), None)
    default_entry = next((e for e in results if e["variant"] == "default"), None)
    if (mimalloc_entry and mimalloc_entry["status"] == "applicable"
            and default_entry and default_entry["status"] == "applicable"):
        same = _probe_same_allocator_behavior()
        if same:
            mimalloc_entry["status"] = "same_as_default"
            mimalloc_entry["reason"] = ("default build already uses mimalloc; "
                                        "explicit PYTHONMALLOC=mimalloc is a no-op")
    return results


def _probe_same_allocator_behavior() -> bool:
    """Heuristic: if PYTHONMALLOC=mimalloc and default produce identical
    allocation patterns on a small probe, mimalloc is likely the default.

    On python.org macOS 3.13+ builds, mimalloc IS the default allocator.
    We detect this by checking if the build references mimalloc internally.
    """
    try:
        import sysconfig
        cflags = sysconfig.get_config_var("PY_CFLAGS_NODIST") or ""
        config_args = sysconfig.get_config_var("CONFIG_ARGS") or ""
        combined = (cflags + " " + config_args).lower()
        if "mimalloc" in combined:
            # Build references mimalloc headers; on 3.13+ macOS this means it's default
            if sys.platform == "darwin" and sys.version_info >= (3, 13):
                return True
    except Exception:
        pass
    return False


# ---------------------------------------------------------------------------
# Deterministic synthetic PREMATCH data generation
# ---------------------------------------------------------------------------

T0 = 1_893_456_000.0  # Fixed deterministic epoch (2030-01-01 UTC)
CYCLE_STEP_SEC = 3.0
FIXTURE_MAX_AGE_SEC = 180.0
HEALTH_TTL_SEC = 120.0

BOOKMAKERS = ("FortunaSK", "NikeSK", "Tipos", "Synottip", "Stake")

SPORTS = ("soccer", "tennis", "icehockey", "basketball")
SYL = ("bo", "ra", "ka", "mi", "ta", "lo", "ve", "zu", "ne", "pa",
       "du", "ke", "si", "ga", "ha", "ju", "le", "mo", "na", "ti")
TEAM_SUFFIX = ("", " FC", " United", " City", " SK", " 1905")


def _make_team(rng: random.Random) -> str:
    core = "".join(rng.choice(SYL) for _ in range(rng.choice((2, 2, 3)))).title()
    return core + rng.choice(TEAM_SUFFIX)


def _gen_selection(rng: random.Random, mid: str, sidx: int, role: str,
                   base_price: float, now: float) -> Any:
    from surebet.ingestion.contract import OPEN, Selection
    price = max(1.02, round(base_price * rng.uniform(0.92, 1.08), 2))
    status = OPEN
    if rng.random() < 0.01:
        status = "suspended"
        price = None
    return Selection(
        id=f"{mid}:s{sidx}", name=role, price=price, status=status, role=role,
    )


def _gen_market(rng: random.Random, fid: str, midx: int, sport: str,
                now: float) -> Any:
    from surebet.ingestion.contract import (
        BTTS, DOUBLE_CHANCE, DRAW_NO_BET, HANDICAP, MATCH, OPEN, REGULATION,
        TOTALS, WINNER, Market, Semantics,
    )
    mid = f"{fid}:m{midx}"
    # Rotate through realistic market types
    kind = midx % 6
    if kind == 0:
        sem = Semantics(WINNER, 3, MATCH, REGULATION)
        roles = ("home", "draw", "away")
        label = "Match Result 1X2"
        base = 2.5
    elif kind == 1:
        sem = Semantics(DOUBLE_CHANCE, 3, MATCH, REGULATION)
        roles = ("1X", "12", "X2")
        label = "Double Chance"
        base = 1.5
    elif kind == 2:
        sem = Semantics(TOTALS, 2, MATCH, REGULATION, "goals", 2.5)
        roles = ("over", "under")
        label = "Total Goals 2.5"
        base = 2.0
    elif kind == 3:
        sem = Semantics(HANDICAP, 2, MATCH, REGULATION, "goals", -0.5)
        roles = ("home", "away")
        label = "Asian Handicap -0.5"
        base = 2.1
    elif kind == 4:
        sem = Semantics(BTTS, 2, MATCH, REGULATION)
        roles = ("yes", "no")
        label = "Both Teams To Score"
        base = 1.9
    else:
        sem = Semantics(DRAW_NO_BET, 2, MATCH, REGULATION)
        roles = ("home", "away")
        label = "Draw No Bet"
        base = 2.3

    sels = tuple(
        _gen_selection(rng, mid, sidx, role, base, now)
        for sidx, role in enumerate(roles)
    )
    status = OPEN if rng.random() > 0.015 else "suspended"
    return Market(
        id=mid, name=label, selections=sels, type_id=f"t:{kind}",
        status=status, semantics=sem, observed_at=now, transport="rest",
        confirmed_at=now, max_age=FIXTURE_MAX_AGE_SEC,
    )


def _gen_fixture(rng: random.Random, book: str, idx: int, now: float) -> Any:
    from surebet.ingestion.contract import OPEN, Fixture
    sport = rng.choice(SPORTS)
    home, away = _make_team(rng), _make_team(rng)
    while away == home:
        away = _make_team(rng)
    fid = f"{book[:3].lower()}:{idx:06d}"
    n_markets = rng.randint(8, 20)
    markets = tuple(
        _gen_market(rng, fid, m, sport, now) for m in range(n_markets)
    )
    start = T0 + 3600.0 + 900.0 * rng.randrange(4, 7 * 24 * 4)
    return Fixture(
        id=fid, name=f"{home} - {away}", sport_raw=sport,
        confirmed_at=now, max_age=FIXTURE_MAX_AGE_SEC, markets=markets,
        sport=sport, competition=f"League {idx % 12}",
        competition_id=f"comp:{sport}:{idx % 12}",
        home=home, away=away, start=start, live=False, status=OPEN,
        complete=True, declared_markets=len(markets), observed_at=now,
        url=f"https://example.invalid/{book}/{fid}",
        refs={"sr": f"sr:{10_000_000 + idx}"} if rng.random() < 0.7 else {},
    )


def generate_inventory(n_per_book: int, seed: int) -> dict[str, list[Any]]:
    """Fixed deterministic inventory of fixtures per bookmaker."""
    from surebet.ingestion.contract import Fixture  # noqa: F401
    result: dict[str, list[Any]] = {}
    for bi, book in enumerate(BOOKMAKERS):
        rng = random.Random(f"{seed}:book:{book}")
        result[book] = [
            _gen_fixture(rng, book, i, T0) for i in range(n_per_book)
        ]
    return result


def mutate_fixtures(fixtures: list[Any], rng: random.Random, now: float,
                    mutation_rate: float) -> tuple[list[Any], list[tuple[str, float]]]:
    """Staggered refresh: mutate a subset of fixtures, heartbeat others.

    Returns (changed_fixtures, confirmed_pairs).
    """
    changed: list[Any] = []
    confirmed: list[tuple[str, float]] = []
    for fx in fixtures:
        r = rng.random()
        if r < mutation_rate:
            # Price movement on 2-5 markets
            new_markets = list(fx.markets)
            n_pick = min(len(new_markets), rng.randint(2, 5))
            for mi in rng.sample(range(len(new_markets)), n_pick):
                m = new_markets[mi]
                new_sels = tuple(
                    replace(s, price=max(1.02, round((s.price or 2.0) * rng.uniform(0.95, 1.05), 2)))
                    if s.price is not None else s
                    for s in m.selections
                )
                new_markets[mi] = replace(
                    m, selections=new_sels, observed_at=now, confirmed_at=now,
                )
            new_fx = replace(fx, markets=tuple(new_markets),
                             confirmed_at=now, observed_at=now)
            changed.append(new_fx)
        elif r < mutation_rate + 0.15:
            # Heartbeat: confirm without content change
            confirmed.append((fx.id, now))
    return changed, confirmed


# ---------------------------------------------------------------------------
# Correctness checksum (excludes wall-clock timings)
# ---------------------------------------------------------------------------

def _canonical_fixture(fx: Any) -> dict:
    """Canonical representation of a fixture for checksum purposes.

    Excludes observed_at/confirmed_at timestamps (wall-clock dependent).
    Includes identity, prices, statuses, and structural freshness indicators.
    """
    markets = []
    for m in fx.markets:
        sels = [
            {
                "id": s.id,
                "name": s.name,
                "price": s.price,
                "status": s.status,
                "role": s.role,
                "offered": s.offered,
            }
            for s in m.selections
        ]
        markets.append({
            "id": m.id,
            "name": m.name,
            "type_id": m.type_id,
            "status": m.status,
            "semantics": (
                None if m.semantics is None else {
                    "family": m.semantics.family,
                    "way": m.semantics.way,
                    "period": m.semantics.period,
                    "scope": m.semantics.scope,
                    "unit": m.semantics.unit,
                    "line": m.semantics.line,
                    "side": m.semantics.side,
                }
            ),
            "selections": sels,
            "has_confirmed_at": m.confirmed_at is not None,
        })
    return {
        "id": fx.id,
        "name": fx.name,
        "sport": fx.sport,
        "competition_id": fx.competition_id,
        "home": fx.home,
        "away": fx.away,
        "start": fx.start,
        "live": fx.live,
        "status": fx.status,
        "complete": fx.complete,
        "refs": dict(sorted(fx.refs.items())) if fx.refs else {},
        "markets": markets,
    }


def store_checksum(store: Any, bookmaker: str, source: str) -> str:
    """SHA-256 of canonical store state for one (bookmaker, source) pair.

    Timings and wall-clock timestamps are deliberately excluded.
    Freshness is represented structurally (has_confirmed_at, offered flags).
    """
    src = store._sources.get((bookmaker, source))
    if src is None:
        return hashlib.sha256(b"empty").hexdigest()
    rows = []
    for fid in sorted(src.entries.keys()):
        e = src.entries[fid]
        rows.append(_canonical_fixture(e.fixture))
    payload = json.dumps(rows, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False, default=str).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def inventory_checksum(inventory: dict[str, list[Any]]) -> str:
    """SHA-256 of the generated inventory (pre-store). For parity verification."""
    rows = []
    for book in sorted(inventory.keys()):
        for fx in inventory[book]:
            rows.append({"book": book, **_canonical_fixture(fx)})
    payload = json.dumps(rows, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False, default=str).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


# ---------------------------------------------------------------------------
# RSS measurement
# ---------------------------------------------------------------------------

def _current_rss_mib() -> float:
    try:
        out = subprocess.run(
            ["ps", "-o", "rss=", "-p", str(os.getpid())],
            capture_output=True, text=True, timeout=5,
        ).stdout
        return round(int(out.strip() or 0) / 1024, 2)
    except Exception:
        return -1.0


def _peak_rss_mib() -> float:
    r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # macOS reports bytes; Linux reports KB
    divisor = (1024 * 1024) if sys.platform == "darwin" else 1024
    return round(r / divisor, 2)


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
# Worker: runs the actual benchmark workload in a subprocess
# ---------------------------------------------------------------------------

def run_worker(variant: str, n_per_book: int, cycles: int, warmup_cycles: int,
               seed: int, mutation_rate: float) -> dict[str, Any]:
    """Execute the benchmark workload and return machine-readable results.

    This function runs inside a fresh subprocess with the variant's env applied.
    """
    from surebet.ingestion.contract import (
        DELTA, SNAPSHOT, Batch, Coverage, Health,
    )
    from surebet.ingestion.store import APPLIED, OddsStore
    from surebet.ingestion import vectors

    result: dict[str, Any] = {
        "variant": variant,
        "pid": os.getpid(),
        "python": sys.version,
        "platform": sys.platform,
        "env": {k: os.environ.get(k) for k in ("PYTHONMALLOC", "MALLOC_ARENA_MAX")},
        "config": {
            "n_per_book": n_per_book,
            "cycles": cycles,
            "warmup_cycles": warmup_cycles,
            "seed": seed,
            "mutation_rate": mutation_rate,
        },
        "cycles_data": [],
        "checksums": {},
        "error": None,
    }

    try:
        # Generate deterministic inventory
        inventory = generate_inventory(n_per_book, seed)
        result["checksums"]["inventory"] = inventory_checksum(inventory)
        total_fixtures = sum(len(v) for v in inventory.values())
        total_markets = sum(len(f.markets) for v in inventory.values() for f in v)
        total_quotes = sum(
            len(m.selections) for v in inventory.values()
            for f in v for m in f.markets
        )
        result["inventory_counts"] = {
            "fixtures": total_fixtures,
            "markets": total_markets,
            "quotes": total_quotes,
        }

        # Create one OddsStore per bookmaker (represents Inspector/Scanner lanes)
        stores: dict[str, OddsStore] = {}
        clock_t = T0

        class Clock:
            def __call__(self) -> float:
                return clock_t

        clock = Clock()
        for book in BOOKMAKERS:
            stores[book] = OddsStore(clock=clock)

        mut_rng = random.Random(seed + 1337)
        # Per-bookmaker mutable copy of inventory for churn
        current_inventory: dict[str, list[Any]] = {
            book: list(fxs) for book, fxs in inventory.items()
        }

        # Vector basis per (bookmaker, reader) for encode/decode round-trip
        vector_basises: dict[tuple[str, str], dict] = {}

        total_cycles = warmup_cycles + cycles
        rss_series: list[float] = []

        for c in range(total_cycles):
            is_warmup = c < warmup_cycles
            if c > 0:
                clock_t += CYCLE_STEP_SEC

            cycle_wall_w0 = time.perf_counter()
            cycle_cpu_w0 = time.process_time()

            # --- Phase 1: Build batches (SNAPSHOT for warmup cycle 0, DELTA after)
            for book in BOOKMAKERS:
                store = stores[book]
                health = Health(True, "connected", ttl=HEALTH_TTL_SEC)

                if c == 0:
                    # Initial SNAPSHOT with full inventory
                    fxs = tuple(current_inventory[book])
                    batch = Batch(
                        book, "prematch", "bench-e1", 1, SNAPSHOT, clock_t,
                        health, fixtures=fxs,
                        coverage=Coverage({"fixtures": len(fxs)}, {}, True),
                    )
                else:
                    # Staggered refresh: mutate subset, heartbeat others
                    changed, confirmed = mutate_fixtures(
                        current_inventory[book], mut_rng, clock_t, mutation_rate,
                    )
                    # Apply mutations back to inventory
                    changed_ids = {f.id for f in changed}
                    current_inventory[book] = [
                        f for f in current_inventory[book] if f.id not in changed_ids
                    ] + changed

                    # Churn: occasionally add new / remove old fixtures
                    if c % 5 == 0 and not is_warmup:
                        # Remove ~2% of fixtures (expiry/drop simulation)
                        n_remove = max(1, len(current_inventory[book]) // 50)
                        removed = current_inventory[book][:n_remove]
                        current_inventory[book] = current_inventory[book][n_remove:]
                        removed_ids = tuple(f.id for f in removed)
                        # Add same number of new fixtures
                        add_rng = random.Random(f"{seed}:churn:{book}:{c}")
                        new_fxs = [
                            _gen_fixture(add_rng, book, 900_000 + c * 100 + i, clock_t)
                            for i in range(n_remove)
                        ]
                        current_inventory[book].extend(new_fxs)
                    else:
                        removed_ids = ()

                    batch = Batch(
                        book, "prematch", "bench-e1", c + 1, DELTA, clock_t,
                        health, after=c, fixtures=tuple(changed),
                        confirmed=tuple(confirmed), removed=removed_ids,
                        coverage=Coverage(
                            {"fixtures": len(current_inventory[book])}, {}, True,
                        ),
                    )

                # --- Phase 2: Wire encode (producer side) ---
                basis_key = (book, "scanner")
                basis = vector_basises.get(basis_key, {})
                encoded_chunks = list(vectors.encode(batch, basis))
                vector_basises[basis_key] = basis

                # --- Phase 3: Wire decode (reader side) ---
                # Parse the NDJSON chunks back
                decode_basis = vector_basises.get((book, "scanner_decode"), {})
                header_line = encoded_chunks[0].rstrip(b"\n")
                header = json.loads(header_line)
                fixture_rows = []
                for chunk in encoded_chunks[1:]:
                    line = chunk.rstrip(b"\n")
                    if line == b"null":
                        break
                    fixture_rows.append(json.loads(line))
                decoded_batch = vectors.decode(header, iter(fixture_rows), decode_basis)
                vector_basises[(book, "scanner_decode")] = decode_basis

                # --- Phase 4: Store apply (OddsStore update) ---
                applied = store.apply(decoded_batch)
                if applied.status != APPLIED:
                    raise RuntimeError(
                        f"Store apply failed for {book} cycle {c}: {applied}"
                    )

                # --- Phase 5: Store changes export + vector round-trip ---
                # Simulate a reader pulling changes via the wire protocol
                changes_batch = store.changes(book, "prematch", store.id, None)
                if changes_batch is not None:
                    export_basis = vector_basises.get((book, "export"), {})
                    export_chunks = list(vectors.encode(changes_batch, export_basis))
                    vector_basises[(book, "export")] = export_basis
                    # Decode the export
                    export_decode_basis = vector_basises.get((book, "export_decode"), {})
                    eh = json.loads(export_chunks[0].rstrip(b"\n"))
                    erows = []
                    for chunk in export_chunks[1:]:
                        line = chunk.rstrip(b"\n")
                        if line == b"null":
                            break
                        erows.append(json.loads(line))
                    vectors.decode(eh, iter(erows), export_decode_basis)
                    vector_basises[(book, "export_decode")] = export_decode_basis

            cycle_wall_ms = (time.perf_counter() - cycle_wall_w0) * 1000.0
            cycle_cpu_ms = (time.process_time() - cycle_cpu_w0) * 1000.0

            rss_current = _current_rss_mib()
            rss_peak = _peak_rss_mib()
            rss_series.append(rss_current)

            # Compute per-cycle checksum (store state after this cycle)
            cycle_checksums = {
                book: store_checksum(stores[book], book, "prematch")
                for book in BOOKMAKERS
            }
            combined = hashlib.sha256(
                json.dumps(cycle_checksums, sort_keys=True).encode()
            ).hexdigest()

            result["cycles_data"].append({
                "cycle": c,
                "kind": "warmup" if is_warmup else "measured",
                "wall_ms": round(cycle_wall_ms, 3),
                "cpu_ms": round(cycle_cpu_ms, 3),
                "rss_current_mib": rss_current,
                "rss_peak_mib": rss_peak,
                "checksum": combined,
                "inventory_size": sum(len(v) for v in current_inventory.values()),
            })

        # Final checksums
        result["checksums"]["final_stores"] = {
            book: store_checksum(stores[book], book, "prematch")
            for book in BOOKMAKERS
        }
        result["checksums"]["final_combined"] = hashlib.sha256(
            json.dumps(result["checksums"]["final_stores"], sort_keys=True).encode()
        ).hexdigest()

        # Aggregate measured cycles only (exclude warmup)
        measured = [d for d in result["cycles_data"] if d["kind"] == "measured"]
        if measured:
            walls = [d["wall_ms"] for d in measured]
            cpus = [d["cpu_ms"] for d in measured]
            result["aggregate"] = {
                "wall_p50_ms": round(_percentile(walls, 0.50), 3),
                "wall_p95_ms": round(_percentile(walls, 0.95), 3),
                "wall_p99_ms": round(_percentile(walls, 0.99), 3),
                "wall_mean_ms": round(sum(walls) / len(walls), 3),
                "cpu_mean_ms": round(sum(cpus) / len(cpus), 3),
                "cpu_total_ms": round(sum(cpus), 3),
                "rss_final_mib": measured[-1]["rss_current_mib"],
                "rss_peak_mib": max(d["rss_peak_mib"] for d in measured),
                "rss_mean_mib": round(sum(d["rss_current_mib"] for d in measured) / len(measured), 2),
                "measured_cycles": len(measured),
            }
        result["rss_series"] = rss_series

    except Exception as e:
        result["error"] = f"{type(e).__name__}: {e}"

    return result


# ---------------------------------------------------------------------------
# Orchestrator: spawns worker subprocesses, collects and compares results
# ---------------------------------------------------------------------------

def _sanitized_env(variant_env: dict[str, str]) -> dict[str, str]:
    """Build a minimal sanitized env for a worker subprocess."""
    clean = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/local/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "PYTHONPATH": str(REPO_ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PHASE_B_LIVE_EXECUTION": "0",
    }
    # Preserve TMPDIR if set and short (for AF_UNIX safety)
    tmpdir = os.environ.get("TMPDIR")
    if tmpdir and len(tmpdir) < 80:
        clean["TMPDIR"] = tmpdir
    clean.update(variant_env)
    return clean


def run_orchestrator(n_per_book: int, cycles: int, warmup_cycles: int,
                     runs: int, seed: int, mutation_rate: float,
                     json_out: str | None, variants_filter: list[str] | None) -> int:
    """Probe variants, spawn workers, collect results, emit comparison."""
    probes = probe_variants()

    # Filter to applicable variants
    applicable = []
    for p in probes:
        if variants_filter and p["variant"] not in variants_filter:
            continue
        applicable.append(p)

    print(f"Platform: {sys.platform} {platform.machine()}", file=sys.stderr)
    print(f"Python: {sys.version.split()[0]}", file=sys.stderr)
    print(f"glibc detected: {_detect_glibc()}", file=sys.stderr)
    print(f"Variant probes:", file=sys.stderr)
    for p in probes:
        status = p["status"]
        reason = p.get("reason", "")
        print(f"  {p['variant']:20s} {status:20s} {reason}", file=sys.stderr)

    runnable = [p for p in applicable if p["status"] == "applicable"]
    if not runnable:
        print("ERROR: No applicable variants to run.", file=sys.stderr)
        return 1

    all_results: list[dict[str, Any]] = []
    for probe in runnable:
        variant = probe["variant"]
        variant_env = VARIANTS[variant]["env"]
        for run_idx in range(runs):
            print(f"Running {variant} (run {run_idx + 1}/{runs})...", file=sys.stderr)
            env = _sanitized_env(variant_env)
            cmd = [
                sys.executable, "-B", str(Path(__file__).resolve()),
                "--worker", "--variant", variant,
                "--n-per-book", str(n_per_book),
                "--cycles", str(cycles),
                "--warmup-cycles", str(warmup_cycles),
                "--seed", str(seed),
                "--mutation-rate", str(mutation_rate),
            ]
            try:
                r = subprocess.run(
                    cmd, env=env, capture_output=True, text=True, timeout=600,
                )
                if r.returncode != 0:
                    print(f"  ERROR rc={r.returncode}: {r.stderr[-500:]}", file=sys.stderr)
                    all_results.append({
                        "variant": variant,
                        "run": run_idx,
                        "error": f"subprocess rc={r.returncode}: {r.stderr[-300:]}",
                    })
                    continue
                # Worker outputs JSON as last line of stdout
                lines = r.stdout.strip().splitlines()
                worker_json = None
                for line in reversed(lines):
                    try:
                        worker_json = json.loads(line)
                        break
                    except json.JSONDecodeError:
                        continue
                if worker_json is None:
                    all_results.append({
                        "variant": variant,
                        "run": run_idx,
                        "error": "no JSON output from worker",
                    })
                    continue
                worker_json["run"] = run_idx
                all_results.append(worker_json)
                agg = worker_json.get("aggregate", {})
                print(f"  wall_p95={agg.get('wall_p95_ms')}ms "
                      f"rss_peak={agg.get('rss_peak_mib')}MiB "
                      f"checksum={worker_json.get('checksums', {}).get('final_combined', '?')[:16]}...",
                      file=sys.stderr)
            except subprocess.TimeoutExpired:
                print(f"  TIMEOUT after 600s", file=sys.stderr)
                all_results.append({
                    "variant": variant, "run": run_idx, "error": "timeout",
                })

    # Build comparison summary
    summary: dict[str, Any] = {
        "benchmark": "allocator_comparison",
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "platform": sys.platform,
        "machine": platform.machine(),
        "python": sys.version,
        "glibc_detected": _detect_glibc(),
        "config": {
            "n_per_book": n_per_book,
            "cycles": cycles,
            "warmup_cycles": warmup_cycles,
            "runs": runs,
            "seed": seed,
            "mutation_rate": mutation_rate,
        },
        "probes": probes,
        "results": all_results,
    }

    # Parity check: all successful runs must have identical final checksums
    checksums_by_variant: dict[str, set[str]] = {}
    for r in all_results:
        if r.get("error"):
            continue
        v = r["variant"]
        fc = r.get("checksums", {}).get("final_combined")
        if fc:
            checksums_by_variant.setdefault(v, set()).add(fc)

    all_checksums = set()
    for v, sums in checksums_by_variant.items():
        all_checksums.update(sums)
    summary["parity"] = {
        "all_identical": len(all_checksums) <= 1,
        "distinct_checksums": len(all_checksums),
        "checksums_by_variant": {
            v: sorted(s) for v, s in checksums_by_variant.items()
        },
    }

    # Comparison table
    comparison = []
    for probe in probes:
        v = probe["variant"]
        variant_runs = [r for r in all_results if r.get("variant") == v and not r.get("error")]
        entry: dict[str, Any] = {
            "variant": v,
            "label": probe["label"],
            "status": probe["status"],
            "reason": probe.get("reason", ""),
        }
        if variant_runs:
            # Aggregate across runs
            p95s = [r["aggregate"]["wall_p95_ms"] for r in variant_runs if "aggregate" in r]
            peaks = [r["aggregate"]["rss_peak_mib"] for r in variant_runs if "aggregate" in r]
            cpus = [r["aggregate"]["cpu_total_ms"] for r in variant_runs if "aggregate" in r]
            entry["runs_ok"] = len(variant_runs)
            entry["wall_p95_ms_mean"] = round(sum(p95s) / len(p95s), 3) if p95s else None
            entry["rss_peak_mib_mean"] = round(sum(peaks) / len(peaks), 2) if peaks else None
            entry["cpu_total_ms_mean"] = round(sum(cpus) / len(cpus), 3) if cpus else None
        else:
            entry["runs_ok"] = 0
        comparison.append(entry)
    summary["comparison"] = comparison

    # Output
    output_json = json.dumps(summary, indent=2, ensure_ascii=False, default=str)
    if json_out:
        Path(json_out).write_text(output_json + "\n", encoding="utf-8")
        print(f"JSON written to {json_out}", file=sys.stderr)

    # Human-readable summary to stdout
    print("\n=== Allocator Comparison Summary ===")
    print(f"Platform: {sys.platform} {platform.machine()}  Python {sys.version.split()[0]}")
    print(f"glibc: {_detect_glibc()}  |  Config: {n_per_book} fixtures/book, "
          f"{cycles} cycles + {warmup_cycles} warmup, {runs} runs, seed={seed}")
    print()
    header = f"{'Variant':<20s} {'Status':<18s} {'p95 ms':>10s} {'RSS peak':>10s} {'CPU tot':>10s} {'Runs':>5s}"
    print(header)
    print("-" * len(header))
    for c in comparison:
        p95 = f"{c.get('wall_p95_ms_mean') or 0:.1f}" if c.get("wall_p95_ms_mean") else "-"
        peak = f"{c.get('rss_peak_mib_mean') or 0:.1f}" if c.get("rss_peak_mib_mean") else "-"
        cpu = f"{c.get('cpu_total_ms_mean') or 0:.0f}" if c.get("cpu_total_ms_mean") else "-"
        print(f"{c['variant']:<20s} {c['status']:<18s} {p95:>10s} {peak:>10s} {cpu:>10s} {c['runs_ok']:>5d}")
    print()
    parity = summary["parity"]
    if parity["all_identical"]:
        print(f"PARITY: OK - all {len(checksums_by_variant)} variants produced identical checksums")
    else:
        print(f"PARITY: FAIL - {parity['distinct_checksums']} distinct checksums across variants!")
        for v, sums in parity["checksums_by_variant"].items():
            print(f"  {v}: {sums}")

    if not json_out:
        print("\n" + output_json)

    return 0 if parity["all_identical"] else 2


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(
        description="Offline allocator comparison for PREMATCH ingestion path",
    )
    ap.add_argument("--worker", action="store_true",
                    help="Run as worker subprocess (internal use)")
    ap.add_argument("--variant", default="default",
                    choices=list(VARIANTS.keys()), help="Variant for worker mode")
    ap.add_argument("--n-per-book", type=int, default=200,
                    help="Fixtures per bookmaker (default: 200)")
    ap.add_argument("--cycles", type=int, default=30,
                    help="Measured cycles (default: 30)")
    ap.add_argument("--warmup-cycles", type=int, default=5,
                    help="Warmup cycles before measurement (default: 5)")
    ap.add_argument("--runs", type=int, default=3,
                    help="Repeated runs per variant (default: 3)")
    ap.add_argument("--seed", type=int, default=42,
                    help="RNG seed for deterministic data (default: 42)")
    ap.add_argument("--mutation-rate", type=float, default=0.10,
                    help="Fraction of fixtures mutated per cycle (default: 0.10)")
    ap.add_argument("--json", dest="json_out", default=None,
                    help="Write machine-readable JSON summary to this path")
    ap.add_argument("--variants", nargs="*", default=None,
                    choices=list(VARIANTS.keys()),
                    help="Run only these variants (default: all applicable)")
    args = ap.parse_args()

    if args.worker:
        result = run_worker(
            args.variant, args.n_per_book, args.cycles,
            args.warmup_cycles, args.seed, args.mutation_rate,
        )
        print(json.dumps(result, ensure_ascii=False, default=str))
        return 0 if result.get("error") is None else 1

    return run_orchestrator(
        args.n_per_book, args.cycles, args.warmup_cycles,
        args.runs, args.seed, args.mutation_rate,
        args.json_out, args.variants,
    )


if __name__ == "__main__":
    sys.exit(main())
