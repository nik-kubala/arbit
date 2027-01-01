"""Operator boundary for one W0-F observation. No backup or restore."""
from contextlib import ExitStack, contextmanager
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import signal
import socket
import stat
import struct
import subprocess
import sys
import time
import types


NS = 10**9
GIB = 1 << 30
AUDIT = "/var/lib/surebet-server/collection-ops/audit.sqlite3"
BASE = "/opt/surebet-server/backups"
LOCKS = ("/run/lock/surebet-shared-timing-deploy.lock", "/opt/surebet-server/.release.lock")
GUARD = "surebet-server-collection-guard.service"
OPS = "surebet-server-collection-ops.service"
TIMER = "surebet-server-bettracker-backup.timer"
TIMER_OBJECT = "/org/freedesktop/systemd1/unit/surebet_2dserver_2dbettracker_2dbackup_2etimer"
GUARD_TIMES = ("ExecMainExitTimestamp", "StateChangeTimestamp")
PY = "/usr/bin/python3.13"
ENV = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
HISTORICAL = {**ENV, "LC_ALL": "C", "TZ": "CET", "HOME": "/nonexistent",
              "PYTHONDONTWRITEBYTECODE": "1"}


def require(ok):
    if not ok:
        raise ValueError


def unique(pairs):
    obj = {}
    for k, v in pairs:
        require(k not in obj)
        obj[k] = v
    return obj


def decode(data):
    obj = json.loads(data.decode("utf-8"), object_pairs_hook=unique, parse_constant=lambda _: require(False))
    require(type(obj) is dict)
    return obj


def digest(data):
    return hashlib.sha256(data).hexdigest()


def check_hash(value):
    require(type(value) is str and re.fullmatch("[0-9a-f]{64}", value) and value != "0"*64)


def absolute(path):
    require(type(path) is str and path.startswith("/") and not path.startswith("//")
            and os.path.normpath(path) == path and path != "/" and path.isprintable())
    return path


def audit_size(inventory):
    dbs = inventory.get("databases")
    require(type(dbs) is dict and AUDIT in dbs)
    for key in dbs:
        absolute(key)
    row = dbs[AUDIT]
    require(type(row) is dict and set(row) == {"size"})
    size = row["size"]
    require(type(size) is int and 512 <= size <= 8 * 1024**2)
    return size


def check_marker(inventory, pin, data):
    marker = inventory["marker"]
    check_hash(pin["off_sha256"])
    require(inventory["off_sha256"] == pin["off_sha256"] and marker["present"] is False
            and marker["path"] == absolute(pin["path"]))
    target = marker["target"]
    require(type(target) is str and target and target.isprintable() and data == (target + "\n").encode())


def unit(data, name):
    row = unique(line.split("=", 1) for line in data.decode("ascii").splitlines())
    require(row["Id"] == name and row["LoadState"] == "loaded" and row["Job"] == "")
    return row


def unix(value):
    require(re.fullmatch(r"@[1-9][0-9]{0,11}", value))
    return int(value[1:])


def guard(data, times):
    row = unit(data, GUARD)
    expected = dict(ActiveState="failed", SubState="failed", MainPID="0", WatchdogUSec="15s",
                    Result="exit-code", ExecMainCode="1", ExecMainStatus="1")
    require(all(row[k] == value for k, value in expected.items()))
    require(set(times) == set(GUARD_TIMES))
    for key, stamp in times.items():
        require(type(stamp) is int and unix(row[key]) == stamp)


def pressure(data, entry):
    rows = data.splitlines()
    require(len(rows) == 2)
    for kind, line in zip((b"some", b"full"), rows):
        match = re.fullmatch(kind + rb" avg10=(\d+\.\d\d) avg60=(\d+\.\d\d) avg300=(\d+\.\d\d) total=\d+", line)
        require(match and all(int(v.replace(b".", b"")) <= (0 if entry else 10000) for v in match.groups()))


def window(grant, nonce, now, mono):
    require(grant["scope"] == "w0g.identity.once" and grant["nonce"] == nonce)
    for key in ("account", "facts", "nonce"):
        check_hash(grant[key])
    start, end = grant["issued"], grant["expires"]
    require(type(start) is type(end) is int and 0 < start <= now // NS < end <= start + 900)
    return mono + end * NS - now


def number(raw):
    require(raw.isdigit())
    return int(raw)


def counters(path, *keys):
    fields = unique(line.split() for line in Path(path).read_bytes().splitlines())
    return tuple(number(fields[k]) for k in keys)


def resources(previous):
    """Local measurements; the custodian covers quotas and independent continuous supervision."""
    entry = previous is None
    floor = (12 if entry else 9) * GIB
    disk = os.statvfs(BASE)
    available, = re.findall(rb"^MemAvailable:\s+([0-9]+) kB$", Path("/proc/meminfo").read_bytes(), re.M)
    require(min(number(available)*1024, disk.f_bavail*disk.f_frsize) >= floor)
    line, = Path("/proc/self/cgroup").read_bytes().decode().splitlines()
    require(line.startswith("0::/"))
    group = absolute(line[3:])
    state = [group, counters("/proc/vmstat", b"oom_kill", b"pswpout")]
    root = Path("/sys/fs/cgroup")
    current = root / group[1:]
    for kind in ("cpu", "memory", "io"):
        pressure(Path("/proc/pressure", kind).read_bytes(), entry)
    while current != root:
        for kind in ("cpu", "memory", "io"):
            pressure((current / (kind + ".pressure")).read_bytes(), entry)
        used = number((current / "memory.current").read_bytes().strip())
        for name in ("memory.max", "memory.high", "memory.swap.max"):
            limit = (current / name).read_bytes().strip()
            if limit != b"max":
                value = number(limit)
                require(name == "memory.swap.max" or value - used >= floor)
            state.append(limit)
        state.append(number((current / "memory.swap.current").read_bytes().strip()))
        state.append(counters(current / "memory.events", b"oom", b"oom_kill"))
        current = current.parent
    require(entry or state == previous)
    return state


def history(job, tick):
    script = absolute(job["script"]["path"])
    expected = job["stdout"].encode()
    require(script.endswith("/rollback.py") and 0 < len(expected) <= 4096)
    require(tick() > 250 * NS)
    deadline = time.monotonic_ns() + 250 * NS
    child = subprocess.Popen(
        ["/usr/bin/timeout", "-k", "2s", "240s", "python3", "-I", "-B", script, "--check"],
        cwd="/", env=HISTORICAL, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, start_new_session=True, close_fds=True)
    out, end = completed(child, deadline, tick)
    require(out == expected)
    return end


def completed(child, deadline, tick):
    try:
        while True:
            left = min(tick(), deadline - time.monotonic_ns())
            require(left > 0)
            try:
                out, err = child.communicate(timeout=min(0.1, left / NS))
                end = time.monotonic_ns()
                require(end < deadline and child.returncode == 0 and not err and len(out) <= 65536)
                return out, end
            except subprocess.TimeoutExpired:
                continue
    finally:
        try:
            stop_group(child)
        finally:
            with ExitStack() as pipes:
                for pipe in (child.stdout, child.stderr):
                    if pipe is not None:
                        pipes.callback(pipe.close)


def stop_group(child):
    """Reap if necessary and confirm group exit, including after a successful communicate."""
    try:
        end = time.monotonic_ns() + 2 * NS
        if child.returncode is None:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait(timeout=max(0, end - time.monotonic_ns()) / NS)
        # A reaped leader's number may be reused. Only probe, never send a signal.
        while (left := end - time.monotonic_ns()) > 0:
            try:
                os.killpg(child.pid, 0)
            except ProcessLookupError:
                return
            time.sleep(min(0.01, left / NS))
    except BaseException:
        raise Unresolved from None
    raise Unresolved


def packet_ok(request, pid, packet, receipt, after, before):
    require(len(packet) == 144 and receipt == hashlib.sha256(packet).digest())
    echoed, parent, child, observed = struct.unpack_from("!32sIIQ", packet)
    require(echoed == request and parent == os.getpid() and child == pid and after < observed < before)


def exact_pipe(fd, size):
    data = os.read(fd, size + 1)
    require(len(data) == size and os.read(fd, 1) == b"")
    return data


def exited(pid):
    status = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    if status is None:
        return False
    require(status.si_pid == pid and status.si_code == os.CLD_EXITED and status.si_status == 0)
    return True


class Unresolved(Exception):
    # One single-threaded attempt. Preserve the outcome through errors in later finally blocks.
    pending = False

    def __init__(self):
        super().__init__()
        Unresolved.pending = True


def reap(pid, success):
    # Single thread, default SIGCHLD. Only a child which is still ours can return 0.
    waited, status = os.waitpid(pid, os.WNOHANG)
    if waited == 0:
        deadline = time.monotonic_ns() + 2 * NS
        os.kill(pid, signal.SIGKILL)
        while time.monotonic_ns() < deadline:
            waited, status = os.waitpid(pid, os.WNOHANG)
            if waited:
                break
            time.sleep(0.01)
        if not waited:
            raise Unresolved
        require(not success)
    require(waited == pid and (not success or status == 0))


class Checkpoints:
    def __init__(self, verify, reserve):
        require(type(reserve) is int and 0 < reserve < 30 * NS)
        self.verify = verify
        self.reserve = reserve
        self.phases = ["entry", "mkdir", "write", "final"]
        self.unresolved = False

    def __call__(self, phase):
        require(self.phases and self.phases[0] == phase)
        try:
            require(self.verify(phase) > (self.reserve if phase == "mkdir" else 0))
        except Unresolved:
            self.unresolved = True
            raise
        self.phases.pop(0)
        return True

    def complete(self):
        if self.unresolved:  # identity.record converts callback failures into Result(False, ...).
            raise Unresolved
        require(not self.phases)


def service_ok(data, service):
    row = unit(data, OPS)
    require(row["ActiveState"] == "active" and row["SubState"] == "running")
    require(type(service["pid"]) is int and service["pid"] > 1 and row["MainPID"] == str(service["pid"]))
    require(type(service["start"]) is int and unix(row["ExecMainStartTimestamp"]) == service["start"])


def timer_usec(prop, tick):
    # systemd 257 formats *USec times as local dates even under --timestamp=unix.
    require(prop in ("NextElapseUSecRealtime", "LastTriggerUSec"))
    deadline = time.monotonic_ns() + min(3 * NS, tick())
    proc = subprocess.Popen(
        ["/usr/bin/busctl", "--system", "--no-pager", "get-property", "org.freedesktop.systemd1",
         TIMER_OBJECT, "org.freedesktop.systemd1.Timer", prop],
        cwd="/", env=ENV, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=True, close_fds=True)
    raw, _ = completed(proc, deadline, tick)
    match = re.fullmatch(rb"t ([1-9][0-9]{0,19})\n", raw)
    require(match and int(match[1]) < 2**64 - 1)
    return int(match[1])


def timer_ok(at, issued, until, tick):
    row = unit(show(TIMER, (), tick), TIMER)
    require(row["ActiveState"] == "active" and row["SubState"] == "waiting")
    require(type(at) is int and timer_usec("NextElapseUSecRealtime", tick) // 1_000_000 == at > until)
    require(timer_usec("LastTriggerUSec", tick) < issued * 1_000_000)


def authorized(request, response, facts):
    require(response == {**request, "facts": facts})


def stamp(s):
    return (s.st_dev, s.st_ino, s.st_uid, s.st_gid, s.st_mode, s.st_nlink,
            s.st_size, s.st_mtime_ns, s.st_ctime_ns)


def no_acl(fd, folder):
    for kind in ("access", "default") if folder else ("access",):
        try:
            os.getxattr(fd, "system.posix_acl_" + kind)
        except OSError as exc:
            require(exc.errno == errno.ENODATA)
        else:
            raise ValueError


def lock_node(path, i, s, pin):
    """The sole writable ancestor is the exact sticky directory of the first lock."""
    require(s.st_uid == s.st_gid == 0)
    if i == 3:
        require(stat.S_ISREG(s.st_mode) and s.st_nlink == 1 and [s.st_dev, s.st_ino] == pin)
        require(stat.S_IMODE(s.st_mode) == 0o600)
        return stamp(s)
    require(stat.S_ISDIR(s.st_mode))
    if path == LOCKS[0] and i in (1, 2):
        require(stat.S_IMODE(s.st_mode) == (0o755 if i == 1 else 0o1777))
    else:
        require(not s.st_mode & 0o022)
    # Sibling churn changes directory size, link count and times, not this identity.
    return stamp(s)[:5]


@contextmanager
def _walk(path, directory=False, pid=None, pin=None):
    parts = absolute(path).split("/")[1:]
    if pin is not None:
        require(path in LOCKS and len(parts) == 3 and not directory and pid is None)
    flags = os.O_RDONLY | os.O_NOATIME | os.O_NONBLOCK | os.O_CLOEXEC
    with ExitStack() as stack:
        fd = os.open("/" if pid is None else f"/proc/{pid}/root", flags | os.O_DIRECTORY)
        stack.callback(os.close, fd)
        chain = []
        for i in range(len(parts) + 1):
            folder = i < len(parts) or directory
            if i:
                before = os.stat(parts[i-1], dir_fd=fd, follow_symlinks=False)
                require(stat.S_ISDIR(before.st_mode) if folder else stat.S_ISREG(before.st_mode))
                if pin is not None:
                    prior = lock_node(path, i, before, pin)
                fd = os.open(parts[i-1], flags | os.O_NOFOLLOW | (os.O_DIRECTORY if folder else 0), dir_fd=fd)
                stack.callback(os.close, fd)
            s = os.fstat(fd)
            if pin is None:
                require(not i or stamp(before) == stamp(s))
                require(s.st_uid == s.st_gid == 0 and not s.st_mode & 0o022 and (folder or s.st_nlink == 1))
            else:
                current = lock_node(path, i, s, pin)
                require(not i or prior == current)
                chain.append((fd, current))
            no_acl(fd, folder)
        yield fd, chain


@contextmanager
def secure(path, directory=False, pid=None):
    """No sticky exception for ordinary paths, even when given a lock's name."""
    with _walk(path, directory, pid) as (fd, _):
        yield fd


def pinned(spec, pid=None):
    check_hash(spec["sha256"])
    with secure(spec["path"], pid=pid) as fd:
        s = os.fstat(fd)
        require(0 < s.st_size <= 32 * 1024**2)
        data = os.pread(fd, s.st_size + 1, 0)
        require(len(data) == s.st_size and digest(data) == spec["sha256"] and stamp(os.fstat(fd)) == stamp(s))
        return data, stamp(s)


def lock_mounts(path, chain):
    require(Path("/proc/sys/fs/protected_hardlinks").read_bytes() == b"1\n")
    devices = {key[0] for _, key in chain}
    mounts = {}
    parts = path.split("/")[1:]
    points = [b"/", *[("/" + "/".join(parts[:i])).encode() for i in range(1, 4)]]
    for row in Path("/proc/self/mountinfo").read_bytes().splitlines():
        left, right = row.split(b" - ", 1)
        mid, parent, numbers, root, point, *_ = left.split()
        dev = os.makedev(*map(int, numbers.split(b":")))
        if dev in devices or point in points:
            require(dev in devices and dev not in mounts and root == b"/" and point in points[:-1])
            fs = right.split()[0]
            require(fs in {b"tmpfs", b"ext4", b"xfs", b"btrfs", b"zfs"})
            mounts[dev] = (int(mid), int(parent), point, fs)
    require(mounts.keys() == devices and len({m[0] for m in mounts.values()}) == len(devices))
    previous = None
    for i, (fd, key) in enumerate(chain):
        mid, parent, point, fs = mounts[key[0]]
        # A mount must start at its exact first component on this walk.
        if mid != previous:
            require(point == points[i] and (i == 0 or parent == previous))
        previous = mid
        if path == LOCKS[0] and i:
            # /run must be its own tmpfs. Only /run/lock may start a second one.
            require(fs == b"tmpfs" and (point == b"/run" or (i >= 2 and point == b"/run/lock")))
        entry, = [line for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines()
                  if line.startswith("mnt_id:")]
        require(int(entry.split()[1]) == mid)
    return mounts


# Single-threaded, one attempt. Only the original descriptors live here, until release.
_chains = {}


def check_lock_nodes(path, pin, chain):
    parts = path.split("/")
    for i, (node, key) in enumerate(chain):
        require(lock_node(path, i, os.fstat(node), pin) == key)
        no_acl(node, i < 3)
        if i:
            current = os.stat(parts[i], dir_fd=chain[i-1][0], follow_symlinks=False)
            require(lock_node(path, i, current, pin) == key)


@contextmanager
def open_lock(path, pin):
    require(path in LOCKS and pin is not None)
    with _walk(path, pin=pin) as (_, chain), ExitStack() as opened:
        # Keep the read-only probe and every ancestor open. Only a verified leaf
        # is reopened for the historical lock protocol; retain its original stamp.
        mounts = lock_mounts(path, chain)
        check_lock_nodes(path, pin, chain)
        fd = os.open(path.rsplit("/", 1)[1], os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
                     dir_fd=chain[-2][0])
        opened.callback(os.close, fd)
        require(fd not in _chains)
        chain[-1] = fd, chain[-1][1]
        _chains[fd] = path, chain, mounts
        opened.callback(_chains.pop, fd)
        yield fd


def lock_ok(path, fd, pin, held):
    require(type(fd) is int and fd >= 3 and not os.get_inheritable(fd))
    flags = fcntl.fcntl(fd, fcntl.F_GETFL)
    require(flags & os.O_ACCMODE == os.O_RDWR and flags & os.O_NOFOLLOW and not flags & os.O_APPEND)
    if path in LOCKS:
        original, chain, mounts = _chains[fd]
        require(path == original and lock_mounts(path, chain) == mounts)
        check_lock_nodes(path, pin, chain)
    else:
        with secure(path) as current:
            s = os.fstat(fd)
            require(stamp(s) == stamp(os.fstat(current)) and [s.st_dev, s.st_ino] == pin)
    rows = [line.split() for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines()
            if line.startswith("lock:")]
    if held:
        row, = rows
        require(row[2:6] == ["FLOCK", "ADVISORY", "WRITE", str(os.getpid())] and row[7:] == ["0", "EOF"])
        major, minor, inode = row[6].split(":")
        require([os.makedev(int(major, 16), int(minor, 16)), int(inode)] == pin)
    else:
        require(not rows)


def release(path, fd, pin):
    try:
        lock_ok(path, fd, pin, True)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        lock_ok(path, fd, pin, False)


@contextmanager
def locks(pins):
    require(len(pins) == 2 and pins[0] != pins[1])
    fds = []
    with ExitStack() as stack:
        for path, pin in zip(LOCKS, pins):
            require(type(pin) is list and len(pin) == 2 and all(type(n) is int and n > 0 for n in pin))
            fd = stack.enter_context(open_lock(path, pin))
            lock_ok(path, fd, pin, False)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            stack.callback(release, path, fd, pin)
            lock_ok(path, fd, pin, True)
            fds.append(fd)
        yield tuple(fds)


def verify_new(leaf):
    with secure(BASE + "/" + leaf, directory=True) as directory:
        parent = os.fstat(directory)
        require(stat.S_IMODE(parent.st_mode) == 0o700 and os.listdir(directory) == ["identity.pin"])
        with secure(BASE + "/" + leaf + "/identity.pin") as fd:
            s = os.fstat(fd)
            require(s.st_dev == parent.st_dev and stat.S_IMODE(s.st_mode) == 0o600 and 0 < s.st_size <= 168)
            data = os.pread(fd, 169, 0)
            require(len(data) == s.st_size and stamp(s) == stamp(os.fstat(fd))
                    and stamp(s) == stamp(os.stat("identity.pin", dir_fd=directory, follow_symlinks=False))
                    and stamp(parent) == stamp(os.fstat(directory)))
            return data, (s.st_dev, s.st_ino)


def seal(result, packet, old):
    require(result.ok is True and result.stage == "record" and result.leaf not in old
            and re.fullmatch(r"w0f-identity-[0-9]{8}T[0-9]{12}Z", result.leaf))
    expected = (" ".join(map(str, struct.unpack_from("!8Q", packet, 48))) + "\n").encode()
    data, key = verify_new(result.leaf)
    require(data == expected and digest(data) == digest(expected))
    return {"leaf": result.leaf, "sha256": digest(data), "key": list(key)}


def show(name, keys, tick):
    require(re.fullmatch(r"surebet-[a-zA-Z0-9@_.-]+\.(service|timer)", name))
    fields = ("Id", "LoadState", "ActiveState", "SubState", "Job", *keys)
    require(all(re.fullmatch("[a-zA-Z]+", key) for key in fields))
    deadline = time.monotonic_ns() + min(3 * NS, tick())
    proc = subprocess.Popen(
        ["/usr/bin/systemctl", "--no-pager", "--timestamp=unix", "show", "--all", "-p", ",".join(fields), name],
        cwd="/", env=ENV, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=True, close_fds=True)
    return completed(proc, deadline, tick)[0]


def inspect(path, tick):
    deadline = time.monotonic_ns() + tick()
    proc = subprocess.Popen([PY, "-ISB", absolute(path), "inspect"], cwd="/", env=ENV,
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            start_new_session=True, close_fds=True)
    out, _ = completed(proc, deadline, tick)
    require(out == b"ok inspect\n")
    return proc.returncode


def existing():
    with secure(BASE, directory=True) as fd:
        return set(os.listdir(fd))


OBSERVER = """
import os, sys, types
src, packet, receipt = map(int, sys.argv[1:])
with os.fdopen(src, 'rb') as f:
    challenge, code = f.read(32), f.read()
m = types.ModuleType('w0f_identity')
exec(compile(code, 'identity.py', 'exec'), vars(m))
result = m.observe(challenge, packet, receipt)
os.close(packet)
os.close(receipt)
sys.exit(0 if result.ok is True and result.stage == 'observe' else 1)
"""


@contextmanager
def spawned(source, request):
    # The sole input is a sealed, anonymous copy of the exact verified bytes.
    with ExitStack() as readers, ExitStack() as writers:
        code = os.memfd_create("w0f", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
        writers.callback(os.close, code)
        require(os.write(code, request + source) == len(request) + len(source))
        fcntl.fcntl(code, fcntl.F_ADD_SEALS,
                    fcntl.F_SEAL_WRITE | fcntl.F_SEAL_SEAL | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK)
        os.lseek(code, 0, 0)
        reads, passes = [], [code]
        for _ in range(2):
            r, w = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
            readers.callback(os.close, r)
            writers.callback(os.close, w)
            reads.append(r)
            passes.append(w)
        actions = [(os.POSIX_SPAWN_OPEN, fd, "/dev/null", os.O_RDWR, 0) for fd in range(3)]
        actions.extend((os.POSIX_SPAWN_DUP2, fd, fd) for fd in passes)
        pid = os.posix_spawn(PY, [PY, "-ISB", "-c", OBSERVER, *map(str, passes)], ENV, file_actions=actions)
        try:
            writers.close()
            yield pid, *reads
        except BaseException:
            reap(pid, False)
            raise
        else:
            reap(pid, True)


@contextmanager
def observation(source, request, after, tick):
    require(type(request) is bytes and len(request) == 32 and any(request))
    with spawned(source, request) as (pid, packet_fd, receipt_fd):
        while not exited(pid):
            time.sleep(min(0.01, tick() / NS))
        tick()
        packet = exact_pipe(packet_fd, 144)
        receipt = exact_pipe(receipt_fd, 32)
        packet_ok(request, pid, packet, receipt, after, time.monotonic_ns())
        yield pid, packet, receipt


def check_parent(peer):
    require(peer.family == socket.AF_UNIX and peer.type == socket.SOCK_SEQPACKET
            and not peer.getpeername() and not peer.getsockname())
    pid, uid, gid = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    require(pid == os.getppid() > 1 and uid == gid == 0)


def runtime():
    require(sys.platform == "linux" and sys.implementation.name == "cpython" and sys.version_info[:2] == (3, 13)
            and sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode
            and sys.executable == PY and sys.orig_argv == [PY, "-ISB", absolute(__file__), "w0g-once"])
    require(os.uname().machine == "x86_64" and os.getcwd() == "/" and dict(os.environ) == ENV)
    require(not any(os.getresuid() + os.getresgid()) and not any(os.getgroups()))
    require(re.fullmatch(rb"13(?:\.[0-9]+)*\n", Path("/etc/debian_version").read_bytes()))
    require(resource.getrlimit(resource.RLIMIT_CORE)[0] == 0 and signal.getsignal(signal.SIGCHLD) == signal.SIG_DFL)
    lines = Path("/proc/self/status").read_bytes().splitlines()
    require({b"Umask:\t0077", b"Threads:\t1", b"TracerPid:\t0"}.issubset(lines))
    for fd in (0, 1, 2):
        require(os.path.samestat(os.fstat(fd), os.stat("/dev/null")))
    os.set_inheritable(3, False)
    for entry in os.listdir("/proc/self/fd"):
        if int(entry) > 3:
            try:
                os.fstat(int(entry))
            except OSError as exc:
                require(exc.errno == errno.EBADF)  # closed listdir descriptor
            else:
                raise ValueError


def host_ok(expected):
    ns = os.stat("/proc/self/ns/mnt")
    require(expected == {"node": os.uname().nodename,
                         "boot": Path("/proc/sys/kernel/random/boot_id").read_bytes().decode().strip(),
                         "namespace": [ns.st_dev, ns.st_ino],
                         "mounts": digest(Path("/proc/self/mountinfo").read_bytes())})


def off(data, name):
    row = unit(data, name)
    require(row["ActiveState"] == "inactive" and row["SubState"] == "dead" and row["MainPID"] == "0")


def operational(p, tick):
    host_ok(p["host"])
    try:
        os.lstat("/run/surebet-server/live-approved")
    except FileNotFoundError:
        require(stat.S_ISDIR(os.lstat("/run/surebet-server").st_mode))
    else:
        raise ValueError
    guard(show(GUARD, ("MainPID", "WatchdogUSec", "Result", "ExecMainCode", "ExecMainStatus",
                       *GUARD_TIMES), tick), p["guard"])
    service_ok(show(OPS, ("MainPID", "ExecMainStartTimestamp"), tick), p["service"])
    pid = p["service"]["pid"]
    # Field 22, after the last ')' of comm. Bind the live process across PID reuse.
    start = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b") ", 1)[1].split()[19]
    require(number(start) == p["service"]["start_ticks"])
    require(os.path.samestat(os.stat(f"/proc/{pid}/root" + AUDIT), os.stat(AUDIT, follow_symlinks=False)))
    units = p["off_units"]
    require(type(units) is list and 0 < len(units) <= 64 and len(set(units)) == len(units))
    require({"surebet-server-housekeeping.service", "surebet-server-bettracker-backup.service",
             "surebet-server-gateway.service", "surebet-server-scanner.service"} <= set(units))
    for name in units:
        require(name.endswith(".service"))
        off(show(name, ("MainPID",), tick), name)
    margin = p["timer_margin"]
    require(type(margin) is int and margin > 0)
    timer_ok(p["timer"], p["issued"], p["expires"] + margin, tick)


def artifacts(plan):
    service = plan["service"]
    require(plan["caller"]["path"] == __file__ and plan["identity"]["path"].endswith("/identity.py"))
    require(service["code"]["path"].endswith("/surebet/server/collection_ops.py"))
    items = {"caller": plan["caller"], "identity": plan["identity"], "service": service["code"],
             "marker": plan["marker"]}
    for name in ("w0b", "w0c"):
        job = plan[name]
        require(job["script"]["path"].endswith("/rollback.py"))
        items[name] = job["inventory"]
        items[name + "_script"] = job["script"]
    paths = [absolute(item["path"]) for item in items.values()]
    require(len(set(paths)) == len(paths))
    refs, data = {}, {}
    for name, spec in items.items():
        path = spec["path"]
        require(not path.startswith(("/var/lib/surebet-server/collection-ops/", BASE + "/w0f-identity-")))
        data[name], refs[name] = pinned(spec, service["pid"] if name == "service" else None)
    require(len({s[:2] for s in refs.values()}) == len(refs))
    return refs, data


def exchange(peer, request, left):
    check_parent(peer)
    raw = json.dumps(request, separators=(",", ":"), allow_nan=False).encode()
    peer.settimeout(min(2, left() / NS))
    require(peer.send(raw) == len(raw))
    peer.settimeout(min(2, left() / NS))
    data, control, flags, _ = peer.recvmsg(65536)
    require(not control and not flags and data)
    check_parent(peer)
    left()
    return decode(data)


class Attempt:
    def __init__(self):
        self.spent = False
        self.observed = None

    def start(self, peer):
        self.peer = peer
        self.fds = ()
        self.nonce = os.urandom(32).hex()
        start = time.monotonic_ns()
        self.plan = p = exchange(peer, {"phase": "begin", "nonce": self.nonce, "scope": "w0g.identity.once"},
                                 lambda: 2 * NS)
        require(set(p) == {"scope", "nonce", "account", "facts", "issued", "expires", "reserve_ns",
                           "timer", "timer_margin", "host", "guard", "service", "off_units", "locks",
                           "caller", "identity", "marker", "w0b", "w0c"})
        self.end = window(p, self.nonce, time.time_ns(), start)
        self.issued, self.expires = p["issued"], p["expires"]
        self.binding = digest(json.dumps(p, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())
        self.baseline = resources(None)
        operational(p, self.tick)
        self.refs, data = artifacts(p)
        self.size = audit_size(decode(data["w0b"]))
        check_marker(decode(data["w0c"]), p["marker"], data["marker"])
        self.source = data["identity"]
        self.identity = types.ModuleType("w0f_identity")
        exec(compile(self.source, "identity.py", "exec"), vars(self.identity))
        require(self.tick() > 500*NS)

    def finish(self, proof):
        request = {"nonce": self.nonce, "phase": "finish", "binding": self.binding, "proof": proof}
        authorized(request, exchange(self.peer, request, self.tick), self.plan["facts"])
        self.tick()

    def tick(self):
        self.left()
        resources(self.baseline)
        return self.left()

    def verify(self, phase):
        self.tick()
        require(len(self.fds) == (0 if phase == "released" else len(LOCKS)) and len(self.plan["locks"]) == 2)
        for path, fd, pin in zip(LOCKS, self.fds, self.plan["locks"]):
            lock_ok(path, fd, pin, True)
        require(artifacts(self.plan)[0] == self.refs)
        operational(self.plan, self.tick)
        request = {"nonce": self.nonce, "phase": phase, "binding": self.binding}
        if self.observed is not None:
            request["observed"] = self.observed
        authorized(request, exchange(self.peer, request, self.tick), self.plan["facts"])
        return self.tick()

    def left(self):
        now = time.time_ns()
        left = min(self.end - time.monotonic_ns(), self.expires * NS - now)
        require(self.issued * NS <= now and left > 0)
        return left

    def execute(self):
        require(not self.spent)
        self.spent = True
        p, identity = self.plan, self.identity
        check = Checkpoints(self.verify, p["reserve_ns"])
        with locks(p["locks"]) as self.fds:
            locked = time.monotonic_ns()
            self.verify("locked")
            old = existing()
            rc = inspect(p["identity"]["path"], self.tick)
            self.verify("inspected")
            b = history(p["w0b"], self.tick)
            self.verify("checked_b")
            c = history(p["w0c"], self.tick)
            self.end = min(self.end, c + 30*NS)
            self.verify("checked_c")
            evidence = identity.Evidence(self.fds, locked, b, c, self.end, AUDIT, self.size, rc,
                                         bytes.fromhex(self.nonce), bytes.fromhex(self.binding))
            request = identity.challenge(evidence)
            with observation(self.source, request, c, self.tick) as (pid, packet, receipt):
                self.observed = digest(packet)
                self.verify("approve")
                witness = identity.Witness(pid, time.monotonic_ns(), packet, receipt)
                result = identity.record(evidence, check, witness)
                check.complete()
                proof = seal(result, packet, old)
            self.verify("post")
            require(proof == seal(result, packet, old))
        self.fds = ()
        self.verify("released")
        return proof


def main():
    Unresolved.pending = False
    try:
        runtime()
        with socket.socket(fileno=3) as peer:
            check_parent(peer)
            run = Attempt()
            run.start(peer)
            run.finish(run.execute())
        run.left()
        return 2 if Unresolved.pending else 0
    except BaseException:
        return 2 if Unresolved.pending else 1


if __name__ == "__main__":
    sys.exit(main())
