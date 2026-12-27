"""Offline snapshot v1. Authenticate this script externally before executing it."""

import hashlib
import json
import os
import re
import resource
import signal
import sqlite3
import stat
import sys
import time
import unicodedata
from collections import Counter
from contextlib import closing, contextmanager
from datetime import date


GIB = 1 << 30
MAX_FILES = 8192
MAX_SECONDS = 1800
DIR_FLAGS = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
DB_ROLES = {"sqlite", "pilot_a", "pilot_b", "legacy_db"}
DERIVED = {"metadata", "pin", "acl", "link", "offline"}
FIXED = dict(sqlite=24, pilot_a=1, pilot_b=1, legacy_db=67, legacy_file=72,
             helper=92, reverse=1, offline=1)
REQUIRED = set(FIXED) | DERIVED | {"config", "learned", "history"}
MAGIC = b"SQLite format 3\0"


class Refused(Exception):
    """Only fixed, non-sensitive reason codes may cross the command boundary."""


def require(condition, reason="inventory"):
    if not condition:
        raise Refused(reason)


def unique(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


def decode(data):
    return json.loads(data.decode("utf-8"), object_pairs_hook=unique)


def number(value, maximum):
    return type(value) is int and 0 <= value <= maximum


def is_digest(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value)


def original_path(path, root):
    # Lexical metadata only. Never resolve, stat or open original destinations.
    require(isinstance(path, str) and path.startswith("/") and path.isprintable())
    require(len(path.encode()) < 4096 and unicodedata.is_normalized("NFC", path))
    parts = path.split("/")[1:]
    require(all(p not in ("", ".", "..") and "\\" not in p and
                p == p.strip() and len(p.encode()) <= 255 for p in parts))
    require(parts[0] not in {"dev", "proc", "sys"})
    require(not (path + "/").casefold().startswith((root + "/").casefold()))
    require(not (root + "/").casefold().startswith((path + "/").casefold()))


def check_archive(daily, items):
    aux = {r["original"]: r for r in items.values() if r["role"] == "legacy_file"}
    bases = {r["original"] for r in items.values() if r["role"] == "legacy_db"}
    checksums = {path + ".sha256" for path in bases}
    metadata = {path + ".meta.json" for path in bases}
    require(checksums <= aux.keys() <= checksums | metadata, "archive")
    require(type(daily) is list and len(daily) == 3, "daily")
    previous, seen = "", set()
    for point in daily:
        require(set(point) == {"date", "db", "meta", "sha256", "meta_sha256"}, "daily")
        day = point["date"]
        require(date.fromisoformat(day).isoformat() == day and day > previous, "daily")
        db = items[point["db"]]
        require(db["role"] == "legacy_db" and db["id"] not in seen, "daily")
        meta = aux.get(db["original"] + ".meta.json")
        require(meta is not None and point["meta"] == meta["id"], "daily")
        require(point["sha256"] == db["sha256"] and point["meta_sha256"] == meta["sha256"],
                "daily")
        previous = day
        seen.add(db["id"])
    return len(seen)


def inventory(data, root):
    doc = decode(data)
    require(set(doc) == {"version", "root", "snapshot_id", "counts", "items", "daily"})
    require(type(doc["version"]) is int and doc["version"] == 1 and doc["root"] == root)
    require(re.fullmatch("[a-f0-9]{32}", doc["snapshot_id"]))
    counts = doc["counts"]
    require(REQUIRED <= counts.keys() <= REQUIRED | {"artifact"})
    require(all(number(n, MAX_FILES) and n > 0 for n in counts.values()))
    require(all(counts[k] == n for k, n in FIXED.items()))
    rows = doc["items"]
    require(type(rows) is list and len(rows) == sum(counts.values()) <= MAX_FILES)
    items, names, targets = {}, set(), set()
    total = 0
    for row in rows:
        require(set(row) == {"id", "role", "original", "uid", "gid", "mode", "mtime_ns",
                             "size", "sha256"})
        key, role, path = row["id"], row["role"], row["original"]
        require(re.fullmatch("[A-Za-z0-9][A-Za-z0-9_]{0,63}", key) and key.lower() not in names)
        require(role in counts and is_digest(row["sha256"]))
        require(number(row["size"], GIB), "size")
        require(row["size"] or role in {"helper", "artifact"}, "size")
        if role == "offline":
            require(row["size"] <= 4096)
        if role in DERIVED:
            require(all(row[k] is None for k in ("original", "uid", "gid", "mode", "mtime_ns")))
        else:
            original_path(path, root)
            require(path.casefold() not in targets)
            require(role == "helper" or not path.endswith(("-wal", "-shm", "-journal")))
            require(number(row["uid"], 2**32 - 2) and number(row["gid"], 2**32 - 2))
            require(re.fullmatch("0[0-7]{3}", row["mode"]) and number(row["mtime_ns"], 2**63 - 1))
            targets.add(path.casefold())
        total += row["size"]
        names.add(key.lower())
        items[key] = row
    require(total <= 16 * GIB, "size")
    require(Counter(row["role"] for row in rows) == counts)
    for path in targets:
        parent = os.path.dirname(path)
        while parent != "/":
            require(parent not in targets)
            parent = os.path.dirname(parent)
    daily_count = check_archive(doc["daily"], items)
    return doc["snapshot_id"], items, daily_count


def stamp(s):
    # Exclude atime: reads alone can update it.
    return (s.st_dev, s.st_ino, s.st_uid, s.st_gid, s.st_mode, s.st_nlink,
            s.st_size, s.st_mtime_ns, s.st_ctime_ns)


def private(s, directory=False):
    require(s.st_uid == os.geteuid(), "owner")
    if directory:
        require(stat.S_ISDIR(s.st_mode) and stat.S_IMODE(s.st_mode) == 0o700, "directory")
    else:
        require(stat.S_ISREG(s.st_mode) and stat.S_IMODE(s.st_mode) == 0o600
                and s.st_nlink == 1, "file")
    return stamp(s)


@contextmanager
def directory(path):
    require(path.startswith("/") and path != "/", "directory")
    fd = os.open("/", DIR_FLAGS)
    try:
        for component in path.split("/")[1:]:
            require(component not in ("", ".", ".."), "directory")
            child = os.open(component, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
            s = os.fstat(fd)
            require(s.st_uid in {0, os.geteuid()} and
                    (not s.st_mode & 0o022 or (s.st_uid == 0 and s.st_mode & stat.S_ISVTX)),
                    "directory")
        private(os.fstat(fd), True)
        yield fd
        require(stamp(os.fstat(fd)) == stamp(os.stat(path, follow_symlinks=False)), "race")
    finally:
        os.close(fd)


def state(fd, name):
    return os.stat(name, dir_fd=fd, follow_symlinks=False)


def listing(fd, expected):
    with os.scandir(fd) as entries:
        found = set()
        for entry in entries:
            require(entry.name in expected and entry.name not in found, "contents")
            found.add(entry.name)
    require(found == expected, "contents")


@contextmanager
def reading(fd, name, expected):
    require(stamp(state(fd, name)) == expected, "race")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=fd), "rb") as stream:
        require(private(os.fstat(stream.fileno())) == expected, "race")
        yield stream
        require(stamp(os.fstat(stream.fileno())) == expected, "race")
    require(stamp(state(fd, name)) == expected, "race")


def control(fd, name, pin, maximum):
    s = state(fd, name)
    initial = private(s)
    require(is_digest(pin) and 0 < s.st_size <= maximum, "pin")
    with reading(fd, name, initial) as stream:
        data = stream.read(maximum + 1)
    require(len(data) == s.st_size and hashlib.sha256(data).hexdigest() == pin, "pin")
    return initial, data


def reserve(extra):
    if sys.platform == "linux":
        with open("/proc/meminfo", "rb") as f:
            lines = [line for line in f if line.startswith(b"MemAvailable:")]
        require(len(lines) == 1, "memory")
        match = re.fullmatch(rb"MemAvailable:\s+([0-9]+)\s+kB", lines[0].rstrip())
        require(match and int(match[1]) * 1024 >= 8 * GIB + extra, "memory")


def configure(db):
    db.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
    db.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
    db.setconfig(sqlite3.SQLITE_DBCONFIG_TRUSTED_SCHEMA, False)
    db.execute("PRAGMA temp_store=MEMORY")
    db.execute("PRAGMA foreign_keys=ON")
    require(db.execute("PRAGMA foreign_keys").fetchone() == (1,), "sqlite")


def integrity(db, size):
    db.execute("PRAGMA query_only=ON")
    page_size = db.execute("PRAGMA page_size").fetchone()[0]
    pages = db.execute("PRAGMA page_count").fetchone()[0]
    require(pages > 0 and pages * page_size == size, "geometry")
    require(db.execute("PRAGMA integrity_check").fetchmany(2) == [("ok",)], "integrity")
    require(db.execute("PRAGMA foreign_key_check").fetchone() is None, "foreign_keys")
    return page_size


def restore(stream, size, unchanged):
    # Only the already authenticated, closed, private snapshot is eligible.
    fd = stream.fileno()
    header = os.pread(fd, 100, 0)
    require(header.startswith(MAGIC) and header[18:20] in (b"\1\1", b"\2\2"), "header")
    base = "/proc/self/fd" if sys.platform == "linux" else "/dev/fd"
    uri = f"file:{base}/{fd}?mode=ro&immutable=1"
    unchanged()
    with closing(sqlite3.connect(uri, uri=True, timeout=0)) as source:
        unchanged()  # A VFS may canonicalize the descriptor path at open.
        configure(source)
        page_size = integrity(source, size)
        with closing(sqlite3.connect(":memory:")) as target:
            configure(target)
            target.execute(f"PRAGMA page_size={page_size}")

            def progress(status, remaining, total):
                require(status in (sqlite3.SQLITE_OK, sqlite3.SQLITE_DONE), "backup")
                require(total * page_size == size, "geometry")
                reserve(0)

            source.backup(target, pages=2048, progress=progress, sleep=0)
            require(integrity(target, size) == page_size, "backup")
    unchanged()


def verify_item(stream, row, snapshot_id, unchanged):
    size = row["size"]
    reserve(size + GIB // 2)
    if row["role"] in DB_ROLES:
        digest = hashlib.sha256()
        remaining = size
        while remaining:
            block = stream.read(min(remaining, 1 << 20))
            require(block, "size")
            digest.update(block)
            remaining -= len(block)
        require(not stream.read(1) and digest.hexdigest() == row["sha256"], "digest")
        restore(stream, size, unchanged)
        return
    # An individual file is the entire restoration unit. Materialize it in
    # private memory, without interpreting paths, unpacking or executing it.
    data = stream.read(size)
    require(len(data) == size and not stream.read(1), "size")
    require(hashlib.sha256(data).hexdigest() == row["sha256"], "digest")
    require(not data.startswith(MAGIC), "role")
    if row["role"] == "offline":
        marker = decode(data)
        require(set(marker) == {"snapshot_id", "closed", "offline", "collection", "live"}
                and marker["snapshot_id"] == snapshot_id and marker["closed"] is True
                and marker["offline"] is True and marker["collection"] is False
                and marker["live"] is False, "offline")


def audit(root, payload, items):
    listing(payload, items.keys())
    device = os.fstat(root).st_dev
    require(os.fstat(payload).st_dev == device, "device")
    result, identities = {}, set()
    for key, row in items.items():
        s = state(payload, key)
        result[key] = private(s)
        require(s.st_size == row["size"], "size")
        require(s.st_dev == device and s.st_ino not in identities, "alias")
        identities.add(s.st_ino)
    return result


def install(root, code):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with os.fdopen(os.open("rollback.py", flags, 0o600, dir_fd=root), "wb") as stream:
        require(stream.write(code) == len(code), "install")
        stream.flush()
        os.fsync(stream.fileno())
    os.fsync(root)


def run(root, payload, seal):
    layout = {"inventory.json", "payload"}
    root_before = private(os.fstat(root), True)
    payload_before = private(os.fstat(payload), True)
    cwd = os.getcwd()
    verifier_pin = os.environ["RECOVERY_VERIFIER_SHA256"]
    inventory_pin = os.environ["RECOVERY_INVENTORY_SHA256"]
    if seal:
        require(os.path.isabs(__file__) and os.path.basename(__file__) == "rollback.py", "cli")
        with directory(os.path.dirname(__file__)) as trusted:
            _, code = control(trusted, "rollback.py", verifier_pin, 1 << 18)
    else:
        require(os.path.abspath(__file__) == cwd + "/rollback.py", "cli")
        layout.add("rollback.py")
        script_before, _ = control(root, "rollback.py", verifier_pin, 1 << 18)
    listing(root, layout)
    manifest_before, raw = control(root, "inventory.json", inventory_pin, 8 << 20)
    snapshot_id, items, daily_count = inventory(raw, cwd)
    files = audit(root, payload, items)

    def unchanged(key=None):
        require(stamp(os.fstat(root)) == root_before and os.getcwd() == cwd, "race")
        require(stamp(state(root, "payload")) == payload_before, "race")
        require(stamp(state(root, "inventory.json")) == manifest_before, "race")
        if key is not None:
            require(stamp(state(payload, key)) == files[key], "race")
        if not seal:
            require(stamp(state(root, "rollback.py")) == script_before, "race")

    restored = 0
    for key, row in items.items():
        unchanged()
        with reading(payload, key, files[key]) as stream:
            verify_item(stream, row, snapshot_id, lambda key=key: unchanged(key))
        restored += row["role"] in DB_ROLES
    require(audit(root, payload, items) == files, "race")
    unchanged()
    if seal:
        install(root, code)
        layout.add("rollback.py")
        control(root, "rollback.py", verifier_pin, 1 << 18)
        require(audit(root, payload, items) == files and
                stamp(state(root, "payload")) == payload_before and
                stamp(state(root, "inventory.json")) == manifest_before, "race")
    listing(root, layout)
    return "SEALED" if seal else f"CHECKED sqlite={restored} files={len(items)} daily={daily_count}"


def _command():
    try:
        require(sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode, "cli")
        require(sys.argv[1:] in (["--seal"], ["--check"]), "cli")
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        signal.signal(signal.SIGALRM, signal.SIG_DFL)
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGALRM})
        signal.alarm(MAX_SECONDS)
        deadline = time.monotonic() + MAX_SECONDS
        reserve(GIB // 2)
        with directory(os.getcwd()) as root:
            payload = os.open("payload", DIR_FLAGS, dir_fd=root)
            try:
                status = run(root, payload, sys.argv[1] == "--seal")
            finally:
                os.close(payload)
        require(time.monotonic() < deadline, "deadline")
        print(status)
        return 0
    except Refused as exc:
        print("FAIL", exc, file=sys.stderr)
    except (Exception, KeyboardInterrupt):
        print("FAIL verification", file=sys.stderr)
    return 1


if __name__ == "__main__":
    if sys.platform != "linux" or os.getuid() != 0 or os.geteuid() != 0:
        sys.exit("FAIL operator")
    sys.exit(_command())
