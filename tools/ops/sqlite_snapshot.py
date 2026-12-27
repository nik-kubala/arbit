"""One approved Linux SQLite recovery copy. Run /usr/bin/python3 -ISB; see README."""
import sys

if __name__ == "__main__" and not (sys.flags.isolated and sys.flags.no_site and not sys.flags.optimize):
    print('{"status":"failed","reason":"refused"}')
    sys.exit(1)

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import stat
import subprocess
import time


PYTHON = ["/usr/bin/python3", "-ISB"]
ENV = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
LIMIT = 512 * 1024**2
STAGE = Path("/var/tmp")
DIRECTORY = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
NEW = os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY
FLAGS = os.ST_RDONLY | os.ST_NOSUID | os.ST_NODEV | os.ST_NOEXEC
BIND_FLAGS = ("ro", "nosuid", "nodev", "noexec", "nosymfollow")
SEALS = fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL


def require(condition):
    if not condition:
        raise ValueError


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
    for name in ("source", "output", "metadata"):
        p = Path(a[name])
        require(p.is_absolute() and p.anchor == "/" and str(p) == a[name])
        require(".." not in p.parts and len(p.parts) >= 3 and p.name.isprintable())
    for key in ("uid", "gid", "timeout"):
        require(re.fullmatch(r"[1-9][0-9]{0,9}", a[key]))
        a[key] = int(a[key])
        require(a[key] < 2**32 - 1)
    require(a["timeout"] <= 900 and a["mode"] in ("WAL", "DELETE"))
    src, dst = Path(a["source"]).parent, Path(a["output"]).parent
    meta = Path(a["metadata"])
    require(meta.parent == dst and meta.suffix == ".json" and a["metadata"] != a["output"])
    require(not any(a["output"] == a["metadata"] + s for s in ("-wal", "-shm", "-journal")))
    require(not (src.is_relative_to(dst) or dst.is_relative_to(src)))
    require(src.parts[1] not in {"usr", "etc", "dev", "proc", "sys", "bin", "sbin", "lib", "lib64"})
    require(not any(p.is_relative_to(STAGE) or STAGE.is_relative_to(p) for p in (src, dst)))
    return a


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
    return bound


def drop(a, program, role, fd):
    cmd = ["/usr/bin/setpriv", "--reuid", str(a["uid"]), "--regid", str(a["gid"]),
           "--clear-groups", "--no-new-privs", "--inh-caps=-all", "--ambient-caps=-all",
           "--bounding-set=-all", "--", "/usr/bin/env", "-i", *[f"{k}={v}" for k, v in ENV.items()],
           *PYTHON, "-c", program + "\nworker()", role, str(fd), json.dumps(a)]
    os.execve(cmd[0], cmd, ENV)


def isolate():
    a = json.loads(sys.argv[1])
    fd = int(sys.argv[2])
    a["bound"] = bind_readonly(a)
    # Stage only inside this namespace. Do not mask the DB, executables or a submount.
    staging = STAGE
    require(not source_mount(staging, private=True))
    d = walk(staging)
    os.fchdir(d)
    mount("-t", "tmpfs", "-o", f"size={LIMIT},mode=0700,uid={a['uid']},gid={a['gid']},"
          "nosuid,nodev,noexec,nosymfollow", "tmpfs", ".")
    os.chdir("/")
    os.close(d)
    require(staging.lstat().st_uid == a["uid"] and staging.is_mount())
    drop(a, sys.argv[3], "capture", fd)


def check_source(a):
    fd = walk(Path(a["source"]).parent, a["uid"])
    try:
        require(identity(fd) == a["bound"] and os.fstatvfs(fd).f_flag & FLAGS == FLAGS)
        require(companions(a, fd) == a["ids"])
        f = os.open(Path(a["source"]).name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(f, "rb") as file:
            require(identity(file.fileno()) == [*a["ids"][0], a["bound"][2]])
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
                require(0 < pages * size <= LIMIT)
                db.backup(target, pages=512, progress=tick, sleep=0.1)
            finally:
                db.rollback()
        check_source(a)
        require(target.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",))
    require(list(path.parent.iterdir()) == [path])
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as copy:
        st = os.fstat(copy.fileno())
        require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_size == pages * size)
        while chunk := copy.read(1024**2):
            require(os.write(fd, chunk) == len(chunk))
    require(os.fstat(fd).st_size == pages * size)


def verify(fd):
    import sqlite3
    from contextlib import closing

    require(fcntl.fcntl(fd, fcntl.F_GET_SEALS) == SEALS)
    size = os.fstat(fd).st_size
    require(100 <= size <= LIMIT)
    data = os.pread(fd, size, 0)
    require(len(data) == size and data[18:20] == b"\x01\x01")
    with closing(sqlite3.connect(":memory:")) as db:
        db.deserialize(data)
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)])
        require(db.execute("PRAGMA foreign_key_check").fetchone() is None)


def worker():
    role, fd, config = sys.argv[1:]
    a = json.loads(config)
    require(os.getresuid() == (a["uid"],) * 3 and os.getresgid() == (a["gid"],) * 3)
    require(not os.getgroups() and os.environ == ENV)
    fields = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines() if ":" in line)
    require(int(fields["NoNewPrivs"]) == 1 and all(int(fields["Cap" + k], 16) == 0
            for k in ("Inh", "Prm", "Eff", "Bnd", "Amb")))
    import ctypes
    require(ctypes.CDLL(None).prctl(4, 0, 0, 0, 0) == 0)  # PR_SET_DUMPABLE
    resource.setrlimit(resource.RLIMIT_FSIZE, (LIMIT, LIMIT))
    if role == "capture":
        capture(a, int(fd))
    else:
        require(role == "verify")
        verify(int(fd))


def run_worker(a, fd, program, capture_db):
    remaining = a["deadline"] - time.monotonic()
    if remaining < 0.001:
        raise TimeoutError
    cmd = ["/usr/bin/timeout", "-k", "1s", f"{remaining:.6f}s",
           "/usr/bin/unshare", "--net", "--pid", "--fork", "--kill-child=KILL"]
    if capture_db:
        cmd += ["--mount", "--propagation", "private"]
        invoke = "isolate()"
    else:
        invoke = "drop(json.loads(sys.argv[1]), sys.argv[3], 'verify', int(sys.argv[2]))"
    cmd += ["--", *PYTHON, "-c", program + "\n" + invoke, json.dumps(a), str(fd), program]
    result = subprocess.run(cmd, pass_fds=(fd,), env=ENV, cwd="/", stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=remaining + 3)
    if result.returncode in (124, 137, -9) or time.monotonic() >= a["deadline"]:
        raise TimeoutError
    require(result.returncode == 0)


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


def publish(d, name, fd, token, deadline):
    tmp = ".partial-" + token
    digest = hashlib.sha256()
    os.lseek(fd, 0, os.SEEK_SET)
    with os.fdopen(os.open(tmp, NEW, 0o600, dir_fd=d), "wb") as file:
        while block := os.read(fd, 1024**2):
            digest.update(block)
            file.write(block)
        file.flush()
        st = os.fstat(file.fileno())
        require(st.st_uid == st.st_gid == 0 and st.st_nlink == 1 and stat.S_IMODE(st.st_mode) == 0o600)
        require(st.st_size == os.fstat(fd).st_size)
        os.fsync(file.fileno())
    with os.fdopen(os.open(tmp, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=d), "rb") as file:
        require(hashlib.file_digest(file, "sha256").digest() == digest.digest())
    if time.monotonic() >= deadline:
        raise TimeoutError
    vacant(d, name)
    os.link(tmp, name, src_dir_fd=d, dst_dir_fd=d, follow_symlinks=False)
    os.unlink(tmp, dir_fd=d)
    os.fsync(d)
    final = os.stat(name, dir_fd=d, follow_symlinks=False)
    require(os.path.samestat(final, st) and final.st_nlink == 1)
    return digest.hexdigest(), final


def describe(st):
    return {"uid": st.st_uid, "gid": st.st_gid, "inode": st.st_ino, "device": st.st_dev,
            "permissions": stat.S_IMODE(st.st_mode), "bytes": st.st_size}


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
        s = walk(src, a["uid"])
        try:
            require(identity(s) == a["src"])
            a["ids"] = companions(a, s)
            fields["source"] = describe(os.stat(Path(a["source"]).name, dir_fd=s, follow_symlinks=False))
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
            run_worker(a, fd, program, True)
        finally:
            parent_unchanged(a)
        fields["mount_flags"] = BIND_FLAGS
        fcntl.fcntl(fd, fcntl.F_ADD_SEALS, SEALS)
        reason = "verification"
        run_worker(a, fd, program, False)
        parent_unchanged(a)
        reason = "publication"
        digest, result = publish(d, out.name, fd, token, a["deadline"])
        record(d, meta, name, dict(fields, status="ok", rc=0, sha256=digest, output=describe(result),
                                   integrity_check="ok", foreign_key_errors=0))
        os.unlink(evidence, dir_fd=d)
        os.fsync(d)
        return {"status": "ok"}
    except Exception as error:
        if isinstance(error, (TimeoutError, subprocess.TimeoutExpired)):
            reason = "timeout"
        os.write(receipt, (reason + "\n").encode())
        os.fsync(receipt)
        record(d, meta, name, dict(fields, status="failed", reason=reason))
        return {"status": "failed", "reason": reason}
    finally:
        os.close(meta)
        os.close(receipt)
        os.close(d)


def main():
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    null = os.open("/dev/null", os.O_RDWR)
    os.dup2(null, 0)
    os.dup2(null, 2)
    for fd in os.listdir("/proc/self/fd"):
        if int(fd) > 2:
            try:
                os.close(int(fd))
            except OSError:
                pass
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
    invoke = "\nprint(json.dumps(snapshot(json.loads(sys.argv[1]), sys.argv[2])))"
    command = ["/usr/bin/timeout", "-k", "1s", f"{a['timeout'] + 1}s",
               *PYTHON, "-c", program + invoke, json.dumps(a), program]
    guard = subprocess.run(command, cwd="/", env=ENV, capture_output=True,
                           stdin=subprocess.DEVNULL, timeout=a["timeout"] + 4)
    if guard.returncode in (124, 137, -9):
        return {"status": "failed", "reason": "timeout"}
    require(guard.returncode == 0 and not guard.stderr)
    return json.loads(guard.stdout)


if __name__ == "__main__":
    try:
        answer = main()
    except BaseException:
        answer = {"status": "failed", "reason": "refused"}
    print(json.dumps(answer, separators=(",", ":")))
    sys.exit(0 if answer["status"] == "ok" else 1)
