"""Black-box checks; execute from an unrelated, isolated cwd."""

import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
CASES = json.loads((HERE / "cases.json").read_text(encoding="utf-8"))


def run(split, *args, data="", script=HERE / "score.py"):
    return subprocess.run(
        [sys.executable, "-B", script, split, *args],
        text=True, input=data, capture_output=True, timeout=5,
    )


class ScoreTests(unittest.TestCase):
    def test_invalid_key_cannot_give_a_false_pass_or_a_prompt(self):
        with tempfile.TemporaryDirectory() as root:
            script = Path(shutil.copy(HERE / "score.py", root))
            for content in (
                '{"dev":{}}',
                '{"dev":{}, "dev":{}}',
                '{"dev":{"sample":{"question":"example","options":{"A":"a","B":"b"},'
                '"answer":"C","why":"example"}}}',
            ):
                script.with_name("cases.json").write_text(content, encoding="utf-8")
                for args in ([], ["--prompt"]):
                    with self.subTest(content=content, args=args):
                        result = run("dev", *args, data="{}", script=script)
                        self.assertEqual(result.returncode, 2)
                        self.assertEqual(result.stdout, "")
                        self.assertNotIn("Traceback", result.stderr)

    def test_blind_prompt_includes_only_requested_questions_and_options(self):
        for split, cases in CASES.items():
            result = run(split, "--prompt")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(cases)
            for other, records in CASES.items():
                for case in records.values():
                    if split == other:
                        self.assertIn(case["question"], result.stdout)
                        for option in case["options"].values():
                            self.assertIn(option, result.stdout)
                    else:
                        self.assertNotIn(case["question"], result.stdout)
                    self.assertNotIn(case["why"], result.stdout)

    def test_all_correct_and_each_single_wrong_answer(self):
        for split, cases in CASES.items():
            answers = {name: case["answer"] for name, case in cases.items()}
            result = run(split, data=json.dumps(answers))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(f"{len(cases)}/{len(cases)}", result.stdout)
            for name, case in cases.items():
                with self.subTest(split=split, case=name):
                    wrong = next(k for k in case["options"] if k != case["answer"])
                    result = run(split, data=json.dumps({**answers, name: wrong}))
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn(f"{len(cases)-1}/{len(cases)}", result.stdout)
                    self.assertIn(case["why"], result.stdout)

    def test_invalid_or_partial_answer_is_never_scored_or_echoed(self):
        answers = {k: v["answer"] for k, v in CASES["dev"].items()}
        key = next(iter(answers))
        valid = json.dumps(answers)
        for data in (
            "", "[]", "{}", "bad-input", valid + valid,
            '{"%s": "bad-input", ' % key + valid[1:],
            json.dumps({**answers, "unexpected": "bad-input"}),
            json.dumps({**answers, key: "bad-input"}),
            json.dumps({**answers, key: [answers[key]]}),
        ):
            with self.subTest(data=data):
                result = run("dev", data=data)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertNotIn("bad-input", result.stderr)
                self.assertNotIn("Traceback", result.stderr)


class SandboxTests(unittest.TestCase):
    """Reproduce cwd-sensitive contracts with fixed code and private fixtures only."""

    @unittest.skipUnless(sys.platform == "darwin", "macOS AF_UNIX byte limit")
    def test_socket_length_counts_utf8_bytes(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            folder = Path(root) / ("x" * (71 - len(root) - 1))
            short = Path(root) / ("y" * (65 - len(root) - 1))
            for directory in (folder, short):
                directory.mkdir()
            name = "é" * 16 + ".sock"
            with socket.socket(socket.AF_UNIX) as server:
                with self.assertRaisesRegex(OSError, "path too long"):
                    server.bind(str(folder / name))
                server.bind(str(short / name))

    def test_absolute_unittest_path_and_runtime_writes(self):
        with tempfile.TemporaryDirectory() as root:
            repo = Path(root).resolve() / "repo"
            work = repo.with_name("work")
            work.mkdir()
            test = repo / "deploy/phase-b/pilot-broker/test_example.py"
            test.parent.mkdir(parents=True)
            test.write_text(
                "import unittest\nclass Test(unittest.TestCase):\n    def test_example(self): pass\n",
                encoding="utf-8",
            )
            for letter, cwd in {"A": repo, "B": work}.items():
                result = subprocess.run(
                    [sys.executable, "-B", "-m", "unittest", test], cwd=cwd,
                    env={"PYTHONPATH": str(repo), "PATH": os.defpath},
                    capture_output=True, timeout=5,
                )
                if letter == CASES["sandbox"]["verify_cwd"]["answer"]:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn(b"Ran 1 test", result.stderr)
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(b"ModuleNotFoundError", result.stderr)
                (cwd / "runtime.json").write_text("{}", encoding="utf-8")
                self.assertEqual(
                    not (repo / "runtime.json").exists(),
                    letter == CASES["sandbox"]["suite_cwd"]["answer"],
                )
                (cwd / "runtime.json").unlink()

    def test_export_outside_cwd(self):
        with tempfile.TemporaryDirectory() as root:
            cwd = Path(root) / "work"
            for letter, tmp in {"A": cwd, "B": cwd / "cache", "C": cwd.parent / "cache"}.items():
                tmp.mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(dir=tmp) as path:
                    export = Path(path) / "report.json"
                    export.write_text("{}", encoding="utf-8")
                    self.assertEqual(
                        not export.resolve().is_relative_to(cwd.resolve()),
                        letter == CASES["sandbox"]["suite_tmp"]["answer"],
                    )


if __name__ == "__main__":
    unittest.main()
