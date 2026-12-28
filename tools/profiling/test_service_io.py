"""Isolated offline tests for measured reader and writer attribution."""
import fcntl
import io
import json
import os
import shutil
import signal
import socket
import stat
import sys
import tempfile
import threading
import unittest
from collections import Counter
from contextlib import ExitStack, chdir, redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import replace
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

    def publish_pair(self, service, kind, before, profile, info):
        with patch.object(service_io, "replay", side_effect=[(None, before), (profile, info)]):
            return service_io.record(self.root, service, kind, 12, 3)["profile"]

    @integration
    def test_readers_compare_snapshot_and_deltas_without_counting_producer_or_decode(self):
        original = socket.socket.recv_into
        digests = set()
        for service, caller in (("scanner", "RemoteAdapter._batch"), ("inspector", "Hub._pull_locked")):
            with tempfile.TemporaryDirectory(dir=self.root) as scratch:
                baseline, before = service_io.replay(service, "network", 12, 3, measured=False, scratch=scratch)
                profile, info = service_io.replay(service, "network", 12, 3, scratch=scratch)
                self.assertFalse(os.listdir(scratch))
            self.assertIsNone(baseline)
            self.assertEqual(self.publish_pair(service, "network", before, profile, info)["unit"], "ns")
            self.assertIs(socket.socket.recv_into, original)
            self.assertEqual(info["digest"], before["digest"])
            for key in ("response_digest", "recv_bytes", "body_bytes", "batches"):
                self.assertEqual(info[key], before[key])
            digests.add(info["digest"])
            self.assertEqual(info["fixtures"], 36)
            self.assertEqual(info["batches"], ["snapshot", "delta", "delta"])
            self.assertEqual(info["wait_path"], [caller, "read_changes", "IO.wait_readable"])
            self.assertEqual(info["wait_samples"], info["recv_ops"])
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

    @integration
    def test_slow_vector_encoding_finishes_before_the_reader_window(self):
        from surebet.ingestion import vectors

        encoded, seen = [], []
        encode, wait = vectors.encode, service_io.capture.select.select

        def delayed(batch, basis):
            threading.Event().wait(0.01)
            yield from encode(batch, basis)
            encoded.append(batch.kind)

        def observe(*args):
            seen.append(list(encoded))
            return wait(*args)

        with (chdir(self.root), patch.object(vectors, "encode", delayed),
              patch.object(service_io.capture.select, "select", observe)):
            info = service_io._network("scanner", 10, 2, True)
        self.assertTrue(seen)
        self.assertTrue(all(kinds == ["snapshot", "delta"] for kinds in seen))
        self.assertEqual(info["wait_scope"], "client_select_prerendered")

    @integration
    def test_inspector_rejects_changed_decoded_envelope_and_size(self):
        from surebet.ingestion import wire

        decode = wire.decode_changes
        for field in ("kind", "at", "size"):
            def corrupt(*args, **kwargs):
                batch, size = decode(*args, **kwargs)
                if batch.kind == "delta":
                    if field == "size":
                        return batch, size + 1
                    if field == "at":
                        return replace(batch, at=batch.at + 0.1), size
                    return replace(batch, kind="snapshot", after=None), size
                return batch, size

            with (self.subTest(field=field), tempfile.TemporaryDirectory(dir=self.root) as work,
                  chdir(work), patch.object(wire, "decode_changes", corrupt), self.assertRaises(ValueError)):
                service_io._network("inspector", 10, 2, True)

    @integration
    def test_same_size_wire_change_is_rejected_even_with_valid_json(self):
        import socketserver

        write = socketserver._SocketWriter.write

        def corrupt(writer, data):
            return write(writer, data.replace(b"no-store", b"no-cache"))

        with (chdir(self.root), patch.object(socketserver._SocketWriter, "write", corrupt),
              self.assertRaises(ValueError)):
            service_io._network("scanner", 10, 1, False)

    def test_socket_wait_outside_real_reader_is_rejected(self):
        with self.assertRaises(RuntimeError):
            service_io.ReaderProfile("scanner").add(["scanner", "wait_readable"], 1)

    def test_scanner_root_alone_does_not_prove_reader_provenance(self):
        from surebet.ingestion import wire
        from surebet.inspector.hub import Hub

        profile = service_io.ReaderProfile("scanner")
        wait = service_io.capture.IO.wait_readable.__code__
        for codes in ([wait, wire.RemoteAdapter._batch.__code__],
                      [wait, wire.read_changes.__code__, Hub._pull_locked.__code__]):
            with patch.object(service_io, "_frames", return_value=(["scanner", "wait_readable"], codes)):
                with self.assertRaises(RuntimeError):
                    profile.add([], 1)
        self.assertFalse(profile.stacks)

    def test_ready_read_without_elapsed_sample_is_detected_even_after_good_read(self):
        from surebet.ingestion import wire

        profile = service_io.ReaderProfile("scanner")
        info, peer = Counter(), object()
        sock = SimpleNamespace(fileno=lambda: 0, getpeername=lambda: peer, gettimeout=lambda: 1)
        capture = service_io.capture
        codes = [capture.IO.wait_readable.__code__, wire.read_changes.__code__, wire.RemoteAdapter._batch.__code__]
        with ExitStack() as stack:
            stack.enter_context(patch.object(socket.socket, "recv_into", lambda sock, buf: 1))
            stack.enter_context(patch.object(capture.os, "fstat", return_value=SimpleNamespace(st_mode=stat.S_IFSOCK)))
            stack.enter_context(patch.object(capture.select, "select", return_value=([sock], [], [])))
            stack.enter_context(patch.object(capture.time, "monotonic_ns", side_effect=[0, 1, 1, 1]))
            stack.enter_context(patch.object(service_io, "_frames", return_value=(["scanner", "wait_readable"], codes)))
            service_io._observe(stack, peer, profile, info)
            self.assertEqual(socket.socket.recv_into(sock, bytearray(1)), 1)
            with self.assertRaises(ValueError):
                socket.socket.recv_into(sock, bytearray(1))
        self.assertEqual((profile.wait_samples, info["recv_ops"]), (1, 2))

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
        self.assertEqual(self.publish_pair("scanner", "disk", before, profile, info)["unit"], "bytes")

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
        for writer, wal in info["wal"].items():
            self.assertEqual(len(wal["sizes"]), 4)
            self.assertEqual(paths[writer]["write_bytes"], wal["sizes"][-1] - wal["sizes"][0])
        self.assertEqual(info["wal"], before["wal"])
        self.assertGreater(paths["ArbHistory.write"]["sync_ns"], 0)
        self.assertEqual({s[0] for s in profile.stacks}, {"inspector"})
        self.assertTrue(any("execute" in frames for frames in profile.stacks))
        self.assertTrue(any(f.startswith("arb_history.py:") for frames in profile.stacks for f in frames))
        self.assertEqual(sum(profile.stacks.values()),
                         sum(p["write_bytes"] + p.get("read_bytes", 0) for p in paths.values()))
        row = self.publish_pair("inspector", "disk", before, profile, info)
        self.assertEqual((row["kind"], row["unit"]), ("disk", "bytes"))
        self.assertEqual(json.loads((self.root / "index.json").read_text())["profiles"], [row])

    def test_incomplete_or_unmatched_trace_fails_closed(self):
        mark = "write(0x3, 0x1, 0) = 0 <0.000001>\n"
        write = "write(0x4, 0x1, 0x4) = 0x4 <0.000003>\n"
        for i, trace in enumerate((mark + write, mark + "unexpected\n" + mark, mark * 3, write, mark + write + mark)):
            info = {"markers": [["_state_write", ["scanner", "other"]], None], "fd": 3,
                    "duration": 0.1, "captured_at": "2026-01-01T00:00:00+00:00",
                    "previous_bytes": 4, "state_bytes": 4}
            for suffix in ("", self.summary(trace.splitlines(keepends=True))):
                with self.subTest(case=i, summary=bool(suffix)), self.assertRaises(ValueError):
                    service_io.disk_profile(trace + suffix, deepcopy(info))

    def sqlite_evidence(self):
        mark = "write(0x3, 0x1, 0) = 0 <0.000001>\n"

        def frame(fd):
            return (f"pwrite64({fd:#x}, 0x1, 0x18, 0x238) = 0x18 <0.000003>\n"
                    f"pwrite64({fd:#x}, 0x1, 0x200, 0x250) = 0x200 <0.000003>\n")

        sync = "fdatasync(0x5) = 0 <0.000008>\n"
        trace = frame(4) + mark + frame(4) + mark + frame(5) + mark + frame(5) + sync + mark + frame(5)
        info = {"markers": [["History.flush", ["inspector", "other", "execute"]], None,
                            ["ArbHistory.write", ["inspector", "write", "arb_history.py:937", "execute"]],
                            None], "fd": 3, "duration": 0.1, "captured_at": "2026-01-01T00:00:00+00:00",
                "cycles": 1, "wal_fds": {"History.flush": [4], "ArbHistory.write": [5]},
                "wal": {w: dict(page=512, sizes=[568, 1104]) for w in ("History.flush", "ArbHistory.write")}}
        return trace.splitlines(keepends=True), info

    def summary(self, lines):
        counts = Counter(line.split("(")[0] for line in lines)
        return ("calls syscall\n----- -------\n" + "".join(f"{n} {op}\n" for op, n in counts.items())
                + f"----- -------\n{len(lines)} total\n")

    def test_sqlite_trace_counts_returned_bytes_only_inside_writer_markers(self):
        lines, info = self.sqlite_evidence()
        profile = service_io.disk_profile("".join(lines) + self.summary(lines), info)
        self.assertEqual(sum(profile.stacks.values()), 1072)
        self.assertEqual(info["paths"]["History.flush"]["write_bytes"], 536)
        self.assertEqual(info["paths"]["ArbHistory.write"],
                         dict(write_bytes=536, write_ops=2, write_ns=6000, sync_ops=1, sync_ns=8000))

    def test_sqlite_rejects_one_write_per_writer_and_corrupt_or_missing_events(self):
        lines, info = self.sqlite_evidence()
        truncated = [x for i, x in enumerate(lines) if i not in (4, 10)]
        cases = [truncated, lines[:3] + lines[4:], lines[:11] + lines[12:],
                 lines[:3] + [lines[4], lines[3]] + lines[5:], lines[:3] + lines[3:4] + lines[3:]]
        for old, new in (("0x238", "0x239"), ("0x4,", "0x5,"), ("= 0x18", "= 0x17"),
                         ("0x18,", "0x19,"), ("0x1,", "bad,")):
            cases.append(lines[:3] + [lines[3].replace(old, new)] + lines[4:])
        for i, bad in enumerate(cases):
            with self.subTest(case=i), self.assertRaises(ValueError):
                # Even a matching syscall count cannot replace independent file evidence.
                service_io.disk_profile("".join(bad) + self.summary(bad), deepcopy(info))
        for text in ("".join(truncated), "".join(lines), "".join(lines[:-1]) + self.summary(lines)):
            with self.assertRaises(ValueError):
                service_io.disk_profile(text, deepcopy(info))

    def scanner_evidence(self):
        p = report.Profile("file", 0.15)
        p.add(["scanner", "canary", "read"], 4)
        p.add(["scanner", "other", "other", "write"], 13)
        return p, dict(digest="a" * 64, cycles=1, previous_bytes=4, state_bytes=13,
                       paths={"_state_write": dict(read_bytes=4),
                              "_write_json_atomic": dict(write_bytes=13, rename_ops=1)})

    def reader_evidence(self, service):
        from surebet.ingestion import wire

        caller = "RemoteAdapter._batch" if service == "scanner" else "Hub._pull_locked"
        site = f"wire.py:{wire.RemoteAdapter._batch.__code__.co_firstlineno + 8}" if service == "scanner" else "other"
        p = report.Profile("select", 0.15)
        p.add([service, site, f"wire.py:{wire.read_changes.__code__.co_firstlineno + 8}", "wait_readable"], 13)
        return p, dict(digest="a" * 64, response_digest="b" * 64, fixtures=10, batches=["snapshot"],
                       body_bytes=100, recv_bytes=150, recv_ops=1, wait_ns=13, wait_samples=1,
                       wait_scope="client_select_prerendered", wait_path=[caller, "read_changes", "IO.wait_readable"])

    def test_record_uses_offline_s2_contract_for_all_four_paths(self):
        expected = []
        for service in ("scanner", "inspector"):
            for kind, unit in (("disk", "bytes"), ("network", "ns")):
                if kind == "network":
                    p, result = self.reader_evidence(service)
                    total, label, hotspot, width = 13, next(iter(p.stacks))[-2], 13, 13
                elif service == "scanner":
                    p, result = self.scanner_evidence()
                    total, label, hotspot, width = 17, "write", 13, 13
                else:
                    lines, result = self.sqlite_evidence()
                    p = service_io.disk_profile("".join(lines) + self.summary(lines), result)
                    result.update(digest="a" * 64, entries=10, episodes=10)
                    total, label, hotspot, width = 1072, "execute", 1072, 536
                with patch.object(service_io, "replay", side_effect=[(None, result), (p, result)]):
                    summary = service_io.record(self.root, service, kind, 10, 1)
                row = summary["profile"]
                self.assertEqual((row["service"], row["kind"], row["unit"]), (service, kind, unit))
                self.assertTrue(row["id"].startswith(f"offline-{service}-{kind}-"))
                self.assertEqual(row["hotspots"][0], {"label": label, "value": hotspot})
                self.assertEqual(summary["total"], total)
                svg = (self.root / row["svg"]).read_text()
                self.assertIn(f"offline / {service} / {kind}", svg)
                self.assertIn(f"{label}: {width} {unit}", svg)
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

    def test_record_requires_the_reader_path_and_matching_response_evidence(self):
        valid, info = self.reader_evidence("inspector")
        good = next(iter(valid.stacks))
        for frames, change in ((["inspector", "wait_readable"], {}),
                               (["inspector", good[2], "wait_readable"], {}),
                               (["inspector", "other", "wire.py:1", "wait_readable"], {}),
                               ([*good[:-1], "scanner", "wait_readable"], {}),
                               (good, dict(wait_path=["RemoteAdapter._batch", "read_changes", "IO.wait_readable"])),
                               (good, dict(wait_samples=2)), (good, dict(wait_ns=4)),
                               (good, dict(batches=["delta"])), (good, dict(fixtures=9)),
                               (good, dict(response_digest="c" * 64)),
                               (good, dict(recv_bytes=149)), (good, dict(body_bytes=101))):
            p = report.Profile("select", 1)
            p.add(frames, 13)
            with (self.subTest(change=tuple(change)), patch.object(service_io, "replay",
                  side_effect=[(None, info), (p, {**info, **change})]), self.assertRaises(ValueError)):
                service_io.record(self.root, "inspector", "network", 10, 1)
        self.assertFalse(list(self.root.iterdir()))

    def test_record_rejects_missing_writer_and_changed_byte_evidence(self):
        valid, info = self.scanner_evidence()
        missing = report.Profile("file", 0.15)
        missing.add(["scanner", "write"], 17)
        for profile, change in ((missing, {}), (valid, {"state_bytes": 12}), (valid, {"cycles": 2})):
            with (patch.object(service_io, "replay", side_effect=[(None, info), (profile, {**info, **change})]),
                  self.assertRaises(ValueError)):
                service_io.record(self.root, "scanner", "disk", 10, 1)
        self.assertFalse(list(self.root.iterdir()))

    def test_record_refuses_unsafe_or_replaced_output(self):
        out = self.root / "profiles"
        out.mkdir(mode=0o700)
        p, info = self.scanner_evidence()

        def replay(*args, measured, **kwargs):
            if measured:
                out.rename(self.root / "old")
                out.mkdir(mode=0o700)
            return (p if measured else None), info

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

    def test_scratch_reserve_applies_before_both_kinds_of_replay(self):
        space = SimpleNamespace(free=(9 << 30) + (100 << 20) - 1)
        with patch.object(service_io.shutil, "disk_usage", return_value=space):
            for kind in ("network", "disk"):
                with self.subTest(kind=kind), self.assertRaisesRegex(OSError, "insufficient offline scratch"):
                    self.replay("scanner", kind)
        self.assertFalse(list(self.root.iterdir()))

    @integration
    def test_child_rejects_oversized_stdout_and_stderr_before_parsing(self):
        for fd in (1, 2):
            cmd = [sys.executable, "-B", "-c",
                   f"import os; os.write({fd}, b' ' * ((2 << 20) + 1)); print('{{}}')"]
            with self.subTest(fd=fd), patch.object(service_io, "_trace_args", return_value=cmd):
                with self.assertRaises(OverflowError):
                    try:
                        self.replay("scanner", "disk")
                    except (KeyError, ValueError):
                        self.fail("unbounded data reached the parser")
            self.assertFalse(list(self.root.iterdir()))

    @integration
    def test_traced_timeout_reaps_detached_descendant(self):
        self.traced_failure("timeout", TimeoutError)

    @integration
    def test_traced_interrupt_reaps_detached_descendant(self):
        self.traced_failure("interrupt", KeyboardInterrupt)

    @integration
    def test_traced_overflow_reaps_detached_descendant(self):
        self.traced_failure("overflow", OverflowError)

    def traced_failure(self, mode, error):
        # A detached grandchild retains a separate lock even after its parent dies.
        worker = """
import fcntl, os, select, socket
assert os.geteuid() and [n for i,n in socket.if_nameindex()] == ['lo']
r, w = os.pipe()
pid = os.fork()
if not pid:
    os.setsid()
    fd = os.open('descendant', os.O_CREAT | os.O_WRONLY, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    os.write(w, b'1')
    select.select([], [], [], 4)
    os._exit(0)
fd = os.open('tracee', os.O_CREAT | os.O_WRONLY, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX)
assert os.read(r, 1)
os.write(1, b'ready\\n')
if MODE == 'overflow':
    os.write(2, b'x' * ((2 << 20) + 1))
os.waitpid(pid, 0)
"""
        initial = {p.name for p in Path("/proc").iterdir() if p.name.isdigit()}
        read, trace = os.read, service_io._trace_args
        with ExitStack() as stack:
            locks = []

            def command(path):
                return trace(path) + [sys.executable, "-B", "-c", f"MODE={mode!r}\n" + worker]

            def observe(fd, size):
                data = read(fd, size)
                if data == b"ready\n":
                    for name in ("tracee", "descendant"):
                        f = stack.enter_context(next(self.root.iterdir()).joinpath(name).open("rb"))
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        locks.append(f)
                    if mode == "interrupt":
                        signal.raise_signal(signal.SIGINT)
                return data

            with (patch.object(service_io, "_trace_args", command),
                  patch.object(service_io, "CHILD_TIMEOUT", 1),
                  patch.object(os, "read", observe), self.assertRaises(error)):
                self.replay("scanner", "disk")
            self.assertEqual(len(locks), 2)
            for f in locks:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(initial, {p.name for p in Path("/proc").iterdir() if p.name.isdigit()})
            self.assertFalse(list(self.root.iterdir()))

    def test_cli_discards_child_diagnostics_and_rejected_options(self):
        argv = ["service_io", "--service", "scanner", "--kind", "network", "--output", str(self.root)]
        for extra in ([], ["--pid", "canary"]):
            output = io.StringIO()
            with (patch.object(sys, "argv", argv + extra),
                  patch.object(service_io, "_run_child", side_effect=RuntimeError("canary")),
                  redirect_stderr(output), redirect_stdout(output), self.assertRaises(SystemExit) as exc):
                service_io.cli()
            self.assertNotEqual(exc.exception.code, 0)
            self.assertNotIn("canary", output.getvalue() + str(exc.exception))
            self.assertFalse(list(self.root.iterdir()))

    def test_cli_fake_child_uses_network_units_and_excludes_wire_data(self):
        def fake_child(cmd, path):
            measured = json.loads(cmd[-1])[-1]
            profile, result = self.reader_evidence("inspector")
            if measured:
                result.update(stacks=list(profile.stacks.items()), duration=0.1, captured_at=profile.captured_at)
            return json.dumps(result), ""

        argv = ["service_io", "--service", "inspector", "--kind", "network", "--output", str(self.root),
                "--events", "10", "--cycles", "1"]
        output = io.StringIO()
        with (patch.object(sys, "argv", argv), redirect_stdout(output),
              patch.object(service_io, "_run_child", fake_child),
              patch.object(service_io.shutil, "disk_usage", return_value=SimpleNamespace(free=12 << 30))):
            service_io.cli()
        summary = json.loads(output.getvalue())
        self.assertTrue(summary["synthetic"])
        self.assertEqual(summary["profile"]["unit"], "ns")
        self.assertEqual(summary["total"], 13)
        self.assertNotIn("stacks", summary["measured"])
        self.assertNotIn("recv_bytes", (self.root / "index.json").read_text())
