"""Metadata only. CLI: inspect. record() requires a trusted in-process caller."""
from contextlib import ExitStack
import ctypes
from dataclasses import astuple, dataclass, field, replace
from datetime import datetime, timezone
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import stat
import struct
import sys
import time


SERVICE = "/var/lib/surebet-server"
COLLECTION = SERVICE + "/collection-ops"
AUDIT = COLLECTION + "/audit.sqlite3"
BASE = "/opt/surebet-server/backups"
PATHS = ("/var", "/var/lib", SERVICE, COLLECTION, AUDIT, "/opt", "/opt/surebet-server", BASE)
PIN = "identity.pin"
RO = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOATIME
DIR = RO | os.O_DIRECTORY
LIBC = ctypes.CDLL(None, use_errno=True)
STATX = 0x1FFF  # BASIC_STATS | BTIME | MNT_ID
CREATE_DIR = 0x40000100
PACKET = struct.Struct("!32sIIQ8Q32s")  # challenge, parent, child, time, identity, view digest


@dataclass(slots=True, repr=False)
class Evidence:
    """Caller-owned lock FDs in acquisition order; times from monotonic_ns()."""
    locks: tuple[int, ...]
    locked_ns: int
    w0b_ns: int
    w0c_ns: int
    deadline_ns: int
    original: str
    size: int
    inspect_rc: int
    nonce: bytes
    provenance: bytes
    _spent: bool = field(default=False, init=False)


@dataclass(slots=True, repr=False)
class Witness:
    """Private, independently accepted by the lock holder before record()."""
    pid: int
    approved_ns: int
    packet: bytes
    receipt: bytes
    _spent: bool = field(default=False, init=False)


@dataclass(frozen=True)
class Result:
    ok: bool
    stage: str
    leaf: str | None = field(default=None, repr=False)

    def __bool__(self):
        return self.ok


def _require(ok):
    if not ok:
        raise ValueError


def _runtime():
    _require(sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode)
    _require(sys.version_info[:2] == (3, 13) and sys.platform == "linux"
             and os.uname().machine == "x86_64" and os.getcwd() == "/")
    _require(not any(os.getresuid() + os.getresgid()))
    _require(resource.getrlimit(resource.RLIMIT_CORE)[0] == 0)
    _require(b"Umask:\t0077" in Path("/proc/self/status").read_bytes().splitlines())


def _lock(fd):
    _require(type(fd) is int and fd >= 3 and not os.get_inheritable(fd))
    _require(fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_NOFOLLOW)
    s = os.fstat(fd)
    _require(stat.S_ISREG(s.st_mode) and s.st_nlink == 1)
    lines = Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines()
    row, = [line.split() for line in lines if line.startswith("lock:")]
    _require(row[2:6] == ["FLOCK", "ADVISORY", "WRITE", str(os.getpid())]
             and row[7:] == ["0", "EOF"])
    major, minor, inode = row[6].split(":")
    _require(os.makedev(int(major, 16), int(minor, 16)) == s.st_dev and int(inode) == s.st_ino)
    return s.st_dev, s.st_ino


def _system():
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    _require(re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", boot))
    ns = os.stat("/proc/self/ns/mnt")
    return os.uname().nodename, boot, ns.st_dev, ns.st_ino


def _digest(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True, separators=(",", ":")).encode()).digest()


def _attempt(e):
    _require(type(e.locks) is tuple and len(e.locks) >= 2)
    _require(type(e.original) is str and e.original == AUDIT)
    _require(type(e.inspect_rc) is int and e.inspect_rc == 0)
    _require(all(type(b) is bytes and len(b) == 32 and any(b) for b in (e.nonce, e.provenance)))
    _require(e.nonce != e.provenance)
    _require(all(type(v) is int and v > 0 for v in
                 (e.locked_ns, e.w0b_ns, e.w0c_ns, e.deadline_ns, e.size)))
    _require(512 <= e.size <= 8 * 1024**2)
    _require(e.locked_ns < e.w0b_ns < e.w0c_ns < e.deadline_ns)
    locks = tuple(map(_lock, e.locks))
    _require(len(set(locks)) == len(locks))
    _require(e.w0c_ns <= time.monotonic_ns() < min(e.deadline_ns, e.w0c_ns + 30_000_000_000))
    return _digest("W0F/2", os.getpid(), _system(), e.nonce.hex(), e.provenance.hex(), e.locks, locks,
                   e.locked_ns, e.w0b_ns, e.w0c_ns, e.deadline_ns, e.original, e.size)


def challenge(evidence):
    """Lock holder only. Binds the request without observing any audit identity."""
    try:
        _runtime()
        _require(type(evidence) is Evidence and evidence._spent is False)
        return _attempt(evidence)
    except BaseException:
        return None


def _guard(evidence, checkpoint, witness):
    e, w = replace(evidence), replace(witness)
    _require(callable(checkpoint) and type(w.pid) is int and w.pid > 0 and w.pid != os.getpid())
    _require(type(w.packet) is bytes and len(w.packet) == PACKET.size)
    _require(type(w.receipt) is bytes and w.receipt == hashlib.sha256(w.packet).digest())
    request, parent, pid, observed, *fields, digest = PACKET.unpack(w.packet)
    _require(parent == os.getpid() and pid == w.pid)
    _require(type(w.approved_ns) is int and e.w0c_ns < observed < w.approved_ns < time.monotonic_ns())
    # Check the exited direct child without starting, signalling or reaping any process.
    status = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    _require(status is not None and status.si_pid == pid
             and status.si_code == os.CLD_EXITED and status.si_status == 0)

    def valid():
        _require(_attempt(e) == request)

    def check(phase):
        valid()
        _require(checkpoint(phase) is True)
        valid()

    check("entry")

    def bind(view):
        _require(view.paths[AUDIT].size == e.size and digest == _fingerprint(view))
        _require(tuple(fields) == _fields(view.paths))
        # Serialize only the earlier witness; the fresh observation is a veto.
        return (" ".join(map(str, fields)) + "\n").encode("ascii")

    return bind, check, valid


@dataclass(frozen=True, repr=False)
class Stamp:
    dev: int
    ino: int
    mode: int
    uid: int
    gid: int
    nlink: int
    size: int
    mtime: int
    ctime: int
    btime: int
    mnt: int
    mask: int
    attributes: int
    attributes_mask: int

    @property
    def key(self):
        return self.dev, self.ino


def _basic(s):
    return (s.st_dev, s.st_ino, s.st_mode, s.st_uid, s.st_gid, s.st_nlink,
            s.st_size, s.st_mtime_ns, s.st_ctime_ns)


def _stamp(fd):
    # Linux amd64 struct statx, AT_EMPTY_PATH: query the open object itself.
    raw = ctypes.create_string_buffer(256)
    _require(LIBC.statx(fd, b"", 0x1000, STATX, raw) == 0)
    mask, _, attrs, links, uid, gid, mode = struct.unpack_from("=IIQIIIH", raw)
    ino, size, _, supported = struct.unpack_from("=QQQQ", raw, 32)
    major, minor, mnt = struct.unpack_from("=IIQ", raw, 136)

    def ns(offset):
        seconds, fraction = struct.unpack_from("=qI", raw, offset)
        _require(fraction < 1_000_000_000)
        return seconds * 1_000_000_000 + fraction

    basic = (os.makedev(major, minor), ino, mode, uid, gid, links, size, ns(112), ns(96))
    _require(basic == _basic(os.fstat(fd)))
    return Stamp(*basic, ns(80), mnt, mask, attrs, supported)


def _metadata(fd):
    s = _stamp(fd)
    _require(s.mask & STATX == STATX and s.btime > 0 and s.mnt > 0)
    for kind in ("access", "default") if stat.S_ISDIR(s.mode) else ("access",):
        try:
            os.getxattr(fd, "system.posix_acl_" + kind)
        except OSError as exc:
            _require(exc.errno == errno.ENODATA)
        else:
            raise ValueError
    _require(_stamp(fd) == s)
    return s


def _keep(stack, fd):
    stack.callback(os.close, fd)
    return fd


def _open(stack, parent, name):
    before = os.stat(name, dir_fd=parent, follow_symlinks=False)
    directory = stat.S_ISDIR(before.st_mode)
    _require(directory or (stat.S_ISREG(before.st_mode) and before.st_nlink == 1))
    fd = _keep(stack, os.open(name, DIR if directory else RO, dir_fd=parent))
    _require(_basic(before) == _basic(os.fstat(fd)))
    return fd


def _root():
    return os.open("/", DIR)


def _tree(stack):
    fds = {"/": _keep(stack, _root())}
    for path in PATHS:
        parent, name = os.path.split(path)
        fds[path] = _open(stack, fds[parent], name)
    return fds


def _magic(fd):
    data = ctypes.create_string_buffer(256)
    _require(LIBC.fstatfs(fd, data) == 0)
    return struct.unpack_from("=Q", data)[0]


def _zfs_version():
    return Path("/sys/module/zfs/version").read_bytes()


def _mountinfo():
    return Path("/proc/self/mountinfo").read_bytes()


def _mounts(table, paths):
    # Decline ambiguous aliases, bind subtrees and overmounts of protected paths.
    rows = {}
    seen = set()
    devices = {s.dev for s in paths.values()}
    protected = {path.encode(): s.mnt for path, s in paths.items()}
    for line in table.splitlines():
        left, right = line.split(b" - ", 1)
        mid, _, numbers, root, point, *_ = left.split()
        dev = os.makedev(*map(int, numbers.split(b":")))
        if point in protected:
            _require(int(mid) == protected[point])
        for directory in (COLLECTION, BASE):
            _require(not point.startswith(directory.encode() + b"/"))
        if dev in devices:
            _require(dev not in seen and root == b"/" and int(mid) not in rows)
            seen.add(dev)
            rows[int(mid)] = dev, point, right.split()[0]
    for path, s in paths.items():
        dev, point, fs = rows[s.mnt]
        _require(dev == s.dev and (path.encode() + b"/").startswith(point.rstrip(b"/") + b"/"))
        if path == BASE:
            _require(fs == b"zfs" and point != BASE.encode() and not s.attributes & 0x2000)
        if path == SERVICE:
            _require(fs in {b"ext4", b"xfs", b"btrfs", b"zfs", b"tmpfs"})
    _require(paths[SERVICE].mnt == paths[COLLECTION].mnt == paths[AUDIT].mnt)


def _private(s, mode):
    _require(s.uid == s.gid == 0 and stat.S_IMODE(s.mode) == mode)


@dataclass(frozen=True, repr=False)
class View:
    paths: dict
    parent: Stamp
    children: dict
    mounts: bytes


def _view(held):
    table = _mountinfo()
    with ExitStack() as stack:
        current = _tree(stack)
        paths = {path: _metadata(fd) for path, fd in current.items()}
        for path, s in paths.items():
            _require(s == _stamp(held[path]))
            if path == AUDIT:
                _private(s, 0o600)
                _require(stat.S_ISREG(s.mode) and s.nlink == 1 and 512 <= s.size <= 8 * 1024**2)
                continue
            _require(stat.S_ISDIR(s.mode))
            if path == SERVICE:
                _require(s.uid != 0 and stat.S_IMODE(s.mode) == 0o750)
            elif path == COLLECTION:
                _private(s, 0o700)
            else:
                _require(s.uid == s.gid == 0 and not s.mode & 0o022)
        _require(os.listdir(current[COLLECTION]) == [os.path.basename(AUDIT)])
        _mounts(table, paths)
        _require(_magic(held[BASE]) == 0x2FC12FC1)
        _require(re.fullmatch(rb"2\.3\.2(?:-[^\s]+)?\n", _zfs_version()))
        seen = {s.key for s in paths.values()}
        _require(len(seen) == len(paths))
        parent = paths.pop(BASE)
        children = {}
        for name in os.listdir(current[BASE]):
            with ExitStack() as child:
                s = _metadata(_open(child, held[BASE], name))
                _require(s.key not in seen and s.mnt == parent.mnt and name not in children)
                _require(s.uid == s.gid == 0 and not s.mode & 0o022)
                seen.add(s.key)
                children[name] = s
        _require(parent.size == len(children) + 2)
        _require(parent.nlink == 2 + sum(stat.S_ISDIR(s.mode) for s in children.values()))
        _require(parent == _stamp(held[BASE]) and table == _mountinfo())
        return View(paths, parent, children, table)


def _watch(stack, parent):
    fd = LIBC.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
    _require(fd >= 0)
    _keep(stack, fd)
    # Follow the kernel's reference to our held FD, never resolve BASE again here.
    wd = LIBC.inotify_add_watch(fd, f"/proc/self/fd/{parent}".encode(), 0x01000FCE)
    _require(wd >= 0)
    return fd, wd


def _event(raw, wd, name):
    _require(len(raw) >= 16)
    length = (len(name) // 16 + 1) * 16
    _require(struct.unpack_from("=iIII", raw) == (wd, CREATE_DIR, 0, length))
    _require(raw[16:] == name.ljust(length, b"\0"))


def _drain(watch, name=None):
    fd, wd = watch
    if name is not None:
        _event(os.read(fd, 65536), wd, name.encode("ascii"))
    try:
        os.read(fd, 65536)
    except BlockingIOError as exc:
        _require(exc.errno == errno.EAGAIN)
    else:
        raise ValueError


def _leaf():
    return datetime.now(timezone.utc).strftime("w0f-identity-%Y%m%dT%H%M%S%fZ")


def _mkdir_delta(before, after, name):
    old, new = before.parent, after.parent
    _require(new.mtime == new.ctime and new.ctime >= max(old.mtime, old.ctime))
    expected = replace(old, size=old.size + 1, nlink=old.nlink + 1,
                       mtime=new.mtime, ctime=new.ctime)
    child = after.children[name]
    _private(child, 0o700)
    _require(stat.S_ISDIR(child.mode) and child.nlink == child.size == 2)
    # ZFS does not sample the new object's btime and the parent's mtime together.
    _require(after == replace(before, parent=expected, children={**before.children, name: child}))


def _fields(paths):
    service = paths[SERVICE]
    return (*service.key, service.uid, service.gid, *paths[COLLECTION].key, *paths[AUDIT].key)


def _fingerprint(view):
    return _digest("W0F/view/2", _system(), hashlib.sha256(view.mounts).hexdigest(),
                   {path: astuple(s) for path, s in view.paths.items()}, BASE, astuple(view.parent),
                   {name: astuple(s) for name, s in view.children.items()})


def _channel(fd):
    _require(type(fd) is int and fd >= 3)
    _require(fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_WRONLY)
    _require(re.fullmatch(r"pipe:\[[0-9]+\]", os.readlink(f"/proc/self/fd/{fd}")))
    s = os.fstat(fd)
    _require(stat.S_ISFIFO(s.st_mode))
    _require(all(not os.path.samestat(s, os.fstat(i)) for i in (0, 1, 2)))
    return s.st_dev, s.st_ino


def observe(request, packet_fd, receipt_fd):
    """Dedicated child. No CLI, files or lock descriptors for the handoff."""
    try:
        _runtime()
        _require(type(request) is bytes and len(request) == 32 and any(request))
        _require(_channel(packet_fd) != _channel(receipt_fd))
        with ExitStack() as stack:
            held = _tree(stack)
            watch = _watch(stack, held[BASE])
            before = _view(held)
            digest = _fingerprint(before)
            _require(_view(held) == before and _fingerprint(before) == digest)
            _drain(watch)
        packet = PACKET.pack(request, os.getppid(), os.getpid(), time.monotonic_ns(),
                             *_fields(before.paths), digest)
        _require(os.write(packet_fd, packet) == len(packet))
        _require(os.write(receipt_fd, hashlib.sha256(packet).digest()) == 32)
        return Result(True, "observe")
    except BaseException:
        return Result(False, "observe")


def _write(directory, child, data, stable):
    digest = hashlib.sha256(data).digest()
    flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(PIN, flags, 0o600, dir_fd=directory)
    try:
        initial = _metadata(fd)
        _private(initial, 0o600)
        _require(stat.S_ISREG(initial.mode) and initial.size == 0 and initial.nlink == 1)
        populated = _metadata(directory)
        _require(initial.mnt == child.mnt and os.listdir(directory) == [PIN])
        _require(populated.mtime == populated.ctime and populated.ctime >= child.ctime)
        _require(populated == replace(child, mtime=populated.mtime, ctime=populated.ctime, size=3))
        stable()
        _require(os.write(fd, data) == len(data))
        os.fsync(fd)
        stable()
        written = _stamp(fd)
        _require(written == replace(initial, size=len(data), mtime=written.mtime, ctime=written.ctime))
    finally:
        os.close(fd)
    with ExitStack() as stack:
        fd = _open(stack, directory, PIN)
        s = _metadata(fd)
        _private(s, 0o600)
        _require(s == written and s.nlink == 1 and s.mnt == _stamp(directory).mnt)
        _require(hashlib.sha256(os.pread(fd, len(data) + 1, 0)).digest() == digest)
        _require(s == _stamp(fd))
        stable()
        return s, populated


def _run(write, evidence=None, checkpoint=None, witness=None):
    stage = "evidence"
    try:
        if write:
            _require(type(evidence) is Evidence and evidence._spent is False)
            evidence._spent = True
            _require(type(witness) is Witness and witness._spent is False)
            witness._spent = True
        stage = "runtime"
        _runtime()
        if write:
            stage = "evidence"
            bind, check, valid = _guard(evidence, checkpoint, witness)
        stage = "baseline"
        with ExitStack() as stack:
            held = _tree(stack)
            parent = held[BASE]
            watch = _watch(stack, parent)
            before = _view(held)
            if not write:
                _require(_view(held) == before)
                _drain(watch)
                return Result(True, "inspect")
            stage = "binding"
            data = bind(before)
            name = _leaf()
            _require(re.fullmatch(r"w0f-identity-[0-9]{8}T[0-9]{12}Z", name))
            _require(name not in before.children)
            stage = "mkdir"
            check("mkdir")
            _require(_view(held) == before)
            _drain(watch)
            valid()
            os.mkdir(name, 0o700, dir_fd=parent)
            stage = "delta"
            directory = _open(stack, parent, name)
            after = _view(held)
            _mkdir_delta(before, after, name)
            child = after.children[name]
            _require(_metadata(directory) == child and not os.listdir(directory))
            _drain(watch, name)
            stage = "write"
            check("write")
            _require(_view(held) == after and not os.listdir(directory))

            def stable():
                _require(_metadata(parent) == after.parent)
                _drain(watch)
                valid()

            stable()
            pin, populated = _write(directory, child, data, stable)
            stage = "sync"
            os.fsync(directory)
            stable()
            os.fsync(parent)
            stable()
            stage = "final"
            check("final")
            _require(_metadata(directory) == populated and os.listdir(directory) == [PIN])
            with ExitStack() as reopened:
                _require(_metadata(_open(reopened, directory, PIN)) == pin)
            _require(_view(held) == replace(after, children={**after.children, name: populated}))
            _drain(watch)
            stage = "close"
        valid()
        return Result(True, "record", name)
    except BaseException:
        return Result(False, stage)


def inspect():
    return _run(False)


def record(evidence, checkpoint, witness):
    return _run(True, evidence, checkpoint, witness)


if __name__ == "__main__":
    result = inspect() if sys.argv[1:] == ["inspect"] else Result(False, "cli")
    print("ok" if result.ok else "failed", result.stage)
    sys.exit(0 if result.ok else 1)
