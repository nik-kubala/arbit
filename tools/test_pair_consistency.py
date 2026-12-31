"""Offline testy kontroly anotácií: python -m unittest tools.test_pair_consistency."""
import json
import subprocess
import sys
import tempfile
import unittest
from itertools import permutations
from pathlib import Path

from surebet.match_eval import evaluate


def pair(a, b, label, **extra):
    return json.dumps({"a": f"left:{a}", "b": f"left:{b}", "label": label, "note": "unused", **extra})


class PairConsistencyTests(unittest.TestCase):
    def run_cli(self, text, expected=0, *, filename="-", identities=None):
        args = ["--identities", str(identities)] if identities is not None else []
        result = subprocess.run(
            [sys.executable, "-B", "-m", "tools.pair_consistency", filename, *args],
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

    def test_unsure_and_decisive_need_review_even_without_graph_conflicts(self):
        for label in ("same", "same_swapped", "different"):
            for rows in permutations([pair(1, 2, label), pair(2, 1, "unsure")]):
                with self.subTest(label=label, reversed=label in rows[1]):
                    report = self.run_cli("\n\n".join(rows), 1)
                    self.assertEqual(report["conflicts"], 0)
                    self.assertEqual(report["mixed_unsure"], 1)
                    self.assertEqual(report["multiple_sources"], 0)
                    self.assertEqual(report["annotation_examples"], [[1, 3]])

    def test_source_disagreement_is_not_a_duplicate_or_an_extra_graph_edge(self):
        rows = [pair(1, 2, "same", source="unused-a"), pair(2, 1, "same", source="unused-b"),
                pair(2, 1, "same", source="unused-a"), pair(1, 2, "different", source="unused-b")]
        for order in (rows, rows[::-1]):
            report = self.run_cli("\n".join(order), 1)
            self.assertEqual(report["duplicates"], 1)
            self.assertEqual(report["conflicts"], 1)
            self.assertEqual(report["multiple_sources"], 1)
            self.assertEqual(report["mixed_unsure"], 0)
            self.assertEqual(report["ambiguous_pairs"], 1)
        self.run_cli("\n".join(rows[:2]), 1)

    def test_scope_is_optional_and_counts_distinct_pairs_and_missing_endpoints(self):
        rows = [pair(1, 2, "same"), pair(2, 3, "different"), pair(3, 2, "different"),
                pair(3, 4, "unsure")]
        text = "\n".join(rows)
        report = self.run_cli(text)
        self.assertIn("out_of_scope", report)
        self.assertIsNone(report["out_of_scope"])
        with tempfile.TemporaryDirectory() as work:
            ids = Path(work) / "ids.jsonl"
            ids.write_text('{"bookmaker":"left","fixture_id":"1"}\n{"bookmaker":"left","fixture_id":2}')
            report = self.run_cli(text, identities=ids)
            self.assertEqual(report["out_of_scope"], 2)
            self.assertEqual(report["unknown_endpoints"], 2)
            ids.write_text("")
            self.assertEqual(self.run_cli(text, identities=ids)["out_of_scope"], 3)
            ids.write_text('{"bookmaker":"unused"}')
            self.run_cli(text, 2, identities=ids)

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

    def test_graph_uses_the_same_spanning_tree_in_both_orders(self):
        rows = [pair(1, 2, "same"), pair(1, 3, "same"), pair(1, 4, "same"),
                pair(2, 3, "same_swapped"), pair(2, 4, "same_swapped"), pair(3, 4, "same")]
        forward = self.run_cli("\n".join(rows), 1)
        reverse = self.run_cli("\n".join(rows[::-1]), 1)
        self.assertEqual(forward["conflicts"], reverse["conflicts"])
        for order, report in ((rows, forward), (rows[::-1], reverse)):
            for example in report["examples"]:
                self.assertEqual(example["kind"], "orientation")
                self.assertEqual(sum("same_swapped" in order[i - 1] for i in example["lines"]) % 2, 1)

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
                          pair("", 2, "same"), '{"a":1,"b":"left:2","label":"same"}',
                          pair(1, 2, "same", source=[]), pair(1, 2, "same", source=" ")):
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


class EvaluationTests(unittest.TestCase):
    def setUp(self):
        self.ids = [{"bookmaker": book, "fixture_id": "1", "sport": "soccer", "phase": "prematch",
                     "home": "Alpha United", "away": "Beta Town", "start": 1900000000, "start_real": True}
                    for book in ("left", "right", "third")]
        self.first = {"a": "left:1", "b": "right:1", "label": "same", "source": "unused-a"}
        self.reverse = {**self.first, "a": "right:1", "b": "left:1"}

    def test_in_scope_requires_one_verdict_and_source_in_both_orders(self):
        for change in ({"label": "unsure"}, {"label": "different"}, {"label": "same_swapped"},
                       {"source": "unused-b"}, {"source": "unused-b", "label": "unsure"}):
            for rows in permutations([self.first, self.reverse | change]):
                with self.subTest(change=change, reversed=rows[0] != self.first):
                    with self.assertRaisesRegex(ValueError, "ručne") as error:
                        evaluate(self.ids, list(rows))
                    self.assertNotIn("left:", str(error.exception))
                    self.assertNotIn("unused", str(error.exception))

    def test_adjudicated_metrics_are_stable_across_permutations(self):
        rows = [self.first, self.reverse, {"a": "third:1", "b": "left:1", "label": "unsure"},
                {"a": "third:1", "b": "right:1", "label": "different", "source": "manual"}]
        expected = evaluate(self.ids, rows)
        self.assertEqual(expected["overall"]["n_pairs"], 3)
        self.assertEqual(expected["by_source"]["unused-a"]["pairwise"]["tp"], 1)
        self.assertEqual(expected["by_source"]["?"]["pairwise"]["unsure_merged"], 1)
        self.assertEqual(expected["by_source"]["manual"]["pairwise"]["fp"], 1)
        self.assertEqual(set(expected["breakdowns"]["by_decision_tier"]), {"manual", "unused-a"})
        for order in permutations(rows):
            self.assertEqual(evaluate(self.ids, list(order)), expected)

    def test_missing_source_is_a_distinct_default_and_invalid_sources_are_rejected(self):
        no_source = {k: v for k, v in self.first.items() if k != "source"}
        for rows in ([self.first, no_source], [no_source, self.first]):
            with self.assertRaises(ValueError):
                evaluate(self.ids, rows)
        for source in (None, [], " "):
            with self.subTest(source=source), self.assertRaises(ValueError):
                evaluate(self.ids, [self.first | {"source": source}])

    def test_orientation_evidence_order_is_stable(self):
        rows = [self.first | {"b": book + ":1", "label": "same_swapped"} for book in ("right", "third")]
        report = evaluate(self.ids, rows)
        self.assertEqual(len(report["overall"]["orientation"]["wrong"]), 2)
        self.assertEqual(evaluate(self.ids, rows[::-1]), report)

    def test_absent_identities_do_not_enter_evaluation_or_require_adjudication(self):
        missing = [self.first | {"b": "absent:1"}, self.reverse | {"a": "absent:1", "label": "unsure"}]
        self.assertEqual(evaluate(self.ids, missing + [self.first]), evaluate(self.ids, [self.first]))
        self.assertEqual(evaluate([], missing)["by_source"], {})

    def test_out_of_scope_pairs_are_filtered_before_reading_verdicts(self):
        pending = {"a": "absent:1", "b": "left:1"}
        self.assertEqual(evaluate(self.ids, [pending, self.first]), evaluate(self.ids, [self.first]))
        with self.assertRaises(ValueError):
            evaluate(self.ids, [pending | {"a": "right:1"}])

    def test_report_rejects_ambiguous_input_without_overwriting_output(self):
        with tempfile.TemporaryDirectory() as work:
            ids, pairs, out = (Path(work) / name for name in ("ids", "pairs", "out"))
            ids.write_text("\n".join(map(json.dumps, self.ids)))
            out.write_text("original")
            for text in (json.dumps(self.first) + "\n" + json.dumps(self.reverse | {"label": "unsure"}),
                         json.dumps(self.first)[:-1] + ', "source": "unused-b"}'):
                with self.subTest(text=text):
                    pairs.write_text(text)
                    result = subprocess.run(
                        [sys.executable, "-B", "-m", "surebet.match_eval", "report",
                         "-d", f"sample={ids},{pairs}", "-o", str(out)], capture_output=True, timeout=10)
                    self.assertEqual(result.returncode, 2)
                    self.assertEqual(result.stdout, b"")
                    self.assertNotIn(b"unused", result.stderr)
                    self.assertNotIn(b"left:", result.stderr)
                    self.assertNotIn(b"Traceback", result.stderr)
                    self.assertEqual(out.read_text(), "original")
