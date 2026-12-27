"""Offline testy kontroly anotácií: python -m unittest tools.test_pair_consistency."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


def pair(a, b, label):
    return json.dumps({"a": f"left:{a}", "b": f"left:{b}", "label": label, "note": "unused"})


class PairConsistencyTests(unittest.TestCase):
    def run_cli(self, text, expected=0, *, filename="-"):
        result = subprocess.run(
            [sys.executable, "-B", "-m", "tools.pair_consistency", filename],
            input=text, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, expected)
        self.assertNotIn("left:", result.stdout + result.stderr)
        self.assertNotIn("unused", result.stdout + result.stderr)
        if expected == 2:
            self.assertEqual(result.stdout, "")
            self.assertNotIn("Traceback", result.stderr)
            return result.stderr
        self.assertEqual(result.stderr, "")
        return json.loads(result.stdout)

    def test_reverse_labels_cannot_silently_overwrite_each_other(self):
        for labels in [("same", "different"), ("different", "same")]:
            with self.subTest(labels=labels):
                text = pair(1, 2, labels[0]) + "\n\n" + pair(2, 1, labels[1])
                report = self.run_cli(text, 1)
                self.assertEqual(report["conflicts"], 1)
                self.assertEqual(report["examples"], [{"kind": "identity", "lines": [1, 3]}])

    def test_indirect_difference_shows_only_the_relevant_chain(self):
        text = "\n".join([pair(1, 3, "different"), pair(0, 1, "same"), pair(1, 2, "same_swapped"),
                          pair(2, 3, "same"), pair(0, 4, "same")])
        report = self.run_cli(text, 1)
        self.assertEqual(report["examples"], [{"kind": "identity", "lines": [1, 3, 4]}])

    def test_odd_number_of_swaps_is_an_orientation_conflict(self):
        text = "\n".join([pair(2, 1, "same_swapped"), pair(3, 2, "same"), pair(1, 3, "same")])
        report = self.run_cli(text, 1)
        self.assertEqual(report["examples"], [{"kind": "orientation", "lines": [1, 2, 3]}])

    def test_even_swaps_duplicates_and_unsure_do_not_create_conflicts(self):
        text = "\n".join([pair(1, 2, "same_swapped"), pair(2, 3, "same_swapped"), pair(3, 1, "same"),
                          pair(2, 1, "same_swapped"), pair(3, 4, "unsure"), pair(1, 4, "different")])
        report = self.run_cli(text)
        self.assertEqual(report["rows"], 6)
        self.assertEqual(report["duplicates"], 1)
        self.assertEqual(report["unsure"], 1)
        self.assertEqual(report["conflicts"], 0)
        self.assertEqual(report["examples"], [])

    def test_different_is_not_transitive(self):
        self.run_cli("\n".join([pair(1, 2, "different"), pair(2, 3, "different"), pair(1, 3, "same")]))

    def test_read_only_file_and_opaque_native_suffix(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "pairs.jsonl"
            text = pair("a:1", "a:2", "same")
            path.write_text(text, encoding="utf-8")
            report = self.run_cli("", filename=str(path))
            self.assertEqual(report["rows"], 1)
            self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_bad_rows_fail_without_a_partial_report(self):
        for malformed in ("unused", "null", "[]", "{}", pair(1, 2, "unknown"), pair(1, 1, "same"),
                          pair("", 2, "same"), '{"a":1,"b":"left:2","label":"same"}'):
            with self.subTest(row=malformed):
                error = self.run_cli(pair(1, 2, "different") + "\n\n" + malformed, 2)
                self.assertIn("3", error)

    def test_missing_and_empty_files_are_not_clean_evidence(self):
        self.run_cli("\n ", 2)
        error = self.run_cli("", 2, filename="unused/missing.jsonl")
        self.assertTrue(error)

    def test_duplicate_json_field_cannot_replace_the_verdict(self):
        error = self.run_cli('{"a":"left:1","b":"left:2","label":"same","label":"different"}', 2)
        self.assertIn("1", error)

    def test_example_limit_does_not_change_the_total(self):
        text = "\n".join(pair(i, i + 1, label) for i in range(12) for label in ("same", "different"))
        report = self.run_cli(text, 1)
        self.assertEqual(report["conflicts"], 12)
        self.assertEqual(len(report["examples"]), 10)

    def test_long_chain_uses_no_recursion(self):
        text = "\n".join(pair(i, i + 1, "same") for i in range(1500))
        report = self.run_cli(text + "\n" + pair(0, 1500, "different"), 1)
        self.assertEqual(report["examples"][0]["lines"], list(range(1, 1502)))
