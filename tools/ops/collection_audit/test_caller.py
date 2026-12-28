"""Serial fixtures. --linux-system also exercises private unprivileged primitives."""
from contextlib import ExitStack, contextmanager, nullcontext
import errno
import hashlib
import json
import os
from pathlib import Path
import stat
import struct
import sys
import tempfile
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
StateChangeTimestamp=@1700000001
ExecMainStatus=1
ActiveState=failed
Result=exit-code
"""
TIMES = {"ExecMainExitTimestamp": 1700000000, "StateChangeTimestamp": 1700000001}
# Synthetic values with the reported systemd 257 output shapes; no host captures.
SERVICE = b"""SubState=running
Job=
ExecMainStartTimestamp=@1700000010
MainPID=53
Id=surebet-server-collection-ops.service
LoadState=loaded
ActiveState=active
"""
TIMER = b"""Id=surebet-server-bettracker-backup.timer
Job=
LoadState=loaded
NextElapseUSecRealtime=Wed 2023-11-15 01:30:00 CET
ActiveState=active
SubState=waiting
LastTriggerUSec=Tue 2023-11-14 01:30:00 CET
"""
OFF_UNITS = ["surebet-server-housekeeping.service", "surebet-server-bettracker-backup.service",
             "surebet-server-gateway.service", "surebet-server-scanner.service"]
LINUX = "--linux-system" in sys.argv
if LINUX:
    sys.argv.remove("--linux-system")


def encoded(obj):
    return json.dumps(obj).encode()


def gone_group(pid, sig):
    """Reaped synthetic commands: only a group-existence probe is valid."""
    if (pid, sig) != (42, 0):
        raise AssertionError("unexpected process-group signal")
    raise ProcessLookupError


class Contracts(unittest.TestCase):
    def test_inactive_enter_does_not_prove_guard_state_change(self):
        wrong = GUARD.replace(b"StateChangeTimestamp", b"InactiveEnterTimestamp")
        with self.assertRaises((ValueError, KeyError)):
            c.guard(wrong, {"ExecMainExitTimestamp": 1700000000, "InactiveEnterTimestamp": 1700000001})
        with self.assertRaises((ValueError, KeyError)):
            c.guard(wrong, TIMES)
        with self.assertRaises(ValueError):
            c.guard(wrong + b"StateChangeTimestamp=@1700000002\n", TIMES)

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
        try:
            c.guard(GUARD, TIMES)
            c.guard(b"\n".join(reversed(GUARD.splitlines())) + b"\n", TIMES)
        except (ValueError, KeyError):
            self.fail("guard rejected independently pinned exit and state-change timestamps")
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
            pid = 42
            stdout = stderr = None
            returncode = 0
            def __init__(self, argv, **kw):
                calls.append((argv, kw))
            def communicate(self, timeout):
                return b"verified\n", b""
        with patch.object(c.subprocess, "Popen", Fake), patch.object(os, "killpg", gone_group):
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
class PrivateLinux(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cwd, tmp = Path.cwd(), Path(os.environ["TMPDIR"])
        if not (sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode
                and os.getuid() == os.geteuid() and cwd != tmp and not list(cwd.iterdir())
                and cwd not in tmp.parents and tmp not in cwd.parents):
            raise RuntimeError("private isolated test directories required")
        for directory in (cwd, tmp):
            info = directory.lstat()
            if not (directory.resolve() == directory and stat.S_ISDIR(info.st_mode)
                    and info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700):
                raise RuntimeError("private test directory required")

    def test_native_system_shape_and_stability(self):
        identity = module("identity")
        first = identity._system()
        self.assertTrue(len(first) == 4 and all(type(v) is str and v for v in first[:2])
                        and all(type(v) is int and v > 0 for v in first[2:]))
        self.assertTrue(first == identity._system())

    def test_real_private_lock_fdinfo_identity_contention_and_release(self):
        # Substitute only path custody: this user cannot own a trusted root tree.
        identity = module("identity")
        with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"]) as home:
            path = str(Path(home) / "fixture")
            read_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK | os.O_NOATIME
            lock_flags = os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC
            # Only fixture setup creates a file, separately from both lock opens.
            os.close(os.open(path, read_flags | os.O_CREAT | os.O_EXCL, 0o600))

            @contextmanager
            def local(name, flags=read_flags):
                self.assertEqual(name, path)
                other = os.open(name, flags)
                try:
                    yield other
                finally:
                    os.close(other)

            with local(path) as probe:
                info = os.fstat(probe)
                key = [info.st_dev, info.st_ino]
            with patch.object(c, "secure", local), local(path, lock_flags) as fd, local(path, lock_flags) as other:
                self.assertFalse(os.get_inheritable(fd))
                self.assertEqual(c.fcntl.fcntl(fd, c.fcntl.F_GETFL) & os.O_ACCMODE, os.O_RDWR)
                c.lock_ok(path, fd, key, False)
                with self.assertRaises(ValueError):
                    identity._lock(fd)
                c.fcntl.flock(fd, c.fcntl.LOCK_EX | c.fcntl.LOCK_NB)
                c.lock_ok(path, fd, key, True)
                self.assertTrue(identity._lock(fd) == tuple(key))
                with self.assertRaises(ValueError):
                    c.lock_ok(path, fd, [info.st_dev, info.st_ino + 1], True)
                with self.assertRaises(BlockingIOError):
                    c.fcntl.flock(other, c.fcntl.LOCK_EX | c.fcntl.LOCK_NB)
                c.release(path, fd, key)
                with self.assertRaises(ValueError):
                    identity._lock(fd)
                c.fcntl.flock(other, c.fcntl.LOCK_EX | c.fcntl.LOCK_NB)
                self.assertTrue(identity._lock(other) == tuple(key))
                c.release(path, other, key)

    def test_private_release_lock_walk_checks_real_descriptors_and_mount_ids(self):
        # A private tree models / for the second lock. Only its own fdinfo is read
        # from procfs; mount topology, hardlink policy and root ownership are fixtures.
        identity = module("identity")
        path = c.LOCKS[1]
        with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"]) as home, ExitStack() as stack:
            folder = Path(home) / "opt" / "surebet-server"
            folder.parent.mkdir(mode=0o700)
            folder.mkdir(mode=0o700)
            leaf = folder / ".release.lock"
            os.close(os.open(leaf, os.O_CREAT | os.O_EXCL | os.O_RDONLY | os.O_NOFOLLOW, 0o600))
            before = leaf.lstat()
            pin = [before.st_dev, before.st_ino]
            root = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            stack.callback(os.close, root)
            dev = os.fstat(root).st_dev
            entry, = [line for line in Path(f"/proc/self/fdinfo/{root}").read_text().splitlines()
                      if line.startswith("mnt_id:")]
            mount_id = int(entry.split()[1])
            active = set()

            def relative(name, parent):
                self.assertTrue(parent in active and name in ("opt", "surebet-server", ".release.lock"))

            def opening(name, flags, *, dir_fd=None):
                if dir_fd is None:
                    self.assertEqual(name, "/")
                    name, dir_fd = ".", root
                else:
                    relative(name, dir_fd)
                fd = os.open(name, flags, dir_fd=dir_fd)
                active.add(fd)
                return fd

            def closing(fd):
                active.remove(fd)
                os.close(fd)

            def lookup(name, *, dir_fd, follow_symlinks):
                relative(name, dir_fd)
                self.assertFalse(follow_symlinks)
                return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)

            node = c.lock_node
            def owned(name, index, info, key):
                self.assertTrue(info.st_uid == os.geteuid() and info.st_gid == os.getegid())
                attrs = {k: getattr(info, k) for k in dir(info) if k.startswith("st_")}
                attrs.update(st_uid=0, st_gid=0)
                return node(name, index, types.SimpleNamespace(**attrs), key)

            def proc(name):
                if name == "/proc/sys/fs/protected_hardlinks":
                    return types.SimpleNamespace(read_bytes=lambda: b"1\n")
                if name == "/proc/self/mountinfo":
                    row = f"{reported} 0 {os.major(dev)}:{os.minor(dev)} / / rw - tmpfs fixture rw\n"
                    return types.SimpleNamespace(read_bytes=lambda: row.encode())
                self.assertTrue(name in {f"/proc/self/fdinfo/{fd}" for fd in active})
                return Path(name)

            local = types.SimpleNamespace(**vars(os))
            local.open, local.close, local.stat = opening, closing, lookup
            with patch.object(c, "os", local), patch.object(c, "Path", proc), patch.object(c, "lock_node", owned):
                reported = mount_id + 1
                with self.assertRaises(ValueError), c.open_lock(path, pin):
                    self.fail("wrong mount accepted")
                self.assertFalse(bool(active))
                reported = mount_id
                with c.open_lock(path, pin) as fd:
                    c.lock_ok(path, fd, pin, False)
                    c.fcntl.flock(fd, c.fcntl.LOCK_EX | c.fcntl.LOCK_NB)
                    try:
                        c.lock_ok(path, fd, pin, True)
                        self.assertTrue(identity._lock(fd) == tuple(pin))
                    finally:
                        c.release(path, fd, pin)
                self.assertFalse(bool(active))
                self.assertFalse(bool(c._chains))

    def test_private_seqpacket_rejects_untrusted_peer_and_strips_no_trailing_data(self):
        left, right = c.socket.socketpair(c.socket.AF_UNIX, c.socket.SOCK_SEQPACKET)
        with left, right:
            right.settimeout(1)
            with self.assertRaises(ValueError):
                c.check_parent(left)
            # Only model the supervisor credential for the transport round trip.
            with patch.object(c, "check_parent"):
                message = {"phase": "fixture"}
                right.send(encoded({"reply": "one"}))
                self.assertEqual(c.exchange(left, message, lambda: NS), {"reply": "one"})
                self.assertEqual(json.loads(right.recv(1024)), message)
                right.send(b"{}" + b" "*65535)
                with self.assertRaises(ValueError):
                    c.exchange(left, message, lambda: NS)

    def test_sealed_input_spawn_two_pipes_nonreaping_wait_and_reap(self):
        source = b"""
import hashlib, os, struct, time
from types import SimpleNamespace
def observe(request, packet_fd, receipt_fd):
    for fd in range(3):
        if not os.path.samestat(os.fstat(fd), os.stat('/dev/null')):
            raise ValueError
    packet = struct.pack('!32sIIQ8Q32s', request, os.getppid(), os.getpid(),
                         time.monotonic_ns(), *range(1, 9), b'y'*32)
    if os.write(packet_fd, packet) != 144 or os.write(receipt_fd, hashlib.sha256(packet).digest()) != 32:
        raise ValueError
    return SimpleNamespace(ok=True, stage='observe')
"""
        start = c.time.monotonic_ns()
        def tick():
            remaining = start + 5*NS - c.time.monotonic_ns()
            if remaining <= 0:
                raise TimeoutError
            return remaining
        with c.observation(source, b"x"*32, start, tick) as (pid, packet, receipt):
            self.assertTrue(c.exited(pid))
            self.assertTrue(packet[:32] == b"x"*32 and hashlib.sha256(packet).digest() == receipt)
            self.assertTrue(struct.unpack_from("!8Q", packet, 48) == tuple(range(1, 9)))
        with self.assertRaises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)


class Cleanup(unittest.TestCase):
    def check_reaped_history(self, status, group, expected, fault=None):
        # A descendant can outlive timeout without keeping either output pipe open.
        now = 0
        probes, waits, finished = [], [], []

        def tick():
            if fault == "tick" and child.returncode is not None:
                raise TimeoutError
            return 300*NS - now

        def communicate(timeout):
            child.returncode = status
            if fault == "tick":
                raise c.subprocess.TimeoutExpired("fixture", timeout)
            if fault == "read":
                raise OSError
            if fault == "no-pipes":
                return None, None
            return b"verified\n", b""

        def probe(pid, sig):
            probes.append((pid, sig))
            if len(probes) > 500:
                raise AssertionError("unbounded group polling")
            if group == "denied":
                raise PermissionError
            if group == "gone" or (group == "draining" and len(probes) >= 3):
                raise ProcessLookupError

        def advance(seconds):
            nonlocal now
            now += int(seconds * NS)
            if seconds <= 0 or now > 2*NS:
                raise AssertionError("cleanup budget exceeded")

        pipe = None if fault == "no-pipes" else types.SimpleNamespace(closed=True, close=lambda: None)
        child = types.SimpleNamespace(pid=42, returncode=None, stdout=pipe, stderr=pipe,
                                      communicate=communicate, wait=lambda timeout=None: waits.append(timeout))
        job = {"script": {"path": "/synthetic/b/rollback.py"}, "stdout": "verified\n"}
        with patch.object(c, "runtime"), patch.object(c.socket, "socket", return_value=nullcontext(object())), \
             patch.object(c, "check_parent"), patch.object(c.Attempt, "start"), patch.object(c.Attempt, "left"), \
             patch.object(c.Attempt, "execute", side_effect=lambda: c.history(job, tick)), \
             patch.object(c.Attempt, "finish", side_effect=lambda proof: finished.append(len(probes))), \
             patch.object(c.subprocess, "Popen", return_value=child), \
             patch.object(c, "os", types.SimpleNamespace(path=os.path, killpg=probe)), \
             patch.object(c, "time", types.SimpleNamespace(monotonic_ns=lambda: now, sleep=advance)), \
             patch.object(c.Unresolved, "pending", False):
            rc = c.main()
        self.assertEqual(rc, expected)
        self.assertFalse(waits, "wait on already reaped process")
        self.assertTrue(probes and all(call == (42, 0) for call in probes))
        self.assertLessEqual(len(probes), 500)
        self.assertLessEqual(now, 2*NS)
        if group == "draining":
            self.assertGreaterEqual(len(probes), 3)
        self.assertEqual(finished, [len(probes)] if expected == 0 else [])

    def test_reaped_timeout_or_success_never_finishes_with_survivors(self):
        for status in (124, 137, -9, 1, 0):
            with self.subTest(status=status):
                self.check_reaped_history(status, "survivors", 2)

    def test_reaped_group_must_disappear_before_reporting_the_command_result(self):
        for group in ("gone", "draining"):
            for status in (124, 137, 0):
                with self.subTest(group=group, status=status):
                    self.check_reaped_history(status, group, 1 if status else 0)

    def test_reaped_group_uncertainty_survives_probe_tick_and_communication_errors(self):
        with self.subTest(fault="denied"):
            self.check_reaped_history(0, "denied", 2)
        for fault in ("tick", "read", "no-pipes"):
            with self.subTest(fault=fault):
                self.check_reaped_history(0, "survivors", 2, fault)

    def test_tick_failure_without_pipes_preserves_bounded_reap_and_cleanup_error(self):
        for expired in (False, True):
            calls = []

            def wait(timeout):
                self.assertTrue(0 < timeout <= 2)
                if expired:
                    raise c.subprocess.TimeoutExpired("fixture", timeout)
                child.returncode = -9
                return -9

            def signal_group(pid, sig):
                calls.append((pid, sig))
                if sig == 0:
                    raise ProcessLookupError

            def tick():
                raise TimeoutError

            child = types.SimpleNamespace(pid=42, returncode=None, wait=wait, stdout=None, stderr=None)
            with self.subTest(expired=expired), patch.object(os, "killpg", signal_group), \
                 patch.object(c.Unresolved, "pending", False):
                with self.assertRaises((TimeoutError, c.Unresolved, AttributeError)) as failure:
                    c.completed(child, NS, tick)
                self.assertIs(type(failure.exception), c.Unresolved if expired else TimeoutError)
                self.assertEqual(c.Unresolved.pending, expired)
                self.assertEqual(calls[0], (42, c.signal.SIGKILL))
                if not expired:
                    self.assertEqual(calls[1:], [(42, 0)])

    def test_unreaped_observer_survives_second_error_in_unlock(self):
        events = []

        def unlock_error(path, fd, pin):
            events.append(fd)
            if fd == 12:
                raise ValueError

        def abort():
            with c.locks([[10, 11], [10, 12]]):
                c.reap(42, False)

        with patch.object(c, "runtime"), patch.object(c.socket, "socket", return_value=nullcontext(object())), \
             patch.object(c, "check_parent"), patch.object(c.Attempt, "start"), \
             patch.object(c.Attempt, "execute", side_effect=abort), patch.object(c.Attempt, "finish") as finish, \
             patch.object(c, "open_lock", side_effect=lambda path, pin: nullcontext(11 + c.LOCKS.index(path))), \
             patch.object(c, "lock_ok"), patch.object(c.fcntl, "flock"), \
             patch.object(c, "release", side_effect=unlock_error), patch.object(os, "waitpid", return_value=(0, 0)), \
             patch.object(os, "kill"), patch.object(c.time, "monotonic_ns", side_effect=[0, 3*NS]):
            rc = c.main()
            self.assertEqual(events, [12, 11])
            finish.assert_not_called()
            self.assertEqual(rc, 2)

    def test_timeout_checks_whole_group_with_one_shared_cleanup_budget(self):
        for gone in (False, True):
            clock, signals = [0], []

            def wait(timeout):
                self.assertGreater(timeout, 0)
                self.assertLessEqual(timeout, 2)
                clock[0] += 1750_000_000
                child.returncode = -9
                return -9

            def signal_group(pid, sig):
                self.assertEqual(pid, 42)
                signals.append(sig)
                if sig == 0 and gone:
                    raise ProcessLookupError

            def advance(seconds):
                self.assertGreater(seconds, 0)
                clock[0] += int(seconds * NS)
                self.assertLessEqual(clock[0], 2*NS + NS//100)

            pipe = types.SimpleNamespace(close=lambda: None)
            child = types.SimpleNamespace(pid=42, returncode=None, wait=wait, stdout=pipe, stderr=pipe)
            with self.subTest(gone=gone), patch.object(os, "killpg", signal_group), \
                 patch.object(c.time, "monotonic_ns", lambda: clock[0]), patch.object(c.time, "sleep", advance):
                with self.assertRaises((ValueError, c.Unresolved)) as failure:
                    c.completed(child, 0, lambda: NS)
                self.assertEqual(isinstance(failure.exception, c.Unresolved), not gone)
                self.assertEqual(signals[0], c.signal.SIGKILL)
                self.assertTrue(signals[1:] and all(sig == 0 for sig in signals[1:]))


class Boundaries(unittest.TestCase):
    def test_secure_keeps_root_chain_strict_even_for_sticky_run_lock(self):
        path = "/run/lock/surebet-shared-timing-deploy.lock"
        def entry(ino, mode):
            return types.SimpleNamespace(st_mode=mode, st_uid=0, st_gid=0, st_dev=1, st_ino=ino,
                                         st_nlink=1, st_size=0, st_mtime_ns=1, st_ctime_ns=1)
        nodes = {fd: entry(fd, stat.S_IFDIR | 0o755) for fd in (10, 11, 12)}
        nodes[13] = entry(13, stat.S_IFREG | 0o600)
        def opened(name, flags, dir_fd=None):
            self.assertFalse(flags & (os.O_CREAT | os.O_TRUNC | os.O_WRONLY | os.O_RDWR))
            if dir_fd is None:
                self.assertEqual(name, "/")
                return 10
            self.assertTrue(flags & os.O_NOFOLLOW)
            return dir_fd + 1
        fake_os = types.SimpleNamespace(**vars(os))
        fake_os.O_NOATIME = 0
        fake_os.open, fake_os.close, fake_os.fstat = opened, lambda fd: None, nodes.__getitem__
        fake_os.stat = lambda name, dir_fd, follow_symlinks: nodes[dir_fd + 1]
        def absent(*args):
            raise OSError(errno.ENODATA, "no ACL")
        fake_os.getxattr = absent
        with patch.object(c, "os", fake_os):
            with c.secure(path) as fd:
                self.assertEqual(fd, 13)
            for fd, field, value in ((12, "st_mode", stat.S_IFDIR | 0o1777), (12, "st_mode", stat.S_IFDIR | 0o777),
                                     (12, "st_mode", stat.S_IFDIR | 0o775), (11, "st_mode", stat.S_IFDIR | 0o1777),
                                     (12, "st_uid", 1), (13, "st_uid", 1), (13, "st_gid", 1),
                                     (13, "st_nlink", 2), (13, "st_mode", stat.S_IFREG | 0o660),
                                     (13, "st_mode", stat.S_IFLNK | 0o600)):
                with self.subTest(fd=fd, field=field, value=value), patch.object(nodes[fd], field, value), \
                     self.assertRaises(ValueError), c.secure(path):
                    self.fail("unsafe lock chain accepted")
            with patch.object(fake_os, "getxattr", return_value=b"acl"), self.assertRaises(ValueError), c.secure(path):
                self.fail("ACL ignored")

    def test_runtime_accepts_only_isolated_untraced_single_thread(self):
        fake_sys = types.SimpleNamespace(platform="linux", implementation=types.SimpleNamespace(name="cpython"),
                                         version_info=(3, 13), executable="/usr/bin/python3.13",
                                         flags=types.SimpleNamespace(isolated=1, no_site=1, dont_write_bytecode=1),
                                         orig_argv=["/usr/bin/python3.13", "-ISB", c.__file__, "w0g-once"])
        null = types.SimpleNamespace(st_dev=1, st_ino=2)
        fake_os = types.SimpleNamespace(uname=lambda: types.SimpleNamespace(machine="x86_64"), getcwd=lambda: "/",
                                        environ={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
                                        getresuid=lambda: (0, 0, 0), getresgid=lambda: (0, 0, 0), getgroups=lambda: [],
                                        path=os.path, fstat=lambda fd: null, stat=lambda p: null,
                                        listdir=lambda p: ["0", "1", "2", "3"], set_inheritable=lambda *a: None)
        status = b"Umask:\t0077\nThreads:\t1\nTracerPid:\t0\n"
        files = {"/etc/debian_version": b"13.1\n", "/proc/self/status": status}
        with patch.object(c, "sys", fake_sys), patch.object(c, "os", fake_os), \
             patch.object(Path, "read_bytes", lambda p: files[str(p)]), \
             patch.object(c.resource, "getrlimit", return_value=(0, 0)), \
             patch.object(c.signal, "getsignal", return_value=c.signal.SIG_DFL):
            c.runtime()
            for attr, change in (("getgroups", lambda: [33]), ("getcwd", lambda: "/fixture"),
                                 ("listdir", lambda p: ["0", "1", "2", "3", "7"]),
                                 ("environ", {**fake_os.environ, "PYTHONPATH": "/extra"})):
                with patch.object(fake_os, attr, change), self.assertRaises(ValueError):
                    c.runtime()
            for bad in (status.replace(b"0077", b"0022"), status.replace(b"Pid:\t0", b"Pid:\t1"),
                        status.replace(b"Threads:\t1", b"Threads:\t2")):
                with patch.dict(files, {"/proc/self/status": bad}), self.assertRaises(ValueError):
                    c.runtime()
            with patch.object(fake_sys.flags, "isolated", 0), self.assertRaises(ValueError):
                c.runtime()

    def test_service_pid_start_and_status_are_pinned(self):
        service = {"pid": 53, "start": 1700000010}
        c.service_ok(SERVICE, service)
        for old, new in ((b"MainPID=53", b"MainPID=54"), (b"@1700000010", b"@1700000011"),
                         (b"active", b"inactive"), (b"running", b"starting"), (b"Job=", b"Job=1")):
            with self.subTest(field=old), self.assertRaises(ValueError):
                c.service_ok(SERVICE.replace(old, new), service)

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
        def opening(path, pin):
            i = paths.index(path)
            self.assertTrue(pin == pins[i])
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
        with patch.object(c, "open_lock", opening), patch.object(c, "lock_ok", verify), \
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


class TimingLock(unittest.TestCase):
    """Only the fixed first lock may use the separately verified sticky parent.

    All inodes, mounts and file modes below are synthetic. No real path lookups.
    """
    first = "/run/lock/surebet-shared-timing-deploy.lock"
    second = "/opt/surebet-server/.release.lock"

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.tree, self.opened, self.held, self.acls = {}, {}, set(), set()
        self.reported = {}
        self.mount_rows = {}
        self.rw_opens = []
        self.pins = [[2, 13], [1, 16]]
        self.mounts = (b"10 9 0:1 / / rw - ext4 fixture rw\n"
                       b"20 10 0:2 / /run rw,nosuid,nodev - tmpfs tmpfs rw\n")
        self.protected = b"1\n"
        for ino, path in enumerate(("/", "/run", "/run/lock", self.first,
                                    "/opt", "/opt/surebet-server", self.second), 10):
            mode = stat.S_IFDIR | (0o1777 if path == "/run/lock" else 0o755)
            if path in (self.first, self.second):
                mode = stat.S_IFREG | 0o600
            self.tree[path] = types.SimpleNamespace(
                st_ino=ino, st_dev=2 if path.startswith("/run") else 1, st_uid=0, st_gid=0, st_mode=mode,
                st_nlink=1, st_size=0, st_ctime_ns=1, st_mtime_ns=1)

        def locate(name, parent):
            if parent is None:
                self.assertEqual(name, "/")
                return name
            self.assertNotIn("/", name)
            return self.opened[parent][0].rstrip("/") + "/" + name

        def lookup(name, *, dir_fd=None, follow_symlinks=True):
            self.assertFalse(follow_symlinks)
            path = locate(name, dir_fd)
            if path not in self.tree:
                raise FileNotFoundError
            return self.tree[path]

        def opened(name, flags, *, dir_fd=None):
            self.assertFalse(flags & (os.O_CREAT | os.O_TRUNC | os.O_WRONLY | os.O_APPEND))
            self.assertTrue(flags & os.O_CLOEXEC)
            if dir_fd is not None:
                self.assertTrue(flags & os.O_NOFOLLOW)
            path = locate(name, dir_fd)
            if flags & os.O_ACCMODE == os.O_RDWR:
                self.assertIn(path, (self.first, self.second))
                self.assertEqual(flags, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
                self.rw_opens.append(path)
            else:
                self.assertEqual(flags & os.O_ACCMODE, os.O_RDONLY)
            node = self.tree[path]
            self.assertFalse(stat.S_ISLNK(node.st_mode) or stat.S_ISFIFO(node.st_mode))
            fd = max(self.opened, default=20) + 1
            self.opened[fd] = path, node, flags
            return fd

        def xattr(fd, key):
            if (self.opened[fd][0], key) in self.acls:
                return b"fixture"
            raise OSError(errno.ENODATA, "no ACL")

        def info(path):
            if path == "/proc/self/mountinfo":
                return self.mounts
            if path == "/proc/sys/fs/protected_hardlinks":
                return self.protected
            self.assertTrue(path.startswith("/proc/self/fdinfo/"))
            fd = int(path.rsplit("/", 1)[1])
            name, s, _ = self.opened[fd]
            rows = self.mount_rows.get(name, f"mnt_id:\t{s.st_dev*10}\n") + f"ino:\t{s.st_ino}\n"
            if fd in self.held:
                dev, ino = self.reported.get(fd, (s.st_dev, s.st_ino))
                rows += f"lock:\t1: FLOCK ADVISORY WRITE 41 00:{dev:02x}:{ino} 0 EOF\n"
            return rows.encode()

        def flock(fd, op):
            if op == c.fcntl.LOCK_UN:
                self.held.remove(fd)
            else:
                self.assertEqual(op, c.fcntl.LOCK_EX | c.fcntl.LOCK_NB)
                self.held.add(fd)

        fake_os = types.SimpleNamespace(path=os.path, open=opened, close=self.opened.pop,
                                        stat=lookup, fstat=lambda fd: self.opened[fd][1], getxattr=xattr,
                                        getpid=lambda: 41, get_inheritable=lambda fd: False,
                                        makedev=lambda major, minor: (major << 8) | minor, O_NOATIME=0)
        for name in ("O_RDONLY", "O_RDWR", "O_ACCMODE", "O_APPEND", "O_DIRECTORY", "O_NONBLOCK",
                     "O_CLOEXEC", "O_NOFOLLOW"):
            setattr(fake_os, name, getattr(os, name))
        stack.enter_context(patch.object(c, "os", fake_os))
        stack.enter_context(patch.object(c.fcntl, "fcntl", lambda fd, op: self.opened[fd][2]))
        stack.enter_context(patch.object(c.fcntl, "flock", flock))
        stack.enter_context(patch.object(c, "Path", lambda path: types.SimpleNamespace(
            read_bytes=lambda: info(path), read_text=lambda: info(path).decode())))

    def tearDown(self):
        self.assertFalse(self.held)
        self.assertFalse(self.opened)
        self.assertFalse(bool(c._chains))

    @contextmanager
    def acquired(self):
        entered = False
        try:
            with c.locks(self.pins) as fds:
                entered = True
                self.assertIs(type(fds), tuple)
                self.assertTrue(all(type(fd) is int for fd in fds))
                self.assertEqual([self.opened[fd][0] for fd in fds], [self.first, self.second])
                self.assertEqual(self.held, set(fds))
                yield fds
        except ValueError:
            if not entered:
                self.fail("verified existing timing lock under the fixed sticky ancestor was refused")
            raise

    def test_pinned_lock_keeps_ancestors_while_unrelated_siblings_turn_over(self):
        with self.acquired() as fds:
            original = {path: fd for fd, (path, _, _) in self.opened.items() if path in ("/run", "/run/lock")}
            self.assertEqual(set(original), {"/run", "/run/lock"})
            for path in original:
                parent = self.tree[path]
                parent.st_size += 1
                parent.st_nlink += 1
                parent.st_ctime_ns += 1
                parent.st_mtime_ns += 1
            c.lock_ok(self.first, fds[0], self.pins[0], True)
            for path, fd in original.items():
                self.assertIs(self.opened[fd][1], self.tree[path])

    def test_permission_is_not_transitive_to_siblings_or_second_lock(self):
        self.tree["/run/lock/other"] = self.tree[self.first]
        for path in (self.first, "/run/lock/other"):
            with self.assertRaises(ValueError), c.secure(path):
                self.fail("generic path walk accepted a writable parent")
        for path, mode in (("/run", 0o1777), ("/run/lock", 0o777), ("/run/lock", 0o1775),
                           ("/run/lock", 0o3777), ("/opt/surebet-server", 0o1777)):
            with self.subTest(path=path, mode=mode), patch.object(self.tree[path], "st_mode", stat.S_IFDIR | mode), \
                 self.assertRaises(ValueError), c.locks(self.pins):
                self.fail("sticky exception escaped its exact path or mode")

    def test_no_absent_unpinned_linked_writable_or_acl_lock(self):
        with patch.dict(self.tree):
            del self.tree[self.first]
            with self.assertRaises((ValueError, FileNotFoundError)), c.locks(self.pins):
                self.fail("missing entry accepted")
        for path, key, value in (("/run", "st_gid", 1), ("/run/lock", "st_uid", 1),
                                 ("/run/lock", "st_gid", 1), (self.first, "st_uid", 1),
                                 (self.first, "st_gid", 1), (self.first, "st_nlink", 2),
                                 (self.first, "st_ino", 999), (self.first, "st_mode", stat.S_IFREG | 0o620),
                                 (self.first, "st_mode", stat.S_IFREG | 0o602),
                                 (self.first, "st_mode", stat.S_IFLNK | 0o600),
                                 (self.first, "st_mode", stat.S_IFIFO | 0o600)):
            with self.subTest(path=path, key=key), patch.object(self.tree[path], key, value), \
                 self.assertRaises(ValueError), c.locks(self.pins):
                self.fail("untrusted lock accepted")
        for path, kind in (("/run", "access"), ("/run/lock", "default"), (self.first, "access")):
            self.acls = {(path, "system.posix_acl_" + kind)}
            with self.subTest(path=path), self.assertRaises(ValueError), c.locks(self.pins):
                self.fail("ACL ignored")

    def test_mount_alias_overlay_and_missing_hardlink_protection_stop(self):
        for table in (self.mounts.replace(b"tmpfs tmpfs", b"nfs fixture"),
                      self.mounts + b"21 20 0:2 /lock /alias rw - tmpfs tmpfs rw\n",
                      self.mounts + b"21 20 0:3 / /run/lock rw - tmpfs tmpfs rw\n",
                      self.mounts + b"21 20 0:2 /lock/source " + self.first.encode() + b" rw - tmpfs tmpfs rw\n"):
            with patch.object(self, "mounts", table), self.assertRaises(ValueError), c.locks(self.pins):
                self.fail("ambiguous mount accepted")
        with patch.object(self, "protected", b"0\n"), self.assertRaises(ValueError), c.locks(self.pins):
            self.fail("unprotected hardlinks accepted")

    def separate_tmpfs(self):
        # Mount table, fdinfo, stat and the external approval are independent fixtures.
        self.mounts += b"73 20 0:3 / /run/lock rw,nosuid,nodev - tmpfs tmpfs rw\n"
        self.mount_rows = {"/run": "mnt_id:\t20\n", "/run/lock": "mnt_id:\t73\n",
                           self.first: "mnt_id:\t73\n"}
        self.tree["/run/lock"].st_dev = self.tree[self.first].st_dev = 3
        self.pins[0] = [3, 13]

    def test_exact_separate_tmpfs_keeps_both_original_parents_through_release(self):
        self.separate_tmpfs()
        with self.acquired() as fds:
            for name in ("/run", "/run/lock"):
                self.assertTrue(any(path == name and node is self.tree[name]
                                    for path, node, _ in self.opened.values()))
            c.lock_ok(self.first, fds[0], self.pins[0], True)
        self.assertEqual(self.rw_opens, [self.first, self.second])

    def test_separate_tmpfs_rejects_bad_parent_device_root_alias_and_covering_mount(self):
        self.separate_tmpfs()
        tables = (
            self.mounts.replace(b"73 20 ", b"73 10 "),
            self.mounts.replace(b"73 20 ", b"20 20 "),
            self.mounts.replace(b"0:3 / ", b"0:4 / "),
            self.mounts.replace(b"0:3 / ", b"0:3 /subtree "),
            self.mounts.replace(b" /run/lock ", b" /run/other "),
            self.mounts.replace(b"tmpfs tmpfs", b"ext4 fixture", 1),
            self.mounts.replace(b"/run/lock rw,nosuid,nodev - tmpfs", b"/run/lock rw,nosuid,nodev - ext4"),
            self.mounts + b"74 10 0:3 / /alias rw - tmpfs tmpfs rw\n",
            self.mounts + b"74 73 0:4 / /run/lock rw - tmpfs tmpfs rw\n",
            self.mounts + b"74 73 0:4 / " + self.first.encode() + b" rw - tmpfs tmpfs rw\n",
        )
        for case, table in enumerate(tables):
            with self.subTest(case=case), patch.object(self, "mounts", table):
                with self.assertRaises(ValueError), c.locks(self.pins):
                    self.fail("invalid separate mount accepted")
                self.assertFalse(self.rw_opens)

    def test_separate_tmpfs_needs_exact_fdinfo_at_entry_and_release(self):
        self.separate_tmpfs()
        for path, row in (("/run", "mnt_id:\t73\n"), ("/run/lock", "mnt_id:\t20\n"),
                          (self.first, "mnt_id:\t20\n"), (self.first, ""),
                          (self.first, "mnt_id:\t73\nmnt_id:\t73\n")):
            with self.subTest(path=path), patch.dict(self.mount_rows, {path: row}):
                with self.assertRaises(ValueError), c.locks(self.pins):
                    self.fail("ambiguous or mismatched descriptor mount accepted")
                self.assertFalse(self.rw_opens)
        with self.assertRaises(ValueError), self.acquired():
            self.mount_rows["/run/lock"] = "mnt_id:\t20\n"

    def test_separate_tmpfs_does_not_authorize_another_pin_acl_owner_or_path(self):
        self.separate_tmpfs()
        with self.assertRaises(ValueError), c.locks([[2, 13], self.pins[1]]):
            self.fail("approval for the other filesystem accepted")
        for field, value in (("st_uid", 1), ("st_gid", 1), ("st_mode", stat.S_IFDIR | 0o777)):
            with patch.object(self.tree["/run/lock"], field, value), self.assertRaises(ValueError), c.locks(self.pins):
                self.fail("untrusted mount root accepted")
        with patch.object(self, "acls", {("/run/lock", "system.posix_acl_default")}), \
             self.assertRaises(ValueError), c.locks(self.pins):
            self.fail("untrusted mount ACL accepted")
        other = "/run/lock/other"
        self.tree[other] = self.tree[self.first]
        with self.assertRaises(ValueError), c.open_lock(other, self.pins[0]):
            self.fail("sibling inherited the exception")
        with self.assertRaises(ValueError), c.secure(self.first):
            self.fail("ordinary open inherited the exception")
        self.assertFalse(self.rw_opens)

    def test_release_detects_path_swap_and_changed_inode_even_if_pin_still_matches(self):
        for path in ("/run", "/run/lock", self.first):
            with self.subTest(path=path), patch.dict(self.tree), self.assertRaises(ValueError), self.acquired():
                self.tree[path] = types.SimpleNamespace(**{**vars(self.tree[path]), "st_ino": 888})
        with self.assertRaises(ValueError), self.acquired():
            # A transient hard link or truncate can leave size, nlink, dev and ino unchanged.
            self.tree[self.first].st_ctime_ns += 1

    def test_both_locks_reject_unapproved_modes_and_special_files(self):
        # 0600 is the sole synthetic positive. No deployment modes are assumed.
        bad = [stat.S_IFREG | mode for mode in (0o400, 0o640, 0o644, 0o620, 0o602, 0o700,
                                               0o610, 0o601, 0o1600, 0o2600, 0o4600)]
        bad.extend(kind | 0o600 for kind in (stat.S_IFLNK, stat.S_IFIFO, stat.S_IFSOCK,
                                             stat.S_IFCHR, stat.S_IFBLK, stat.S_IFDIR))
        for path in (self.first, self.second):
            for case, mode in enumerate(bad):
                with self.subTest(path=path, case=case), patch.object(self.tree[path], "st_mode", mode), \
                     self.assertRaises(ValueError), c.locks(self.pins):
                    self.fail("unsupported file accepted")

    def test_unknown_acl_support_cannot_prove_absence(self):
        for code in (errno.ENOTSUP, errno.EPERM):
            with patch.object(c.os, "getxattr", side_effect=OSError(code, "unavailable")), \
                 self.assertRaises(ValueError), c.locks(self.pins):
                self.fail("unverified ACL state accepted")

    def test_only_verified_leaves_are_opened_rdwr_once_for_the_actual_flock(self):
        for path in (self.first, self.second):
            for change in ("pin", "acl", "mount"):
                self.rw_opens.clear()
                with self.subTest(path=path, change=change), ExitStack() as edits:
                    if change == "pin":
                        edits.enter_context(patch.object(self.tree[path], "st_ino", 999))
                    elif change == "acl":
                        edits.enter_context(patch.object(self, "acls", {(path, "system.posix_acl_access")}))
                    else:
                        table = self.mounts + b"31 10 0:3 / " + path.encode() + b" rw - ext4 fixture rw\n"
                        edits.enter_context(patch.object(self, "mounts", table))
                    with self.assertRaises(ValueError), c.locks(self.pins):
                        self.fail("unverified file admitted")
                    self.assertNotIn(path, self.rw_opens)
        self.rw_opens.clear()
        with self.acquired() as fds:
            self.assertEqual(self.rw_opens, [self.first, self.second])
            for fd in fds:
                self.assertEqual(self.opened[fd][2], os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)

    def test_change_between_prevalidation_and_rdwr_open_stops_before_flock(self):
        original = c.os.open
        def changed(name, flags, *, dir_fd=None):
            fd = original(name, flags, dir_fd=dir_fd)
            if flags & os.O_ACCMODE == os.O_RDWR:
                self.tree[self.first].st_ctime_ns += 1
            return fd
        with patch.object(c.os, "open", changed), patch.object(c.fcntl, "flock", side_effect=AssertionError), \
             self.assertRaises(ValueError), c.locks(self.pins):
            self.fail("lock changed during acquisition")

    def test_lock_fd_must_remain_rdwr_nofollow_and_noninheritable(self):
        with self.acquired() as fds:
            for path, fd, pin in zip((self.first, self.second), fds, self.pins):
                flags = self.opened[fd][2] & ~os.O_ACCMODE
                for bad in ((flags & ~os.O_NOFOLLOW) | os.O_RDWR, flags | os.O_RDONLY,
                            flags | os.O_WRONLY, flags | os.O_RDWR | os.O_APPEND):
                    with self.subTest(path=path, flags=bad), patch.object(c.fcntl, "fcntl", return_value=bad), \
                         self.assertRaises(ValueError):
                        c.lock_ok(path, fd, pin, True)
                with patch.object(c.os, "get_inheritable", return_value=True), self.assertRaises(ValueError):
                    c.lock_ok(path, fd, pin, True)

    def test_fdinfo_lock_row_must_match_device_and_inode_at_check_and_release(self):
        for i, path in enumerate((self.first, self.second)):
            dev, ino = self.pins[i]
            for field, wrong in (("device", (dev + 1, ino)), ("inode", (dev, ino + 1))):
                with self.subTest(path=path, field=field, stage="check"), self.acquired() as fds:
                    with patch.dict(self.reported, {fds[i]: wrong}), self.assertRaises(ValueError):
                        c.lock_ok(path, fds[i], self.pins[i], True)
                with self.subTest(path=path, field=field, stage="release"), patch.dict(self.reported), \
                     self.assertRaises(ValueError), self.acquired() as fds:
                    self.reported[fds[i]] = wrong

    def test_mount_must_cover_each_pinned_component(self):
        # A matching device somewhere in the ancestry cannot justify a covered FD.
        self.tree["/opt/surebet-server"].st_dev = self.tree[self.second].st_dev = 3
        self.pins[1][0] = 3
        for point in (b"/", b"/opt"):
            table = self.mounts + b"30 10 0:3 / " + point + b" rw - ext4 fixture rw\n"
            with self.subTest(point=point), patch.object(self, "mounts", table), \
                 self.assertRaises(ValueError), c.locks(self.pins):
                self.fail("stacked mount or wrong covering mount accepted")

    def test_release_rechecks_original_stamp_permissions_and_mount_topology(self):
        for path in (self.first, self.second):
            for field in ("st_ctime_ns", "st_mtime_ns", "st_size", "st_mode", "st_nlink", "st_uid", "st_gid"):
                with self.subTest(path=path, field=field), ExitStack() as edits, \
                     self.assertRaises(ValueError), self.acquired():
                    node = self.tree[path]
                    edits.enter_context(patch.object(node, field, getattr(node, field) + 1))
            with patch.object(self, "acls", set()), self.assertRaises(ValueError), self.acquired():
                self.acls.add((path, "system.posix_acl_access"))
        with patch.object(self, "protected", self.protected), self.assertRaises(ValueError), self.acquired():
            self.protected = b"0\n"
        with self.assertRaises(ValueError), self.acquired():
            self.mounts = self.mounts.replace(b"20 10 ", b"20 99 ")


class SimulatedOperation(unittest.TestCase):
    """Keep the caller's checks; replace only external processes, custody and filesystem I/O."""

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.phases, self.commands, self.reads = [], [], []
        self.units = {c.GUARD: GUARD, c.OPS: SERVICE, c.TIMER: TIMER}
        for name in OFF_UNITS:
            self.units[name] = (f"Id={name}\nLoadState=loaded\nActiveState=inactive\n"
                                "SubState=dead\nMainPID=0\nJob=\n").encode()
        self.raw = {"NextElapseUSecRealtime": b"t 1700001010123456\n",
                    "LastTriggerUSec": b"t 1699999000123456\n"}
        self.approved = False
        self.audit = types.SimpleNamespace(st_dev=10, st_ino=12)
        self.view = self.audit
        self.proc = b"53 (ops (worker)) S " + b"0 " * 18 + b"456\n"
        self.data = {}

        def artifact(path, body=b"synthetic"):
            self.data[path] = body
            return {"path": path, "sha256": hashlib.sha256(body).hexdigest()}

        identity = b"""
from types import SimpleNamespace
def Evidence(*args): return args
def challenge(e): return b'x'*32
def Witness(*args): return args
def record(e, checkpoint, witness):
    for phase in ('entry', 'mkdir', 'write', 'final'):
        if checkpoint(phase) is not True: raise ValueError
    return SimpleNamespace(ok=True, stage='record', leaf='w0f-identity-20300101T010000000001Z')
"""
        self.plan = {
            "scope": "w0g.identity.once", "issued": 1700000100, "expires": 1700000900,
            "nonce": "1"*64, "account": "2"*64, "facts": "3"*64,
            "guard": TIMES.copy(), "timer": 1700001010, "timer_margin": 100, "reserve_ns": 2*NS,
            "host": {"node": "local", "boot": "fixture", "namespace": [10, 12],
                     "mounts": hashlib.sha256(b"table").hexdigest()},
            "service": {"pid": 53, "start": 1700000010, "start_ticks": 456,
                        "code": artifact("/fixture/surebet/server/collection_ops.py")},
            "off_units": OFF_UNITS.copy(), "locks": [[10, 11], [10, 12]],
            "identity": artifact("/fixture/identity.py", identity), "caller": artifact(c.__file__),
            "marker": {**artifact("/fixture/marker", b"off\n"), "off_sha256": "4"*64},
            "w0b": {"script": artifact("/fixture/b/rollback.py"), "stdout": "verified\n",
                    "inventory": artifact("/fixture/b/inventory", encoded({"databases": {AUDIT: {"size": 8192}}}))},
            "w0c": {"script": artifact("/fixture/c/rollback.py"), "stdout": "verified\n",
                    "inventory": artifact("/fixture/c/inventory", encoded({
                        "marker": {"path": "/fixture/marker", "target": "off", "present": False},
                        "off_sha256": "4"*64}))},
        }

        def read(path):
            return {"/proc/sys/kernel/random/boot_id": b"fixture\n", "/proc/self/mountinfo": b"table",
                    "/proc/53/stat": self.proc}[str(path)]

        def status(path, **kwargs):
            return {"/proc/self/ns/mnt": self.audit, "/proc/53/root" + AUDIT: self.view, AUDIT: self.audit}[path]

        def lstat(path):
            if path == "/run/surebet-server/live-approved" and not self.approved:
                raise FileNotFoundError
            self.assertIn(path, ("/run/surebet-server", "/run/surebet-server/live-approved"))
            return types.SimpleNamespace(st_mode=stat.S_IFDIR)

        def pin(spec, pid=None):
            path = spec["path"]
            self.assertEqual(pid, 53 if path.endswith("collection_ops.py") else None)
            return self.data[path], (1, list(self.data).index(path) + 1)

        def answer(peer, request, tick):
            self.phases.append(request["phase"])
            if request["phase"] == "begin":
                return self.plan
            return {**request, "facts": self.plan["facts"]}

        @contextmanager
        def observed(source, request, after, tick):
            self.assertEqual(request, b"x"*32)
            packet = struct.pack("!32sIIQ8Q32s", request, 41, 42, after+1, *range(1, 9), b"y"*32)
            yield 42, packet, hashlib.sha256(packet).digest()

        fake_os = types.SimpleNamespace(path=os.path, stat=status, lstat=lstat, urandom=lambda n: b"\x11"*n,
                                        uname=lambda: types.SimpleNamespace(nodename="local"), killpg=gone_group)
        for obj, name, replacement in (
                (c, "os", fake_os), (c, "Path", lambda path: types.SimpleNamespace(read_bytes=lambda: read(path))),
                (c.time, "time_ns", lambda: 1700000101*NS),
                (c.subprocess, "Popen", self.process), (c, "pinned", pin), (c, "exchange", answer),
                (c, "resources", lambda prev: ()), (c, "locks", lambda pins: nullcontext((11, 12))),
                (c, "lock_ok", lambda *args: None), (c, "existing", set), (c, "observation", observed),
                (c, "verify_new", lambda leaf: (b"1 2 3 4 5 6 7 8\n", (2, 3)))):
            stack.enter_context(patch.object(obj, name, replacement))

    def process(self, argv, **kw):
        self.assertTrue(kw["close_fds"] and kw["cwd"] == "/")
        if argv[0] == "/usr/bin/systemctl":
            self.assertIn("--timestamp=unix", argv)
            self.assertIn("show", argv)
            fields = set(argv[argv.index("-p")+1].split(","))
            name = argv[-1]
            self.reads.append(name)
            out = b"".join(line for line in self.units[name].splitlines(keepends=True)
                           if line.split(b"=", 1)[0].decode() in fields)
        elif argv[0] == "/usr/bin/busctl":
            self.assertEqual(argv[-5:-1], ["get-property", "org.freedesktop.systemd1",
                             "/org/freedesktop/systemd1/unit/surebet_2dserver_2dbettracker_2dbackup_2etimer",
                             "org.freedesktop.systemd1.Timer"])
            self.reads.append(argv[-1])
            out = self.raw[argv[-1]]
        elif argv[0] == "/usr/bin/python3.13":
            self.assertEqual(argv[1:], ["-ISB", "/fixture/identity.py", "inspect"])
            self.commands.append("inspect")
            out = b"ok inspect\n"
        else:
            self.assertEqual((argv[0], argv[-1]), ("/usr/bin/timeout", "--check"))
            self.commands.append(argv[-2])
            out = b"verified\n"
        return types.SimpleNamespace(pid=42, returncode=0, stdout=None, stderr=None,
                                     communicate=lambda timeout: (out, b""))

    def test_raw_timer_is_independent_of_human_display(self):
        # Isolate timer RED from the separate guard timestamp mismatch.
        with patch.object(c, "guard"):
            try:
                c.operational(self.plan, lambda: NS)
            except (ValueError, KeyError):
                self.fail("valid raw timer rejected when systemctl displays local dates")
        self.assertIn("NextElapseUSecRealtime", self.reads)
        self.assertIn("LastTriggerUSec", self.reads)
        self.assertTrue(set(OFF_UNITS + [c.GUARD, c.OPS, c.TIMER]) <= set(self.reads))

    def test_raw_timer_invalid_stale_changed_and_boundary(self):
        for key in self.raw:
            for value in (b"t 0\n", b"t 18446744073709551615\n", b"t 18446744073709551616\n",
                          b"t -1\n", b"u 1700001010123456\n", b"t 123\nextra\n", b"@1700001010\n",
                          b"t 1700001010000000\nt 1700001010000000\n", b"Wed 2023-11-15 01:30:00 CET\n"):
                with self.subTest(key=key, value=value), patch.dict(self.raw, {key: value}), \
                     self.assertRaises(ValueError):
                    c.operational(self.plan, lambda: NS)
        for key, value in (("timer", 1700001011), ("timer_margin", 110)):
            with patch.dict(self.plan, {key: value}), self.assertRaises(ValueError):
                c.operational(self.plan, lambda: NS)
        with patch.dict(self.raw, {"LastTriggerUSec": b"t 1700000100000000\n"}), self.assertRaises(ValueError):
            c.operational(self.plan, lambda: NS)

    def test_operational_rejects_queue_state_marker_pid_and_view_changes(self):
        for name, old, new in ((c.TIMER, b"Job=", b"Job=1"), (c.TIMER, b"waiting", b"running"),
                               (c.TIMER, b"active", b"inactive"), (c.GUARD, b"Job=", b"Job=1"),
                               (c.OPS, b"running", b"failed"), (c.OPS, b"PID=53", b"PID=54"),
                               *((unit, b"dead", b"running") for unit in OFF_UNITS)):
            with self.subTest(name=name, old=old), patch.dict(self.units, {name: self.units[name].replace(old, new)}), \
                 self.assertRaises(ValueError):
                c.operational(self.plan, lambda: NS)
        for key, value in (("approved", True), ("proc", self.proc.replace(b"456", b"457")),
                           ("view", types.SimpleNamespace(st_dev=10, st_ino=13))):
            with patch.object(self, key, value), self.assertRaises(ValueError):
                c.operational(self.plan, lambda: NS)

    def test_start_to_finish_preserves_checks_and_no_history_replay(self):
        attempt = c.Attempt()
        try:
            attempt.start(object())
        except (ValueError, KeyError):
            self.fail("valid supervised attempt rejected before inspect")
        self.assertEqual(attempt.size, 8192)
        attempt.finish(attempt.execute())
        self.assertEqual(self.commands, ["inspect", "/fixture/b/rollback.py", "/fixture/c/rollback.py"])
        self.assertEqual(self.phases, ["begin", "locked", "inspected", "checked_b", "checked_c", "approve",
                                       "entry", "mkdir", "write", "final", "post", "released", "finish"])
        for key in OFF_UNITS + [c.GUARD, c.OPS, c.TIMER, "NextElapseUSecRealtime", "LastTriggerUSec"]:
            self.assertGreaterEqual(self.reads.count(key), 12)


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

    def test_history_rejects_outer_timeout_even_when_process_returns_success(self):
        times = iter((0, NS))
        with patch.object(c.subprocess, "Popen") as process, patch.object(os, "killpg", gone_group), \
             patch.object(c.time, "monotonic_ns", lambda: next(times, 250*NS)):
            proc = process.return_value
            proc.pid = 42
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
        with patch.object(c.subprocess, "Popen") as process, patch.object(os, "killpg", gone_group):
            proc = process.return_value
            proc.pid = 42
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
        with patch.object(c.subprocess, "Popen") as process, patch.object(os, "killpg", gone_group):
            process.return_value.pid = 42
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
