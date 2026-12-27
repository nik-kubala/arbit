#!/usr/bin/env python3
"""Offline tests for tools/benchmarks/bench_allocator.py.

Run from a temp directory with PYTHONPATH=<repo>:
  python3 -m unittest discover -s <repo>/tools/benchmarks -p "test_bench_allocator.py" -v
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import math
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import bench_allocator as ba  # noqa: E402


class TestSyntheticIdentifiers(unittest.TestCase):
    """Bookmaker identifiers must be synthetic, not real names."""

    def test_bookmakers_are_synthetic(self):
        real_names = {"FortunaSK", "NikeSK", "Tipos", "Synottip", "Stake",
                       "TipsportSK", "MonacoBetSK", "fortuna", "nike", "tipos",
                       "synottip", "stake", "tipsport", "monacobet"}
        for b in ba.BOOKMAKERS:
            self.assertNotIn(b, real_names, f"Real bookmaker name used: {b}")
            self.assertTrue(b.startswith("book-"), f"Not synthetic: {b}")

    def test_bookmaker_count(self):
        self.assertEqual(len(ba.BOOKMAKERS), 5)
        self.assertEqual(len(set(ba.BOOKMAKERS)), 5, "IDs must be unique")


class TestDeterminism(unittest.TestCase):
    def test_same_seed_same_inventory_checksum(self):
        inv1 = ba.generate_inventory(10, seed=42)
        inv2 = ba.generate_inventory(10, seed=42)
        self.assertEqual(ba.inventory_checksum(inv1), ba.inventory_checksum(inv2))

    def test_different_seed_different_checksum(self):
        inv1 = ba.generate_inventory(10, seed=42)
        inv2 = ba.generate_inventory(10, seed=43)
        self.assertNotEqual(ba.inventory_checksum(inv1), ba.inventory_checksum(inv2))

    def test_inventory_counts(self):
        inv = ba.generate_inventory(10, seed=42)
        total = sum(len(v) for v in inv.values())
        self.assertEqual(total, 10 * len(ba.BOOKMAKERS))

    def test_unique_fixture_ids(self):
        inv = ba.generate_inventory(10, seed=42)
        all_ids = set()
        for book, fxs in inv.items():
            for fx in fxs:
                self.assertNotIn(fx.id, all_ids, f"Duplicate ID: {fx.id}")
                all_ids.add(fx.id)


class TestChecksumIncludesSimulatedTimestamps(unittest.TestCase):
    """Checksum must include simulated confirmed/observed data."""

    def test_checksum_includes_confirmed_at(self):
        from surebet.ingestion.contract import Fixture, Market, Selection, OPEN

        sel = Selection(id="s1", name="home", price=2.0, status=OPEN, role="home")
        m = Market(id="m1", name="M", selections=(sel,), type_id="t:0",
                    status=OPEN, observed_at=1000.0, confirmed_at=1000.0)
        fx1 = Fixture(id="f1", name="A - B", sport_raw="soccer",
                      confirmed_at=1000.0, max_age=180.0, markets=(m,),
                      sport="soccer", observed_at=1000.0)
        fx2 = Fixture(id="f1", name="A - B", sport_raw="soccer",
                      confirmed_at=2000.0, max_age=180.0, markets=(m,),
                      sport="soccer", observed_at=1000.0)
        h1 = __import__("hashlib").sha256()
        h2 = __import__("hashlib").sha256()
        ba._feed_fixture(h1, fx1)
        ba._feed_fixture(h2, fx2)
        self.assertNotEqual(h1.hexdigest(), h2.hexdigest(),
                            "confirmed_at change must alter checksum")

    def test_checksum_includes_observed_at(self):
        from surebet.ingestion.contract import Fixture, Market, Selection, OPEN

        sel = Selection(id="s1", name="home", price=2.0, status=OPEN, role="home")
        m1 = Market(id="m1", name="M", selections=(sel,), type_id="t:0",
                     status=OPEN, observed_at=1000.0, confirmed_at=1000.0)
        m2 = Market(id="m1", name="M", selections=(sel,), type_id="t:0",
                     status=OPEN, observed_at=2000.0, confirmed_at=1000.0)
        fx1 = Fixture(id="f1", name="A - B", sport_raw="soccer",
                      confirmed_at=1000.0, max_age=180.0, markets=(m1,),
                      sport="soccer", observed_at=1000.0)
        fx2 = Fixture(id="f1", name="A - B", sport_raw="soccer",
                      confirmed_at=1000.0, max_age=180.0, markets=(m2,),
                      sport="soccer", observed_at=1000.0)
        h1 = __import__("hashlib").sha256()
        h2 = __import__("hashlib").sha256()
        ba._feed_fixture(h1, fx1)
        ba._feed_fixture(h2, fx2)
        self.assertNotEqual(h1.hexdigest(), h2.hexdigest(),
                            "observed_at change must alter checksum")

    def test_checksum_includes_prices(self):
        from surebet.ingestion.contract import Fixture, Market, Selection, OPEN

        s1 = Selection(id="s1", name="home", price=2.0, status=OPEN, role="home")
        s2 = Selection(id="s1", name="home", price=3.0, status=OPEN, role="home")
        m1 = Market(id="m1", name="M", selections=(s1,), type_id="t:0", status=OPEN)
        m2 = Market(id="m1", name="M", selections=(s2,), type_id="t:0", status=OPEN)
        fx1 = Fixture(id="f1", name="A - B", sport_raw="soccer",
                      confirmed_at=0.0, max_age=180.0, markets=(m1,), sport="soccer")
        fx2 = Fixture(id="f1", name="A - B", sport_raw="soccer",
                      confirmed_at=0.0, max_age=180.0, markets=(m2,), sport="soccer")
        h1 = __import__("hashlib").sha256()
        h2 = __import__("hashlib").sha256()
        ba._feed_fixture(h1, fx1)
        ba._feed_fixture(h2, fx2)
        self.assertNotEqual(h1.hexdigest(), h2.hexdigest())


class TestWorkerParity(unittest.TestCase):
    """Worker must produce identical checksums across allocator envs."""

    def _run_worker(self, env_extra: dict[str, str], **kwargs) -> dict:
        env = ba._sanitized_env(env_extra)
        cmd = [sys.executable, "-B",
               str(REPO_ROOT / "tools/benchmarks/bench_allocator.py"),
               "--worker", "--variant", "default",
               "--n-per-book", str(kwargs.get("n", 10)),
               "--cycles", str(kwargs.get("cycles", 3)),
               "--warmup-cycles", str(kwargs.get("warmup", 1)),
               "--seed", str(kwargs.get("seed", 42)),
               "--expiry-cycle", str(kwargs.get("expiry", 0))]
        if kwargs.get("parallel"):
            cmd.extend(["--parallel-lanes", str(kwargs["parallel"])])
        r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0)
        return json.loads(r.stdout)

    def test_default_run_no_error(self):
        result = self._run_worker({})
        self.assertIsNone(result.get("error"))
        self.assertIn("final_combined", result.get("checksums", {}))

    def test_parity_default_vs_malloc(self):
        r1 = self._run_worker({})
        r2 = self._run_worker({"PYTHONMALLOC": "malloc"})
        self.assertIsNone(r1.get("error"))
        self.assertIsNone(r2.get("error"))
        self.assertEqual(r1["checksums"]["final_combined"],
                         r2["checksums"]["final_combined"])

    def test_parity_default_vs_mimalloc(self):
        ok, _ = ba._probe_env({"PYTHONMALLOC": "mimalloc"})
        if not ok:
            self.skipTest("mimalloc not supported")
        r1 = self._run_worker({})
        r2 = self._run_worker({"PYTHONMALLOC": "mimalloc"})
        self.assertEqual(r1["checksums"]["final_combined"],
                         r2["checksums"]["final_combined"])

    def test_per_cycle_checksums_deterministic(self):
        r1 = self._run_worker({})
        r2 = self._run_worker({})
        c1 = [d["checksum"] for d in r1["cycles_data"]]
        c2 = [d["checksum"] for d in r2["cycles_data"]]
        self.assertEqual(c1, c2)

    def test_inventory_match_all_cycles(self):
        """Store inventory must match expected at every cycle."""
        result = self._run_worker({}, n=20, cycles=8, expiry=6)
        self.assertIsNone(result.get("error"))
        for d in result["cycles_data"]:
            self.assertTrue(d["inventory_match"],
                            f"Inventory mismatch at cycle {d['cycle']}: "
                            f"{d['store_counts']}")

    def test_churn_preserves_inventory_count(self):
        """Churn drops and adds equal numbers, count stays stable."""
        result = self._run_worker({}, n=50, cycles=12, expiry=0)
        self.assertIsNone(result.get("error"))
        for d in result["cycles_data"]:
            for book, count in d["store_counts"].items():
                self.assertEqual(count, 50,
                                 f"cycle {d['cycle']} {book}: expected 50, got {count}")

    def test_expiry_recovers_with_snapshot(self):
        """After drop_source, next batch must be SNAPSHOT, not GAP."""
        result = self._run_worker({}, n=20, cycles=6, expiry=4)
        self.assertIsNone(result.get("error"),
                          f"Expiry caused error: {result.get('error')}")
        self.assertTrue(result["aggregate"]["all_inventory_match"])

    def test_parallel_lanes_deterministic(self):
        """Parallel lanes must produce same checksums as serial."""
        r_serial = self._run_worker({}, n=12, cycles=11, expiry=7, parallel=None)
        r_parallel = self._run_worker({}, n=12, cycles=11, expiry=7, parallel=3)
        self.assertIsNone(r_serial.get("error"))
        self.assertIsNone(r_parallel.get("error"))
        self.assertEqual(r_serial["checksums"]["final_combined"],
                          r_parallel["checksums"]["final_combined"],
                          "Parallel lanes must not affect correctness")
        self.assertEqual([d["checksum"] for d in r_serial["cycles_data"]],
                         [d["checksum"] for d in r_parallel["cycles_data"]])

    def test_parallel_work_reaches_two_threads_with_independent_bases(self):
        from surebet.ingestion import vectors

        barrier = threading.Barrier(2, timeout=5)
        bases = {}
        threads = set()
        lock = threading.Lock()
        encode = vectors.encode

        def capture(batch, basis):
            if batch.seq == 1 and batch.bookmaker in ("book-a", "book-b"):
                with lock:
                    threads.add(threading.get_ident())
                    bases[batch.bookmaker] = basis
                barrier.wait()
            yield from encode(batch, basis)

        with patch.object(vectors, "encode", capture):
            result = ba.run_worker("default", 12, 6, 1, 42, .1, 2, 0)
        self.assertIsNone(result["error"])
        self.assertEqual(len(threads), 2)
        self.assertIsNot(bases["book-a"], bases["book-b"])
        for book, basis in bases.items():
            self.assertEqual(len(basis), 12)
            self.assertTrue(all(fid.startswith(book + ":") for fid in basis))
        self.assertEqual(result["cycles_data"][0].get("threads_used"), 2)

    def test_one_generation_and_lazy_decode_on_both_paths(self):
        from surebet.ingestion import vectors

        generated = []
        consumed = []
        generate, encode, decode = ba._gen_fixture, vectors.encode, vectors.decode

        def record(*args):
            fixture = generate(*args)
            generated.append(fixture.id)
            return fixture

        def chunks(batch, basis):
            consumed.append(0)
            for chunk in encode(batch, basis):
                consumed[-1] += 1
                yield chunk

        at_decode = []

        def read(header, rows, basis):
            at_decode.append(consumed[-1])
            return decode(header, rows, basis)

        with patch.object(ba, "_gen_fixture", record), patch.object(vectors, "encode", chunks), \
                patch.object(vectors, "decode", read):
            result = ba.run_worker("default", 4, 1, 1, 42, .1, 1, 0)
        self.assertIsNone(result["error"])
        self.assertEqual(len(generated), 20)
        self.assertEqual(len(set(generated)), 20)
        self.assertEqual(at_decode, [1] * 20, "decode must start after just the header")
        self.assertEqual(consumed[:10], [5] * 10)

    def test_store_checksum_accepts_public_source_views(self):
        from surebet.ingestion.store import OddsStore

        class PublicView:
            sources = OddsStore().sources

        self.assertEqual(ba.store_checksum(PublicView(), "book-a", "prematch"),
                         __import__("hashlib").sha256(b"empty").hexdigest())

    def test_incomplete_export_fails_the_worker(self):
        from surebet.ingestion import vectors
        from dataclasses import replace

        decode = vectors.decode
        calls = 0

        def lose_export_row(*args):
            nonlocal calls
            calls += 1
            batch = decode(*args)
            return replace(batch, fixtures=batch.fixtures[1:]) if calls == 2 else batch

        with patch.object(vectors, "decode", lose_export_row):
            result = ba.run_worker("default", 2, 1, 1, 42, .1, 1, 0)
        self.assertEqual(result["error"], "cycle 0: incomplete_export")

    def test_expiry_tombs_stale_confirmation_then_recovers_same_store_and_cursor(self):
        from surebet.ingestion.contract import SNAPSHOT
        from surebet.ingestion.store import OddsStore

        changes, drop = OddsStore.changes, OddsStore.drop_source
        dropped, reconnected, expired = {}, {}, set()

        def trace(store, book, source, epoch=None, after=None, **kw):
            batch = changes(store, book, source, epoch, after, **kw)
            if batch and batch.removed and batch.fixtures:
                if batch.removed == (batch.fixtures[0].id,):
                    expired.add(book)
            if batch and book in dropped:
                reconnected.setdefault(book, (store is dropped[book], epoch == store.id,
                                               after is not None, batch.kind))
            return batch

        def trace_drop(store, book, source):
            dropped[book] = store
            return drop(store, book, source)

        with patch.object(OddsStore, "changes", trace), patch.object(OddsStore, "drop_source", trace_drop):
            result = ba.run_worker("default", 3, 4, 1, 42, 0, 1, 2)
        self.assertIsNone(result["error"])
        self.assertEqual(set(dropped), set(ba.BOOKMAKERS))
        self.assertEqual(reconnected, {b: (True, True, True, SNAPSHOT) for b in ba.BOOKMAKERS})
        self.assertEqual(expired, set(ba.BOOKMAKERS))

    def test_drop_failure_cannot_be_hidden_by_a_fresh_store(self):
        from surebet.ingestion.store import OddsStore

        with patch.object(OddsStore, "drop_source", return_value=False):
            result = ba.run_worker("default", 2, 2, 1, 42, .1, 1, 1)
        self.assertEqual(result["error"], "expiry 1: drop_failed")

    def test_only_deltas_contribute_to_steady_timings(self):
        result = self._run_worker({}, n=4, warmup=0, cycles=4, expiry=2)
        rows = result["cycles_data"]
        self.assertEqual([r["kind"] for r in rows], ["initial", "measured", "recovery", "measured"])
        agg = result["aggregate"]
        self.assertEqual(agg["measured_cycles"], 2)
        a, b = sorted([rows[1]["wall_ms"], rows[3]["wall_ms"]])
        for key, fraction in [("wall_mean_ms", .5), ("wall_p50_ms", .5),
                              ("wall_p95_ms", .95), ("wall_p99_ms", .99)]:
            self.assertAlmostEqual(agg[key], a * (1 - fraction) + b * fraction, delta=.00051)
        self.assertAlmostEqual(agg["cpu_mean_ms"], (rows[1]["cpu_ms"] + rows[3]["cpu_ms"]) / 2,
                               delta=.00051)
        self.assertEqual(agg["recovery_wall_ms"], rows[2]["wall_ms"])
        self.assertEqual(agg["recovery_cpu_ms"], rows[2]["cpu_ms"])
        self.assertGreaterEqual(agg["expiry_wall_ms"], 0)
        self.assertEqual(agg["rss_after_drop_mib"], result["rss_after_drop_mib"])
        self.assertEqual(agg.get("rss_before_drop_mib"), rows[1]["rss_working_mib"])
        self.assertEqual(agg.get("rss_recovery_mib"), rows[2]["rss_working_mib"])

    def test_expiry_inside_warmup_preserves_requested_delta_count(self):
        run = self._run_worker({}, n=3, cycles=2, warmup=3, expiry=1)
        self.assertEqual([r["kind"] for r in run["cycles_data"]],
                         ["initial", "recovery", "warmup", "measured", "measured"])
        self.assertEqual(run["aggregate"]["measured_cycles"], 2)
        for row in run["cycles_data"][:2]:
            self.assertEqual(row["work"]["mutated"], 0)
            self.assertEqual(row["work"]["snapshot_fixtures"], 15)

    def test_peak_rss_always_gte_working(self):
        """RSS peak must be max(working, ru_maxrss) – never less than working."""
        working = ba._current_rss_mib()
        peak = ba._peak_rss_mib(working)
        if working is not None and peak is not None:
            self.assertGreaterEqual(peak, working,
                                    "peak must be >= working (kernel counters batched)")

    def test_peak_rss_with_none_working(self):
        """Peak with None working should fall back to rusage or None."""
        peak = ba._peak_rss_mib(None)
        self.assertTrue(peak is None or isinstance(peak, float))

    def test_rss_after_drop_recorded(self):
        """rss_after_drop_mib must be recorded at expiry cycle."""
        result = self._run_worker({}, n=20, cycles=6, expiry=4)
        self.assertIsNone(result.get("error"))
        self.assertIsNotNone(result.get("rss_after_drop_mib"),
                              "rss_after_drop_mib must be in result")
        # Also check it's in the expiry cycle entry
        expiry_entries = [d for d in result["cycles_data"]
                          if d.get("rss_after_drop_mib") is not None]
        self.assertEqual(len(expiry_entries), 1,
                         "exactly one cycle should have rss_after_drop_mib")
        self.assertEqual(expiry_entries[0]["cycle"], 4)

    def test_churn_additions_excluded_from_mutation(self):
        """Newly added IDs must not be mutated/confirmed in the same cycle.

        Verifies that churn additions appear in Batch.fixtures but are
        excluded from the changed/confirmed loop.
        """
        result = self._run_worker({}, n=50, cycles=12, expiry=0)
        self.assertIsNone(result.get("error"))
        # All cycles must have inventory match (ID sets compared, not just sizes)
        for d in result["cycles_data"]:
            self.assertTrue(d["inventory_match"],
                            f"cycle {d['cycle']}: inventory mismatch")

        from surebet.ingestion import vectors

        # Exercise both possible branches for every survivor. Inspect the
        # producer batch before a duplicate upsert could mask a changed price.
        original_rng = ba.random.Random
        encode, generate = vectors.encode, ba._gen_fixture

        def rng(seed):
            instance = original_rng(seed)
            if ":mut:" in str(seed):
                instance.random = lambda: .1
            return instance

        for rate in (0., 1.):
            batches, additions = [], {}

            def remember(random, book, uid, now):
                fixture = generate(random, book, uid, now)
                if uid.startswith("churn:"):
                    additions[fixture.id] = fixture
                return fixture

            def capture(batch, basis):
                if batch.seq == 6 and batch.after == 5:
                    batches.append(batch)
                yield from encode(batch, basis)

            with self.subTest(rate=rate), patch.object(ba.random, "Random", rng), \
                    patch.object(ba, "_gen_fixture", remember), patch.object(vectors, "encode", capture):
                run = ba.run_worker("default", 12, 5, 1, 42, rate, 1, 0)
                self.assertIsNone(run["error"])
                self.assertEqual(len(batches), 5)
                self.assertEqual(len(additions), 5)
                for batch in batches:
                    new_id = f"{batch.bookmaker}:churn:{batch.bookmaker}:5:0000"
                    self.assertEqual(batch.removed, (f"{batch.bookmaker}:init:000000",))
                    self.assertEqual([f for f in batch.fixtures if f.id == new_id], [additions[new_id]])
                    self.assertNotIn(new_id, dict(batch.confirmed))
                    self.assertEqual(len(batch.confirmed), 0 if rate else 11)
                    self.assertEqual(len(batch.fixtures), 12 if rate else 1)


class TestProbeClassification(unittest.TestCase):
    """Probe must fail closed and not assume build support implies default."""

    def test_glibc_detection_on_darwin(self):
        if sys.platform == "darwin":
            self.assertFalse(ba._detect_glibc())

    def test_ldd_fallback_does_not_inherit_ambient_settings(self):
        response = subprocess.CompletedProcess([], 0, "ldd (GNU libc)", "")
        with patch.object(sys, "platform", "linux"), \
                patch.object(ba.platform, "libc_ver", return_value=("", "")), \
                patch.dict(os.environ, {"BENCH_UNRELATED": "unset-in-child"}), \
                patch.object(subprocess, "run", return_value=response) as run:
            self.assertTrue(ba._detect_glibc())
        env = run.call_args.kwargs.get("env")
        self.assertIsNotNone(env)
        self.assertNotIn("BENCH_UNRELATED", env)
        self.assertEqual(env["PHASE_B_LIVE_EXECUTION"], "0")

    def test_probe_errors_do_not_echo_interpreter_text(self):
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 1, "", "untrusted diagnostic")):
            ok, reason = ba._probe_env({})
        self.assertFalse(ok)
        self.assertNotIn("untrusted", reason)

    def test_build_flags_do_not_attest_runtime_gil_or_allocator(self):
        env = {"PYTHONMALLOC": "mimalloc", "MALLOC_ARENA_MAX": None}
        for flag, build, gil in ((1, True, None), (0, False, True), (None, None, None)):
            with self.subTest(flag=flag), patch.object(ba.sysconfig, "get_config_var", return_value=flag), \
                    patch.object(sys, "version_info", (3, 13)):
                runtime = ba._runtime("mimalloc", env, 2)
                self.assertIs(runtime["free_threaded_build"], build)
                self.assertIs(runtime["gil_enabled"], gil)
                self.assertTrue(runtime["env_matches_request"])
                self.assertIsNone(runtime["effective_allocator"])

    def test_unknown_ambient_allocator_values_are_not_copied(self):
        with patch.dict(os.environ, {"MALLOC_ARENA_MAX": "untrusted diagnostic"}):
            result = ba.run_worker("default", 1, 1, 1, 1, .1, 1, 0)
        self.assertIsNone(result["error"])
        self.assertNotIn("untrusted", json.dumps(result))

    def test_probe_variants_no_same_as_default(self):
        """same_as_default status must not exist anymore."""
        probes = ba.probe_variants()
        for p in probes:
            self.assertNotEqual(p["status"], "same_as_default",
                                "same_as_default heuristic must be removed")
            self.assertIn(p["status"], ("applicable", "not_applicable",
                                        "not_supported"))

    def test_glibc_variants_not_applicable_on_darwin(self):
        if sys.platform != "darwin":
            self.skipTest("only on Darwin")
        probes = ba.probe_variants()
        by_v = {p["variant"]: p for p in probes}
        for v in ("arena2", "malloc_arena2"):
            self.assertEqual(by_v[v]["status"], "not_applicable")

    def test_invalid_pythonmalloc_rejected(self):
        ok, detail = ba._probe_env({"PYTHONMALLOC": "nonexistent_xyz"})
        self.assertFalse(ok)
        self.assertTrue(detail)

    def test_sanitized_env_on_probes(self):
        """Probes must use sanitized env, not os.environ."""
        env = ba._sanitized_env({"PYTHONMALLOC": "malloc"})
        dangerous = ("SUREBET_BOOKMAKERS_CONFIG", "SUREBET_OWNER_STAKE_FILE",
                     "DATABASE_URL", "SSH_KEY", "PYTHONHOME")
        for var in dangerous:
            self.assertNotIn(var, env)
        self.assertEqual(env.get("PHASE_B_LIVE_EXECUTION"), "0")
        self.assertEqual(env.get("PYTHONMALLOC"), "malloc")

    def test_fail_closed_on_unknown_libc(self):
        """Unknown libc must mark glibc variants not_applicable."""
        # Save original
        orig = ba._detect_glibc
        try:
            ba._detect_glibc = lambda: None  # simulate unknown
            probes = ba.probe_variants()
            by_v = {p["variant"]: p for p in probes}
            for v in ("arena2", "malloc_arena2"):
                self.assertEqual(by_v[v]["status"], "not_applicable")
                self.assertIn("unknown", by_v[v]["reason"].lower())
        finally:
            ba._detect_glibc = orig


class TestRSSMeasurement(unittest.TestCase):
    """RSS returns null when unavailable, not 0 or -1."""

    def test_current_rss_not_negative(self):
        rss = ba._current_rss_mib()
        if rss is not None:
            self.assertGreater(rss, 0)

    def test_peak_rss_not_negative(self):
        rss = ba._peak_rss_mib()
        if rss is not None:
            self.assertGreater(rss, 0)

    def test_rss_types(self):
        """RSS values must be float or None, never int 0 or -1."""
        rss = ba._current_rss_mib()
        self.assertTrue(rss is None or isinstance(rss, float))
        peak = ba._peak_rss_mib()
        self.assertTrue(peak is None or isinstance(peak, float))


class TestCorrectnessGate(unittest.TestCase):
    """Gate fails on worker errors, zero runs, any cycle mismatch."""

    def test_validate_worker_result_catches_error(self):
        err = ba._validate_worker_result({"error": "inventory: ValueError"}, 5)
        self.assertEqual(err, "worker error: inventory: ValueError")

    def test_worker_exception_survives_nonzero_exit_without_free_text(self):
        marker = "untrusted diagnostic" * 100
        out = io.StringIO()
        with patch.object(ba, "generate_inventory", side_effect=ValueError(marker)), \
                patch.object(sys, "argv", ["bench", "--worker"]), contextlib.redirect_stdout(out):
            worker_rc = ba.main()
        self.assertEqual(worker_rc, 1)
        self.assertNotIn(marker, out.getvalue())
        self.assertEqual(json.loads(out.getvalue())["error"], "inventory: ValueError")
        for data, expected in ((out.getvalue(), "inventory: ValueError"),
                               (json.dumps({"error": marker}), "worker failure"),
                               ("", "worker failure")):
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as tmp:
                report = Path(tmp) / "report.json"
                output = io.StringIO()
                worker = subprocess.CompletedProcess([], worker_rc, data, marker)
                with patch.object(ba, "_probe_env", return_value=(True, "ok")), \
                        patch.object(subprocess, "run", return_value=worker), \
                        contextlib.redirect_stderr(output), contextlib.redirect_stdout(output):
                    rc = ba.run_orchestrator(1, 1, 1, 1, 42, .1, 1, 0, str(report), ["default"])
                self.assertEqual(rc, 2)
                text = report.read_text()
                self.assertNotIn("untrusted", text + output.getvalue())
                summary = json.loads(text)
                error = summary["results"][0]["error"]
                self.assertLess(len(error), 100)
                self.assertIn("rc=1", error)
                self.assertIn(expected, error)
                self.assertIn(expected, summary["parity"]["gate_errors"][0])
                self.assertIn(expected, output.getvalue())

    def test_validate_worker_result_catches_missing_checksum(self):
        err = ba._validate_worker_result({"cycles_data": []}, 5)
        self.assertIsNotNone(err)

    def test_validate_worker_result_catches_zero_cycles(self):
        err = ba._validate_worker_result({
            "checksums": {"final_combined": "abc"},
            "cycles_data": [],
        }, 5)
        self.assertIsNotNone(err)
        self.assertIn("zero", err.lower())

    def test_validate_worker_result_catches_zero_measured(self):
        err = ba._validate_worker_result({
            "checksums": {"final_combined": "abc"},
            "cycles_data": [
                {"cycle": 0, "kind": "warmup", "inventory_match": True,
                 "checksum": "abc"},
            ],
            "aggregate": {},
        }, 5)
        self.assertIsNotNone(err)
        self.assertIn("measured", err.lower())

    def test_validate_worker_result_catches_cycle_count_mismatch(self):
        """Expected cycles must match actual measured count."""
        err = ba._validate_worker_result({
            "checksums": {"final_combined": "y"},
            "cycles_data": [
                {"cycle": 0, "kind": "warmup", "inventory_match": True,
                 "checksum": "x"},
                {"cycle": 1, "kind": "measured", "inventory_match": True,
                 "checksum": "y"},
            ],
            "aggregate": {},
            "error": None,
        }, 5)  # expected 5 measured, got 1
        self.assertIsNotNone(err)
        self.assertIn("mismatch", err.lower())

    def test_validate_worker_result_catches_inventory_mismatch(self):
        err = ba._validate_worker_result({
            "checksums": {"final_combined": "y"},
            "cycles_data": [
                {"cycle": 0, "kind": "warmup", "inventory_match": True,
                 "checksum": "x"},
                {"cycle": 1, "kind": "measured", "inventory_match": False,
                 "checksum": "y"},
            ],
            "aggregate": {},
            "error": None,
        }, 1)  # 1 measured cycle expected
        self.assertIsNotNone(err)
        self.assertIn("inventory", err.lower())

    def test_validate_worker_result_accepts_valid(self):
        err = ba._validate_worker_result({
            "checksums": {"final_combined": "y"},
            "cycles_data": [
                {"cycle": 0, "kind": "warmup", "inventory_match": True,
                 "checksum": "x"},
                {"cycle": 1, "kind": "measured", "inventory_match": True,
                 "checksum": "y"},
            ],
            "aggregate": {"wall_p95_ms": 1.0},
            "error": None,
        }, 1, expected_total_cycles=2)
        self.assertIsNone(err)


class TestArgValidation(unittest.TestCase):
    """CLI argument validation rejects invalid values."""

    def _make_args(self, **kwargs) -> argparse.Namespace:
        defaults = {
            "n_per_book": 10, "cycles": 5, "warmup_cycles": 2,
            "runs": 1, "parallel_lanes": 1, "expiry_cycle": 0,
            "mutation_rate": 0.1,
        }
        defaults.update(kwargs)
        return argparse.Namespace(**defaults)

    def test_valid_args_pass(self):
        err = ba._validate_args(self._make_args())
        self.assertIsNone(err)

    def test_zero_n_per_book_rejected(self):
        err = ba._validate_args(self._make_args(n_per_book=0))
        self.assertIsNotNone(err)
        self.assertIn("n-per-book", err)

    def test_negative_n_per_book_rejected(self):
        err = ba._validate_args(self._make_args(n_per_book=-5))
        self.assertIsNotNone(err)

    def test_zero_cycles_rejected(self):
        err = ba._validate_args(self._make_args(cycles=0))
        self.assertIsNotNone(err)
        self.assertIn("cycles", err)

    def test_negative_warmup_rejected(self):
        err = ba._validate_args(self._make_args(warmup_cycles=-1))
        self.assertIsNotNone(err)
        self.assertIn("warmup", err)

    def test_zero_runs_rejected(self):
        err = ba._validate_args(self._make_args(runs=0))
        self.assertIsNotNone(err)
        self.assertIn("runs", err)

    def test_zero_parallel_lanes_rejected(self):
        err = ba._validate_args(self._make_args(parallel_lanes=0))
        self.assertIsNotNone(err)
        self.assertIn("parallel-lanes", err)

    def test_negative_parallel_lanes_rejected(self):
        err = ba._validate_args(self._make_args(parallel_lanes=-2))
        self.assertIsNotNone(err)

    def test_negative_expiry_rejected(self):
        err = ba._validate_args(self._make_args(expiry_cycle=-1))
        self.assertIsNotNone(err)
        self.assertIn("expiry", err)

    def test_expiry_beyond_total_rejected(self):
        err = ba._validate_args(self._make_args(
            expiry_cycle=100, warmup_cycles=2, cycles=5))
        self.assertIsNotNone(err)
        self.assertIn("expiry", err)

    def test_nan_mutation_rate_rejected(self):
        err = ba._validate_args(self._make_args(mutation_rate=float("nan")))
        self.assertIsNotNone(err)
        self.assertIn("mutation", err)

    def test_inf_mutation_rate_rejected(self):
        err = ba._validate_args(self._make_args(mutation_rate=float("inf")))
        self.assertIsNotNone(err)

    def test_negative_mutation_rate_rejected(self):
        err = ba._validate_args(self._make_args(mutation_rate=-0.1))
        self.assertIsNotNone(err)

    def test_mutation_rate_above_one_rejected(self):
        err = ba._validate_args(self._make_args(mutation_rate=1.5))
        self.assertIsNotNone(err)

    def test_mutation_rate_zero_ok(self):
        err = ba._validate_args(self._make_args(mutation_rate=0.0))
        self.assertIsNone(err)

    def test_mutation_rate_one_ok(self):
        err = ba._validate_args(self._make_args(mutation_rate=1.0))
        self.assertIsNone(err)

    def test_direct_calls_reject_bad_config_before_work(self):
        with patch.object(ba, "_probe_env", side_effect=AssertionError), \
                patch.object(ba, "generate_inventory", side_effect=AssertionError):
            for value in (0, True, 1.5, "1"):
                with self.subTest(value=value):
                    result = ba.run_worker("default", value, 2, 1, 1, .1, 1, 0)
                    self.assertIn("n-per-book", result["error"])
            self.assertIn("variant", ba.run_worker("bad", 1, 1, 1, 1, .1, 1, 0)["error"])
            for runs, variants in [(0, None), (1, []), (1, ["bad"]), (1, ["default"] * 2)]:
                with self.subTest(runs=runs, variants=variants):
                    self.assertEqual(ba.run_orchestrator(1, 2, 1, runs, 1, .1, 1, 0,
                                                         None, variants), 1)

    def test_snapshot_only_measurement_rejected_before_launch(self):
        for warmup, expiry in [(0, 0), (1, 1)]:
            with self.subTest(warmup=warmup, expiry=expiry):
                args = self._make_args(cycles=1, warmup_cycles=warmup, expiry_cycle=expiry)
                self.assertIn("delta", ba._validate_args(args))

    def test_invalid_report_target_rejected_before_probing(self):
        with patch.object(ba, "probe_variants", side_effect=AssertionError("unexpected work")):
            for value in (True, [], "", "bad\0path"):
                with self.subTest(value_type=type(value).__name__):
                    self.assertEqual(ba.run_orchestrator(1, 2, 1, 1, 42, .1, 1, 0,
                                                         value, ["default"]), 1)


class TestValidateWorkerResultHardened(unittest.TestCase):
    """_validate_worker_result rejects malformed input cleanly, never raises."""

    def _valid_result(self) -> dict:
        return {
            "variant": "default",
            "checksums": {"final_combined": "abc123"},
            "cycles_data": [
                {"cycle": 0, "kind": "warmup", "inventory_match": True,
                 "checksum": "x0"},
                {"cycle": 1, "kind": "measured", "inventory_match": True,
                 "checksum": "abc123"},
            ],
            "aggregate": {"wall_p95_ms": 1.0},
            "error": None,
        }

    def test_non_dict_rejected(self):
        err = ba._validate_worker_result("not a dict", 1)
        self.assertIsNotNone(err)
        self.assertIn("not a dict", err)

    def test_none_rejected(self):
        err = ba._validate_worker_result(None, 1)
        self.assertIsNotNone(err)

    def test_list_rejected(self):
        err = ba._validate_worker_result([1, 2, 3], 1)
        self.assertIsNotNone(err)

    def test_non_dict_cycle_entry_rejected(self):
        r = self._valid_result()
        r["cycles_data"][0] = "not a dict"
        err = ba._validate_worker_result(r, 1)
        self.assertIsNotNone(err)
        self.assertIn("not a dict", err)

    def test_non_int_cycle_index_rejected(self):
        r = self._valid_result()
        r["cycles_data"][0]["cycle"] = "zero"
        err = ba._validate_worker_result(r, 1)
        self.assertIsNotNone(err)
        self.assertIn("non-int", err)

    def test_bool_or_unordered_cycle_and_truthy_inventory_rejected(self):
        for field, value in [("cycle", False), ("inventory_match", "false"),
                             ("inventory_match", 1), ("kind", "unexpected")]:
            with self.subTest(field=field, value=value):
                result = self._valid_result()
                result["cycles_data"][0][field] = value
                self.assertIsNotNone(ba._validate_worker_result(result, 1))
        result = self._valid_result()
        result["cycles_data"][0]["cycle"], result["cycles_data"][1]["cycle"] = 1, 0
        self.assertIsNotNone(ba._validate_worker_result(result, 1))

    def test_bad_metrics_rejected_before_comparison(self):
        for field in ("wall_p95_ms", "rss_working_final_mib", "rss_peak_mib",
                      "wall_p99_ms", "cpu_mean_ms", "rss_after_drop_mib"):
            for value in ("1", True, [], {}, -1, math.inf, math.nan, 10**400):
                with self.subTest(field=field, value_type=type(value).__name__):
                    result = self._valid_result()
                    result["aggregate"][field] = value
                    self.assertIsNotNone(ba._validate_worker_result(result, 1))

    def test_bad_cycle_metrics_and_conflicting_aggregate_are_rejected(self):
        for field, value in [("wall_ms", []), ("cpu_ms", True), ("rss_peak_mib", math.nan),
                             ("threads_used", False), ("threads_used", 0)]:
            with self.subTest(field=field):
                result = self._valid_result()
                result["cycles_data"][1][field] = value
                self.assertIsNotNone(ba._validate_worker_result(result, 1))
        for field, value in [("measured_cycles", True), ("measured_cycles", 2),
                             ("all_inventory_match", "true"), ("all_inventory_match", False)]:
            with self.subTest(field=field):
                result = self._valid_result()
                result["aggregate"][field] = value
                self.assertIsNotNone(ba._validate_worker_result(result, 1))

    def test_duplicate_cycle_index_rejected(self):
        r = self._valid_result()
        r["cycles_data"][1]["cycle"] = 0  # duplicate of cycle 0
        err = ba._validate_worker_result(r, 1)
        self.assertIsNotNone(err)
        self.assertIn("duplicate", err)

    def test_missing_cycle_index_rejected(self):
        r = self._valid_result()
        r["cycles_data"][1]["cycle"] = 5  # gap: 0, 5 instead of 0, 1
        err = ba._validate_worker_result(r, 1)
        self.assertIsNotNone(err)
        self.assertIn("sequential", err)

    def test_empty_cycle_checksum_rejected(self):
        r = self._valid_result()
        r["cycles_data"][0]["checksum"] = ""
        err = ba._validate_worker_result(r, 1)
        self.assertIsNotNone(err)
        self.assertIn("empty", err)

    def test_missing_cycle_checksum_rejected(self):
        r = self._valid_result()
        del r["cycles_data"][0]["checksum"]
        err = ba._validate_worker_result(r, 1)
        self.assertIsNotNone(err)

    def test_wrong_variant_rejected(self):
        r = self._valid_result()
        err = ba._validate_worker_result(r, 1, expected_variant="mimalloc")
        self.assertIsNotNone(err)
        self.assertIn("variant", err)

    def test_correct_variant_accepted(self):
        r = self._valid_result()
        err = ba._validate_worker_result(r, 1, expected_variant="default")
        self.assertIsNone(err)

    def test_final_vs_last_checksum_mismatch_rejected(self):
        r = self._valid_result()
        r["checksums"]["final_combined"] = "different_from_last"
        err = ba._validate_worker_result(r, 1)
        self.assertIsNotNone(err)
        self.assertIn("final_combined", err)

    def test_non_dict_checksums_rejected(self):
        r = self._valid_result()
        r["checksums"] = "not a dict"
        err = ba._validate_worker_result(r, 1)
        self.assertIsNotNone(err)

    def test_non_list_cycles_data_rejected(self):
        r = self._valid_result()
        r["cycles_data"] = "not a list"
        err = ba._validate_worker_result(r, 1)
        self.assertIsNotNone(err)

    def test_non_dict_aggregate_rejected(self):
        r = self._valid_result()
        r["aggregate"] = "not a dict"
        err = ba._validate_worker_result(r, 1)
        self.assertIsNotNone(err)

    def test_valid_result_accepted(self):
        r = self._valid_result()
        err = ba._validate_worker_result(r, 1, expected_total_cycles=2,
                                          expected_variant="default")
        self.assertIsNone(err)


class TestOrchestratorRunner(unittest.TestCase):
    def test_selected_variants_and_effective_settings_reported_conservatively(self):
        # Force only the platform classifier: arena2 may be accepted but
        # ignored. Even two successful real CPython runs prove no difference.
        with tempfile.TemporaryDirectory() as tmpdir, \
                patch.object(ba, "_detect_glibc", return_value=True) as detect, \
                patch.object(ba, "_probe_env", wraps=ba._probe_env) as probe:
            path = Path(tmpdir) / "summary.json"
            rc = ba.run_orchestrator(3, 4, 1, 1, 42, .1, 2, 2, str(path), ["default", "arena2"])
            summary = json.loads(path.read_text())
        self.assertEqual(rc, 0)
        self.assertEqual(detect.call_count, 1)
        self.assertEqual(probe.call_count, 2)
        self.assertEqual(summary["config"]["variants_filter"], ["default", "arena2"])
        by_key = {p["variant"]: p for p in summary["comparison"]}
        self.assertEqual(by_key["mimalloc"]["status"], "filtered_out")
        self.assertTrue(summary["parity"]["cross_variant"])
        self.assertFalse(summary["parity"]["cross_allocator"])
        self.assertEqual(summary["parity"]["cycle_checksum_count"], 5)
        for result in summary["results"]:
            runtime = result["runtime"]
            self.assertIsNone(runtime["effective_allocator"])
            self.assertIsNone(runtime["effective_arena_max"])
            self.assertIn(runtime["gil_enabled"], (True, False, None))
            self.assertIn(runtime["free_threaded_build"], (True, False, None))
            self.assertEqual(runtime["requested_env"], ba.VARIANTS[result["variant"]]["env"])
            self.assertTrue(runtime["env_matches_request"])
            self.assertIn(runtime["max_threads_used_per_cycle"], (1, 2))
            self.assertEqual(result["aggregate"]["measured_cycles"], 3)
            for key in ("wall_p99_ms", "cpu_mean_ms", "rss_after_drop_mib", "recovery_wall_ms"):
                self.assertEqual(by_key[result["variant"]][key + "_mean"], result["aggregate"][key])

    def test_unavailable_selection_reports_no_success(self):
        with tempfile.TemporaryDirectory() as tmpdir, patch.object(ba, "_detect_glibc", return_value=None):
            path = Path(tmpdir) / "summary.json"
            rc = ba.run_orchestrator(3, 4, 1, 1, 42, .1, 1, 2, str(path), ["arena2"])
            self.assertEqual(rc, 1)
            self.assertTrue(path.is_file())
            summary = json.loads(path.read_text())
            self.assertFalse(summary["parity"]["all_identical"])
            self.assertEqual(summary["results"], [])

    def test_short_cli_defaults_allow_clean_json_on_stdout(self):
        r = subprocess.run([sys.executable, "-B", ba.__file__, "--n-per-book", "2",
                            "--cycles", "2", "--runs", "1", "--variants", "default"],
                           env=ba._sanitized_env(), text=True, capture_output=True, timeout=30)
        self.assertEqual(r.returncode, 0)
        summary = json.loads(r.stdout)
        self.assertEqual(summary["config"]["expiry_cycle"], 0)
        self.assertEqual(summary["results"][0]["aggregate"]["measured_cycles"], 2)
        self.assertIn("single run", r.stderr)

    def test_wrong_env_phase_or_metrics_cannot_claim_parity(self):
        result = ba.run_worker("default", 2, 3, 1, 42, .1, 1, 2)
        for key in ("env", "phase", "aggregate", "metric", "thread", "config"):
            record = json.loads(json.dumps(result))
            if key == "env":
                record["env"]["PYTHONMALLOC"] = "malloc"
            elif key == "phase":
                record["cycles_data"][2]["kind"] = "warmup"
            elif key == "aggregate":
                record["aggregate"] = {}
            elif key == "metric":
                record["aggregate"]["wall_p95_ms"] = ["bad"]
            elif key == "thread":
                record["cycles_data"][0]["threads_used"] = True
            else:
                record["config"]["parallel_lanes"] = 2
            worker = subprocess.CompletedProcess([], 0, json.dumps(record), "")
            with self.subTest(key=key), tempfile.TemporaryDirectory() as tmpdir, \
                    patch.object(subprocess, "run", return_value=worker):
                path = Path(tmpdir) / "summary.json"
                rc = ba.run_orchestrator(2, 3, 1, 1, 42, .1, 1, 2, str(path), ["default"])
                self.assertEqual(rc, 2)
                self.assertFalse(json.loads(path.read_text())["parity"]["all_identical"])

    def test_orchestrator_small_run(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            json_path = os.path.join(tmpdir, "result.json")
            rc = ba.run_orchestrator(
                n_per_book=5, cycles=2, warmup_cycles=1, runs=1,
                seed=42, mutation_rate=0.1, parallel_lanes=1,
                expiry_cycle=0, json_out=json_path,
                variants_filter=["default"],
            )
            self.assertEqual(rc, 0)
            with open(json_path) as f:
                summary = json.load(f)
            self.assertTrue(summary["parity"]["all_identical"])
            self.assertFalse(summary["parity"]["cross_allocator"],
                             "Single variant must not claim cross-allocator parity")

    def test_orchestrator_detects_single_variant(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            json_path = os.path.join(tmpdir, "result.json")
            ba.run_orchestrator(
                n_per_book=5, cycles=2, warmup_cycles=1, runs=1,
                seed=42, mutation_rate=0.1, parallel_lanes=1,
                expiry_cycle=0, json_out=json_path,
                variants_filter=["default"],
            )
            with open(json_path) as f:
                summary = json.load(f)
            self.assertEqual(len(summary["parity"]["successful_variants"]), 1)
            self.assertFalse(summary["parity"]["cross_allocator"])

    def test_orchestrator_handles_malformed_worker_json(self):
        """Orchestrator must handle malformed worker output without exceptions.

        Table-driven: each case mocks subprocess.run to return malformed
        JSON and asserts the orchestrator returns nonzero rc without raising.
        """
        from unittest.mock import patch, MagicMock

        cases = [
            ("empty_list", "[]"),
            ("empty_dict", "{}"),
            ("missing_variant", json.dumps({
                "checksums": {"final_combined": "abc"},
                "cycles_data": [
                    {"cycle": 0, "kind": "measured", "inventory_match": True,
                     "checksum": "abc"},
                ],
                "aggregate": {},
                "error": None,
            })),
            ("invalid_aggregate", json.dumps({
                "variant": "default",
                "checksums": {"final_combined": "abc"},
                "cycles_data": [
                    {"cycle": 0, "kind": "measured", "inventory_match": True,
                     "checksum": "abc"},
                ],
                "aggregate": "not a dict",
                "error": None,
            })),
            ("non_dict_json", '"just a string"'),
            ("list_of_lists", "[[1, 2], [3, 4]]"),
        ]

        for name, stdout in cases:
            with self.subTest(case=name):
                mock_result = MagicMock()
                mock_result.returncode = 0
                mock_result.stdout = stdout
                mock_result.stderr = ""

                with tempfile.TemporaryDirectory() as tmpdir:
                    json_path = os.path.join(tmpdir, "result.json")
                    with patch("subprocess.run", return_value=mock_result):
                        rc = ba.run_orchestrator(
                            n_per_book=5, cycles=2, warmup_cycles=1, runs=1,
                            seed=42, mutation_rate=0.1, parallel_lanes=1,
                            expiry_cycle=0, json_out=json_path,
                            variants_filter=["default"],
                        )
                    # Must return nonzero (gate failure), not raise
                    self.assertNotEqual(rc, 0,
                                        f"case {name}: expected nonzero rc")
                    # JSON output must still be written
                    self.assertTrue(os.path.exists(json_path),
                                    f"case {name}: JSON not written")
                    with open(json_path) as f:
                        summary = json.load(f)
                    self.assertFalse(summary["parity"]["all_identical"],
                                     f"case {name}: parity should be False")
                    self.assertTrue(len(summary["parity"]["gate_errors"]) > 0,
                                    f"case {name}: expected gate errors")


if __name__ == "__main__":
    unittest.main()
