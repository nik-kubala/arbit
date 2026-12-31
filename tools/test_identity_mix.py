"""Offline testy decompozície identity mix; bez siete a produkčných dát."""
from __future__ import annotations

import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


REPO = Path(__file__).resolve().parents[1]
SCRIPT = Path(__file__).with_name("identity_mix.py")


def _load_module():
    if __package__:
        return importlib.import_module(f"{__package__}.identity_mix")
    return importlib.import_module("identity_mix")


def _row(group: str, verified, total) -> dict:
    return {
        "group": group,
        "n_identity_verified": verified,
        "n_all_2leg": total,
        "ignored_private_field": "DO_NOT_EMIT",
    }


def _snapshot(rows: list[dict]) -> dict:
    return {"sport_stats": rows, "extracted_at_utc": "DO_NOT_EMIT"}


def _simpson_before() -> dict:
    return _snapshot([_row("sport-A-private", 81, 90), _row("sport-B-private", 1, 10)])


def _simpson_after() -> dict:
    return _snapshot([_row("sport-A-private", 10, 10), _row("sport-B-private", 18, 90)])


def _run_cli(arguments: list[str], root: Path) -> subprocess.CompletedProcess[str]:
    work = root / "work"
    tmp = root / "tmp"
    work.mkdir(exist_ok=True)
    tmp.mkdir(exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(work),
        "PYTHONPATH": str(REPO),
        "TMPDIR": str(tmp),
        "PHASE_B_LIVE_EXECUTION": "0",
        "live_enabled": "0",
        "AUTO_RELOGIN": "0",
        "COOP": "0",
    }
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPT), *arguments],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


class IdentityMixTests(unittest.TestCase):
    def test_full_snapshot_checks_both_totals_before_selecting_common_sports(self) -> None:
        mix = _load_module()
        before = _snapshot([_row("common", 1, 2)])
        after = _snapshot([_row("common", 1, 2), _row("new", 2, 3)])
        after["scanner_crosscheck"] = {"strict_2leg_sk_episodes": 99}
        after["filter_funnel"] = {
            "strict_2leg_sk_episodes": 5,
            "identity_verified_2leg": 3,
            "publication_verified_2leg": 0,
            "settlement_verified_2leg": 1,
        }
        for wrap in (lambda s: s, lambda s: {"snapshot": s}, lambda s: {"bundle": {"snapshot": s}}):
            payload = wrap(after)
            valid = mix.compare_snapshots(before, payload)
            self.assertEqual(valid["all_group"]["after"]["share_pct"], 60.0)
            self.assertEqual(valid["common_group"]["after"]["share_pct"], 50.0)
            for key, wrong in (("strict_2leg_sk_episodes", 6), ("identity_verified_2leg", 2)):
                with self.subTest(key=key, wrapper=next(iter(payload))):
                    invalid = dict(after, filter_funnel={**after["filter_funnel"], key: wrong})
                    with self.assertRaises(mix.InputError):
                        mix.compare_snapshots(before, wrap(invalid))

    def test_funnel_requires_integer_totals_even_when_counts_are_zero_or_one(self) -> None:
        mix = _load_module()
        snapshot = _snapshot([_row("unknown", 0, 1)])
        counts = {"strict_2leg_sk_episodes": 1, "identity_verified_2leg": 0}
        self.assertEqual(mix.parse_snapshot(dict(snapshot, filter_funnel=counts)), {"unknown": (0, 1)})
        for funnel in (
            None, [], {}, {"strict_2leg_sk_episodes": 1}, {"identity_verified_2leg": 0},
            dict(counts, strict_2leg_sk_episodes=True), dict(counts, identity_verified_2leg=False),
            dict(counts, strict_2leg_sk_episodes=1.0), dict(counts, identity_verified_2leg="0"),
        ):
            with self.subTest(funnel=funnel), self.assertRaises(mix.InputError):
                mix.decompose(dict(snapshot, filter_funnel=funnel), snapshot)

    def test_partial_overlap_can_reverse_only_the_common_change(self) -> None:
        mix = _load_module()
        before = _snapshot([_row("a", 6, 10), _row("b", 2, 10), _row("old", 0, 5)])
        after = _snapshot([_row("b", 1, 8), _row("a", 2, 2), _row("new", 10, 10)])
        result = mix.compare_snapshots(before, after)
        self.assertEqual(result["all_group"]["change_pp"], 33.0)
        common = result["common_group"]
        self.assertEqual(common["group_count"], 2)
        self.assertEqual(common["before"]["share_pct"], 40.0)
        self.assertEqual(common["after"]["share_pct"], 30.0)
        self.assertEqual(common["denominator_coverage"]["before"]["coverage_pct"], 80.0)
        self.assertEqual(common["denominator_coverage"]["after"]["coverage_pct"], 50.0)
        dec = result["decomposition"]
        self.assertEqual(dec["adjusted_after_pct"], 56.25)
        self.assertEqual(dec["within_sport_pp"], 16.25)
        self.assertEqual(dec["sport_mix_pp"], -26.25)
        self.assertEqual(dec["common_change_pp"], -10.0)
        self.assertTrue(dec["sign_reversal"])
        self.assertFalse(dec["sign_reversal_all_group"])

    def test_empty_denominator_has_no_rate_change_or_coverage(self) -> None:
        mix = _load_module()
        for rows in ([], [_row("a", 0, 0)]):
            before = _snapshot(rows)
            before["filter_funnel"] = {"strict_2leg_sk_episodes": 0, "identity_verified_2leg": 0}
            result = mix.compare_snapshots(before, _snapshot([_row("a", 1, 2)]))
            self.assertIsNone(result["all_group"]["before"]["share_pct"])
            self.assertIsNone(result["all_group"]["change_pp"])
            coverage = result["common_group"]["denominator_coverage"]
            self.assertIsNone(coverage["before"]["coverage_pct"])
            self.assertEqual(coverage["after"]["coverage_pct"], 0.0)
            self.assertIsNone(result["decomposition"])

    def test_simpson_decomposition_and_coverage(self) -> None:
        mix = _load_module()
        result = mix.compare_snapshots(_simpson_before(), _simpson_after())

        self.assertAlmostEqual(result["all_group"]["before"]["share_pct"], 82.0)
        self.assertAlmostEqual(result["all_group"]["after"]["share_pct"], 28.0)
        self.assertAlmostEqual(result["all_group"]["change_pp"], -54.0)
        self.assertEqual(result["common_group"]["group_count"], 2)
        self.assertAlmostEqual(result["common_group"]["before"]["share_pct"], 82.0)
        self.assertAlmostEqual(result["common_group"]["after"]["share_pct"], 28.0)
        self.assertAlmostEqual(result["common_group"]["change_pp"], -54.0)
        coverage = result["common_group"]["denominator_coverage"]
        self.assertAlmostEqual(coverage["before"]["coverage_pct"], 100.0)
        self.assertAlmostEqual(coverage["after"]["coverage_pct"], 100.0)

        dec = result["decomposition"]
        self.assertAlmostEqual(dec["adjusted_before_pct"], 82.0)
        self.assertAlmostEqual(dec["adjusted_after_pct"], 92.0)
        self.assertAlmostEqual(dec["within_sport_pp"], 10.0)
        self.assertAlmostEqual(dec["sport_mix_pp"], -64.0)
        self.assertAlmostEqual(dec["common_change_pp"], -54.0)
        self.assertTrue(dec["sign_reversal"])
        self.assertTrue(dec["sign_reversal_all_group"])

    def test_cli_accepts_direct_and_nested_snapshot_without_leaks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            before = root / "before.json"
            after = root / "after.json"
            before.write_text(json.dumps({"snapshot": _simpson_before()}), encoding="utf-8")
            after.write_text(json.dumps(_simpson_after()), encoding="utf-8")
            proc = _run_cli([str(before), str(after)], root)

            self.assertEqual(proc.returncode, 0, "CLI failed")
            result = json.loads(proc.stdout)
            self.assertAlmostEqual(result["decomposition"]["adjusted_after_pct"], 92.0)
            combined = proc.stdout + proc.stderr
            for marker in ("sport-A-private", "sport-B-private", "DO_NOT_EMIT", str(before), str(after)):
                self.assertTrue(marker not in combined, "CLI leaked input data")

    def test_no_common_nonzero_group_has_null_decomposition(self) -> None:
        mix = _load_module()
        before = _snapshot([_row("before-only-private", 1, 2)])
        after = _snapshot([_row("after-only-private", 1, 4)])
        result = mix.compare_snapshots(before, after)

        self.assertIsNone(result["decomposition"])
        self.assertEqual(result["common_group"]["group_count"], 0)
        self.assertIsNone(result["common_group"]["before"]["share_pct"])
        self.assertIsNone(result["common_group"]["after"]["share_pct"])
        self.assertIsNone(result["common_group"]["change_pp"])
        self.assertAlmostEqual(result["all_group"]["before"]["share_pct"], 50.0)
        self.assertAlmostEqual(result["all_group"]["after"]["share_pct"], 25.0)
        coverage = result["common_group"]["denominator_coverage"]
        self.assertAlmostEqual(coverage["before"]["coverage_pct"], 0.0)
        self.assertAlmostEqual(coverage["after"]["coverage_pct"], 0.0)
        serialized = json.dumps(result, ensure_ascii=False)
        self.assertTrue("before-only-private" not in serialized, "group name leaked")
        self.assertTrue("after-only-private" not in serialized, "group name leaked")

    def test_zero_denominators_are_not_common_and_coverage_is_explicit(self) -> None:
        mix = _load_module()
        before = _snapshot([_row("zero-private", 0, 0), _row("common-private", 5, 10)])
        after = _snapshot([_row("zero-private", 10, 10), _row("common-private", 5, 10)])
        result = mix.compare_snapshots(before, after)

        self.assertEqual(result["common_group"]["group_count"], 1)
        self.assertAlmostEqual(result["all_group"]["before"]["share_pct"], 50.0)
        self.assertAlmostEqual(result["all_group"]["after"]["share_pct"], 75.0)
        self.assertAlmostEqual(result["common_group"]["before"]["share_pct"], 50.0)
        self.assertAlmostEqual(result["common_group"]["after"]["share_pct"], 50.0)
        coverage = result["common_group"]["denominator_coverage"]
        self.assertEqual(coverage["before"]["common_n_all_2leg"], 10)
        self.assertEqual(coverage["before"]["total_n_all_2leg"], 10)
        self.assertEqual(coverage["after"]["common_n_all_2leg"], 10)
        self.assertEqual(coverage["after"]["total_n_all_2leg"], 20)
        self.assertAlmostEqual(coverage["after"]["coverage_pct"], 50.0)
        self.assertAlmostEqual(result["decomposition"]["within_sport_pp"], 0.0)
        self.assertAlmostEqual(result["decomposition"]["sport_mix_pp"], 0.0)

    def test_validation_rejects_duplicates_non_integer_and_invalid_counts(self) -> None:
        mix = _load_module()
        cases = [
            [_row("duplicate-private", 1, 1), _row("duplicate-private", 0, 1)],
            [_row("bool-private", True, 1)],
            [_row("float-private", 1.0, 1)],
            [_row("string-private", "1", 1)],
            [_row("negative-private", -1, 1)],
            [_row("negative-total-private", 0, -1)],
            [_row("too-many-private", 2, 1)],
            [_row("missing-private", None, 1)],
            [{"group": "unknown", "n_all_2leg": 1}],
            [_row("", 0, 1)],
        ]
        for index, rows in enumerate(cases):
            with self.subTest(case=index):
                with self.assertRaises(ValueError):
                    mix.parse_snapshot(_snapshot(rows))
        for index, payload in enumerate((None, [], {}, {"snapshot": {}}, {"sport_stats": {}})):
            with self.subTest(payload=index):
                with self.assertRaises(ValueError):
                    mix.parse_snapshot(payload)

    def test_exact_arithmetic_does_not_invent_float_sign_reversal(self) -> None:
        mix = _load_module()
        before = _snapshot([_row("rate-a-private", 1, 3), _row("rate-b-private", 4, 6)])
        after = _snapshot([_row("rate-a-private", 2, 6), _row("rate-b-private", 4, 6)])
        result = mix.compare_snapshots(before, after)
        dec = result["decomposition"]

        self.assertAlmostEqual(dec["within_sport_pp"], 0.0)
        self.assertAlmostEqual(dec["common_change_pp"], -100.0 / 18.0)
        self.assertAlmostEqual(dec["sport_mix_pp"], -100.0 / 18.0)
        self.assertFalse(dec["sign_reversal"])

    def test_reserved_group_labels_are_only_join_keys(self) -> None:
        mix = _load_module()
        rows_before = [
            _row("snapshot", 1, 2),
            _row("bundle", 1, 2),
            _row("sport_stats", 1, 2),
        ]
        rows_after = [
            _row("snapshot", 2, 2),
            _row("bundle", 1, 2),
            _row("sport_stats", 0, 2),
        ]
        result = mix.compare_snapshots(_snapshot(rows_before), _snapshot(rows_after))
        self.assertEqual(result["common_group"]["group_count"], 3)
        self.assertAlmostEqual(result["all_group"]["before"]["share_pct"], 50.0)
        self.assertAlmostEqual(result["all_group"]["after"]["share_pct"], 50.0)

    def test_cli_rejects_bad_input_with_generic_bounded_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            before = root / "private-before.json"
            after = root / "private-after.json"
            before.write_text(json.dumps(_simpson_before()), encoding="utf-8")
            after.write_text(
                json.dumps(_snapshot([
                    _row("duplicate-secret-sport", 1, 1),
                    _row("duplicate-secret-sport", 0, 1),
                ])),
                encoding="utf-8",
            )
            proc = _run_cli([str(before), str(after)], root)

            self.assertNotEqual(proc.returncode, 0)
            combined = proc.stdout + proc.stderr
            for marker in (
                "duplicate-secret-sport", "sport-A-private", "sport-B-private",
                "DO_NOT_EMIT", str(before), str(after),
            ):
                self.assertTrue(marker not in combined, "error leaked input data")
            self.assertLessEqual(len(combined), 500)

    def test_cli_rejects_truncated_bundle_without_emitting_data(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            before = root / "before.json"
            after = root / "after.json"
            before.write_text(json.dumps(_simpson_before()), encoding="utf-8")
            partial = _snapshot([])
            partial["filter_funnel"] = {"strict_2leg_sk_episodes": 100, "identity_verified_2leg": 28}
            after.write_text(json.dumps({"snapshot": partial}), encoding="utf-8")
            proc = _run_cli([str(before), str(after)], root)
            self.assertEqual(proc.returncode, 2)
            self.assertEqual(proc.stdout, "")
            self.assertEqual(proc.stderr, "Chyba: neplatný alebo nečitateľný vstup.\n")

    def test_cli_help_documents_usage_meaning_and_caveats(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proc = _run_cli(["--help"], Path(td))
            self.assertEqual(proc.returncode, 0, "help failed")
            text = proc.stdout.lower()
            self.assertIn("použitie", text)
            self.assertIn("offline", text)
            self.assertIn("nie je", text)
            self.assertIn("prekrý", text)


if __name__ == "__main__":
    unittest.main()
