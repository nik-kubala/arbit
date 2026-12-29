"""Black-box contract tests for `python3 -m tools.profiling`."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
CANARY = "canary7f3a9c2e"
MARKUP = "<b>x</b>"
FOLDED = ("run (hidden.py:1);loads (decoder.py:2) 12\n"
          f"helper (/home/{CANARY}/{MARKUP}/widget.py:1) 1\n")


def run_cli(*args, stdin=""):
    env = dict(os.environ, PHASE_B_LIVE_EXECUTION="0")
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(REPO_ROOT), env.get("PYTHONPATH")]))
    with tempfile.TemporaryDirectory() as cwd:
        return subprocess.run(
            [sys.executable, "-B", "-m", "tools.profiling", *args],
            input=stdin, capture_output=True, text=True, cwd=cwd, env=env, timeout=60)


class ProfilingCliContractTests(unittest.TestCase):
    def setUp(self):
        self.out = str(Path(tempfile.mkdtemp(prefix="prof-out-")).resolve())
        self.addCleanup(shutil.rmtree, self.out, True)

    def import_cpu(self, service="scanner", stdin=FOLDED):
        return run_cli("import-cpu", "--service", service, "--source", "py-spy",
                       "--duration", "10", "--output", self.out, stdin=stdin)

    def assert_no_leak(self, proc):
        blob = proc.stdout + proc.stderr
        for f in Path(self.out).rglob("*"):
            if f.is_file():
                blob += f.read_text(errors="replace")
        self.assertNotIn(CANARY, blob, "canary leaked into stdout/stderr/artifacts")
        self.assertNotIn(MARKUP, blob, "markup leaked into stdout/stderr/artifacts")

    def assert_rejected_cleanly(self, proc):
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("No module named", proc.stderr, "CLI must validate, not crash")
        self.assert_no_leak(proc)
        self.assertEqual(list(Path(self.out).iterdir()), [], "published on failure")

    def test_capabilities_prints_boolean_json(self):
        proc = run_cli("capabilities")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        for key in ("py-spy", "memray", "perf"):
            self.assertIn(key, data)
            self.assertIsInstance(data[key], bool, key)

    def test_import_cpu_publishes_valid_index_and_reports(self):
        proc = self.import_cpu()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        index = json.loads((Path(self.out) / "index.json").read_text())
        self.assertEqual(index["version"], 1)
        self.assertEqual(len(index["profiles"]), 1)
        prof = index["profiles"][0]
        self.assertRegex(prof["id"], r"^[a-zA-Z0-9_-]{1,64}$")
        self.assertEqual((prof["service"], prof["kind"], prof["unit"]), ("scanner", "cpu", "samples"))
        self.assertEqual(prof["duration_s"], 10)
        captured = datetime.fromisoformat(prof["captured_at"].replace("Z", "+00:00"))
        self.assertEqual(captured.utcoffset(), timedelta(0), "captured_at must be UTC")
        self.assertIn({"label": "loads", "value": 12}, prof["hotspots"])
        reports = [f for f in Path(self.out).iterdir() if f.suffix in (".svg", ".html")]
        self.assertEqual({f.suffix for f in reports}, {".svg", ".html"}, "need .svg + .html")
        for f in reports:
            self.assertGreater(f.stat().st_size, 0, f"{f.name} empty")
        self.assert_no_leak(proc)

    def test_invalid_service_exits_nonzero_without_leak_or_publish(self):
        self.assert_rejected_cleanly(self.import_cpu(service=CANARY))

    def test_fortuna_cpu_import_keeps_service_and_combines_redacted_leaves(self):
        for source in ("py-spy", "perf"):
            proc = run_cli("import-cpu", "--source", source, "--service", "fortuna",
                           "--output", self.out, "--duration", "4.25",
                           stdin=f"parse_markets;parse_market;parse_outcome ({CANARY}:4) 8\n"
                                 f"parse_market;{MARKUP} 1\nrun;{CANARY} 2\n")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assert_no_leak(proc)
            row = json.loads(proc.stdout)["profile"]
            self.assertEqual((row["service"], row["kind"], row["unit"], row["duration_s"]),
                             ("fortuna", "cpu", "samples", 4.25))
            self.assertEqual(row["hotspots"], [{"label": "parse_outcome", "value": 8},
                                               {"label": "other", "value": 3}])
            self.assertIn("fortuna / cpu", (Path(self.out) / row["svg"]).read_text())

    def test_fortuna_has_no_replay_or_ram_import(self):
        for command in (("import-ram", "--input", CANARY), ("replay", "--kind", "cpu"),
                        ("replay", "--kind", "baseline")):
            proc = run_cli(*command, "--service", "fortuna", "--output", self.out)
            self.assert_rejected_cleanly(proc)
            self.assertEqual(proc.returncode, 2)

    def test_corrupt_input_exits_nonzero_without_leak_or_publish(self):
        bad = f"run (hidden.py:1);loads (decoder.py:2) {CANARY}\n"
        self.assert_rejected_cleanly(self.import_cpu(stdin=bad))

    def test_import_never_guesses_or_echoes_invalid_capture_metadata(self):
        for date, duration in (("", "1"), ("2026-01-01", "10"), (CANARY, "5"), ("2026-01-01T00:00:00Z", "nan")):
            self.assert_rejected_cleanly(run_cli(
                "import-cpu", "--source", "perf", "--service", "scanner", "--output", self.out,
                "--captured-at", date, "--duration", duration, stdin="run;loads 2\n"))

    def test_memray_missing_capture_has_sanitized_error(self):
        self.assert_rejected_cleanly(run_cli("import-ram", "--service", "gateway",
                                             "--output", self.out, "--input", CANARY))

    def test_gateway_transport_cannot_claim_scanner_or_inspector_measurements(self):
        for service in ("scanner", "inspector"):
            for kind in ("disk", "network"):
                with self.subTest(service=service, kind=kind):
                    self.assert_rejected_cleanly(run_cli("replay", "--service", service, "--kind", kind,
                                                         "--events", "10", "--cycles", "1", "--output", self.out))

    def test_replay_transports_match_and_use_real_byte_counts(self):
        results = []
        for kind in ("disk", "network"):
            proc = run_cli("replay", "--service", "gateway", "--kind", kind, "--output", self.out,
                           "--events", "10", "--cycles", "2")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            results.append(json.loads(proc.stdout))
        disk, net = results
        self.assertEqual(disk["disk_ops"], 4)
        self.assertEqual(disk["disk_bytes"], net["socket_bytes"] * 2)
        self.assertGreater(net["socket_bytes"], 10000)
        self.assertEqual(disk["digest"], net["digest"])
        profiles = json.loads((Path(self.out) / "index.json").read_text())["profiles"]
        self.assertEqual([(p["kind"], p["unit"]) for p in profiles], [("network", "ns"), ("disk", "bytes")])
        self.assertEqual(sum(h["value"] for h in profiles[1]["hotspots"]), disk["disk_bytes"])
        self.assertEqual(profiles[0]["hotspots"], [{"label": "transfer", "value": net["wait_ns"]}])
        self.assertEqual(profiles[1]["hotspots"], [{"label": "snapshot", "value": disk["disk_bytes"]}])
        for profile in profiles:
            self.assertTrue(profile["id"].startswith("offline-"))
            svg = (Path(self.out) / profile["svg"]).read_text()
            self.assertIn("offline", svg)
            self.assertIn("synthetic Gateway export", svg)

    def test_replay_bounds_and_no_false_empty_profile(self):
        for size in ("9", "401"):
            self.assert_rejected_cleanly(run_cli("replay", "--service", "scanner", "--kind", "cpu",
                                                 "--events", size, "--output", self.out))
        p = self.import_cpu(stdin="py-spy> no output\n")
        self.assert_rejected_cleanly(p)
        self.assertIn("no samples", p.stderr)

    def test_real_scanner_and_inspector_have_results_without_external_profilers(self):
        for service in ("scanner", "inspector"):
            proc = run_cli("replay", "--service", service, "--kind", "baseline",
                           "--events", "10", "--cycles", "1")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            stats = json.loads(proc.stdout)
            self.assertGreater(stats["results"], 0)
            self.assertGreater(stats["cpu_ms"], 0)
            self.assertGreater(stats["quotes"], 0)


if __name__ == "__main__":
    unittest.main()
