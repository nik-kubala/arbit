"""Serial, synthetic tests. Never call systemd or open operational paths."""
from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
from pathlib import Path
import stat
import struct
import sys
import types
import unittest
from unittest.mock import patch


def module(name):
    p = Path(__file__).with_name(name + ".py")
    mod = types.ModuleType(name)
    mod.__file__ = str(p)
    exec(compile(p.read_bytes(), str(p), "exec"), vars(mod))
    return mod


c = module("caller")
AUDIT = "/var/lib/surebet-server/collection-ops/audit.sqlite3"
GIB = 1 << 30
NS = 10**9
PSI = b"some avg10=0.00 avg60=0.00 avg300=0.00 total=72\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=1\n"
GUARD = b"""ExecMainExitTimestamp=@1700000000
Job=
SubState=failed
ExecMainCode=1
Id=surebet-server-collection-guard.service
MainPID=0
LoadState=loaded
WatchdogUSec=15s
InactiveEnterTimestamp=@1700000001
ExecMainStatus=1
ActiveState=failed
Result=exit-code
"""
TIMES = {"ExecMainExitTimestamp": 1700000000, "InactiveEnterTimestamp": 1700000001}
LINUX = "--linux-system" in sys.argv
if LINUX:
    sys.argv.remove("--linux-system")


def encoded(obj):
    return json.dumps(obj).encode()


class Contracts(unittest.TestCase):
    def test_w0b_uses_only_unambiguous_absolute_size(self):
        good = {AUDIT: {"size": 8192}}
        self.assertEqual(c.audit_size({"databases": good}), 8192)
        for db in ({}, {"audit.sqlite3": {"size": 8192}},
                   {**good, AUDIT.replace("/audit", "//audit"): {"size": 8192}},
                   {**good, AUDIT.replace("/audit", "/./audit"): {"size": 8192}},
                   *({AUDIT: {"size": n}} for n in (False, 1, 8192.0, "8192", 8388609))):
            with self.subTest(db=db), self.assertRaises(ValueError):
                c.audit_size({"databases": db})

    def test_w0c_absent_then_exact_marker_now(self):
        pin = {"path": "/synthetic/off", "off_sha256": "a" * 64}
        marker = {"path": pin["path"], "target": "off", "present": False}
        good = {"marker": marker, "off_sha256": pin["off_sha256"]}
        c.check_marker(good, pin, b"off\n")
        for data in (b"off", b"off\n\n", b"on\n"):
            with self.assertRaises(ValueError):
                c.check_marker(good, pin, data)
        for change in ({"present": 0}, {"present": True}, {"path": "/wrong"},
                       {"target": "off\n"}, {"target": ""}):
            with self.assertRaises(ValueError):
                c.check_marker({**good, "marker": {**marker, **change}}, pin, b"off\n")
        with self.assertRaises(ValueError):
            c.check_marker({**good, "off_sha256": "b" * 64}, pin, b"off\n")

    def test_duplicate_keys_and_invalid_numbers_are_not_evidence(self):
        for data in (b'{"marker":{"present":true,"present":false}}', b'{"a":NaN}', b'[]'):
            with self.assertRaises(ValueError):
                c.decode(data)

    def test_unordered_single_unit_exact_times(self):
        c.guard(GUARD, TIMES)
        c.guard(b"\n".join(reversed(GUARD.splitlines())) + b"\n", TIMES)
        for key in TIMES:
            with self.assertRaises(ValueError):
                c.guard(GUARD, {**TIMES, key: TIMES[key] + 1})
        for source, altered in ((b"@1700000000", b"Tue 2023-11-14 22:13:20 CET"),
                                (b"@1700000001", b"@1700000001.1"),
                                (b"MainPID=0", b"MainPID=1"), (b"15s", b"16s"),
                                (b"Status=1", b"Status=0"), (b"Code=1", b"Code=2"),
                                (b"failed", b"inactive"), (b"exit-code", b"signal")):
            with self.subTest(source=source), self.assertRaises(ValueError):
                c.guard(GUARD.replace(source, altered), TIMES)
        for extra in (b"MainPID=0\n", GUARD, b"bad\n"):
            with self.assertRaises(ValueError):
                c.guard(GUARD + extra, TIMES)

    def test_pressure_requires_all_six_exact_zeroes_only_on_entry(self):
        c.pressure(PSI, True)
        for row in (0, 1):
            for col in (b"avg10", b"avg60", b"avg300"):
                lines = PSI.splitlines(keepends=True)
                lines[row] = lines[row].replace(col + b"=0.00", col + b"=0.01")
                with self.subTest(row=row, col=col), self.assertRaises(ValueError):
                    c.pressure(b"".join(lines), True)
                c.pressure(b"".join(lines), False)
        for bad in (b"", PSI.splitlines()[0], PSI + PSI, PSI.replace(b"avg60", b"avg10"),
                    PSI.replace(b"0.00", b"nan"), PSI.replace(b"0.00", b"100.01")):
            with self.assertRaises(ValueError):
                c.pressure(bad, False)

    def test_attempt_cannot_extend_deadline_or_reuse_accounting(self):
        nonce = "1" * 64
        grant = {"nonce": nonce, "scope": "w0g.identity.once", "issued": 10, "expires": 910,
                 "account": "2" * 64, "facts": "3" * 64}
        self.assertEqual(c.window(grant, nonce, 11 * NS, 5 * NS), 904 * NS)
        for change in ({"nonce": "0"*64}, {"issued": 12}, {"expires": 911}, {"expires": 11},
                       {"expires": 13.0}, {"scope": "backup"}, {"account": True}, {"facts": ""}):
            with self.assertRaises(ValueError):
                c.window({**grant, **change}, nonce, 11 * NS, 5 * NS)


class Controls(unittest.TestCase):
    def test_capacity_including_ancestor_and_events(self):
        prefix = "/sys/fs/cgroup/session"
        files = {"/proc/self/cgroup": b"0::/session/job\n", "/proc/meminfo": b"MemAvailable: 12582912 kB\n",
                 "/proc/vmstat": b"oom_kill 4\npswpout 2\n"}
        for folder in (prefix, prefix + "/job"):
            for name, value in {"memory.max": b"max", "memory.high": str(13*GIB).encode(),
                                "memory.current": str(GIB).encode(), "memory.swap.max": b"0",
                                "memory.swap.current": b"0", "memory.events": b"oom 1\noom_kill 0\n"}.items():
                files[folder + "/" + name] = value
            for kind in ("cpu", "memory", "io"):
                files[folder + "/" + kind + ".pressure"] = files["/proc/pressure/" + kind] = PSI
        disk = types.SimpleNamespace(f_bavail=12, f_frsize=GIB)
        with patch.object(Path, "read_bytes", lambda p: files[str(p)]), patch.object(os, "statvfs", return_value=disk):
            baseline = c.resources(None)
            for key, bad in (("/proc/pressure/io", PSI.replace(b"0.00", b"0.01")),
                             (prefix+"/memory.pressure", PSI.replace(b"0.00", b"0.01")),
                             (prefix+"/job/cpu.pressure", b"")):
                with patch.dict(files, {key: bad}), self.assertRaises(ValueError):
                    c.resources(None)
            disk.f_bavail = 9
            c.resources(baseline)
            with self.assertRaises(ValueError):
                c.resources(None)
            for key, bad in (("/proc/vmstat", b"oom_kill 4\npswpout 3\n"),
                             ("/proc/vmstat", b"oom_kill 5\npswpout 2\n"),
                             ("/proc/meminfo", b"MemAvailable: 9437183 kB\n"),
                             (prefix+"/memory.current", str(4*GIB+1).encode()),
                             (prefix+"/job/memory.events", b"oom 2\noom_kill 0\n"),
                             (prefix+"/job/memory.swap.current", b"1"),
                             (prefix+"/memory.max", b"wrong")):
                with self.subTest(key=key), patch.dict(files, {key: bad}), self.assertRaises(ValueError):
                    c.resources(baseline)
            disk.f_bavail = 8
            with self.assertRaises(ValueError):
                c.resources(baseline)

    def test_history_has_no_selectable_command_or_environment(self):
        job = {"script": {"path": "/synthetic/b/rollback.py"}, "stdout": "verified\n"}
        calls = []
        class Fake:
            returncode = 0
            def __init__(self, argv, **kw):
                calls.append((argv, kw))
            def communicate(self, timeout):
                return b"verified\n", b""
        with patch.object(c.subprocess, "Popen", Fake):
            c.history(job, lambda: 350*NS)
            for path in ("rollback.py", "/s/../rollback.py", "/s/restore", "//s/rollback.py"):
                with self.assertRaises(ValueError):
                    c.history({**job, "script": {"path": path}}, lambda: None)
            with self.assertRaises(ValueError):
                c.history(job, lambda: 249*NS)
            self.assertEqual(len(calls), 1)
            argv, args = calls[0]
            self.assertEqual(argv, ["/usr/bin/timeout", "-k", "2s", "240s", "python3", "-I", "-B",
                                    "/synthetic/b/rollback.py", "--check"])
            self.assertEqual(args["env"], {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "LANG": "C.UTF-8",
                                           "TZ": "CET", "HOME": "/nonexistent", "PYTHONDONTWRITEBYTECODE": "1"})
            self.assertTrue(args["close_fds"] and args["cwd"] == "/")
            with self.assertRaises(ValueError):
                c.history({**job, "stdout": "mismatch"}, lambda: 350*NS)
            Fake.returncode = 1
            with self.assertRaises(ValueError):
                c.history(job, lambda: 350*NS)

    def test_completed_child_must_match_challenge_own_pid_and_receipt(self):
        request = b"x"*32
        def packet(req=request, parent=35, pid=42, observed=15):
            return struct.pack("!32sIIQ8Q32s", req, parent, pid, observed, *range(1, 9), b"y"*32)
        good = packet()
        receipt = hashlib.sha256(good).digest()
        with patch.object(os, "getpid", return_value=35):
            c.packet_ok(request, 42, good, receipt, 10, 20)
            for bad in (packet(req=b"!"*32), packet(parent=34), packet(pid=41),
                        packet(observed=9), packet(observed=20), good+b"\x00", good[:-1]):
                with self.assertRaises(ValueError):
                    c.packet_ok(request, 42, bad, hashlib.sha256(bad).digest(), 10, 20)
            for bad in (receipt[:-1], receipt+b"\x00", b"z"*32):
                with self.assertRaises(ValueError):
                    c.packet_ok(request, 42, good, bad, 10, 20)

    def test_pipe_rejects_trailing_or_missing_eof(self):
        for reads in ([b"xx"], [b"x", b"y"], [b""], [b"x", BlockingIOError()]):
            with patch.object(os, "read", side_effect=reads), self.assertRaises((ValueError, BlockingIOError)):
                c.exact_pipe(5, 1)
        with patch.object(os, "read", side_effect=[b"x", b""]):
            self.assertEqual(c.exact_pipe(5, 1), b"x")

    def test_waitid_is_nonblocking_does_not_reap_and_rejects_bad_exit(self):
        ok = dict(si_pid=42, si_code=os.CLD_EXITED, si_status=0)
        for diff in ({}, {"si_status": 1}, {"si_code": os.CLD_KILLED}, {"si_pid": 43}):
            with patch.object(os, "waitid", return_value=types.SimpleNamespace(**{**ok, **diff})) as wait:
                if diff:
                    with self.assertRaises(ValueError):
                        c.exited(42)
                else:
                    self.assertTrue(c.exited(42))
                wait.assert_called_once_with(os.P_PID, 42, os.WEXITED | os.WNOHANG | os.WNOWAIT)

    def test_unreapable_child_reports_pending_without_blocking(self):
        with patch.object(os, "waitpid", return_value=(0, 0)) as wait, patch.object(os, "kill") as kill, \
             patch.object(c.time, "monotonic_ns", side_effect=[0, 3*NS]), patch.object(c.time, "sleep"):
            with self.assertRaises(c.Unresolved):
                c.reap(42, False)
            kill.assert_called_once_with(42, c.signal.SIGKILL)
            self.assertTrue(all(call.args == (42, os.WNOHANG) for call in wait.call_args_list))
        with patch.object(os, "waitpid", side_effect=ChildProcessError), patch.object(os, "kill") as kill:
            with self.assertRaises(ChildProcessError):
                c.reap(42, False)
            kill.assert_not_called()
        with patch.object(os, "waitpid", return_value=(42, 256)), patch.object(os, "kill") as kill:
            with self.assertRaises(ValueError):
                c.reap(42, True)
            kill.assert_not_called()

    def test_order_strict_measured_reserve_and_stale_post_check(self):
        phases = []
        def verify(phase):
            phases.append(phase)
            return 4 * NS
        check = c.Checkpoints(verify, 3 * NS)
        for phase in ("entry", "mkdir", "write", "final"):
            self.assertIs(check(phase), True)
        check.complete()
        self.assertEqual(phases, ["entry", "mkdir", "write", "final"])
        with self.assertRaises(ValueError):
            check("final")
        for value in (0, -1, 30*NS, True):
            with self.assertRaises(ValueError):
                c.Checkpoints(verify, value)
        check = c.Checkpoints(verify, 4*NS)
        check("entry")
        with self.assertRaises(ValueError):
            check("mkdir")
        with self.assertRaises(ValueError):
            check.complete()
        with self.assertRaises(ValueError):
            c.Checkpoints(verify, NS)("write")
        with self.assertRaises(ValueError):
            c.Checkpoints(lambda _: 0, NS)("entry")

    @unittest.skipUnless(LINUX and sys.platform == "linux" and os.geteuid() != 0,
                         "requires explicitly allocated unprivileged Linux")
    def test_native_system_shape_and_stability(self):
        identity = module("identity")
        first = identity._system()
        self.assertTrue(len(first) == 4 and all(type(v) is str and v for v in first[:2])
                        and all(type(v) is int and v > 0 for v in first[2:]))
        self.assertTrue(first == identity._system())


class Boundaries(unittest.TestCase):
    def test_service_pid_boot_and_timer_are_not_display_strings(self):
        service = {"pid": 53, "start": 1700000010}
        sample = dict(Id="surebet-server-collection-ops.service", LoadState="loaded", Job="",
                      ActiveState="active", SubState="running", MainPID="53",
                      ExecMainStartTimestamp="@1700000010")
        timer = dict(Id="surebet-server-bettracker-backup.timer", LoadState="loaded", Job="",
                     ActiveState="active", SubState="waiting", NextElapseUSecRealtime="@1700001010")
        def lines(data):
            return "".join(f"{key}={value}\n" for key, value in data.items()).encode()
        c.service_ok(lines(sample), service)
        c.timer_ok(lines(timer), 1700001010, 1700001000)
        for diff in ({"MainPID": "54"}, {"ExecMainStartTimestamp": "@1700000011"},
                     {"ActiveState": "inactive"}, {"SubState": "starting"}):
            with self.assertRaises(ValueError):
                c.service_ok(lines({**sample, **diff}), service)
        for at, until in ((1700001010, 1700001010), (1700001011, 1700001000)):
            with self.assertRaises(ValueError):
                c.timer_ok(lines(timer), at, until)

    def test_custody_is_per_phase_per_attempt_and_not_an_approval_flag(self):
        request = {"nonce": "1"*64, "phase": "mkdir", "binding": "2"*64}
        response = {**request, "facts": "3"*64}
        c.authorized(request, response, "3"*64)
        for change in ({"phase": "write"}, {"nonce": "4"*64}, {"binding": "3"*64},
                       {"facts": True}, {"facts": "1"*64}, {"approved": True}):
            with self.assertRaises(ValueError):
                c.authorized(request, {**response, **change}, "3"*64)

    def test_trusted_read_rejects_replaced_or_changed_file_and_wrong_pin(self):
        spec = {"path": "/synthetic/inventory.json", "sha256": hashlib.sha256(b"snapshot").hexdigest()}
        here = types.SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_uid=0, st_gid=0, st_dev=42,
                                     st_ino=10, st_size=8, st_nlink=1, st_mtime_ns=1, st_ctime_ns=1)
        moved = types.SimpleNamespace(**{**vars(here), "st_ino": 99})
        @contextmanager
        def opened(*args, **kw):
            yield 55
        with patch.object(c, "secure", opened), patch.object(os, "pread", return_value=b"snapshot"), \
             patch.object(os, "fstat", return_value=here):
            self.assertEqual(c.pinned(spec)[0], b"snapshot")
            with self.assertRaises(ValueError):
                c.pinned({**spec, "sha256": "1"*64})
            with patch.object(os, "fstat", side_effect=[here, moved]), self.assertRaises(ValueError):
                c.pinned(spec)
            with patch.object(os, "pread", return_value=b"changed!"), self.assertRaises(ValueError):
                c.pinned(spec)

    def test_lock_order_partial_failure_and_verified_release(self):
        events = []
        paths = ("/run/lock/surebet-shared-timing-deploy.lock", "/opt/surebet-server/.release.lock")
        @contextmanager
        def opening(path):
            i = paths.index(path)
            try:
                yield 10 + i
            finally:
                events.append(("close", i))
        def flock(fd, op):
            events.append(("take" if op == c.fcntl.LOCK_EX | c.fcntl.LOCK_NB else "unlock", fd-10))
            if fail and fd == 11:
                raise BlockingIOError
        def verify(path, fd, pin, held):
            self.assertEqual(paths[fd-10], path)
            self.assertEqual(pin, [42, fd])
            events.append(("verify", fd-10, held))
        pins = [[42, 10], [42, 11]]
        with patch.object(c, "secure", opening), patch.object(c, "lock_ok", verify), \
             patch.object(c.fcntl, "flock", flock):
            fail = False
            with c.locks(pins) as fds:
                self.assertEqual(fds, (10, 11))
            self.assertEqual([e for e in events if e[0] == "take"], [("take", 0), ("take", 1)])
            self.assertEqual(events[-8:], [("verify", 1, True), ("unlock", 1), ("verify", 1, False), ("close", 1),
                                           ("verify", 0, True), ("unlock", 0), ("verify", 0, False), ("close", 0)])
            events.clear()
            fail = True
            with self.assertRaises(BlockingIOError), c.locks(pins):
                self.fail("continued without both locks")
            self.assertEqual(events[-3:], [("unlock", 0), ("verify", 0, False), ("close", 0)])

    def test_seal_uses_only_new_success_and_exact_eight_fields(self):
        name = "w0f-identity-20300101T010000000001Z"
        result = types.SimpleNamespace(leaf=name, ok=True, stage="record")
        packet = struct.pack("!32sIIQ8Q32s", b"x"*32, 1, 2, 3, *range(1, 9), b"y"*32)
        data = b"1 2 3 4 5 6 7 8\n"
        with patch.object(c, "verify_new", return_value=(data, (12, 14))) as read:
            proof = c.seal(result, packet, {"old"})
            self.assertEqual(proof["sha256"], hashlib.sha256(data).hexdigest())
            read.reset_mock()
            with self.assertRaises(ValueError):
                c.seal(result, packet, {name})
            for diff in ({"ok": False}, {"stage": "inspect"}, {"leaf": "../old"}):
                with self.assertRaises(ValueError):
                    c.seal(types.SimpleNamespace(**{**vars(result), **diff}), packet, set())
            read.assert_not_called()
            read.return_value = (data.replace(b"1", b"2"), (12, 14))
            with self.assertRaises(ValueError):
                c.seal(result, packet, set())


class Flow(unittest.TestCase):
    def test_approval_is_specific_to_observed_packet_and_is_single_use(self):
        run = c.Attempt()
        run.nonce, run.binding, run.peer = "1"*64, "2"*64, object()
        run.fds, run.refs, run.tick = (11, 12), {}, lambda: NS
        run.plan = {"locks": [[10, 11], [10, 12]], "facts": "3"*64}
        run.observed = "4"*64
        def replay(_, req, tick):
            return {**req, "facts": "3"*64, "observed": "5"*64}
        with patch.object(c, "lock_ok"), patch.object(c, "operational"), \
             patch.object(c, "artifacts", return_value=({}, {})), patch.object(c, "exchange", replay):
            with self.assertRaises(ValueError):
                run.verify("approve")
            with patch.object(c, "exchange", side_effect=lambda _, req, tick: {**req, "facts": "3"*64}) as peer:
                run.verify("approve")
                self.assertEqual(peer.call_args.args[1].get("observed"), "4"*64)
        run.spent = True
        with patch.object(c, "locks", side_effect=AssertionError("re-acquired")):
            with self.assertRaises(ValueError):
                run.execute()

    def test_guard_and_timer_reject_queued_jobs(self):
        timer = (b"Id=surebet-server-bettracker-backup.timer\nLoadState=loaded\nActiveState=active\n"
                 b"SubState=waiting\nNextElapseUSecRealtime=@1700001010\nJob=1\n")
        with self.assertRaises(ValueError):
            c.timer_ok(timer, 1700001010, 1700001000)
        with self.assertRaises(ValueError):
            c.guard(GUARD.replace(b"Job=", b"Job=3"), TIMES)

    def test_history_rejects_outer_timeout_even_when_process_returns_success(self):
        with patch.object(c.subprocess, "Popen") as process, \
             patch.object(c.time, "monotonic_ns", side_effect=[0, NS, 250*NS]):
            proc = process.return_value
            proc.returncode = 0
            proc.communicate.return_value = b"ok\n", b""
            with self.assertRaises(ValueError):
                c.history({"script": {"path": "/synthetic/b/rollback.py"}, "stdout": "ok\n"}, lambda: 300*NS)

    def test_reject_incomplete_ledger_or_reused_pins_before_exec(self):
        sf = lambda name: {"path": "/synthetic/" + name, "sha256": "a"*64}
        script = sf("a/rollback.py")
        plan = {"caller": {"path": c.__file__, "sha256": "1"*64}, "identity": sf("identity.py"),
                "marker": sf("off"), "service": {"pid": 42, "code": sf("surebet/server/collection_ops.py")},
                "w0b": {"script": script, "inventory": sf("b")}, "w0c": {"script": script, "inventory": sf("c")}}
        with patch.object(c, "pinned") as pinned:
            with self.assertRaises(ValueError):
                c.artifacts(plan)
            pinned.assert_not_called()
        plan["w0c"]["script"] = sf("c/rollback.py")
        plan["w0b"]["inventory"] = {**sf("b"), "path": "/opt/surebet-server/backups/w0f-identity-old/identity.pin"}
        with patch.object(c, "pinned", return_value=(b"data", (1, 2))) as pinned:
            with self.assertRaises(ValueError):
                c.artifacts(plan)
            self.assertTrue(all(call.args[0]["path"] != plan["w0b"]["inventory"]["path"]
                                for call in pinned.call_args_list))

    def test_finish_ack_survives_private_json_round_trip_only_for_this_proof(self):
        run = c.Attempt()
        run.nonce, run.binding, run.plan = "a"*64, "b"*64, {"facts": "c"*64}
        run.tick = lambda: NS
        result = types.SimpleNamespace(leaf="w0f-identity-20300101T010000000001Z", ok=True, stage="record")
        packet = struct.pack("!32sIIQ8Q32s", b"x"*32, 1, 2, 3, *range(1, 9), b"y"*32)
        with patch.object(c, "verify_new", return_value=(b"1 2 3 4 5 6 7 8\n", (42, 43))):
            proof = c.seal(result, packet, set())
        class Peer:
            flags = 0
            change = False
            def settimeout(self, value):
                pass
            def send(self, raw):
                self.request = json.loads(raw)
                return len(raw)
            def recvmsg(self, size):
                if self.change:
                    self.request["proof"]["leaf"] = "old"
                return encoded({**self.request, "facts": "c"*64}), [], self.flags, ""
        run.peer = Peer()
        with patch.object(c, "check_parent"):
            self.assertEqual(proof["key"], [42, 43])
            run.finish(proof)
            self.assertEqual(run.peer.request["phase"], "finish")
            run.peer.change = True
            with self.assertRaises(ValueError):
                run.finish(proof)
            run.peer.change = False
            run.peer.flags = 1
            with self.assertRaises(ValueError):
                run.finish(proof)

    def test_extra_authorization_or_bypass_fields_stop_before_measurement(self):
        run = c.Attempt()
        plan = {"issued": 10, "expires": 900, "nonce": "1"*64, "scope": "w0g.identity.once",
                "facts": "2"*64, "account": "3"*64, "skip_checks": True}
        with patch.object(c, "exchange", return_value=plan), patch.object(os, "urandom", return_value=b"\x11"*32), \
             patch.object(c.time, "time_ns", return_value=20*NS), patch.object(c, "resources") as measure, \
             patch.object(c, "operational", side_effect=ValueError):
            with self.assertRaises(ValueError):
                run.start(object())
            measure.assert_not_called()

    def test_lost_custody_and_declined_approval_never_reach_record(self):
        run = c.Attempt()
        run.nonce, run.binding = "1"*64, "2"*64
        run.plan = {"locks": [[10, 11], [10, 12]], "facts": "3"*64}
        run.tick = lambda: NS
        run.refs, run.fds, run.peer = {}, (11,), object()
        with patch.object(c, "lock_ok"), patch.object(c, "operational"), \
             patch.object(c, "artifacts", return_value=({}, {})), \
             patch.object(c, "exchange", side_effect=lambda _, req, tick: {**req, "facts": "3"*64}):
            with self.assertRaises(ValueError):
                run.verify("approve")
            run.fds = (11, 12)
            self.assertEqual(run.verify("approve"), NS)
            with patch.object(c, "exchange", return_value={}), self.assertRaises(ValueError):
                run.verify("approve")

    def test_swallowed_unresolved_checkpoint_is_reported_as_unresolved(self):
        def verify(phase):
            raise c.Unresolved()
        checks = c.Checkpoints(verify, NS)
        with self.assertRaises(c.Unresolved):
            checks("entry")
        # W0-F returns a failed Result on callback exception.
        with self.assertRaises(c.Unresolved):
            checks.complete()

    def test_inspect_requires_exact_success_without_stderr(self):
        with patch.object(c.subprocess, "Popen") as process:
            proc = process.return_value
            for rc, out, err in ((0, b"ok inspect\n", b""), (1, b"ok inspect\n", b""),
                                 (0, b"ok inspect\n", b"warning"), (0, b"ok record\n", b"")):
                proc.returncode = rc
                proc.communicate.return_value = out, err
                if rc or err or b"record" in out:
                    with self.assertRaises(ValueError):
                        c.inspect("/synthetic/identity.py", lambda: NS)
                else:
                    self.assertEqual(c.inspect("/synthetic/identity.py", lambda: NS), 0)
                    self.assertEqual(process.call_args.args[0], ["/usr/bin/python3.13", "-ISB",
                                                                 "/synthetic/identity.py", "inspect"])

    def test_no_live_cli_or_unsupervised_fd(self):
        with patch.object(c, "runtime", side_effect=ValueError), patch.object(c.socket, "socket") as sock:
            self.assertNotEqual(c.main(), 0)
            sock.assert_not_called()
        peer = types.SimpleNamespace(family=c.socket.AF_UNIX, type=c.socket.SOCK_SEQPACKET,
                                     getpeername=lambda: "", getsockname=lambda: "",
                                     getsockopt=lambda *a: struct.pack("3i", 53, 0, 0))
        with patch.object(os, "getppid", return_value=53), patch.object(c.socket, "SO_PEERCRED", 17, create=True):
            c.check_parent(peer)
            for credentials in ((52, 0, 0), (53, 501, 0), (53, 0, 501)):
                peer.getsockopt = lambda *a: struct.pack("3i", *credentials)
                with self.assertRaises(ValueError):
                    c.check_parent(peer)

    def test_changed_control_pin_at_checkpoint_stops_without_rerun(self):
        run = c.Attempt()
        run.fds = (11, 12)
        run.plan = {"locks": [[10, 11], [10, 12]], "facts": "1"*64}
        run.nonce = "2"*64
        run.binding = "3"*64
        run.tick = lambda: NS
        run.refs = {"w0c": ("stamp",)}
        run.peer = object()
        with patch.object(c, "lock_ok"), patch.object(c, "operational"), \
             patch.object(c, "artifacts", return_value=({"w0c": ("changed",)}, {})), \
             patch.object(c, "exchange", side_effect=lambda _, req, tick: {**req, "facts": "1"*64}), \
             patch.object(c, "history") as history:
            with self.assertRaises(ValueError):
                run.verify("mkdir")
            history.assert_not_called()

    def test_host_boot_view_must_match_without_alias_or_fallback(self):
        values = {"/proc/sys/kernel/random/boot_id": b"synthetic\n", "/proc/self/mountinfo": b"table"}
        ns = types.SimpleNamespace(st_dev=10, st_ino=12)
        expected = {"node": "local", "boot": "synthetic", "namespace": [10, 12],
                    "mounts": hashlib.sha256(b"table").hexdigest()}
        with patch.object(os, "uname", return_value=types.SimpleNamespace(nodename="local")), \
             patch.object(os, "stat", return_value=ns), patch.object(Path, "read_bytes", lambda p: values[str(p)]):
            c.host_ok(expected)
            for change in ({"node": "other"}, {"boot": "new"}, {"namespace": [10, 13]}, {"mounts": "2"*64}):
                with self.assertRaises(ValueError):
                    c.host_ok({**expected, **change})

    def test_active_or_pending_maintenance_cannot_pass(self):
        name = "surebet-server-housekeeping.service"
        data = (f"Id={name}\nLoadState=loaded\nActiveState=inactive\nSubState=dead\nMainPID=0\nJob=\n").encode()
        c.off(data, name)
        for before, after in ((b"Job=", b"Job=1"), (b"PID=0", b"PID=31"), (b"inactive", b"active"),
                              (b"dead", b"running"), (b"loaded", b"not-found")):
            with self.assertRaises(ValueError):
                c.off(data.replace(before, after), name)

    def test_parent_receives_no_outcome_on_failed_release_or_expiry(self):
        class FakePeer:
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                pass
        with patch.object(c, "runtime"), patch.object(c.socket, "socket", return_value=FakePeer()), \
             patch.object(c, "check_parent"), patch.object(c.Attempt, "start"), \
             patch.object(c.Attempt, "execute", side_effect=c.Unresolved), \
             patch.object(c.Attempt, "finish") as finish:
            self.assertEqual(c.main(), 2)
            finish.assert_not_called()

    def test_deadline_is_absolute_and_checkpoints_do_not_extend_it(self):
        run = c.Attempt()
        run.end, run.issued, run.expires = 50*NS, 500, 1400
        with patch.object(c.time, "monotonic_ns", return_value=45*NS), \
             patch.object(c.time, "time_ns", return_value=600*NS):
            self.assertEqual(run.left(), 5*NS)
        for wall, mono in ((499, 45), (1400, 45), (600, 50)):
            with patch.object(c.time, "monotonic_ns", return_value=mono*NS), \
                 patch.object(c.time, "time_ns", return_value=wall*NS), self.assertRaises(ValueError):
                run.left()

    def test_hung_observer_cannot_reach_record(self):
        events = []
        def timeout():
            raise TimeoutError
        with ExitStack() as stack:
            for name in ("MFD_CLOEXEC", "MFD_ALLOW_SEALING"):
                stack.enter_context(patch.object(os, name, 1, create=True))
            for name in ("F_ADD_SEALS", "F_SEAL_WRITE", "F_SEAL_SEAL", "F_SEAL_GROW", "F_SEAL_SHRINK"):
                stack.enter_context(patch.object(c.fcntl, name, 1, create=True))
            stack.enter_context(patch.object(c.fcntl, "fcntl"))
            stack.enter_context(patch.object(os, "pipe2", side_effect=[(12, 14), (13, 15)], create=True))
            for name, result in (("memfd_create", 11), ("close", None), ("write", 36),
                                 ("lseek", 0), ("posix_spawn", 41)):
                stack.enter_context(patch.object(os, name, return_value=result, create=True))
            stack.enter_context(patch.object(c, "exited", return_value=False))
            stack.enter_context(patch.object(c, "reap", lambda pid, success: events.append((pid, success))))
            with self.assertRaises(TimeoutError), c.observation(b"code", b"x"*32, 1, timeout):
                self.fail("hung child used")
        self.assertEqual(events, [(41, False)])

    def test_systemd_query_has_exact_unit_fields_and_no_implicit_local_time(self):
        with patch.object(c.subprocess, "Popen") as process:
            process.return_value.communicate.return_value = (GUARD, b"")
            process.return_value.returncode = 0
            data = c.show(c.GUARD, ("MainPID", "ExecMainExitTimestamp"), lambda: 10*NS)
            self.assertEqual(data, GUARD)
            argv, = process.call_args.args
            self.assertEqual(argv[0], "/usr/bin/systemctl")
            self.assertIn("--timestamp=unix", argv)
            self.assertIn("show", argv)
            self.assertEqual(argv[-1], "surebet-server-collection-guard.service")

    @unittest.skipUnless(Path(__file__).with_name("identity.py").exists(), "private W0-F test export absent")
    def test_w0f_interface_with_synthetic_system(self):
        with patch.object(os, "O_NOATIME", 0, create=True):
            identity = module("identity")
        with patch.object(identity, "_runtime", lambda: None), \
             patch.object(identity, "_lock", lambda fd: (10, fd)), \
             patch.object(identity, "_system", lambda: ("fixture", "boot", 10, 11)):
            now = c.time.monotonic_ns()
            attempt = identity.Evidence((11, 12), now-30, now-20, now-10, now+NS,
                                        AUDIT, 8192, 0, b"a"*32, b"b"*32)
            request = identity.challenge(attempt)
            self.assertTrue(type(request) is bytes and len(request) == 32)
            packet = struct.pack("!32sIIQ8Q32s", request, os.getpid(), 42, now, *range(1, 9), b"x"*32)
            receipt = hashlib.sha256(packet).digest()
            witness = identity.Witness(42, c.time.monotonic_ns(), packet, receipt)
            c.packet_ok(request, witness.pid, witness.packet, witness.receipt, attempt.w0c_ns, witness.approved_ns)

    def test_controls_once_before_observation_post_before_release(self):
        events = []
        run = c.Attempt()
        run.end, run.expires, run.issued = 900*NS, 910, 10
        run.plan = {"reserve_ns": 2*NS, "locks": [[10, 11], [10, 12]],
                    "w0b": "w0b", "w0c": "w0c", "identity": {"path": "/synthetic/identity.py"}}
        run.nonce, run.binding = "1"*64, "2"*64
        run.size, run.source = 8192, b"code"

        @contextmanager
        def locked(_):
            events.append("lock")
            try:
                yield 11, 12
            finally:
                events.append("unlock")
        @contextmanager
        def observed(code, request, after, tick):
            self.assertEqual((code, request, after), (b"code", b"x"*32, 20*NS))
            events.append("observed")
            yield 42, b"packet", b"receipt"
            events.append("reaped")
        def verify(phase):
            events.append(phase)
            if phase == "entry":
                self.assertEqual(run.end, 50*NS)
            return 5*NS
        def record(attempt, checkpoint, witness):
            self.assertEqual(attempt[:6], ((11, 12), NS, 10*NS, 20*NS, 50*NS, AUDIT))
            self.assertEqual(witness[0], 42)
            for phase in ("entry", "mkdir", "write", "final"):
                checkpoint(phase)
            return "recorded"
        def history(job, tick):
            events.append(job)
            return (10 if job == "w0b" else 20)*NS
        run.verify = verify
        run.tick = lambda: 5*NS
        run.identity = types.SimpleNamespace(Evidence=lambda *args: args, Witness=lambda *args: args,
                                             challenge=lambda e: b"x"*32, record=record)
        def checked(*args):
            events.append("inspect")
            return 0
        with patch.object(c, "locks", locked), patch.object(c, "history", history), \
             patch.object(c, "inspect", checked), patch.object(c, "observation", observed), \
             patch.object(c, "existing", return_value=set()), patch.object(c.time, "monotonic_ns", return_value=NS), \
             patch.object(c, "seal", return_value={"sha256": "3"*64}):
            self.assertEqual(run.execute(), {"sha256": "3"*64})
        self.assertEqual(events, ["lock", "locked", "inspect", "inspected", "w0b", "checked_b",
                                  "w0c", "checked_c", "observed", "approve", "entry", "mkdir",
                                  "write", "final", "reaped", "post", "unlock", "released"])


if __name__ == "__main__":
    unittest.main()
