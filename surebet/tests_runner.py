"""Offline regresie spúšťača: python -m unittest surebet.tests_runner."""
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from . import tests
from .ingestion import registry


class RunnerTests(unittest.TestCase):
    def test_partial_adapter_failure_aborts_listing_and_execution(self):
        with patch.object(registry, "test_modules", return_value=["sample:record"]), \
             patch.object(registry, "discovery_errors", return_value={"broken": "ImportError"}):
            with patch.object(sys, "argv", ["tests", "--list"]), self.assertRaisesRegex(RuntimeError, "broken"):
                tests.main()
            with patch.object(tests, "_start", side_effect=AssertionError("partial discovery started")), \
                 self.assertRaisesRegex(RuntimeError, "broken"):
                tests.run(1)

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

def hold():
    # Pri chybe rodiča zmizne adresár testu. Neposielame signály na odložené PID.
    deadline = time.monotonic() + 60
    while root.exists() and time.monotonic() < deadline:
        time.sleep(0.05)

def sleeper():
    return subprocess.Popen([sys.executable, '-c', 'from sample import hold; hold()'])

def leak():
    child = sleeper()
    (root / 'leak').write_text(json.dumps([child.pid, str(Path.cwd())]))

def remember():
    (root / 'previous').write_text(str(Path.cwd().parent))

def check_cleanup():
    assert not Path((root / 'previous').read_text()).exists(), 'previous suite still on disk'

def overlap():
    marker = root / str(os.getpid())
    marker.touch()
    deadline = time.monotonic() + 5
    while len(list(root.glob('[0-9]*'))) < 2:
        assert time.monotonic() < deadline, 'workers did not overlap'
        time.sleep(0.01)

def block():
    code = "from sample import sleeper, hold; print(sleeper().pid, flush=True); hold()"
    child = subprocess.Popen([sys.executable, '-c', code], stdout=subprocess.PIPE)
    grandchild = int(child.stdout.readline())
    (root / 'pending').write_text(json.dumps([os.getpid(), child.pid, grandchild, str(Path.cwd())]))
    (root / 'pending').rename(root / 'ready')
    hold()
""", encoding="utf-8")

    def command(self, jobs, *entries, extra=()):
        names = ["sample:" + name for name in entries]
        # Replace just discovery; the real CLI launches the real worker processes.
        code = f"from surebet import tests; tests._manifest = lambda: {names!r}; tests.main()"
        return [sys.executable, "-B", "-c", code, "--jobs", str(jobs), *extra]

    def invoke(self, jobs, *entries, extra=()):
        return subprocess.run(self.command(jobs, *entries, extra=extra), cwd=self.root, env=self.env,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=30)

    def test_release_stage_keeps_legacy_arguments_and_propagates_failure(self):
        # Spustíme skutočný stage nad syntetickým balíkom bez pip, práv root či prístupu k službám.
        tools = self.root / "bin"
        tools.mkdir()
        for name, body in {
            "flock": "exit 0",
            "chown": "exit 0",
            "runuser": 'shift 3; exec "$@"',
            "python3": '''set -eu
test "$1 $2" = "-m venv"
mkdir -p "$3/bin"
ln -s "$TEST_PYTHON" "$3/bin/python"
ln -s "$TOOLS/flock" "$3/bin/pip"''',
        }.items():
            path = tools / name
            path.write_text("#!/bin/sh\n" + body + "\n")
            path.chmod(0o755)
        pkg = self.root / "pkg"
        (pkg / "surebet").mkdir(parents=True)
        (pkg / "surebet" / "__init__.py").touch()
        (pkg / "surebet" / "main.py").touch()
        (pkg / "requirements.txt").touch()
        script = Path(__file__).resolve().parents[1] / "deploy/bin/surebet-release"
        (pkg / "deploy/bin").mkdir(parents=True)
        shutil.copy(script, pkg / "deploy/bin")
        dest = self.root / "release"
        env = dict(PATH=f"{tools}:{os.environ['PATH']}", TMPDIR=str(self.root), HOME=str(self.root),
                   SUREBET_RELEASE_ROOT=str(dest), TEST_PYTHON=sys.executable, TOOLS=str(tools))
        for rev, rc in (("old", 0), ("new", 0), ("failed", 7)):
            if rev != "old":
                (pkg / "surebet/tests_runner.py").touch()
            marker = self.root / rev
            (pkg / "surebet/tests.py").write_text(f"""
import os, sys
assert 'SUREBET_RELEASE_ROOT' not in os.environ
with open({str(marker)!r}, 'a') as out:
    print(' '.join(sys.argv[1:]), file=out)
sys.exit({rc})
""")
            archive = self.root / "pkg.tgz"
            with tarfile.open(archive, "w:gz") as tgz:
                tgz.add(pkg, arcname=".")
            p = subprocess.run(["bash", str(script), "stage", rev, str(archive)], env=env, cwd=self.root,
                               capture_output=True, text=True, timeout=20)
            self.assertEqual(p.returncode, int(bool(rc)), p.stderr)
            self.assertEqual(marker.read_text().splitlines(), ["" if rev == "old" else "--jobs 1"])
            self.assertEqual((dest / "releases" / rev).exists(), not rc)
            self.assertFalse((dest / "current").exists())

    def test_release_forces_serial_even_with_older_installed_launcher(self):
        # Starší skript predkompiluje s konečnou cestou, importuje z .build-REV a nepodáva argumenty.
        staged = self.root / "releases/.build-offline"
        package = staged / "surebet"
        package.mkdir(parents=True)
        shutil.copy(tests.__file__, package)
        (package / "__init__.py").write_text(f"__path__.append({str(Path(tests.__file__).parent)!r})\n")
        shutil.copy(self.root / "sample.py", staged)
        env = dict(PATH=os.environ["PATH"], HOME=str(self.root), PYTHONPATH=str(staged),
                   PYTHONDONTWRITEBYTECODE="1", LANG="C.UTF-8")
        dest = self.root / "releases/offline/surebet"
        subprocess.run([sys.executable, "-m", "compileall", "-q", "-d", str(dest), str(package)],
                       env=env, cwd=self.root, check=True, timeout=20)
        for entry in ("tests.main()", "tests.run(6)"):
            code = f"""
from pathlib import Path
from surebet import tests
assert Path(tests.__file__).samefile({str(package / 'tests.py')!r})
assert Path(tests.__spec__.cached).is_file()
tests._manifest = lambda: ['sample:remember', 'sample:check_cleanup']
{entry}
"""
            p = subprocess.run([sys.executable, "-c", code], env=env, cwd=self.root, text=True,
                               capture_output=True, timeout=20)
            self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
            self.assertIn("limit procesov: 1", p.stdout)

    def test_completed_suite_removed_before_next_serial_worker(self):
        p = self.invoke(1, "remember", "check_cleanup")
        self.assertEqual(p.returncode, 0, p.stdout)

    def test_short_tmpdir_is_honored_and_long_path_has_short_fallback(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            for short in (True, False):
                requested = Path(tmp) if short else self.root / ("long" * 24)
                requested.mkdir(exist_ok=True)
                self.env["TMPDIR"] = str(requested)
                p = self.invoke(1, "record")
                self.assertEqual(p.returncode, 0, p.stdout)
                _, cwd, scratch = next(json.loads(s) for s in p.stdout.splitlines() if s.startswith("["))
                self.assertEqual(Path(cwd).is_relative_to(requested.resolve()), short)
                self.assertLess(len(os.fsencode(scratch)), 65)
                self.assertFalse(any(requested.iterdir()))

    def test_recorder_early_failure_is_not_masked_by_join(self):
        from .recorder_tests import _TwoBatches
        rec = _TwoBatches(root=self.root)
        rec.start()
        try:
            with self.assertRaisesRegex(ValueError, "original"):
                try:
                    raise ValueError("original")
                finally:
                    rec.close()
            self.assertFalse(rec._thread.is_alive())
        finally:
            if rec._thread.is_alive():
                for _ in range(2):
                    rec.capture([], "prematch")
                rec._thread.join(2)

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
                self.assertIn("sample:early: rc=0 (neúplný beh)", result.stdout)
                self.assertIn("sample:crash: rc=7 (zlyhanie)", result.stdout)
                self.assertIn("sample:record", result.stdout)
                self.assertNotIn("Všetky testy prešli", result.stdout)

    def test_invalid_concurrency_fails_before_execution(self):
        for jobs in (0, -1, 13, 999):
            self.assertEqual(self.invoke(jobs, "record").returncode, 2)
        p = self.invoke(12, "record")
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertIn("limit procesov: 12", p.stdout)

    def test_programmatic_run_cannot_report_success_with_zero_workers(self):
        for jobs in (0, 13, True, 1.0, 1.5):
            with self.subTest(jobs=jobs), self.assertRaises(ValueError):
                with patch.object(tests, "_manifest", return_value=[]):
                    tests.run(jobs)

    def test_match_selects_suites_and_rejects_empty_selection(self):
        p = self.invoke(1, "record", "cache", extra=("--match", "cache"))
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertIn("sample:cache", p.stdout)
        self.assertNotIn("sample:record", p.stdout)
        p = self.invoke(1, "record", "cache", extra=("--match", "sample:c*"))
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertIn("sample:cache", p.stdout)
        self.assertNotIn("sample:record", p.stdout)
        p = self.invoke(1, "record", extra=("--match", "no-such-suite"))
        self.assertNotEqual(p.returncode, 0, p.stdout)
        self.assertNotIn("Všetky testy prešli", p.stdout)
        with patch.object(tests, "_manifest", return_value=["sample:record"]), \
             self.assertRaises(RuntimeError):
            tests.run(1, match=["missing"])

    def test_fail_fast_stops_scheduling_remaining_suites(self):
        p = self.invoke(1, "fail", "record", extra=("--fail-fast",))
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn("sample:fail", p.stdout)
        self.assertNotIn("sample:record", p.stdout)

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
        self.assertIn("sample:leak: rc=0 (zostal proces)", result.stdout)
        self.assertNotIn("Všetky testy prešli", result.stdout)
        child, cwd = json.loads((self.root / "leak").read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(child, 0)
        self.assertFalse(Path(cwd).parent.parent.exists())

    def test_group_signals_precede_reap_even_on_cancellation(self):
        # Model jadra: po waitpid sa číslo skupiny okamžite pridelí cudziemu procesu.
        class Leader:
            pid = 12345
            returncode = None

            def poll(self):
                return None if running else self.wait()

            def wait(self, timeout=None):
                self.returncode = 0
                return 0

        def start(name, root):
            root.mkdir()
            (root / "log").touch()
            (root / "done").touch()
            if running:
                signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
            return proc

        def observe(kind, pid, options):
            if pid == os.getpid():
                raise ChildProcessError  # kontrola podpory waitid pred štartom
            self.assertEqual((kind, pid), (os.P_PID, proc.pid))
            self.assertTrue(options & os.WNOWAIT)
            if state in ("lost", "cancel_lost") or (state == "lost_during_scan" and scanned):
                raise ChildProcessError
            return None if running else SimpleNamespace(si_pid=pid)

        def group_signal(pgid, sig):
            self.assertEqual(pgid, proc.pid)
            if sig:
                self.assertIsNone(proc.returncode, "signál po uvoľnení PID")
                self.assertNotEqual(state, "lost_during_scan")
                signals.append(sig)
            elif proc.returncode is not None:
                if state in ("late", "late_denied") and not probes:
                    probes.append(sig)  # člen sa objavil medzi výpisom a wait(); už len zisťujeme
                    if state == "late_denied":
                        raise PermissionError
                    return
                raise ProcessLookupError

        real_scan = os.scandir

        def scan(path):
            nonlocal scanned
            if path != "/proc":
                return real_scan(path)
            scanned = True
            if state == "restricted":
                raise PermissionError
            return nullcontext(SimpleNamespace(name=n) for n in members)

        lost = ("lost", "cancel_lost", "lost_during_scan")
        for state in ("clean", "leak", "cancel", *lost, "restricted", "hidden", "late", "late_denied"):
            proc, signals = Leader(), []
            scanned, probes = False, []
            running = state in ("cancel", "cancel_lost")
            members = [] if state == "hidden" else ["12345"]
            if state in ("leak", "lost_during_scan"):
                members.append("12346")
            with (self.subTest(state=state), patch.object(tests, "_manifest", return_value=["sample"]),
                  patch.object(tests, "_scratch_parent", return_value=str(self.root)),
                  patch.object(tests, "_start", start), patch.object(sys, "platform", "linux"),
                  patch.object(os, "waitid", observe, create=True), patch.object(os, "killpg", group_signal),
                  patch.object(os, "listdir", return_value=members), patch.object(os, "scandir", scan),
                  patch.object(os, "getpgid", return_value=proc.pid),
                  redirect_stdout(StringIO()), redirect_stderr(StringIO())):
                if state in (*lost, "restricted", "hidden"):
                    with self.assertRaises(RuntimeError):
                        tests.run(1)
                elif state == "clean":
                    tests.run(1)
                else:
                    with self.assertRaises(SystemExit) as exc:
                        tests.run(1)
                    self.assertEqual(exc.exception.code, 128 + signal.SIGTERM if running else 1)
                must_stop = state in ("cancel", "leak", "restricted", "hidden")
                self.assertEqual(signals, [signal.SIGKILL] if must_stop else [])
                if state not in lost:
                    self.assertEqual(proc.returncode, 0)

    def test_linux_process_scan_has_deadline(self):
        def entries():
            yield SimpleNamespace(name="12345")
            yield SimpleNamespace(name="12346")
            self.fail("prekročený limit prechádzania /proc")

        with (patch.object(sys, "platform", "linux"), patch.object(os, "listdir", return_value=[]),
              patch.object(os, "scandir", return_value=nullcontext(entries())),
              patch.object(time, "monotonic", side_effect=[0, 0, 10]),
              patch.object(os, "getpgid", return_value=12345), self.assertRaises(TimeoutError)):
            tests._has_descendant(12345)

    def test_automatic_reaping_is_rejected_before_launch(self):
        with (patch.object(signal, "getsignal", return_value=signal.SIG_IGN),
              patch.object(tests, "_manifest", return_value=["sample"]),
              patch.object(tests, "_start", side_effect=AssertionError("unsafe launch")),
              self.assertRaisesRegex(RuntimeError, "SIGCHLD")):
            tests.run(1)

    def test_unsupported_exit_observation_stops_before_launch(self):
        def unavailable(*args):
            raise NotImplementedError

        for waitid in (None, unavailable):
            with (self.subTest(waitid=waitid), patch.object(sys, "platform", "linux"),
                  patch.object(os, "waitid", waitid, create=True),
                  patch.object(tests, "_manifest", return_value=["sample"]),
                  patch.object(tests, "_start", side_effect=AssertionError("unsafe launch")),
                  self.assertRaisesRegex(RuntimeError, "waitid")):
                tests.run(1)

    @unittest.skipUnless(os.name == "posix", "process groups")
    def test_termination_reaps_worker_and_its_subprocess(self):
        for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
            with self.subTest(signal=sig), subprocess.Popen(
                    self.command(2, "block"), cwd=self.root, env=self.env,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) as proc:
                ready = self.root / "ready"
                deadline = time.monotonic() + 10
                while not ready.exists() and proc.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                if not ready.exists():
                    proc.terminate()
                    self.fail(proc.communicate(timeout=10)[0])
                worker, child, grandchild, cwd = json.loads(ready.read_text())
                ready.unlink()
                try:
                    proc.send_signal(sig)
                    proc.send_signal(sig)
                    output, _ = proc.communicate(timeout=10)
                    self.assertEqual(proc.returncode, 128 + sig, output)
                    self.assertFalse(Path(cwd).parent.parent.exists())
                    for pid in (worker, child, grandchild):
                        with self.assertRaises(ProcessLookupError):
                            os.kill(pid, 0)
                finally:
                    if proc.poll() is None:
                        proc.kill()
