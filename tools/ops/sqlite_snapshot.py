"""One approved Linux SQLite recovery copy. Run /usr/bin/python3 -ISB; see README."""
import sys

if __name__ == "__main__" and not (sys.flags.isolated and sys.flags.no_site
                                   and sys.flags.dont_write_bytecode and not sys.flags.optimize):
    print('{"status":"failed","reason":"refused"}')
    sys.exit(1)

import argparse
from contextlib import contextmanager
import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import signal
import stat
import subprocess
import time


PYTHON = ["/usr/bin/python3", "-ISB"]
ENV = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
MIB = 1024**2
GIB = 1024**3
LIMIT = GIB
STAGE_LIMIT = LIMIT + 32 * MIB
STAGE = Path("/var/tmp")
DIRECTORY = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
NEW = os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY
FLAGS = os.ST_RDONLY | os.ST_NOSUID | os.ST_NODEV | os.ST_NOEXEC
BIND_FLAGS = ("ro", "nosuid", "nodev", "noexec", "nosymfollow")
SEALS = fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL
CONFIG_LIMIT = 64 * 1024
BASE = {"uid", "gid", "source", "deadline"}
CONFIG_KEYS = {
    "snapshot": BASE | {"mode", "timeout", "output", "metadata"},
    "isolate-capture": BASE | {"parent", "src", "ids", "mode", "timeout"},
    "isolate-verify": BASE | {"parent", "src"},
    "capture": BASE | {"bound", "ids", "mode", "timeout"},
    "verify": BASE,
}


def require(condition):
    if not condition:
        raise ValueError


class CapacityError(Exception):
    pass


class SourceAccessError(Exception):
    pass


def image_size(pages, page_size):
    require(type(pages) is int and type(page_size) is int)
    require(512 <= page_size <= 65536 and page_size & (page_size - 1) == 0)
    require(0 < pages * page_size <= LIMIT)
    return pages * page_size


def reserve(ram, disk, preflight=False):
    # Leave another GiB above the operator's 8 GiB stop during the run.
    if min(ram, disk) < (12 if preflight else 9) * GIB:
        raise CapacityError


def guard(d, deadline, preflight=False):
    if time.monotonic() >= deadline:
        raise TimeoutError
    try:
        with open("/proc/meminfo", "rb") as info:
            available, unit = next(line.split()[1:] for line in info if line.startswith(b"MemAvailable:"))
        require(unit == b"kB")
        fs = os.fstatvfs(d)
        reserve(int(available) * 1024, fs.f_bavail * fs.f_frsize, preflight)
    except (OSError, StopIteration, ValueError) as error:
        raise CapacityError from error


def cap(which, ceiling):
    # Never increase an inherited limit.
    value = min([ceiling] + [n for n in resource.getrlimit(which) if n != resource.RLIM_INFINITY])
    resource.setrlimit(which, (value, value))


def limit_worker(size):
    import sqlite3
    from contextlib import closing

    require(0 <= size <= LIMIT)
    cap(resource.RLIMIT_FSIZE, LIMIT)
    # During deserialize the read-only mapping and SQLite's allocation coexist.
    cap(resource.RLIMIT_AS, 2 * size + 256 * MIB)
    heap = size + 128 * MIB
    with closing(sqlite3.connect(":memory:")) as db:
        require(db.execute(f"PRAGMA hard_heap_limit={heap}").fetchone() == (heap,))


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError


def arguments():
    parser = Parser(add_help=False, allow_abbrev=False)
    for key, dest in (("db", "source"), ("out", "output"), ("deadline", "timeout"),
                      ("mode", "mode"), ("uid", "uid"), ("gid", "gid"), ("metadata", "metadata")):
        parser.add_argument("--" + key, dest=dest, required=True, action="append")
    values = vars(parser.parse_args())
    require(all(len(v) == 1 for v in values.values()))
    a = {key: v[0] for key, v in values.items()}
    for key in ("uid", "gid", "timeout"):
        require(re.fullmatch(r"[1-9][0-9]{0,9}", a[key]))
        a[key] = int(a[key])
    return a


def validate_config(stage, a):
    require(type(a) is dict and set(a) == CONFIG_KEYS[stage])
    require(all(type(a[k]) is int and 0 < a[k] < 2**32 - 1 for k in ("uid", "gid")))
    if "timeout" in a:
        require(type(a["timeout"]) is int and 1 <= a["timeout"] <= 900 and a["mode"] in ("WAL", "DELETE"))
    now = time.monotonic()
    require(type(a["deadline"]) is float and 0 < a["deadline"] <= now + a.get("timeout", 900))
    if a["deadline"] <= now:
        raise TimeoutError
    for key in {"source", "output", "metadata"} & a.keys():
        require(type(a[key]) is str and "\0" not in a[key])
        p = Path(a[key])
        require(p.is_absolute() and p.anchor == "/" and str(p) == a[key])
        require(".." not in p.parts and len(p.parts) >= 3 and p.name.isprintable())
        require(not p.parent.is_relative_to(STAGE) and not STAGE.is_relative_to(p.parent))
    src = Path(a["source"]).parent
    require(src.parts[1] not in {"usr", "etc", "dev", "proc", "sys", "bin", "sbin", "lib", "lib64"})
    if stage == "snapshot":
        dst, meta = Path(a["output"]).parent, Path(a["metadata"])
        require(meta.parent == dst and meta.suffix == ".json" and a["metadata"] != a["output"])
        require(not any(a["output"] == a["metadata"] + s for s in ("-wal", "-shm", "-journal")))
        require(not (src.is_relative_to(dst) or dst.is_relative_to(src)))
    if "parent" in a:
        require(type(a["parent"]) is str and re.fullmatch(r"mnt:\[[1-9][0-9]{0,19}\]", a["parent"]))

    def check_id(value, n):
        require(type(value) is list and len(value) == n)
        require(all(type(part) is int and 0 <= part < 2**64 for part in value) and all(value[1:]))

    for key in {"src", "bound"} & a.keys():
        check_id(a[key], 3)
    if "ids" in a:
        require(type(a["ids"]) is list and len(a["ids"]) == (3 if a["mode"] == "WAL" else 1))
        for item in a["ids"]:
            check_id(item, 2)
            require(item[0] == a["src" if "src" in a else "bound"][0])
        require(len({item[1] for item in a["ids"]}) == len(a["ids"]))


def encode_config(stage, a):
    validate_config(stage, a)
    data = json.dumps([stage, a], allow_nan=False, sort_keys=True, separators=(",", ":")).encode("ascii")
    require(0 < len(data) <= CONFIG_LIMIT)
    return data


@contextmanager
def config_fd(stage, a):
    """Only the sealed, read-only open description crosses an exec boundary."""
    data = encode_config(stage, a)
    rw = os.memfd_create("config", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    try:
        os.fchmod(rw, 0o400)
        require(os.write(rw, data) == len(data))
        fcntl.fcntl(rw, fcntl.F_ADD_SEALS, SEALS)
        fd = os.open(f"/proc/self/fd/{rw}", os.O_RDONLY | os.O_CLOEXEC)
    finally:
        os.close(rw)
    try:
        yield fd
    finally:
        os.close(fd)


def read_config(stage, fd):
    require(type(fd) is int and fd >= 3)
    try:
        try:
            st = os.fstat(fd)
            require(stat.S_ISREG(st.st_mode) and st.st_nlink == st.st_uid == st.st_gid == 0)
            require(stat.S_IMODE(st.st_mode) == 0o400 and 0 < st.st_size <= CONFIG_LIMIT)
            require(fcntl.fcntl(fd, fcntl.F_GETFL) & (os.O_ACCMODE | os.O_PATH) == os.O_RDONLY)
            require(fcntl.fcntl(fd, fcntl.F_GET_SEALS) == SEALS)
            data = os.pread(fd, st.st_size + 1, 0)
            require(len(data) == st.st_size)
        finally:
            os.close(fd)
        packet = json.loads(data.decode("ascii"))
        require(type(packet) is list and len(packet) == 2 and packet[0] == stage)
        # Reject duplicates, trailing bytes, non-finite numbers and noncanonical encodings.
        require(encode_config(stage, packet[1]) == data)
        return packet[1]
    except TimeoutError:
        raise
    except (OSError, KeyError, TypeError, ValueError, RecursionError, OverflowError):
        raise ValueError from None


def stage_config(stage, a):
    return config_fd(stage, {key: a[key] for key in CONFIG_KEYS[stage]})


def walk(path, uid=0):
    """Pin each component, refusing symlinks and untrusted writable parents."""
    fd = os.open("/", DIRECTORY)
    try:
        for component in path.parts[1:]:
            nxt = os.open(component, os.O_PATH | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = nxt
            st = os.fstat(fd)
            require(st.st_uid in (0, uid))
            require(not st.st_mode & 0o022 or (st.st_uid == 0 and st.st_mode & stat.S_ISVTX))
        return os.open(".", DIRECTORY, dir_fd=fd)
    finally:
        os.close(fd)


def identity(fd):
    st = os.fstat(fd)
    info = Path(f"/proc/self/fdinfo/{fd}").read_text()
    mount = int(re.search(r"^mnt_id:\s+([0-9]+)$", info, re.M)[1])
    return [st.st_dev, st.st_ino, mount]


def directory(path, uid=0):
    fd = walk(path, uid)
    try:
        return identity(fd)
    finally:
        os.close(fd)


def companions(a, fd):
    ids = []
    for suffix in ("", "-wal", "-shm", "-journal"):
        try:
            st = os.stat(Path(a["source"]).name + suffix, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            require(suffix == "-journal" or (suffix and a["mode"] == "DELETE"))
            continue
        require(not suffix or (suffix != "-journal" and a["mode"] == "WAL"))
        require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and not st.st_mode & 0o022)
        require((st.st_uid, st.st_gid) == (a["uid"], a["gid"]))
        if not suffix:
            require(100 <= st.st_size <= LIMIT)
        elif suffix == "-shm":
            require(st.st_size >= 32768)
        else:
            require(st.st_size == 0 or st.st_size > 32)
        ids.append([st.st_dev, st.st_ino])
    return ids


def mount_table(private=False):
    table = []
    for line in Path("/proc/self/mountinfo").read_bytes().splitlines():
        fields = line.split(b" - ", 1)[0].split()
        if private:
            require(not any(t.startswith((b"shared:", b"master:", b"propagate_from:", b"unbindable"))
                            for t in fields[6:]))
        path = re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m[1], 8)]), fields[4])
        table.append((int(fields[0]), Path(os.fsdecode(path)), set(fields[5].split(b","))))
    require(table)
    return table


def source_mount(src, private=False):
    table = mount_table(private)
    require(not any(src in p.parents for _, p, _ in table))
    return [(number, flags) for number, p, flags in table if p == src]


def mount(*args):
    subprocess.run(["/usr/bin/mount", "-nic", *args], check=True, env=ENV)


def bind_readonly(a):
    """Mounted only by the freshly unshared root process. Never probe with a write."""
    require(os.readlink("/proc/self/ns/mnt") != a["parent"])
    src = Path(a["source"]).parent
    require(not source_mount(src, private=True))
    fd = walk(src, a["uid"])
    original = identity(fd)
    require(original[:2] == a["src"][:2] and companions(a, fd) == a["ids"])
    # fchdir pins the mount target even if a pathname is concurrently renamed.
    os.fchdir(fd)
    mount("--bind", ".", ".")
    os.close(fd)
    fd = walk(src, a["uid"])
    bound = identity(fd)
    records = source_mount(src, private=True)
    require(bound[:2] == original[:2] and bound[2] != original[2])
    require(len(records) == 1 and records[0][0] == bound[2])
    os.fchdir(fd)
    mount("-o", "remount,bind," + ",".join(BIND_FLAGS), ".", ".")
    os.chdir("/")
    records = source_mount(src, private=True)
    require(len(records) == 1 and records[0][0] == bound[2])
    require(all(flag.encode() in records[0][1] for flag in BIND_FLAGS))
    require(os.fstatvfs(fd).f_flag & FLAGS == FLAGS and directory(src, a["uid"]) == bound)
    os.close(fd)
    # Report the actual VFS options and the two IDs in this namespace before setpriv.
    print(json.dumps({"pre_bind_mount_id": original[2], "bind_mount_id": records[0][0],
                      "mount_flags": sorted(flag.decode("ascii") for flag in records[0][1])}), flush=True)
    return bound


def mask_source(a):
    """The verifier needs only its sealed fd. Hide the source tree before dropping root."""
    src = Path(a["source"]).parent
    require(os.readlink("/proc/self/ns/mnt") != a["parent"] and not source_mount(src, private=True))
    d = walk(src, a["uid"])
    original = identity(d)
    require(original[:2] == a["src"][:2])
    os.fchdir(d)
    mount("-t", "tmpfs", "-o", "size=4096,mode=0000,uid=0,gid=0," + ",".join(BIND_FLAGS), "tmpfs", ".")
    os.chdir("/")
    os.close(d)
    records = source_mount(src, private=True)
    require(len(records) == 1 and records[0][0] != original[2])
    require(all(flag.encode() in records[0][1] for flag in BIND_FLAGS))
    st = src.lstat()
    require(st.st_uid == st.st_gid == 0 and stat.S_IMODE(st.st_mode) == 0 and st.st_dev != original[0])


def drop(a, program, role, fd):
    with stage_config(role, a) as config:
        # setpriv's --reuid/--regid expose their operands. Switch all IDs here
        # after dropping the bounding set while CAP_SETPCAP is still effective.
        close_extra({config, fd})
        os.set_inheritable(config, True)
        os.set_inheritable(fd, True)
        prctl = ctypes.CDLL(None).prctl
        require(prctl(38, 1, 0, 0, 0) == 0)  # PR_SET_NO_NEW_PRIVS
        last = int(Path("/proc/sys/kernel/cap_last_cap").read_text())
        require(0 <= last < 64)
        for cap_number in range(last + 1):
            require(prctl(24, cap_number, 0, 0, 0) == 0)  # PR_CAPBSET_DROP
        os.setgroups([])
        os.setresgid(a["gid"], a["gid"], a["gid"])
        os.setresuid(a["uid"], a["uid"], a["uid"])
        cmd = ["/usr/bin/setpriv", "--no-new-privs", "--inh-caps=-all", "--ambient-caps=-all",
               "--", *PYTHON, "-c", program + "\nworker()", role, str(fd), str(config)]
        os.execve(cmd[0], cmd, ENV)


def isolate():
    config, image, program, role = sys.argv[1:]
    fd = int(image)
    require(role in ("capture", "verify") and fd >= 3 and fd != int(config))
    a = read_config("isolate-" + role, int(config))
    close_extra({fd})
    if role == "verify":
        mask_source(a)
        drop(a, program, role, fd)
    a["bound"] = bind_readonly(a)
    # Stage only inside this namespace. Do not mask the DB, executables or a submount.
    staging = STAGE
    require(not source_mount(staging, private=True))
    d = walk(staging)
    os.fchdir(d)
    # Keep uid/gid out of mount(8) arguments. Linux MS_{NOSUID,NODEV,NOEXEC,NOSYMFOLLOW}.
    flags = 2 | 4 | 8 | 256
    options = f"size={STAGE_LIMIT},mode=0700,uid={a['uid']},gid={a['gid']}".encode("ascii")
    require(ctypes.CDLL(None).mount(b"tmpfs", b".", b"tmpfs", ctypes.c_ulong(flags), options) == 0)
    os.chdir("/")
    os.close(d)
    st = staging.lstat()
    require((st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)) == (a["uid"], a["gid"], 0o700))
    records = source_mount(staging, private=True)
    require(staging.is_mount() and len(records) == 1)
    require({b"rw", b"nosuid", b"nodev", b"noexec", b"nosymfollow"} <= records[0][1])
    drop(a, program, role, fd)


def check_source(a):
    fd = walk(Path(a["source"]).parent, a["uid"])
    try:
        require(identity(fd) == a["bound"] and os.fstatvfs(fd).f_flag & FLAGS == FLAGS)
        require(companions(a, fd) == a["ids"])
        # Real opens exercise traversal, ACLs and read access under the dropped identity.
        # Only run outside the lifetime of the SQLite connection (POSIX locks).
        for suffix, expected in zip(("", "-wal", "-shm"), a["ids"]):
            name = Path(a["source"]).name + suffix
            f = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            with os.fdopen(f, "rb") as file:
                require(identity(file.fileno()) == [*expected, a["bound"][2]])
                if not suffix:
                    header = file.read(100)
                    require(header[:16] == b"SQLite format 3\0" and header[18:20] ==
                            (b"\x02\x02" if a["mode"] == "WAL" else b"\x01\x01"))
    finally:
        os.close(fd)


def check_read_handles(a):
    """Inspect SQLite's own descriptors. Do not reopen/close DB files under POSIX locks."""
    seen = set()
    for entry in os.listdir("/proc/self/fd"):
        fd = int(entry)
        try:
            st = os.fstat(fd)
        except OSError:
            continue  # transient listdir descriptor
        if [st.st_dev, st.st_ino] in a["ids"]:
            require(identity(fd)[2] == a["bound"][2])
            require(fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY)
            seen.add((st.st_dev, st.st_ino))
    require(len(seen) == len(a["ids"]))


def capture(a, fd):
    import sqlite3
    from contextlib import closing

    def tick(status, left, total):
        require(time.monotonic() < a["deadline"] and total >= 0)

    check_source(a)
    path = STAGE / "copy"
    with closing(sqlite3.connect(path, isolation_level=None)) as target:
        with closing(sqlite3.connect(Path(a["source"]).as_uri() + "?mode=ro", uri=True,
                                     isolation_level=None, timeout=min(3, a["timeout"]))) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA query_only=ON")
            require(db.execute("PRAGMA query_only").fetchone() == (1,))
            db.execute("BEGIN")
            try:
                db.execute("SELECT COUNT(*) FROM sqlite_schema").fetchone()
                require(db.execute("PRAGMA journal_mode").fetchone() == (a["mode"].lower(),))
                check_read_handles(a)
                pages = db.execute("PRAGMA page_count").fetchone()[0]
                size = db.execute("PRAGMA page_size").fetchone()[0]
                expected = image_size(pages, size)
                db.backup(target, pages=512, progress=tick, sleep=0.1)
            finally:
                db.rollback()
        check_source(a)
        require(target.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",))
        require(target.execute("PRAGMA page_size").fetchone() == (size,))
        require(target.execute("PRAGMA page_count").fetchone() == (pages,))
    require(list(path.parent.iterdir()) == [path])
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as copy:
        st = os.fstat(copy.fileno())
        require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_size == expected)
        while chunk := copy.read(1024**2):
            require(os.write(fd, chunk) == len(chunk))
    require(os.fstat(fd).st_size == expected)


def verify(fd):
    import mmap
    import sqlite3
    from contextlib import closing

    require(fcntl.fcntl(fd, fcntl.F_GET_SEALS) == SEALS)
    size = os.fstat(fd).st_size
    require(100 <= size <= LIMIT)
    with closing(sqlite3.connect(":memory:")) as db:
        with mmap.mmap(fd, size, access=mmap.ACCESS_READ) as data:
            require(data[18:20] == b"\x01\x01")
            digest = hashlib.sha256(data).hexdigest()
            db.deserialize(data)
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA query_only=ON")
        pages = db.execute("PRAGMA page_count").fetchone()[0]
        page_size = db.execute("PRAGMA page_size").fetchone()[0]
        require(image_size(pages, page_size) == size)
        integrity = db.execute("PRAGMA integrity_check").fetchall()
        require(integrity == [("ok",)])
        violations = db.execute("PRAGMA foreign_key_check").fetchmany(1)
        require(not violations)
    print(json.dumps({"page_count": pages, "page_size": page_size, "sha256": digest,
                      "integrity_check": integrity[0][0], "foreign_key_errors": len(violations)}))


def worker():
    role, fd, config = sys.argv[1:]
    require(ctypes.CDLL(None).prctl(4, 0, 0, 0, 0) == 0)  # PR_SET_DUMPABLE
    fd = int(fd)
    require(role in ("capture", "verify") and fd >= 3 and fd != int(config))
    a = read_config(role, int(config))
    close_extra({fd})
    os.set_inheritable(fd, False)
    require(os.getresuid() == (a["uid"],) * 3 and os.getresgid() == (a["gid"],) * 3)
    require(not os.getgroups() and os.environ == ENV)
    fields = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines() if ":" in line)
    require(int(fields["NoNewPrivs"]) == 1 and all(int(fields["Cap" + k], 16) == 0
            for k in ("Inh", "Prm", "Eff", "Bnd", "Amb")))
    if role == "capture":
        limit_worker(0)
        try:
            capture(a, fd)
        except PermissionError:
            sys.exit(os.EX_NOPERM)
    else:
        require(role == "verify" and not os.access(Path(a["source"]).parent, os.X_OK))
        limit_worker(os.fstat(fd).st_size)
        verify(fd)


def run_worker(a, fd, program, capture_db, d):
    guard(d, a["deadline"])
    remaining = a["deadline"] - time.monotonic()
    if remaining < 0.001:
        raise TimeoutError
    role = "capture" if capture_db else "verify"
    cmd = ["/usr/bin/timeout", "-k", "1s", f"{remaining:.6f}s",
           "/usr/bin/unshare", "--net", "--pid", "--fork", "--kill-child=KILL",
           "--mount", "--propagation", "private", "--mount-proc",
           "--", *PYTHON, "-c", program + "\nisolate()"]
    with stage_config("isolate-" + role, a) as config, subprocess.Popen(
        [*cmd, str(config), str(fd), program, role], pass_fds=(config, fd), env=ENV, cwd="/",
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True
    ) as p:
        try:
            while True:
                try:
                    rc = p.wait(timeout=0.1)
                    break
                except subprocess.TimeoutExpired:
                    guard(d, a["deadline"])
        except BaseException:
            if p.poll() is None:
                os.killpg(p.pid, signal.SIGKILL)
            raise
        guard(d, a["deadline"])
        if rc in (124, 137, -9):
            raise TimeoutError
        if capture_db and rc == os.EX_NOPERM:
            raise SourceAccessError
        require(rc == 0)
        report = p.stdout.read(1025)
        require(len(report) <= 1024)
        return json.loads(report)


def parent_unchanged(a):
    require(os.readlink("/proc/self/ns/mnt") == a["parent"])
    src = Path(a["source"]).parent
    require(directory(src, a["uid"]) == a["src"] and not source_mount(src))
    require(directory(Path(a["output"]).parent) == a["dest"])


def vacant(d, name):
    for suffix in ("", "-wal", "-shm", "-journal"):
        try:
            os.stat(name + suffix, dir_fd=d, follow_symlinks=False)
        except FileNotFoundError:
            continue
        raise FileExistsError


def publish(d, name, fd, token, deadline, verified_digest):
    guard(d, deadline)
    tmp = ".partial-" + token
    os.lseek(fd, 0, os.SEEK_SET)
    with os.fdopen(os.open(tmp, NEW, 0o600, dir_fd=d), "wb") as file:
        while block := os.read(fd, MIB):
            guard(d, deadline)
            file.write(block)
        file.flush()
        st = os.fstat(file.fileno())
        require(st.st_uid == st.st_gid == 0 and st.st_nlink == 1 and stat.S_IMODE(st.st_mode) == 0o600)
        require(st.st_size == os.fstat(fd).st_size)
        os.fsync(file.fileno())
    digest = hashlib.sha256()
    with os.fdopen(os.open(tmp, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=d), "rb") as file:
        require(os.path.samestat(st, os.fstat(file.fileno())))
        while block := file.read(MIB):
            guard(d, deadline)
            digest.update(block)
    require(digest.hexdigest() == verified_digest)
    guard(d, deadline)
    vacant(d, name)
    os.link(tmp, name, src_dir_fd=d, dst_dir_fd=d, follow_symlinks=False)
    os.unlink(tmp, dir_fd=d)
    os.fsync(d)
    final = os.stat(name, dir_fd=d, follow_symlinks=False)
    require(os.path.samestat(final, st) and final.st_nlink == 1 and final.st_size == st.st_size)
    guard(d, deadline)
    return digest.hexdigest(), final


def describe(st):
    return {"uid": st.st_uid, "gid": st.st_gid, "inode": st.st_ino, "device": st.st_dev,
            "mode": st.st_mode, "permissions": stat.S_IMODE(st.st_mode),
            "bytes": st.st_size, "mtime_ns": st.st_mtime_ns}


def record(d, fd, name, fields):
    """Write only to the exclusively reserved inode. A torn record is never acceptance."""
    st = os.fstat(fd)
    require(st.st_uid == st.st_gid == 0 and st.st_nlink == 1 and stat.S_IMODE(st.st_mode) == 0o600)
    require(os.path.samestat(st, os.stat(name, dir_fd=d, follow_symlinks=False)))
    data = (json.dumps(fields, sort_keys=True) + "\n").encode()
    os.ftruncate(fd, 0)
    require(os.pwrite(fd, data, 0) == len(data))
    os.fsync(fd)


def snapshot(a, program):
    src, out = Path(a["source"]).parent, Path(a["output"])
    d = walk(out.parent)
    st = os.fstat(d)
    require(st.st_uid == st.st_gid == 0 and stat.S_IMODE(st.st_mode) == 0o700)
    a["dest"] = identity(d)
    a["parent"] = os.readlink("/proc/self/ns/mnt")
    a["src"] = directory(src, a["uid"])
    # Reject bind aliases before even creating a receipt in the destination.
    require(a["src"][:2] != a["dest"][:2])
    require(a["src"][0] != a["dest"][0] or a["src"][2] == a["dest"][2])
    parent_unchanged(a)
    token = os.urandom(16).hex()
    evidence = ".failed-" + token
    name = Path(a["metadata"]).name
    meta = os.open(name, NEW, 0o600, dir_fd=d)
    fields = {"status": "unconfirmed", "rc": 1, "deadline_seconds": a["timeout"], "mode": a["mode"]}
    record(d, meta, name, fields)
    receipt = os.open(evidence, NEW, 0o600, dir_fd=d)
    reason = "preflight"
    try:
        os.write(receipt, b"unconfirmed\n")
        os.fsync(receipt)
        os.fsync(d)
        vacant(d, out.name)
        guard(d, a["deadline"], preflight=True)
        s = walk(src, a["uid"])
        try:
            require(identity(s) == a["src"])
            a["ids"] = companions(a, s)
            st = os.stat(Path(a["source"]).name, dir_fd=s, follow_symlinks=False)
            require([st.st_dev, st.st_ino] == a["ids"][0])
            fields["source"] = describe(st)
            fields["source_mount_id"] = a["src"][2]
            fields["sidecars"] = {
                kind: {"device": entry[0], "inode": entry[1], "uid": a["uid"], "gid": a["gid"]}
                for kind, entry in zip(("wal", "shm"), a["ids"][1:])
            }
            require(companions(a, s) == a["ids"])
        finally:
            os.close(s)
        parent_unchanged(a)
        fd = os.memfd_create("snapshot", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
        reason = "capture"
        try:
            proof = run_worker(a, fd, program, True, d)
        finally:
            parent_unchanged(a)
        require(set(proof) == {"pre_bind_mount_id", "bind_mount_id", "mount_flags"})
        require(proof["pre_bind_mount_id"] != proof["bind_mount_id"])
        require(set(BIND_FLAGS) <= set(proof["mount_flags"]) and "rw" not in proof["mount_flags"])
        fields.update(proof)
        fcntl.fcntl(fd, fcntl.F_ADD_SEALS, SEALS)
        reason = "verification"
        verified = run_worker(a, fd, program, False, d)
        require(image_size(verified["page_count"], verified["page_size"]) == os.fstat(fd).st_size)
        require(re.fullmatch("[0-9a-f]{64}", verified["sha256"]))
        require(verified["integrity_check"] == "ok" and type(verified["foreign_key_errors"]) is int
                and verified["foreign_key_errors"] == 0)
        fields.update(page_count=verified["page_count"], page_size=verified["page_size"])
        parent_unchanged(a)
        reason = "publication"
        digest, result = publish(d, out.name, fd, token, a["deadline"], verified["sha256"])
        record(d, meta, name, dict(fields, status="ok", rc=0, sha256=digest, output=describe(result),
                                   integrity_check=verified["integrity_check"],
                                   foreign_key_errors=verified["foreign_key_errors"]))
        guard(d, a["deadline"])
        os.unlink(evidence, dir_fd=d)
        os.fsync(d)
        return {"status": "ok"}
    except Exception as error:
        if isinstance(error, (TimeoutError, subprocess.TimeoutExpired)):
            reason = "timeout"
        elif isinstance(error, CapacityError):
            reason = "capacity"
        elif isinstance(error, SourceAccessError):
            reason = "source_access"
        os.write(receipt, (reason + "\n").encode())
        os.fsync(receipt)
        record(d, meta, name, dict(fields, status="failed", reason=reason))
        return {"status": "failed", "reason": reason}
    finally:
        os.close(meta)
        os.close(receipt)
        os.close(d)


def close_extra(keep):
    for entry in os.listdir("/proc/self/fd"):
        fd = int(entry)
        if fd > 2 and fd not in keep:
            try:
                os.close(fd)
            except OSError:
                pass  # transient listdir descriptor


def supervisor():
    config, program = sys.argv[1:]
    a = read_config("snapshot", int(config))
    close_extra(set())
    print(json.dumps(snapshot(a, program)))


def main():
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    cap(resource.RLIMIT_AS, 2 * LIMIT + 256 * MIB)
    cap(resource.RLIMIT_FSIZE, LIMIT)
    null = os.open("/dev/null", os.O_RDWR)
    os.dup2(null, 0)
    os.dup2(null, 2)
    close_extra(set())
    require(os.getresuid() == (0, 0, 0) and os.getegid() == 0)
    path = Path(__file__)
    parent = walk(path.parent)
    with os.fdopen(os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent), "r") as file:
        st = os.fstat(file.fileno())
        require(stat.S_ISREG(st.st_mode) and st.st_uid == 0 and not st.st_mode & 0o022)
        program = "__name__ = 'isolated_worker'\n" + file.read()
    os.close(parent)
    os.chdir("/")
    a = arguments()
    a["deadline"] = time.monotonic() + a["timeout"]
    # Also bound the root-side preflight and fsync. No path is interpolated
    # into Python source. Only this verified script is run by the children.
    with config_fd("snapshot", a) as config:
        command = ["/usr/bin/timeout", "-k", "1s", f"{a['timeout'] + 1}s",
                   *PYTHON, "-c", program + "\nsupervisor()", str(config), program]
        result = subprocess.run(command, cwd="/", env=ENV, pass_fds=(config,), capture_output=True,
                                stdin=subprocess.DEVNULL, timeout=a["timeout"] + 4)
    if result.returncode in (124, 137, -9):
        return {"status": "failed", "reason": "timeout"}
    require(result.returncode == 0 and not result.stderr)
    reply = json.loads(result.stdout)
    if reply == {"status": "ok"}:
        return {"status": "ok"}
    require(set(reply) == {"status", "reason"} and reply["status"] == "failed")
    require(reply["reason"] in ("preflight", "capture", "verification", "publication",
                                "timeout", "capacity", "source_access"))
    return {"status": "failed", "reason": reply["reason"]}


if __name__ == "__main__":
    try:
        answer = main()
    except BaseException:
        answer = {"status": "failed", "reason": "refused"}
    print(json.dumps(answer, separators=(",", ":")))
    sys.exit(0 if answer["status"] == "ok" else 1)
