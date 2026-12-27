"""Isolated offline tests for measured reader and writer attribution."""
import io
import json
import os
import shutil
import socket
import sys
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tools.profiling import report, service_io


integration = unittest.skipUnless(os.environ.get("PROFILE_IO_INTEGRATION") == "1",
                                  "explicit local I/O integration only")


class ServiceIO(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name).resolve()

    def replay(self, service, kind, measured=True):
        out = service_io.replay(service, kind, 12, 3, measured=measured, scratch=self.root)
        self.assertEqual(list(self.root.iterdir()), [])
        return out

    @integration
    def test_readers_compare_snapshot_and_deltas_without_counting_producer_or_decode(self):
        original = socket.socket.recv_into
        digests = set()
        for service, caller in (("scanner", "RemoteAdapter._batch"), ("inspector", "Hub._pull_locked")):
            baseline, before = self.replay(service, "network", False)
            self.assertIsNone(baseline)
            profile, info = self.replay(service, "network")
            self.assertIs(socket.socket.recv_into, original)
            self.assertEqual(info["digest"], before["digest"])
            digests.add(info["digest"])
            self.assertEqual(info["fixtures"], 36)
            self.assertEqual(info["batches"], ["snapshot", "delta", "delta"])
            self.assertEqual(info["calls"][caller], info["recv_ops"])
            self.assertEqual(info["calls"]["read_changes"], info["recv_ops"])
            self.assertGreater(info["recv_bytes"], info["body_bytes"])
            self.assertGreater(info["body_bytes"], 0)
            self.assertGreater(info["decode_cpu_ns"], 0)
            self.assertGreater(info["wait_ns"], 0)
            self.assertLess(info["wait_ns"], info["wall_ns"])
            if service == "inspector":
                self.assertGreater(info["ingest_ns"], 0)
                self.assertLess(info["wait_ns"] + info["ingest_ns"], info["wall_ns"])
            self.assertEqual(sum(profile.stacks.values()), info["wait_ns"])
            for frames in profile.stacks:
                self.assertEqual((frames[0], frames[-1]), (service, "wait_readable"))
                self.assertTrue(any(f.startswith("wire.py:") for f in frames))
        self.assertEqual(len(digests), 1)

    def test_socket_wait_outside_real_reader_is_rejected(self):
        with self.assertRaises(RuntimeError):
            service_io.ReaderProfile("scanner").add(["scanner", "wait_readable"], 1)

    @integration
    @unittest.skipUnless(sys.platform == "linux" and shutil.which("strace"), "Linux strace")
    def test_atomic_scanner_merge_counts_reads_and_writes_only(self):
        _, before = self.replay("scanner", "disk", False)
        profile, info = self.replay("scanner", "disk")
        self.assertEqual(info["digest"], before["digest"])
        self.assertEqual(info["paths"]["_state_write"]["read_bytes"], info["previous_bytes"])
        writes = info["paths"]["_write_json_atomic"]
        self.assertEqual(writes["write_bytes"], info["state_bytes"])
        self.assertEqual(writes["write_ops"], 3)
        self.assertEqual(writes["rename_ops"], 3)
        self.assertGreater(writes["write_ns"], 0)
        self.assertEqual(sum(profile.stacks.values()), info["previous_bytes"] + info["state_bytes"])
        self.assertEqual({s[0] for s in profile.stacks}, {"scanner"})
        self.assertEqual({s[-1] for s in profile.stacks}, {"read", "write"})

    @integration
    @unittest.skipUnless(sys.platform == "linux" and shutil.which("strace"), "Linux strace")
    def test_distinct_sqlite_writers_exclude_bootstrap_verification_and_sync_from_bytes(self):
        _, before = self.replay("inspector", "disk", False)
        profile, info = self.replay("inspector", "disk")
        self.assertEqual(info["digest"], before["digest"])
        self.assertEqual((info["entries"], info["episodes"]), (36, 36))
        paths = info["paths"]
        self.assertEqual(set(paths), {"History.flush", "ArbHistory.write"})
        for p in paths.values():
            self.assertGreater(p["write_ops"], 0)
            self.assertGreater(p["write_bytes"], 0)
        self.assertGreater(paths["ArbHistory.write"]["sync_ns"], 0)
        self.assertEqual({s[0] for s in profile.stacks}, {"inspector"})
        self.assertTrue(any("execute" in frames for frames in profile.stacks))
        self.assertTrue(any(f.startswith("arb_history.py:") for frames in profile.stacks for f in frames))
        self.assertEqual(sum(profile.stacks.values()),
                         sum(p["write_bytes"] + p.get("read_bytes", 0) for p in paths.values()))
        row = report.publish(self.root, "inspector", profile, offline=True)
        self.assertEqual((row["kind"], row["unit"]), ("disk", "bytes"))
        self.assertEqual(json.loads((self.root / "index.json").read_text())["profiles"], [row])

    def test_incomplete_or_unmatched_trace_fails_closed(self):
        mark = "write(0x3, 0x1, 0) = 0 <0.000001>\n"
        write = "write(0x4, 0x1, 0x4) = 0x4 <0.000003>\n"
        for trace in (mark + write, mark + "unexpected\n" + mark, mark * 3, write, mark + write + mark):
            info = {"markers": [["_state_write", ["scanner", "other"]], None], "fd": 3,
                    "duration": 0.1, "captured_at": "2026-01-01T00:00:00+00:00",
                    "previous_bytes": 4, "state_bytes": 4}
            with self.subTest(trace=trace), self.assertRaises(ValueError):
                service_io.disk_profile(trace, info)

    def test_sqlite_trace_counts_returned_bytes_only_inside_writer_markers(self):
        mark = "write(0x3, 0x1, 0) = 0 <0.000001>\n"
        data = "pwrite64(0x5, 0x1, 0x20, 0) = 0x10 <0.000003>\n"
        sync = "fdatasync(0x5) = 0 <0.000008>\n"
        trace = data + mark + data + mark + data + mark + data * 2 + sync + mark + data
        info = {"markers": [["History.flush", ["inspector", "other", "execute"]], None,
                            ["ArbHistory.write", ["inspector", "write", "arb_history.py:937", "execute"]],
                            None], "fd": 3, "duration": 0.1, "captured_at": "2026-01-01T00:00:00+00:00"}
        profile = service_io.disk_profile(trace, info)
        self.assertEqual(sum(profile.stacks.values()), 48)
        self.assertEqual(info["paths"]["History.flush"]["write_bytes"], 16)
        self.assertEqual(info["paths"]["ArbHistory.write"],
                         dict(write_bytes=32, write_ops=2, write_ns=6000, sync_ops=1, sync_ns=8000))

    def test_record_uses_offline_s2_contract_for_all_four_paths(self):
        expected = []
        for service in ("scanner", "inspector"):
            for kind, source, op, caller, unit in (("disk", "file", "write", "other", "bytes"),
                                                   ("network", "select", "wait_readable", "wire.py:278", "ns")):
                p = report.Profile(source, 0.15)
                p.add([service, "canary", caller, op], 13)
                result = {"digest": "a" * 64, "cpu_ns": 10, "wall_ns": 30}
                with patch.object(service_io, "replay", side_effect=[(None, result), (p, result)]):
                    summary = service_io.record(self.root, service, kind, 10, 1)
                row = summary["profile"]
                self.assertEqual((row["service"], row["kind"], row["unit"]), (service, kind, unit))
                self.assertTrue(row["id"].startswith(f"offline-{service}-{kind}-"))
                self.assertEqual(row["hotspots"], [{"label": op if caller == "other" else caller, "value": 13}])
                self.assertEqual(summary["total"], 13)
                svg = (self.root / row["svg"]).read_text()
                self.assertIn(f"offline / {service} / {kind}", svg)
                self.assertIn(f"{op}: 13 {unit}", svg)
                self.assertIn(svg, (self.root / row["html"]).read_text())
                expected.insert(0, row)
        with report.private_directory(self.root) as fd:
            self.assertEqual(report._index(fd), expected)
        self.assertEqual(len(list(self.root.iterdir())), 9)
        for f in self.root.iterdir():
            self.assertEqual(f.stat().st_mode & 0o777, 0o600)
            self.assertNotIn("canary", f.read_text())

    def test_record_rejects_mismatched_results_service_source_or_operation(self):
        for source, service, op, digest in (("file", "scanner", "read", "b"),
                                            ("file", "inspector", "write", "a"),
                                            ("select", "scanner", "write", "a"),
                                            ("file", "scanner", "wait_readable", "a")):
            p = report.Profile(source, 1)
            p.add([service, op], 1)
            runs = [(None, {"digest": "a" * 64}), (p, {"digest": digest * 64})]
            with patch.object(service_io, "replay", side_effect=runs), self.assertRaises(ValueError):
                service_io.record(self.root, "scanner", "disk", 10, 1)
        self.assertFalse(list(self.root.iterdir()))

    def test_record_refuses_unsafe_or_replaced_output(self):
        out = self.root / "profiles"
        out.mkdir(mode=0o700)
        p = report.Profile("file", 1)
        p.add(["scanner", "other", "write"], 5)

        def replay(*args, measured, **kwargs):
            if measured:
                out.rename(self.root / "old")
                out.mkdir(mode=0o700)
            return (p if measured else None), {"digest": "a" * 64, "wall_ns": 30, "cpu_ns": 10}

        with patch.object(service_io, "replay", replay):
            out.chmod(0o750)
            with self.assertRaises(ValueError):
                service_io.record(out, "scanner", "disk", 10, 1)
            out.chmod(0o700)
            with self.assertRaises(ValueError):
                service_io.record(out, "scanner", "disk", 10, 1)
        self.assertFalse(list(out.iterdir()))
        self.assertFalse(list((self.root / "old").iterdir()))

    def test_scratch_and_existing_operational_profiles_stay_separate(self):
        p = report.Profile("file", 1)
        p.add(["scanner", "other", "write"], 5)
        sample = {"digest": "a" * 64}
        out = self.root / "profiles"
        out.mkdir(mode=0o700)
        with patch.object(service_io, "replay", side_effect=[(None, sample), (p, sample)]):
            with self.assertRaises(ValueError):
                service_io.record(out, "scanner", "disk", 10, 1, scratch=out)
        report.publish(out, "scanner", p)
        prior = {f.name: f.read_bytes() for f in out.iterdir()}
        with patch.object(service_io, "replay", side_effect=[(None, sample), (p, sample)]):
            with self.assertRaises(ValueError):
                service_io.record(out, "scanner", "disk", 10, 1, scratch=self.root)
        self.assertEqual({f.name: f.read_bytes() for f in out.iterdir()}, prior)

    def test_worker_refuses_preexisting_state(self):
        state = self.root / "state.json"
        state.write_bytes(b"untouched")
        with chdir(self.root), self.assertRaises(FileExistsError):
            service_io._disk("scanner", 10, 1, False)
        self.assertEqual(state.read_bytes(), b"untouched")
        self.assertEqual(os.listdir(self.root), ["state.json"])

    def test_rejects_wrong_target_or_unbounded_work(self):
        for args in (("gateway", "disk", 10, 2), ("scanner", "cpu", 10, 2),
                     ("scanner", "network", 401, 2), ("inspector", "disk", 10, 9)):
            with self.assertRaises(ValueError):
                service_io.replay(*args, scratch=self.root)
        self.assertFalse(list(self.root.iterdir()))

    def test_cli_discards_child_diagnostics_and_rejected_options(self):
        argv = ["service_io", "--service", "scanner", "--kind", "network", "--output", str(self.root)]
        for extra in ([], ["--pid", "canary"]):
            output = io.StringIO()
            failed = SimpleNamespace(returncode=1, stdout="canary", stderr="canary")
            with (patch.object(sys, "argv", argv + extra),
                  patch.object(service_io.subprocess, "run", return_value=failed),
                  redirect_stderr(output), redirect_stdout(output), self.assertRaises(SystemExit) as exc):
                service_io.cli()
            self.assertNotEqual(exc.exception.code, 0)
            self.assertNotIn("canary", output.getvalue() + str(exc.exception))
            self.assertFalse(list(self.root.iterdir()))

    def test_cli_fake_child_uses_network_units_and_excludes_wire_data(self):
        def fake_child(cmd, **kwargs):
            measured = json.loads(cmd[-1])[-1]
            result = dict(digest="a" * 64, wall_ns=10, cpu_ns=4)
            if measured:
                result.update(stacks=[[["inspector", "wire.py:288", "wait_readable"], 3]],
                              duration=0.1, captured_at="2026-01-01T00:00:00+00:00",
                              recv_ops=1, recv_bytes=32, body_bytes=24, wait_ns=3)
            return SimpleNamespace(returncode=0, stdout=json.dumps(result), stderr="")

        argv = ["service_io", "--service", "inspector", "--kind", "network", "--output", str(self.root)]
        output = io.StringIO()
        with (patch.object(sys, "argv", argv), redirect_stdout(output),
              patch.object(service_io.subprocess, "run", fake_child),
              patch.object(service_io.shutil, "disk_usage", return_value=SimpleNamespace(free=12 << 30))):
            service_io.cli()
        summary = json.loads(output.getvalue())
        self.assertTrue(summary["synthetic"])
        self.assertEqual(summary["profile"]["unit"], "ns")
        self.assertEqual(summary["total"], 3)
        self.assertNotIn("stacks", summary["measured"])
        self.assertNotIn("recv_bytes", (self.root / "index.json").read_text())
