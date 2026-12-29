"""Offline trust boundaries: a synthetic Memray recording and a fake py-spy process."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools.profiling import capture
from tools.profiling.test_cli import CANARY, run_cli


class Imports(unittest.TestCase):
    def setUp(self):
        private = tempfile.TemporaryDirectory()
        self.addCleanup(private.cleanup)
        self.root = Path(private.name).resolve()
        self.out = self.root / "profiles"
        self.out.mkdir(mode=0o700)

    def artifacts(self):
        return {p.name: p.read_bytes() for p in self.out.iterdir() if p.is_file()}

    def spy(self, scenario, duration=1, pid=99999999, service="scanner"):
        # A controlled executable is the only program on PATH. Never inspect a host PID.
        exe = self.root / "py-spy"
        exe.write_text(f"""#!{sys.executable}
import sys, time
from pathlib import Path
scenario = {scenario!r}
Path(__file__).with_name("arguments").write_text(" ".join(sys.argv[1:]))
rate = "25" if scenario == "wrong_rate" else "20"
seconds = "1" if scenario == "wrong_duration" else sys.argv[sys.argv.index("-d") + 1]
print(f"py-spy> Sampling process {{rate}} times a second for {{seconds}} seconds. Press Control-C to exit.", flush=True)
if scenario in ("success", "errors", "wrong_rate", "wrong_duration"):
    time.sleep(1.15)
if scenario == "warning":
    print("py-spy> behind in sampling {CANARY}")
if scenario == "early":
    print("py-spy> Stopped sampling because process exited")
if scenario == "stderr":
    print("{CANARY}", file=sys.stderr)
print("run ({CANARY}:1);loads (hidden.py:2) 12")
if scenario == "late_exit":
    sys.stdout.flush()
    time.sleep(1.05)
if scenario != "partial":
    print("py-spy> Wrote raw flamegraph data to '/dev/stdout'. Samples:",
          13 if scenario == "lost" else 12, "Errors:", int(scenario == "errors"))
sys.exit(1 if scenario == "failure" else 0)
""")
        exe.chmod(0o700)
        with patch.dict(os.environ, PATH=str(self.root)):
            return run_cli("capture-cpu", "--pid", str(pid), "--duration", str(duration),
                           "--service", service, "--output", str(self.out))

    def test_fortuna_capture_requires_full_window_and_zero_errors(self):
        for scenario in ("short", "errors"):
            proc = self.spy(scenario, service="fortuna")
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("incomplete", proc.stderr)
            self.assertFalse(self.artifacts())
        proc = self.spy("success", service="fortuna")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        row, = json.loads(self.artifacts()["index.json"])["profiles"]
        self.assertEqual((row["service"], row["kind"], row["unit"]), ("fortuna", "cpu", "samples"))
        self.assertGreaterEqual(row["duration_s"], 1)
        self.assertNotIn(CANARY.encode(), b"".join(self.artifacts().values()))

    def test_completed_capture_uses_measured_elapsed_and_only_publishes_safe_files(self):
        proc = self.spy("success")
        self.assertEqual((self.root / "arguments").read_text(),
                         "record --nonblocking -f raw -r 20 -d 2 -p 99999999 -o /dev/stdout")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        self.assertNotIn(CANARY, proc.stdout)
        files = self.artifacts()
        self.assertEqual(len(files), 3)
        self.assertNotIn(CANARY.encode(), b"".join(files.values()))
        row, = json.loads(files["index.json"])["profiles"]
        self.assertGreaterEqual(row["duration_s"], 1.04)
        self.assertLess(row["duration_s"], 2)
        self.assertEqual(json.loads(proc.stdout)["profile"], row)
        self.assertEqual(row["hotspots"], [{"label": "loads", "value": 12}])

    def test_largest_minimum_runs_at_most_fifteen_seconds(self):
        proc = self.spy("short", duration=14)
        self.assertEqual((self.root / "arguments").read_text(),
                         "record --nonblocking -f raw -r 20 -d 15 -p 99999999 -o /dev/stdout")
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(self.artifacts())

    def test_invalid_pid_or_minimum_never_starts_producer(self):
        for pid, duration in ((0, 1), (-1, 1), (99999999, 0), (99999999, 15), (99999999, 60)):
            with self.subTest(pid=pid, duration=duration):
                proc = self.spy("short", duration=duration, pid=pid)
                self.assertNotEqual(proc.returncode, 0)
                self.assertFalse((self.root / "arguments").exists())
                self.assertFalse(self.artifacts())

    def test_measured_window_must_reach_minimum_without_exceeding_cap(self):
        raw = b"run;loads 99\npy-spy> Wrote raw flamegraph data to '/dev/stdout'. Samples: 99 Errors: 0\n"
        stamp = "2026-12-27T00:00:00Z"
        for minimum, elapsed in ((4, 3.847153), (5, 4.362885), (14, 15.001), (1, 6.001)):
            with self.subTest(minimum=minimum, elapsed=elapsed), self.assertRaises(capture.IncompleteCapture):
                capture.checked_spy(0, b"", raw, minimum, elapsed, stamp)
        for minimum, elapsed in ((4, 4.0), (4, 4.362885), (14, 14.999)):
            profile = capture.checked_spy(0, b"", raw, minimum, elapsed, stamp)
            self.assertEqual(profile.duration, elapsed)

    def test_capture_failures_never_append_to_existing_index(self):
        ok = run_cli("import-cpu", "--source", "perf", "--service", "gateway", "--output",
                     str(self.out), "--duration", "2", stdin="loads 7\n")
        self.assertEqual(ok.returncode, 0)
        before = self.artifacts()
        for scenario in ("failure", "short", "early", "errors", "lost", "partial", "warning", "stderr",
                         "late_exit", "wrong_rate", "wrong_duration"):
            with self.subTest(scenario=scenario):
                proc = self.spy(scenario)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("incomplete", proc.stderr)
                self.assertNotIn(CANARY, proc.stderr + proc.stdout)
                self.assertEqual(self.artifacts(), before)

    def test_offline_import_cannot_ignore_pyspy_failure_diagnostics(self):
        proc = run_cli("import-cpu", "--source", "py-spy", "--service", "scanner", "--output",
                       str(self.out), "--duration", "2",
                       stdin=f"loads 7\npy-spy> Stopped sampling because process exited {CANARY}\n")
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn(CANARY, proc.stderr + proc.stdout)
        self.assertFalse(self.artifacts())

    def test_complete_duration_alone_does_not_authorize_publication(self):
        # Vary just the exit status, diagnostic or summary; the time gate already passed.
        check = capture.checked_spy
        good = b"py-spy> Wrote raw flamegraph data to '/dev/stdout'. Samples: 5 Errors: 0\n"
        raw = b"run;loads 5\n"
        for code, err, summary in (
            (1, b"", good), (0, b"failure", good), (0, b"", b""),
            (0, b"", good.replace(b"5", b"6")), (0, b"", good.replace(b"Errors: 0", b"Errors: 1")),
            (0, b"", good + b"py-spy> Stopped sampling because process exited\n"),
            (0, b"", good + b"py-spy> behind in sampling\n"),
        ):
            with self.assertRaises(ValueError):
                check(code, err, raw + summary, 10, 10.1, "2026-12-27T00:00:00Z")
        self.assertEqual(check(0, b"", raw + good, 10, 10.1, "2026-12-27T00:00:00Z").duration, 10.1)

    def test_memray_boundary_uses_private_pinned_single_link_file(self):
        reader = capture.private_recording
        private = self.root / "private"
        private.mkdir(mode=0o700)
        file = private / "recording"
        file.write_bytes(b"fixture")
        file.chmod(0o600)
        alias = self.root / "alias"
        alias.symlink_to(private)
        symlink = private / "link"
        symlink.symlink_to(file)
        unsafe = self.root / "public"
        unsafe.mkdir(mode=0o700)
        unsafe.chmod(0o755)
        repo = self.root / "repo"
        repo.mkdir(mode=0o700)
        (repo / ".git").touch()
        nested = self.out / "raw"
        nested.mkdir(mode=0o700)
        for folder in (self.out, nested, repo, unsafe):
            (folder / file.name).write_bytes(b"fixture")
            (folder / file.name).chmod(0o600)
        missing = private / "missing"
        fifo = private / "fifo"
        os.mkfifo(fifo, 0o600)
        for path in (symlink, alias / file.name, file.parent / ".." / "private" / file.name,
                     Path("relative"), missing, fifo, private, *(d / file.name for d in (self.out, nested, repo, unsafe))):
            with self.subTest(name=path.name), self.assertRaises((OSError, ValueError)), reader(path, self.out):
                self.fail("unsafe recording accepted")
        hardlink = private / "hardlink"
        os.link(file, hardlink)
        with self.assertRaises(ValueError), reader(file, self.out):
            self.fail("multiple names accepted")
        hardlink.unlink()
        file.chmod(0o644)
        with self.assertRaises(ValueError), reader(file, self.out):
            self.fail("public recording accepted")
        file.chmod(0o600)
        with self.assertRaises(ValueError):
            with reader(file, self.out) as pinned:
                file.rename(private / "original")
                file.write_bytes(b"replacement")
                self.assertEqual(Path(pinned).read_bytes(), b"fixture")

    def test_memray_real_recording_or_explicit_missing_dependency(self):
        file = self.root / "recording.bin"
        have_memray = importlib.util.find_spec("memray") is not None
        if have_memray:
            gen = subprocess.run([sys.executable, "-B", "-c", """
import memray, os
os.umask(0o077)
def loads():
    return bytearray(250000)
with memray.Tracker("recording.bin"):
    retained = loads()
"""], cwd=self.root, capture_output=True, timeout=30)
            self.assertEqual(gen.returncode, 0)
        else:
            file.write_bytes(b"fixture")
        file.chmod(0o600)
        if have_memray:
            alias = self.root / "alias"
            alias.symlink_to(self.root)
            for path in (alias / file.name, self.root / "profiles" / ".." / file.name):
                refused = run_cli("import-ram", "--service", "inspector", "--output", str(self.out),
                                  "--input", str(path))
                self.assertNotEqual(refused.returncode, 0)
                self.assertFalse(self.artifacts())
        proc = run_cli("import-ram", "--service", "inspector", "--output", str(self.out), "--input", str(file))
        if have_memray:
            self.assertEqual(proc.returncode, 0, proc.stderr)
            row, = json.loads(self.artifacts()["index.json"])["profiles"]
            self.assertEqual((row["kind"], row["unit"]), ("ram", "bytes"))
            self.assertGreaterEqual(dict((h["label"], h["value"]) for h in row["hotspots"])["loads"], 250000)
        else:
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("dependency unavailable", proc.stderr)
            self.assertFalse(self.artifacts())
