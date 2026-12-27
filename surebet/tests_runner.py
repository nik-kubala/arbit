"""Offline regresie spúšťača: python -m unittest surebet.tests_runner."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from . import tests
from .ingestion import registry


class RunnerTests(unittest.TestCase):
    def test_missing_adapter_discovery_is_not_a_green_run(self):
        with patch.object(registry, "test_modules", return_value=[]), self.assertRaises(RuntimeError):
            tests._manifest()

    def test_manifest_tracks_registry_and_special_entrypoints(self):
        names = ["surebet.bookmakers.example.tests", "surebet.bookmakers.example.tests_new"]
        with patch.object(registry, "test_modules", return_value=names):
            manifest = tests._manifest()
        self.assertEqual(len(manifest), len(set(manifest)))
        self.assertEqual([n for n in manifest if n.startswith("surebet.bookmakers.")], names)
        for name in ("surebet.tests:_core", "surebet.tests:_scanner", "surebet.tests:_matching",
                     "surebet.server.tests_ram_history", "surebet.ingestion.tests_reader_memory",
                     "surebet.arbitrage_calc_tests:test_presentation_profit_floor_and_guarantee",
                     "surebet.tests:_formal"):
            self.assertIn(name, manifest)

    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.root = Path(sandbox.name)
        self.env = dict(os.environ, PYTHONPATH=os.pathsep.join(
            (str(Path(__file__).resolve().parents[1]), str(self.root))))
        (self.root / "sample.py").write_text("""
import json, os, random, subprocess, sys, tempfile, time
from pathlib import Path

root = Path(__file__).parent

def record():
    assert not Path('state').exists()
    Path('state').touch()
    assert 'MUTATED' not in os.environ
    os.environ['MUTATED'] = 'yes'
    random.seed(1)
    cwd = Path.cwd()
    tmp = Path(tempfile.gettempdir()).resolve()
    assert not tmp.is_relative_to(cwd)
    assert Path.home().resolve() == cwd
    assert os.environ['PHASE_B_LIVE_EXECUTION'] == '0'
    print(json.dumps([os.getpid(), str(cwd), str(tmp)]))

def cache():
    assert sys.pycache_prefix
    compiled = Path(__spec__.cached)
    assert compiled.is_file()
    assert compiled.is_relative_to(Path(sys.pycache_prefix))
    assert not (root / '__pycache__').exists()
    print('cache=' + sys.pycache_prefix)

def fail():
    raise AssertionError('sample failure')

def early():
    sys.exit(0)

def crash():
    os._exit(7)

def leak():
    subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])

def overlap():
    marker = root / str(os.getpid())
    marker.touch()
    deadline = time.monotonic() + 5
    while len(list(root.glob('[0-9]*'))) < 2:
        assert time.monotonic() < deadline, 'workers did not overlap'
        time.sleep(0.01)

def block():
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
    (root / 'pending').write_text(json.dumps([os.getpid(), child.pid, str(Path.cwd())]))
    (root / 'pending').rename(root / 'ready')
    time.sleep(60)
""", encoding="utf-8")

    def command(self, jobs, *entries):
        names = ["sample:" + name for name in entries]
        # Replace just discovery; the real CLI launches the real worker processes.
        code = f"from surebet import tests; tests._manifest = lambda: {names!r}; tests.main()"
        return [sys.executable, "-B", "-c", code, "--jobs", str(jobs)]

    def invoke(self, jobs, *entries):
        return subprocess.run(self.command(jobs, *entries), cwd=self.root, env=self.env,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=30)

    def test_serial_and_parallel_isolate_and_clean_up_every_invocation(self):
        for jobs in (1, 2):
            with self.subTest(jobs=jobs):
                result = self.invoke(jobs, "record", "record", "record")
                self.assertEqual(result.returncode, 0, result.stdout)
                rows = [json.loads(s) for s in result.stdout.splitlines() if s.startswith("[")]
                self.assertEqual(len(rows), 3)
                for column in zip(*rows):
                    self.assertEqual(len(set(column)), 3)
                for _, cwd, tmp in rows:
                    self.assertFalse(Path(cwd).exists() or Path(tmp).exists())
                self.assertEqual(result.stdout.count("Všetky testy prešli"), 1)

    def test_nonzero_and_incomplete_workers_cannot_report_success(self):
        for jobs in (1, 2):
            with self.subTest(jobs=jobs):
                result = self.invoke(jobs, "fail", "early", "crash", "record")
                self.assertEqual(result.returncode, 1)
                self.assertIn("AssertionError: sample failure", result.stdout)
                self.assertIn("sample:early: rc=0", result.stdout)
                self.assertIn("sample:crash: rc=7", result.stdout)
                self.assertIn("sample:record", result.stdout)
                self.assertNotIn("Všetky testy prešli", result.stdout)

    def test_invalid_concurrency_fails_before_execution(self):
        for jobs in (0, -1, 999):
            self.assertEqual(self.invoke(jobs, "record").returncode, 2)

    def test_programmatic_run_cannot_report_success_with_zero_workers(self):
        with self.assertRaises(ValueError):
            tests.run(0)

    def test_empty_discovery_fails_closed(self):
        with patch.object(tests, "_manifest", return_value=[]), self.assertRaises(RuntimeError):
            tests.run()

    def test_workers_really_overlap(self):
        result = self.invoke(2, "overlap", "overlap")
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_bytecode_is_shared_only_within_this_run(self):
        result = self.invoke(2, "cache", "cache")
        self.assertEqual(result.returncode, 0, result.stdout)
        paths = [line[6:] for line in result.stdout.splitlines() if line.startswith("cache=")]
        self.assertEqual(len(paths), 2)
        self.assertEqual(paths[0], paths[1])
        self.assertFalse(Path(paths[0]).exists())

    def test_worker_leaking_subprocess_fails_even_on_normal_return(self):
        result = self.invoke(2, "leak")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("sample:leak", result.stdout)
        self.assertNotIn("Všetky testy prešli", result.stdout)

    @unittest.skipUnless(os.name == "posix", "process groups")
    def test_termination_reaps_worker_and_its_subprocess(self):
        with subprocess.Popen(self.command(2, "block"), cwd=self.root, env=self.env,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) as proc:
            ready = self.root / "ready"
            deadline = time.monotonic() + 10
            while not ready.exists() and proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            proc.terminate()
            output, _ = proc.communicate(timeout=10)
            self.assertTrue(ready.exists(), output)
            self.assertNotEqual(proc.returncode, 0)
            worker, child, cwd = json.loads(ready.read_text())
            self.assertFalse(Path(cwd).exists())
            for pid in (worker, child):
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)
