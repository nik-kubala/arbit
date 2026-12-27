"""One coordinated Collection Ops audit snapshot. Debian 13 amd64, Python 3.13 -ISB."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import stat
import subprocess
import sys
import time


DB = Path("/var/lib/surebet-server/collection-ops/audit.sqlite3")
SERVICE = DB.parent.parent
PY = ["/usr/bin/python3.13", "-ISB"]
ENV = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
DIR = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
NEW = os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_RDWR
LIMIT = 8 * 1024**2
SEALS = fcntl.F_SEAL_WRITE | fcntl.F_SEAL_SEAL | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK
FLAGS = {"ro", "nosuid", "nodev", "noexec", "nosymfollow"}
SCHEMA = [("table", "audit", "audit", "CREATE TABLE audit (event TEXT NOT NULL)")]


def require(condition):
    if not condition:
        raise ValueError


def cap(which, limit):
    values = [n for n in resource.getrlimit(which) if n != resource.RLIM_INFINITY]
    bound = min([limit, *values])
    resource.setrlimit(which, (bound, bound))


def mount_id(fd):
    lines = Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines()
    return next(int(line.split()[1]) for line in lines if line.startswith("mnt_id:"))


def identity(s):
    return s.st_dev, s.st_ino


def owned(s, mode):
    return s.st_uid == s.st_gid == 0 and stat.S_IMODE(s.st_mode) == mode


def walk(path):
    """Only trusted, non-writable ancestors. The service component is handled separately."""
    require(path.anchor == "/" and ".." not in path.parts)
    fd = os.open("/", DIR)
    try:
        for part in path.parts[1:]:
            child = os.open(part, DIR, dir_fd=fd)
            os.close(fd)
            fd = child
            s = os.fstat(fd)
            require(s.st_uid == s.st_gid == 0 and not s.st_mode & 0o022)
        return fd
    except BaseException:
        os.close(fd)
        raise


def describe(s):
    return dict(uid=s.st_uid, gid=s.st_gid, inode=s.st_ino, device=s.st_dev,
                mode=s.st_mode, permissions=stat.S_IMODE(s.st_mode),
                bytes=s.st_size, mtime_ns=s.st_mtime_ns)


def audit_file(folder):
    require(os.listdir(folder) == [DB.name])
    s = os.stat(DB.name, dir_fd=folder, follow_symlinks=False)
    require(stat.S_ISREG(s.st_mode) and owned(s, 0o600) and s.st_nlink == 1)
    require(512 <= s.st_size <= LIMIT)
    return dict(describe(s), ctime_ns=s.st_ctime_ns)


def source(pin):
    """Check all pins in this namespace. Return the pinned parent and a change detector."""
    base = walk(SERVICE.parent)
    try:
        service = os.open(SERVICE.name, DIR, dir_fd=base)
    finally:
        os.close(base)
    try:
        a = os.fstat(service)
        require(a.st_uid != 0 and stat.S_IMODE(a.st_mode) == 0o750)
        require((*identity(a), a.st_uid, a.st_gid) == pin[:4])
        folder = os.open(DB.parent.name, DIR, dir_fd=service)
        try:
            p = os.fstat(folder)
            require(owned(p, 0o700) and identity(p) == pin[4:6])
            mid = mount_id(folder)
            require(mount_id(service) == mid)
            info = audit_file(folder)
            require((info["device"], info["inode"]) == pin[6:])
            file = os.open(DB.name, os.O_PATH | os.O_NOFOLLOW, dir_fd=folder)
            try:
                require(mount_id(file) == mid and identity(os.fstat(file)) == pin[6:])
            finally:
                os.close(file)
            return folder, (info, p.st_ctime_ns, a.st_ctime_ns, mid)
        except BaseException:
            os.close(folder)
            raise
    finally:
        os.close(service)


def spaces():
    return [os.stat("/proc/self/ns/" + name).st_ino for name in ("mnt", "pid", "net", "ipc")]


def mounts(private=False):
    table = {}
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        left, right = line.split(" - ", 1)
        f = left.split()
        require(not private or len(f) == 6)
        table[int(f[0])] = (f[4], set(f[5].split(",")), right.split()[0])
    require(table)
    return table


def mount(*args):
    subprocess.run(["/usr/bin/mount", "-nic", *args], env=ENV, check=True,
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)


def runtime(root):
    """A new tmpfs. No host root, procfs, devices, application code or writable tree."""
    mount("-t", "tmpfs", "-o", "mode=0700,size=2M,nosuid,nodev,noexec", "tmpfs", root)
    files = ["/usr/bin/setpriv", PY[0], "/usr/lib/python3.13", "/lib64/ld-linux-x86-64.so.2"]
    files += ["/lib/x86_64-linux-gnu/" + n for n in
              ("libcap-ng.so.0", "libm.so.6", "libz.so.1", "libexpat.so.1", "libc.so.6",
               "libsqlite3.so.0", "libcrypto.so.3", "libzstd.so.1")]
    for path in files:
        dest = root / path[1:]
        dest.parent.mkdir(parents=True, exist_ok=True)
        if Path(path).is_dir():
            dest.mkdir()
        else:
            dest.touch()
        mount("--bind", path, dest)
        mount("-o", "remount,bind,ro,nosuid,nodev", dest, dest)


def sandbox():
    # Called only by unshare. The setup process never loads SQLite.
    require(stat.S_ISFIFO(os.fstat(0).st_mode))
    require(fcntl.fcntl(0, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY)
    packet = sys.stdin.buffer.read(4097)
    require(len(packet) <= 4096)
    config = json.loads(packet)
    require(os.getpid() == 1 and all(a != b for a, b in zip(spaces(), config["ns"], strict=True)))
    mounts(private=True)
    root = Path(config["root"])
    program = b"__name__='isolated'\n" + Path(__file__).read_bytes() + b"\nparser()\n"
    require(len(program) <= 65536)
    runtime(root)
    if config["capture"]:
        pin = tuple(config["pin"])
        folder, state = source(pin)
        require(state[0] == config["info"])
        dest = root / "src"
        dest.mkdir()
        # A fresh FD in this mount namespace pins the *directory*, including journals.
        os.fchdir(folder)
        mount("--bind", ".", dest)
        os.chdir("/")
        mount("-o", "remount,bind," + ",".join(sorted(FLAGS)), dest, dest)
        bound = os.open(dest, DIR)
        mid = mount_id(bound)
        name, flags, _ = mounts(private=True)[mid]
        require(name == str(dest) and mid != state[-1] and FLAGS <= flags and "rw" not in flags)
        require(identity(os.fstat(bound)) == pin[4:6] and audit_file(bound) == state[0])
        os.close(bound)
        os.close(folder)
        print(json.dumps(dict(pre_bind_mount_id=state[-1], bind_mount_id=mid,
                              mount_flags=sorted(flags))), flush=True)
    mount("-o", "remount,ro,nosuid,nodev,noexec", "tmpfs", root)
    for path, flags, _ in mounts(private=True).values():
        if path == str(root) or path.startswith(str(root) + "/"):
            require({"ro", "nodev", "nosuid"} <= flags and "rw" not in flags)
    # Replace the exhausted one-way config pipe. No dynamic values on the
    # parser command line. Only sealed code, status and image survive exec.
    code = os.memfd_create("code", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    require(os.write(code, program) == len(program))
    fcntl.fcntl(code, fcntl.F_ADD_SEALS, SEALS)
    os.lseek(code, 0, os.SEEK_SET)
    os.dup2(code, 0)
    status = os.open("/proc/self/status", os.O_RDONLY)
    os.set_inheritable(config["image"], False)
    pair = [fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 5) for fd in (status, config["image"])]
    for dest, fd in enumerate(pair, 3):
        os.dup2(fd, dest)
    os.chroot(root)
    os.chdir("/")
    os.execve("/usr/bin/setpriv", ["setpriv", "--clear-groups", "--no-new-privs",
              "--bounding-set=-all", "--ambient-caps=-all", "--inh-caps=-all", *PY,
              "-", "capture" if config["capture"] else "verify"], {})


def header(raw, size):
    require(raw[:16] == b"SQLite format 3\0" and raw[18:20] == b"\1\1")
    page = int.from_bytes(raw[16:18], "big")
    page = 65536 if page == 1 else page
    require(512 <= page <= 65536 and not page & (page - 1))
    require(0 < size <= LIMIT and size % page == 0)
    return page


def shape(db):
    require(db.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema LIMIT 2").fetchall() == SCHEMA)
    count = db.execute("PRAGMA page_count").fetchone()[0]
    size = db.execute("PRAGMA page_size").fetchone()[0]
    require(0 < count * size <= LIMIT)
    return count, size


def parser():
    require(fcntl.fcntl(0, fcntl.F_GET_SEALS) == SEALS)
    with open(3) as f:
        status = dict(line.split(":", 1) for line in f if ":" in line)
    require(all(int(status[k], 16) == 0 for k in ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb")))
    require(int(status["NoNewPrivs"]) == 1 and not os.getgroups())
    require(not any(os.getresuid() + os.getresgid()) and os.getpid() == 1)
    require(os.statvfs("/").f_flag & os.ST_RDONLY and not Path("/proc").exists())
    cap(resource.RLIMIT_AS, 96 * 1024**2)
    cap(resource.RLIMIT_FSIZE, LIMIT)
    cap(resource.RLIMIT_CPU, 5)
    import sqlite3
    from contextlib import closing

    image, deadline = 4, time.monotonic() + 3

    def progress(code, left, total):
        require(code in (sqlite3.SQLITE_OK, sqlite3.SQLITE_DONE) and total == count)
        require(time.monotonic() < deadline)

    with closing(sqlite3.connect(":memory:", isolation_level=None, timeout=0)) as mem:
        mem.execute("PRAGMA hard_heap_limit=50331648")
        mem.execute("PRAGMA trusted_schema=OFF")
        if sys.argv[1] == "capture":
            folder = os.open("/src", DIR)
            require(os.fstatvfs(folder).f_flag & os.ST_RDONLY)
            before = audit_file(folder)
            with open("/src/" + DB.name, "rb") as f:
                page = header(f.read(100), before["bytes"])
            uri = "file:/src/" + DB.name + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=0, isolation_level=None)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("PRAGMA query_only=ON")
                require(db.execute("PRAGMA query_only").fetchone() == (1,))
                db.execute("BEGIN")
                count, size = shape(db)
                require(size == page and count * size == before["bytes"])
                require(db.execute("PRAGMA journal_mode").fetchone() == ("delete",))
                db.backup(mem, pages=16, progress=progress, sleep=0)
                require(db.in_transaction)
                db.execute("ROLLBACK")
            require(audit_file(folder) == before)
            os.close(folder)
            raw = mem.serialize()
            require(len(raw) == count * size and os.write(image, raw) == len(raw))
        else:
            require(not Path("/src").exists() and fcntl.fcntl(image, fcntl.F_GET_SEALS) == SEALS)
            length = os.fstat(image).st_size
            require(0 < length <= LIMIT)
            raw = os.pread(image, length, 0)
            page = header(raw, length)
            require(len(raw) == length)
            mem.deserialize(raw)
            mem.execute("PRAGMA query_only=ON")
            count, size = shape(mem)
            require(size == page and count * size == length)
            require(mem.execute("PRAGMA integrity_check(1)").fetchall() == [("ok",)])
            require(mem.execute("PRAGMA foreign_key_check").fetchone() is None)
            print(json.dumps(dict(page_size=size, page_count=count, sha256=hashlib.sha256(raw).hexdigest())))


def guard(fd, deadline, initial=False):
    require(time.monotonic() < deadline)
    disk = os.fstatvfs(fd)
    available = next(x.split() for x in Path("/proc/meminfo").read_text().splitlines()
                     if x.startswith("MemAvailable:"))
    require(available[2] == "kB")
    require(min(int(available[1]) * 1024, disk.f_bavail * disk.f_frsize) >= (12 if initial else 9) * 1024**3)


def run_worker(config, directory, capture):
    command = ["/usr/bin/unshare", "--mount", "--propagation", "private", "--net", "--ipc",
               "--pid", "--fork", "--kill-child", "--mount-proc", *PY, "-c",
               "import runpy,sys; runpy.run_path(sys.argv[1])['sandbox']()", __file__]
    request = dict(ns=config["ns"], root=config["root"], image=config["image"], capture=capture)
    if capture:
        request.update(pin=config["pin"], info=config["info"])
    packet = json.dumps(request).encode()
    require(len(packet) <= 4096)
    with subprocess.Popen(command, env=ENV, pass_fds=(config["image"],), stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as p:
        try:
            p.stdin.write(packet)
            p.stdin.close()
            while True:
                guard(directory, config["deadline"])
                try:
                    require(p.wait(timeout=0.1) == 0)
                    break
                except subprocess.TimeoutExpired:
                    continue
            raw = p.stdout.read(1025)
            require(len(raw) <= 1024)
            return json.loads(raw)
        finally:
            if p.poll() is None:
                p.kill()


def publish(d, name, data, digest):
    """A crash may leave an unconfirmed file. Neither final name is ever replaced."""
    temp = ".partial-" + os.urandom(16).hex()
    fd = os.open(temp, NEW, 0o600, dir_fd=d)
    try:
        require(os.write(fd, data) == len(data))
        os.fsync(fd)
        require(hashlib.sha256(os.pread(fd, len(data), 0)).hexdigest() == digest)
        os.link(temp, name, src_dir_fd=d, dst_dir_fd=d, follow_symlinks=False)
        os.unlink(temp, dir_fd=d)
        os.fsync(d)
        s = os.stat(name, dir_fd=d, follow_symlinks=False)
        require(os.path.samestat(s, os.fstat(fd)) and owned(s, 0o600) and s.st_nlink == 1)
        require(s.st_size == len(data))
        return describe(s)
    finally:
        os.close(fd)


def confirm_closed(d, name, expected, digest):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=d)
    try:
        s = os.fstat(fd)
        require(stat.S_ISREG(s.st_mode) and s.st_nlink == 1 and describe(s) == expected)
        require(hashlib.sha256(os.pread(fd, s.st_size, 0)).hexdigest() == digest)
        current = os.stat(name, dir_fd=d, follow_symlinks=False)
        require(describe(current) == expected and s.st_ctime_ns == current.st_ctime_ns)
    finally:
        os.close(fd)


def snapshot():
    dest, seconds = Path(sys.argv[2]), int(sys.argv[3])
    deadline = time.monotonic() + seconds
    line = sys.stdin.buffer.read(257)
    require(len(line) <= 256 and re.fullmatch(rb"[0-9]+(?: [0-9]+){7}\n", line))
    pin = tuple(map(int, line.split()))
    d = walk(dest)
    folder, original = source(pin)
    table = mounts()
    info, _, _, mid = original
    out = os.fstat(d)
    require(owned(out, 0o700) and not os.listdir(d) and identity(out) != pin[4:6])
    require(out.st_dev != pin[4] or mount_id(d) == mid)
    for index in (mid, mount_id(d)):
        require(table[index][2] in {"ext4", "xfs", "btrfs", "zfs", "tmpfs"})
    guard(d, deadline, initial=True)

    def stable():
        guard(d, deadline)
        current, state = source(pin)
        os.close(current)
        require(state == original and mounts() == table)
        other = walk(dest)
        require(os.path.samestat(os.fstat(other), out) and owned(os.fstat(other), 0o700))
        require(mount_id(other) == mount_id(d))
        os.close(other)

    image = os.memfd_create("audit", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    os.mkdir(".view", 0o700, dir_fd=d)
    config = dict(ns=spaces(), pin=pin, info=info, root=str(dest / ".view"),
                  image=image, deadline=deadline)
    try:
        proof = run_worker(config, d, True)
        stable()
        require(set(proof) == {"pre_bind_mount_id", "bind_mount_id", "mount_flags"})
        require(proof["pre_bind_mount_id"] != proof["bind_mount_id"])
        require(FLAGS <= set(proof["mount_flags"]) and "rw" not in proof["mount_flags"])
        fcntl.fcntl(image, fcntl.F_ADD_SEALS, SEALS)
        checked = run_worker(config, d, False)
        stable()
    finally:
        os.rmdir(".view", dir_fd=d)
    require(set(checked) == {"page_count", "page_size", "sha256"})
    require(all(type(checked[key]) is int and 0 < checked[key] <= LIMIT
                for key in ("page_count", "page_size")))
    require(checked["page_count"] * checked["page_size"] == os.fstat(image).st_size == info["bytes"])
    raw = os.pread(image, LIMIT, 0)
    require(len(raw) == info["bytes"] and hashlib.sha256(raw).hexdigest() == checked["sha256"])
    require(not os.listdir(d))
    stable()
    result = publish(d, DB.name, raw, checked["sha256"])
    stable()
    after = audit_file(folder)
    require(after == info)
    # Keep ctime for race detection only. Both receipt descriptors match #77.
    before_public = {key: info[key] for key in result}
    after_public = {key: after[key] for key in result}
    record = dict(status="ok", rc=0, mode="DELETE", deadline_seconds=seconds,
                  source=before_public, source_after=after_public, source_mount_id=mid, sidecars={},
                  output=result, integrity_check="ok", foreign_key_errors=0, **proof, **checked)
    data = (json.dumps(record, sort_keys=True) + "\n").encode()
    digest = hashlib.sha256(data).hexdigest()
    receipt = publish(d, "audit.json", data, digest)
    confirm_closed(d, "audit.json", receipt, digest)
    confirm_closed(d, DB.name, result, checked["sha256"])
    stable()
    require(set(os.listdir(d)) == {DB.name, "audit.json"})


def main():
    os.umask(0o077)
    cap(resource.RLIMIT_CORE, 0)
    try:
        require(sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode)
        require(not any(os.getresuid() + os.getresgid()) and os.getcwd() == "/")
        require(sys.version_info[:2] == (3, 13) and os.uname().machine == "x86_64")
        require(len(sys.argv) == 6 and sys.argv[1::2] == ["--destination", "--deadline", "--coordinated"])
        dest, seconds = sys.argv[2], sys.argv[4]
        require(re.fullmatch(r"/[a-zA-Z0-9_./-]+", dest) and str(Path(dest)) == dest)
        require(SERVICE not in (Path(dest), *Path(dest).parents))
        require(re.fullmatch(r"[1-9][0-9]?", seconds) and int(seconds) <= 30)
        program = Path(__file__)
        fd = walk(program.parent)
        s = os.stat(program.name, dir_fd=fd, follow_symlinks=False)
        require(stat.S_ISREG(s.st_mode) and s.st_nlink == 1 and owned(s, 0o600))
        # Independent wall-clock watchdog for setup, parsing, verification and publication.
        command = ["/usr/bin/timeout", "--signal=KILL", seconds, *PY, "-c",
                   "import os,runpy,sys; os.umask(0o077); runpy.run_path(sys.argv[1])['snapshot']()",
                   str(program), dest, seconds]
        result = subprocess.run(command, env=ENV, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        require(result.returncode == 0)
    except Exception:
        print('{"status":"failed"}')
        return 1
    print('{"status":"ok"}')
    return 0


if __name__ == "__main__":
    sys.exit(main())
