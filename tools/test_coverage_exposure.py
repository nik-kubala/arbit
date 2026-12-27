"""Testy offline nástroja tools/coverage_exposure.py – stdlib, bez siete, len syntetické dáta.

Spustenie z dočasného cwd s PYTHONPATH=<repo> (viď .opencode/skills/offline-verification/SKILL.md):
    python3.13 -B <repo>/tools/test_coverage_exposure.py
Obsahuje aj reálne CLI testy cez subprocess: exit kódy, ohraničené chybové hlásenia
bez echo surových hodnôt a ciest, limit dôkazných zoznamov.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import coverage_exposure as cx

TOOL = Path(__file__).resolve().parent / "coverage_exposure.py"


def _g(sport, key, families):
    return {"sport": sport, "key": key, "families": list(families), "pairs": {}}


def _books(*families):
    return {f"book{i}": {"bookmaker": f"Book{i}", "family": fam, "rows": 1, "errors": []}
            for i, fam in enumerate(families)}


def _math_export():
    """#1 krehká (2 rodiny), #2 robustná (3), #3 krehká (2), #4 robustná (4); books navyše Echo mimo skupín."""
    groups = [
        _g("soccer", "h2h", ["Alpha", "Bravo"]),
        _g("soccer", "totals", ["Alpha", "Bravo", "Charlie"]),
        _g("tennis", "h2h", ["Bravo", "Charlie"]),
        _g("soccer", "ah", ["Alpha", "Bravo", "Charlie", "Delta"]),
    ]
    return {"books": _books("Alpha", "Bravo", "Charlie", "Delta", "Echo"), "groups": groups}


class ValidateTests(unittest.TestCase):
    def test_valid_export_passes(self):
        groups, fams, book_fams, total = cx.validate(_math_export())
        self.assertEqual(len(groups), 4)
        self.assertEqual(fams, ["Alpha", "Bravo", "Charlie", "Delta"])
        self.assertEqual(book_fams, {"Alpha", "Bravo", "Charlie", "Delta", "Echo"})
        self.assertEqual(total, 5)
        self.assertEqual([g["sport"] for g in groups], ["soccer", "soccer", "tennis", "soccer"])

    def test_top_level_must_be_object(self):
        for bad in ([], "x", 1, None, 3.5):
            with self.subTest(bad=bad), self.assertRaises(cx.ExportError):
                cx.validate(bad)

    def test_missing_or_wrong_books_and_groups(self):
        for bad in ({"groups": []}, {"books": {}}, {"books": [], "groups": []},
                    {"books": {}, "groups": {}}, {"books": {}, "groups": None}):
            with self.subTest(bad=bad), self.assertRaises(cx.ExportError):
                cx.validate(bad)

    def test_empty_groups_rejected(self):
        with self.assertRaises(cx.ExportError):
            cx.validate({"books": _books("Alpha"), "groups": []})

    def test_group_shape(self):
        mutations = (
            lambda g: g.update(sport=1),
            lambda g: g.update(sport=""),
            lambda g: g.update(key=None),
            lambda g: g.update(key=""),
            lambda g: g.update(families="Alpha"),
            lambda g: g.update(families=[]),
            lambda g: g.update(families=["Alpha"]),
            lambda g: g.update(families=["Alpha", 1]),
            lambda g: g.update(families=["Alpha", ""]),
            lambda g: g.pop("sport"),
            lambda g: g.pop("key"),
            lambda g: g.pop("families"),
        )
        for mutate in mutations:
            data = _math_export()
            mutate(data["groups"][0])
            with self.subTest(mutate=mutate), self.assertRaises(cx.ExportError):
                cx.validate(data)
        data = _math_export()
        data["groups"][0] = "nie objekt"
        with self.assertRaises(cx.ExportError):
            cx.validate(data)

    def test_duplicate_family_within_group(self):
        data = _math_export()
        data["groups"][0]["families"] = ["Alpha", "Alpha", "Bravo"]
        with self.assertRaises(cx.ExportError):
            cx.validate(data)

    def test_duplicate_groups_rejected_same_key_other_sport_ok(self):
        data = _math_export()
        data["groups"].append(_g("soccer", "h2h", ["Charlie", "Delta"]))
        with self.assertRaises(cx.ExportError):
            cx.validate(data)
        data = _math_export()
        data["groups"].append(_g("icehockey", "h2h", ["Charlie", "Delta"]))
        groups, *_ = cx.validate(data)
        self.assertEqual(len(groups), 5)

    def test_incomplete_export_with_book_errors_rejected(self):
        data = _math_export()
        data["books"]["book0"]["errors"] = ["zdroj zlyhal"]
        with self.assertRaises(cx.ExportError):
            cx.validate(data)

    def test_book_entry_shape(self):
        for bad_entry in ("x", {"family": "Alpha"}, {"family": "", "errors": []},
                          {"family": "Alpha", "errors": "x"}, {"errors": []}):
            books = _books("Alpha", "Bravo")
            books["book9"] = bad_entry
            with self.subTest(bad=bad_entry), self.assertRaises(cx.ExportError):
                cx.validate({"books": books, "groups": [_g("s", "k", ["Alpha", "Bravo"])]})

    def test_group_family_must_exist_in_books(self):
        data = _math_export()
        data["groups"][0]["families"] = ["Alpha", "Zeta"]
        with self.assertRaises(cx.ExportError):
            cx.validate(data)

    def test_error_messages_bounded_and_without_echo(self):
        sentinel = "SENTINEL-VALUE-123"
        data = {"books": _books("Alpha", "Bravo"),
                "groups": [_g("soccer", "h2h", ["Alpha", sentinel, sentinel])]}
        with self.assertRaises(cx.ExportError) as cm:
            cx.validate(data)
        self.assertLessEqual(len(str(cm.exception)), 200)
        self.assertNotIn(sentinel, str(cm.exception))
        data = {"books": _books("Alpha", "Bravo"),
                "groups": [_g("soccer", "h2h", ["Alpha", sentinel])]}
        with self.assertRaises(cx.ExportError) as cm:
            cx.validate(data)
        self.assertNotIn(sentinel, str(cm.exception))
        self.assertLessEqual(len(str(cm.exception)), 200)


class AnalyzeTests(unittest.TestCase):
    def _report(self, data=None, max_evidence=cx.DEFAULT_MAX_EVIDENCE):
        data = _math_export() if data is None else data
        groups, fams, book_fams, total = cx.validate(data)
        return cx.analyze(groups, fams, book_fams, total, max_evidence=max_evidence)

    def test_global_counts(self):
        r = self._report()
        self.assertEqual(r["schema"], "coverage-exposure/1")
        self.assertEqual(r["global"]["groups_total"], 4)
        self.assertEqual(r["global"]["robust_3plus"], 2)
        self.assertEqual(r["global"]["fragile_exactly_2"], 2)
        self.assertEqual(r["global"]["by_family_count"], {"2": 2, "3": 1, "4": 1})
        self.assertEqual(r["input"]["books_total"], 5)
        self.assertEqual(r["input"]["families_in_groups"], 4)
        self.assertEqual(r["input"]["families_in_books_not_in_groups"], 1)

    def test_counterfactual_per_family(self):
        r = self._report()
        self.assertEqual([f["ref"] for f in r["families"]], ["F1", "F2", "F3", "F4"])
        fam = {f["ref"]: f for f in r["families"]}
        a = fam["F1"]  # Alpha: #1(2), #2(3), #4(4)
        self.assertEqual(a["groups_containing"], 3)
        self.assertEqual(a["drop_below_2"], {"count": 1, "groups": [1], "truncated": False})
        self.assertEqual(a["become_fragile_3to2"], {"count": 1, "groups": [2], "truncated": False})
        self.assertEqual(a["remain_at_least_2"], 3)
        self.assertEqual(a["remain_robust_3plus"], 1)
        b = fam["F2"]  # Bravo: #1(2), #2(3), #3(2), #4(4)
        self.assertEqual(b["groups_containing"], 4)
        self.assertEqual(b["drop_below_2"], {"count": 2, "groups": [1, 3], "truncated": False})
        self.assertEqual(b["become_fragile_3to2"], {"count": 1, "groups": [2], "truncated": False})
        self.assertEqual(b["remain_at_least_2"], 2)
        self.assertEqual(b["remain_robust_3plus"], 1)
        c = fam["F3"]  # Charlie: #2(3), #3(2), #4(4)
        self.assertEqual(c["drop_below_2"], {"count": 1, "groups": [3], "truncated": False})
        self.assertEqual(c["become_fragile_3to2"], {"count": 1, "groups": [2], "truncated": False})
        self.assertEqual(c["remain_at_least_2"], 3)
        self.assertEqual(c["remain_robust_3plus"], 1)
        d = fam["F4"]  # Delta: len #4(4)
        self.assertEqual(d["groups_containing"], 1)
        self.assertEqual(d["drop_below_2"], {"count": 0, "groups": [], "truncated": False})
        self.assertEqual(d["become_fragile_3to2"], {"count": 0, "groups": [], "truncated": False})
        self.assertEqual(d["remain_at_least_2"], 4)
        self.assertEqual(d["remain_robust_3plus"], 2)

    def test_ranking_by_loss(self):
        r = self._report()
        self.assertEqual(r["ranking"]["order"], ["F2", "F1", "F3", "F4"])

    def test_refs_follow_sorted_label_order(self):
        data = {"books": _books("Alpha", "Bravo", "Charlie"),
                "groups": [_g("s", "k1", ["Alpha", "Bravo"]), _g("s", "k2", ["Bravo", "Charlie"])]}
        r = self._report(data)
        fam = {f["ref"]: f for f in r["families"]}
        # zoradené názvy: Alpha=F1 (1 skupina), Bravo=F2 (2 skupiny), Charlie=F3 (1 skupina)
        self.assertEqual(fam["F1"]["groups_containing"], 1)
        self.assertEqual(fam["F2"]["groups_containing"], 2)
        self.assertEqual(fam["F3"]["groups_containing"], 1)

    def test_no_raw_values_in_report_and_deterministic(self):
        data = {"books": _books("Žltá", "Alpha", " beta"),
                "groups": [_g("ŠPORT-X", "KĽÚČ-Y", ["Žltá", "Alpha", " beta"])]}
        r = self._report(data)
        self.assertEqual([f["ref"] for f in r["families"]], ["F1", "F2", "F3"])
        blob = json.dumps(r, ensure_ascii=False)
        for raw in ("Žltá", "Alpha", " beta", "ŠPORT-X", "KĽÚČ-Y"):
            self.assertNotIn(raw, blob)
        r2 = self._report(data)
        self.assertEqual(json.dumps(r, ensure_ascii=False, sort_keys=True),
                         json.dumps(r2, ensure_ascii=False, sort_keys=True))

    def test_evidence_cap(self):
        groups = [_g("soccer", f"k{i}", ["Alpha", f"Other{i}"]) for i in range(60)]
        data = {"books": _books("Alpha", *[f"Other{i}" for i in range(60)]), "groups": groups}
        r = self._report(data)
        alpha = next(f for f in r["families"] if f["ref"] == "F1")
        self.assertEqual(alpha["drop_below_2"]["count"], 60)
        self.assertEqual(len(alpha["drop_below_2"]["groups"]), cx.DEFAULT_MAX_EVIDENCE)
        self.assertIs(alpha["drop_below_2"]["truncated"], True)
        r5 = self._report(data, max_evidence=5)
        alpha5 = next(f for f in r5["families"] if f["ref"] == "F1")
        self.assertEqual(alpha5["drop_below_2"]["count"], 60)
        self.assertEqual(len(alpha5["drop_below_2"]["groups"]), 5)
        self.assertIs(alpha5["drop_below_2"]["truncated"], True)

    def test_markdown_summary_no_raw_values(self):
        md = cx.markdown(self._report())
        self.assertIn("F2", md)
        self.assertIn("#1", md)
        for raw in ("Alpha", "Bravo", "soccer", "tennis", "h2h"):
            self.assertNotIn(raw, md)


class CliTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.dir = Path(self._td.name)

    def _run(self, *args):
        env = dict(os.environ, PHASE_B_LIVE_EXECUTION="0", live_enabled="0")
        return subprocess.run([sys.executable, "-B", str(TOOL), *map(str, args)],
                              capture_output=True, text=True, cwd=self.dir, env=env, timeout=60)

    def _write(self, name, data):
        p = self.dir / name
        p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return p

    def test_valid_export_json_stdout(self):
        p = self._write("in.json", _math_export())
        res = self._run(p)
        self.assertEqual(res.returncode, 0, res.stderr)
        report = json.loads(res.stdout)
        self.assertEqual(report["schema"], "coverage-exposure/1")
        self.assertEqual(report["ranking"]["order"], ["F2", "F1", "F3", "F4"])
        self.assertEqual(report["global"]["robust_3plus"], 2)

    def test_validation_error_rc3_bounded_no_echo(self):
        sentinel = "SENTINEL-FAM-999"
        data = _math_export()
        data["groups"][0]["families"] = ["Alpha", sentinel, sentinel]
        p = self._write("bad.json", data)
        res = self._run(p)
        self.assertEqual(res.returncode, 3)
        self.assertEqual(res.stdout, "")
        self.assertLessEqual(len(res.stderr), 400)
        self.assertNotIn(sentinel, res.stderr)
        self.assertNotIn(str(p), res.stderr)
        self.assertNotIn("bad.json", res.stderr)

    def test_incomplete_export_rc3(self):
        data = _math_export()
        data["books"]["book0"]["errors"] = ["x"]
        p = self._write("inc.json", data)
        res = self._run(p)
        self.assertEqual(res.returncode, 3)

    def test_empty_groups_rc3(self):
        p = self._write("empty.json", {"books": _books("Alpha"), "groups": []})
        res = self._run(p)
        self.assertEqual(res.returncode, 3)

    def test_top_level_list_rc3(self):
        p = self._write("list.json", [1, 2])
        res = self._run(p)
        self.assertEqual(res.returncode, 3)

    def test_missing_file_rc1_no_path_echo(self):
        res = self._run(self.dir / "nonexistent.json")
        self.assertEqual(res.returncode, 1)
        self.assertNotIn("nonexistent", res.stderr)

    def test_invalid_json_rc1_no_content_echo(self):
        p = self.dir / "broken.json"
        p.write_text("{nie json", encoding="utf-8")
        res = self._run(p)
        self.assertEqual(res.returncode, 1)
        self.assertNotIn("nie json", res.stderr)

    def test_markdown_flag(self):
        p = self._write("in.json", _math_export())
        res = self._run(p, "--markdown")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("F2", res.stdout)
        self.assertNotIn("Alpha", res.stdout)
        self.assertNotIn("soccer", res.stdout)

    def test_max_evidence_cap_via_cli(self):
        groups = [_g("soccer", f"k{i}", ["Alpha", f"Other{i}"]) for i in range(60)]
        data = {"books": _books("Alpha", *[f"Other{i}" for i in range(60)]), "groups": groups}
        p = self._write("big.json", data)
        res = self._run(p, "--max-evidence", "7")
        self.assertEqual(res.returncode, 0, res.stderr)
        report = json.loads(res.stdout)
        alpha = next(f for f in report["families"] if f["ref"] == "F1")
        self.assertEqual(alpha["drop_below_2"]["count"], 60)
        self.assertEqual(len(alpha["drop_below_2"]["groups"]), 7)
        self.assertIs(alpha["drop_below_2"]["truncated"], True)

    def test_max_evidence_below_one_rejected(self):
        p = self._write("in.json", _math_export())
        res = self._run(p, "--max-evidence", "0")
        self.assertEqual(res.returncode, 2)

    def test_tool_is_stdlib_only_offline(self):
        src = TOOL.read_text(encoding="utf-8")
        for forbidden in ("import surebet", "from surebet", "socket", "requests", "urllib",
                          "http.client", "subprocess"):
            self.assertNotIn(forbidden, src)


if __name__ == "__main__":
    unittest.main()
