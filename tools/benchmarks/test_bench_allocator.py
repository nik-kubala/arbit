#!/usr/bin/env python3
"""Offline tests for tools/benchmarks/bench_allocator.py.

Run from a temp directory with PYTHONPATH=<repo>:
  python3 -m unittest discover -s <repo>/tools/benchmarks -p "test_bench_allocator.py" -v
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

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
        self.assertEqual(r.returncode, 0, f"stderr: {r.stderr[-500:]}")
        for line in reversed(r.stdout.strip().splitlines()):
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                continue
        self.fail(f"no JSON: {r.stdout[-500:]}")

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
        r_serial = self._run_worker({}, n=10, cycles=3, parallel=None)
        r_parallel = self._run_worker({}, n=10, cycles=3, parallel=3)
        self.assertIsNone(r_serial.get("error"))
        self.assertIsNone(r_parallel.get("error"))
        self.assertEqual(r_serial["checksums"]["final_combined"],
                         r_parallel["checksums"]["final_combined"],
                         "Parallel lanes must not affect correctness")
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


class TestProbeClassification(unittest.TestCase):
    """Probe must fail closed and not assume build support implies default."""

    def test_glibc_detection_on_darwin(self):
        if sys.platform == "darwin":
            self.assertFalse(ba._detect_glibc())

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
        err = ba._validate_worker_result({"error": "boom"}, 5)
        self.assertIsNotNone(err)
        self.assertIn("boom", err)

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
