"""Offline v1/v2 and shutdown-only checks. Authenticate externally before executing."""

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
from datetime import date, datetime, timezone
from typing import NamedTuple
from zoneinfo import ZoneInfo


GIB = 1 << 30
MAX_FILES = 8192
MAX_SECONDS = 1800
DIR_FLAGS = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
DB_ROLES = {"sqlite", "pilot_a", "pilot_b", "legacy_db"}
DERIVED = {"metadata", "pin", "acl", "link", "offline"}
FIXED = dict(sqlite=24, pilot_a=1, pilot_b=1, legacy_db=67, legacy_file=72,
             helper=92, reverse=1, offline=1)
V2_FIXED = dict(FIXED, legacy_db=69, legacy_file=75)
V2_PINS = {key: f"RECOVERY_{key.upper()}_SHA256"
           for key in ("w0b", "baseline", "inspector", "timer")}
ENTRY_PINS = {key: f"RECOVERY_ENTRY_{key.upper()}_SHA256"
              for key in ("auth", "w0b", "baseline", "pair", "triple", "map", "cut", "app")}
ENTRY = "ENTRY_ONLY/1"
MAX_INT = 2**63 - 1
LOCAL = "Europe/Bratislava"
HISTORY = ["2026-12-25", "2026-12-26", "2026-12-27"]
DAY = "2026-12-28"
APP_ID = 0x42545452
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


def canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode()


def number(value, maximum):
    return type(value) is int and 0 <= value <= maximum


def is_digest(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value)


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


class Authority:
    """Custodian consumes the nonce externally, keeps this regular file revocable."""

    def __init__(self):
        begin = time.monotonic_ns()
        self.entered = time.time_ns() // 1000
        allowed = {"RECOVERY_VERIFIER_SHA256", "RECOVERY_INVENTORY_SHA256", *ENTRY_PINS.values()}
        require(sys.argv[1:] == ["--check"] and os.environ.get("RECOVERY_PURPOSE") == "ENTRY_ONLY"
                and {k for k in os.environ if k.startswith("RECOVERY_")} == allowed | {"RECOVERY_PURPOSE"}
                and all(is_digest(os.environ[k]) for k in allowed), "authority")
        self.pins = {k: os.environ[n] for k, n in ENTRY_PINS.items()}
        self.stamp = private(os.fstat(0))
        raw = self.read()
        auth = decode(raw)
        allowed.remove(ENTRY_PINS["auth"])
        self.start, self.end = auth["start_us"], auth["expires_us"]
        origin = auth["start_mono_ns"]
        self.snapshot = auth["snapshot_id"]
        expected = dict(purpose="ENTRY_ONLY", authority="SHUTDOWN_ONLY", command="rollback.py --check",
                        root=os.getcwd(), snapshot_id=self.snapshot, nonce=auth["nonce"],
                        start_us=self.start, expires_us=self.end, start_mono_ns=origin,
                        pins={k: os.environ[k] for k in allowed})
        require(raw == canonical(expected) and re.fullmatch("[a-f0-9]{32}", auth["nonce"])
                and number(self.start, MAX_INT) and number(self.end, MAX_INT)
                and self.start <= self.entered < self.end <= self.start + 900_000_000
                and number(origin, begin), "authority")
        self.deadline = min(begin + (self.end - self.entered) * 1000, origin + (self.end - self.start) * 1000)
        self.last = self.entered
        self.check()
        signal.setitimer(signal.ITIMER_REAL, max(1, self.deadline-time.monotonic_ns()) / 1e9)

    def read(self):
        s = os.fstat(0)
        require(stamp(s) == self.stamp and s.st_gid == os.getegid()
                and 0 < s.st_size <= 16384, "authority")
        raw = os.pread(0, s.st_size+1, 0)
        require(len(raw) == s.st_size and hashlib.sha256(raw).hexdigest() == self.pins["auth"]
                and stamp(os.fstat(0)) == self.stamp, "authority")
        return raw

    def check(self):
        self.read()
        now = time.time_ns() // 1000
        require(self.last <= now < self.end and time.monotonic_ns() < self.deadline, "authority")
        self.last = now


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


class Backup(NamedTuple):
    day: str
    db: dict
    checksum: dict
    meta: dict | None
    source: dict
    created_us: int | None


def check_evidence(doc, items, authority):
    """Verify the externally approved projections and their source evidence."""
    if authority:
        pins = authority.pins
        groups = ("pair", "triple")
        keys = ("baseline", *groups, "map", "cut", "app")
    else:
        pins = {key: os.environ[name] for key, name in V2_PINS.items()}
        groups = ("inspector", "timer")
        keys = ("baseline", *groups)
    for key in keys:
        require(digest(doc[key]) == pins[key], "pin")
    base = doc["baseline"]
    require(set(base) == {"date", "timezone", "items", "daily", "evidence", "schedule"}
            and base["date"] == HISTORY[-1] and base["timezone"] == LOCAL, "baseline")
    # Source evidence is opaque. Its authenticity and interpretation require the
    # independent operator handoff. Never derive any of these pins from the copy.
    digests = Counter(row["sha256"] for row in items.values())
    seen = set()
    refs = [base["evidence"], base["schedule"], *(doc[k]["evidence"] for k in groups)]
    if authority:
        refs.extend(doc["cut"]["proofs"].values())
        refs.extend((doc["app"]["evidence"], doc["app"]["manifest"]))
        refs.extend(f["proof"] for f in doc["map"]["files"].values() if "proof" in f)
    for ref in refs:
        require(set(ref) == {"id", "sha256"} and ref["id"] not in seen, "evidence")
        row = items[ref["id"]]
        require(row["role"] == "metadata" and row["sha256"] == ref["sha256"]
                and digests[row["sha256"]] == 1, "evidence")
        seen.add(row["id"])
    if authority:
        require(seen == {k for k, r in items.items() if r["role"] == "metadata"}, "evidence")
    require(base["evidence"]["sha256"] == pins["w0b"], "pin")
    return pins["baseline"]


def extension(doc, items, authority=None):
    baseline_pin = check_evidence(doc, items, authority)
    base = doc["baseline"]
    pair_doc, triple_doc = ((doc["pair"], doc["triple"]) if authority
                            else (doc["inspector"], doc["timer"]))
    roles = {"legacy_db", "legacy_file", "helper", "reverse"}
    remaining = {k: r for k, r in items.items() if r["role"] in roles}

    def partition(proof, count):
        rows = proof["items"]
        require(type(rows) is list and len(rows) == count, "partition")
        for row in rows:
            # Compare exact JSON types as well (True == 1 in Python).
            require(canonical(remaining.pop(row["id"], None)) == canonical(row), "partition")
        return rows

    expected = {role: FIXED[role] for role in roles}
    frozen = {r["id"]: r for r in partition(base, sum(expected.values()))}
    require(Counter(r["role"] for r in frozen.values()) == expected, "baseline")
    prior = base["daily"]
    check_archive(prior, frozen)
    require([p["date"] for p in prior] == HISTORY
            and (authority or doc["daily"][:2] == prior[1:]), "daily")

    source = next((r for r in items.values()
                   if r["role"] == "sqlite" and r["original"] == pair_doc["source"]), None)
    require(source is not None, "source")
    fields = {"date", "timezone", "source", "snapshot_id", "baseline_sha256",
              "items", "writer", "revision", "evidence"}
    if authority:
        fields.add("scheduled")
        producers = ((pair_doc, "unknown", "unknown"), (triple_doc, "unknown", "unknown"))
    else:
        producers = ((pair_doc, "inspector", "ad37de08e4dbf666de8a57cb6d772682dfa7c59b"),
                     (triple_doc, "surebet-server-bettracker-backup.timer", "67f7d55f6ca09331488c68fc9f65c6267cf3643e"))
    for proof, writer, revision in producers:
        require(set(proof) == (fields | {"created_us"} if proof is triple_doc else fields)
                and (not authority or proof["scheduled"] == "unknown")
                and proof["writer"] == writer and proof["revision"] == revision
                and proof["snapshot_id"] == doc["snapshot_id"] and proof["source"] == source["original"]
                and proof["baseline_sha256"] == baseline_pin
                and proof["timezone"] == LOCAL and proof["date"] == DAY, "addition" if authority else "writer")

    pair, triple = partition(pair_doc, 2), partition(triple_doc, 3)
    require(not remaining, "partition")
    for group in (pair, triple):
        db = group[0]
        require(db["role"] == "legacy_db", "archive")
        for row, suffix in zip(group[1:], (".sha256", ".meta.json")):
            require(row["role"] == "legacy_file" and row["original"] == db["original"] + suffix,
                    "archive")
    folder = os.path.dirname(pair[0]["original"])
    for row in items.values():
        if row["role"] in {"legacy_db", "legacy_file"}:
            require(os.path.dirname(row["original"]) == folder, "archive")
        elif row["original"] and row["role"] != "helper":
            require(not row["original"].casefold().startswith(folder.casefold() + "/"), "archive")
    if not authority:
        last = doc["daily"][-1]
        require(last["date"] == DAY and last["db"] == triple[0]["id"]
                and last["meta"] == triple[2]["id"], "daily")
    us = triple_doc["created_us"]
    require(number(us, 2**63 - 1), "daily")
    local = datetime.fromtimestamp(us // 1_000_000, ZoneInfo(LOCAL))
    require(local.isoformat() == "2026-12-28T03:19:05+01:00", "daily")
    if authority:
        # A local date encoded at midnight is not a publication timestamp.
        mtime = pair[0]["mtime_ns"] // 1000
        require(datetime.fromtimestamp(mtime // 1_000_000, ZoneInfo(LOCAL)).date().isoformat() == DAY
                and mtime <= us <= doc["cut"]["quiet_us"], "daily")
    paths = {r["original"]: r for r in frozen.values() if r["role"] == "legacy_file"}
    backups = [Backup(DAY, *pair, None, source, None), Backup(DAY, *triple, source, us)]
    for point in prior:
        db = frozen[point["db"]]
        backups.append(Backup(point["date"], db, paths[db["original"] + ".sha256"],
                              frozen[point["meta"]], source, None))
    require(all(b.checksum["size"] <= 65536 and (not b.meta or b.meta["size"] <= 65536)
                for b in backups), "size")
    return backups


def inventory(data, root, authority=None):
    doc = decode(data)
    fields = {"version", "root", "snapshot_id", "counts", "items", "daily"}
    version = doc["version"]
    require(doc["root"] == root)
    if authority:
        require(version == ENTRY and doc["snapshot_id"] == authority.snapshot, "authority")
        fields.remove("daily")
        fields.update(("baseline", "pair", "triple", "map", "cut", "app"))
        fixed = V2_FIXED
    elif type(version) is int and version == 1:
        require(not any(name in os.environ for name in V2_PINS.values()), "pin")
        fixed = FIXED
    else:
        require(type(version) is int and version == 2)
        fields.update(("baseline", "inspector", "timer"))
        fixed = V2_FIXED
    require(set(doc) == fields)
    require(re.fullmatch("[a-f0-9]{32}", doc["snapshot_id"]))
    counts = doc["counts"]
    require(REQUIRED <= counts.keys() <= REQUIRED | {"artifact"})
    require(all(number(n, MAX_FILES) and n > 0 for n in counts.values()))
    require(all(counts[k] == n for k, n in fixed.items()))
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
    daily_count = check_archive(doc["baseline"]["daily"] if authority else doc["daily"], items)
    backups = extension(doc, items, authority) if authority or version == 2 else []
    return doc["snapshot_id"], items, daily_count, backups, doc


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


def tracker_state(db, journal):
    """Read the fields recorded by the two producers from the restored image."""
    require(db.execute("PRAGMA application_id").fetchone() == (APP_ID,) and
            db.execute("PRAGMA user_version").fetchone() == (2,), "tracker")
    tables = {r[1] for r in db.execute("PRAGMA main.table_list") if r[2] == "table"}
    require({"events", "control"} <= tables, "tracker")
    count, first, seq = db.execute(
        "SELECT COUNT(*), MIN(seq), COALESCE(MAX(seq), 0) FROM events"
    ).fetchone()
    require(type(seq) is int and count == seq and (not count or first == 1), "tracker")
    rows = db.execute("SELECT id, stopped, version, restore_pending FROM control").fetchmany(2)
    require(len(rows) == 1, "tracker")
    key, stopped, version, pending = rows[0]
    require(key == 1 and stopped in (0, 1) and pending in (0, 1) and number(version, 2**63 - 1),
            "tracker")
    return seq, dict(stopped=bool(stopped), version=version, restore_pending=bool(pending)), journal


def check_cut(doc, auth):
    cut, app = doc["cut"], doc["app"]
    require(set(cut) == {"snapshot_id", "map_sha256", "window_us", "quiet_us", "captured_us",
                         "confirmed_us", "ram_pending", "in_flight", "automatic_writers",
                         "manual_writers", "live", "proofs", "inactive_artifact",
                         "replays_sha256", "review_sha256", "registry_sha256"}
            and cut["snapshot_id"] == auth.snapshot and cut["map_sha256"] == auth.pins["map"]
            and set(cut["proofs"]) == {"before", "after", "barrier", "drain", "pilot", "ledger",
                                       "archive", "review", "state", "artifact", "quarantine"}
            and cut["live"] is False
            and all(number(cut[k], 0) for k in ("ram_pending", "in_flight", "automatic_writers",
                                                "manual_writers")), "cut")
    times = (cut["window_us"], cut["quiet_us"], cut["captured_us"], app["started_us"],
             app["finished_us"], cut["confirmed_us"])
    require(all(number(t, MAX_INT) for t in times) and times[0] == auth.start
            and all(a < b for a, b in zip(times, times[1:])) and times[-1] <= auth.entered, "cut")
    require(set(app) == {"snapshot_id", "source", "cut_sha256", "started_us", "finished_us",
                         "manifest", "backup", "code", "restore", "restored_sha256", "journal_verified", "evidence"}
            and app["snapshot_id"] == auth.snapshot and app["cut_sha256"] == auth.pins["cut"]
            and set(app["code"]) == {"backup", "restore", "journal"} and all(map(is_digest, app["code"].values()))
            and app["journal_verified"] is True and is_digest(app["restored_sha256"]), "app")


def source_map(doc, items, source):
    m, counts, cut = doc["map"], doc["counts"], doc["cut"]
    require(set(m) == {"snapshot_id", "graph", "files", "acl", "links", "pin", "directories", "symlinks"}
            and m["snapshot_id"] == doc["snapshot_id"] and counts["config"] == 412
            and counts.get("artifact") == 1 and counts["history"] + counts["learned"] == 52, "map")
    for label, role in (("links", "link"), ("pin", "pin"), ("acl", "acl")):
        row = items[m[label]["id"]]
        require(counts[role] == 1 and row["role"] == role
                and m[label] == dict(id=row["id"], sha256=row["sha256"]), "map")
    graph = m["graph"]
    require(set(graph) == {"tracker", "history", "pending", "registry", "review", "pilots"}
            and graph["tracker"] == source["id"] and type(graph["pilots"]) is list
            and 1 <= len(graph["pilots"]) <= 2, "graph")
    graph_ids = {v: k for k, v in graph.items() if k != "pilots"}
    require(len(graph_ids) == 5 and all(items[k]["role"] == "sqlite" for k in graph_ids), "graph")
    for pair in graph["pilots"]:
        require(set(pair) == {"state", "journal"}, "graph")
        for label, key in pair.items():
            require(key not in graph_ids and items[key]["role"] in {"sqlite", "pilot_a", "pilot_b"}, "graph")
            graph_ids[key] = label
    require(all(k in graph_ids for k, r in items.items() if r["role"] in ("pilot_a", "pilot_b")), "graph")

    files = m["files"]
    require(len(files) == 728 and files.keys() == {k for k, r in items.items() if r["original"]}, "map")
    paths = {items[k]["original"].casefold() for k in files}
    aliases, identities = 0, set()
    for key, f in files.items():
        row = items[key]
        fields = {"device", "inode", "aliases", "nlink", "row_sha256", "acl_sha256"}
        if row["role"] in DB_ROLES:
            fields.add("schema_sha256")
            require(is_digest(f["schema_sha256"]), "map")
            if row["role"] != "legacy_db":
                fields.update(("proof", "from_us", "to_us", "method", "page_size"))
                require(number(f["from_us"], MAX_INT) and number(f["to_us"], MAX_INT)
                        and cut["quiet_us"] <= f["from_us"] < f["to_us"] <= cut["captured_us"], "cut")
        if row["role"] == "artifact":
            require(row["size"] == 0 and cut["inactive_artifact"] == dict(id=key, sha256=row["sha256"]), "map")
        identity = (f["device"], f["inode"])
        require(set(f) == fields and f["row_sha256"] == digest(row) and is_digest(f["acl_sha256"])
                and all(number(x, 2**64-1) for x in identity) and f["inode"] > 0
                and identity not in identities and type(f["aliases"]) is list
                and number(f["nlink"], MAX_FILES) and f["nlink"] == len(f["aliases"]) + 1, "map")
        identities.add(identity)
        if f["aliases"]:
            require(row["role"] == "config", "map")
            aliases += 1
            for path in f["aliases"]:
                original_path(path, doc["root"])
                require(path.casefold() not in paths, "map")
                paths.add(path.casefold())
    require(aliases == 46, "map")
    dirs, resolved = set(), set()
    for label, n in (("directories", 59), ("symlinks", 122)):
        require(type(m[label]) is list and len(m[label]) == n, "map")
        for rec in m[label]:
            path = rec["path"]
            original_path(path, doc["root"])
            fields = {"path", "uid", "gid", "mode", "mtime_ns", "acl_sha256"}
            if label == "directories":
                dirs.add(path)
            else:
                fields.update(("target", "resolved"))
                target, dest = rec["target"], rec["resolved"]
                require(isinstance(target, str) and target and target.isprintable()
                        and len(target.encode()) < 4096 and "\\" not in target, "map")
                # Only leading relative parent steps. Do not normalize away an
                # intermediate file or symlink traversal (e.g. link/../file).
                parts = target.removeprefix("/").split("/")
                up = 0
                while up < len(parts) and parts[up] == "..":
                    up += 1
                require(up <= (0 if target.startswith("/") else path.count("/")-1)
                        and all(p not in ("", ".", "..") for p in parts[up:]), "map")
                expected = dest if dest in dirs else items[dest]["original"] if dest in files else None
                require(expected and os.path.normpath(os.path.join(os.path.dirname(path), target)) == expected,
                        "map")
                resolved.add(expected)
            require(set(rec) == fields and path.casefold() not in paths
                    and all(number(rec[k], 2**32-2) for k in ("uid", "gid"))
                    and re.fullmatch("0[0-7]{3}", rec["mode"]) and is_digest(rec["acl_sha256"])
                    and number(rec["mtime_ns"], MAX_INT), "map")
            paths.add(path.casefold())
    require(len(resolved) == 104, "map")
    leaves = paths - {d.casefold() for d in dirs}
    for path in paths:
        parent = os.path.dirname(path)
        while parent != "/":
            require(parent not in leaves, "map")
            parent = os.path.dirname(parent)
    return graph_ids


def capture(row, f, raw, identities):
    """Bind the capture receipt to the original identity and the final closed image."""
    data = decode(raw)
    src = data["source"]
    expected = dict(device=f["device"], inode=f["inode"], uid=row["uid"], gid=row["gid"],
                    mtime_ns=row["mtime_ns"], permissions=int(row["mode"], 8))
    require(data["status"] == "ok" and number(data["rc"], 0) and data["integrity_check"] == "ok"
            and number(data["foreign_key_errors"], 0) and data["sha256"] == row["sha256"]
            and canonical({k: src[k] for k in expected}) == canonical(expected)
            and number(data["output"]["bytes"], GIB) and data["output"]["bytes"] == row["size"]
            and number(data["page_size"], 65536) and data["page_size"] == f["page_size"]
            and number(data["page_count"], GIB) and data["page_count"] * data["page_size"] == row["size"],
            "capture")
    if f["method"] in ("closed", "collection_audit"):
        require(data["mode"] == ("CLOSED" if f["method"] == "closed" else "DELETE")
                and data["sidecars"] == {} and canonical(data["source_after"]) == canonical(src)
                and src["bytes"] == row["size"], "capture")
        if f["method"] == "collection_audit":
            require(row["uid"] == row["gid"] == 0 and row["mode"] == "0600", "capture")
    else:
        require(f["method"] == "sqlite_snapshot" and row["uid"] > 0 and row["gid"] > 0
                and data["mode"] in ("DELETE", "WAL"), "capture")
        sides = data["sidecars"]
        require(set(sides) == ({"wal", "shm"} if data["mode"] == "WAL" else set()), "capture")
        for side in sides.values():
            identity = (side["device"], side["inode"])
            require(number(identity[0], 2**64-1) and number(identity[1], 2**64-1) and identity[1]
                    and identity not in identities and side["uid"] == row["uid"] and side["gid"] == row["gid"],
                    "capture")
            identities.add(identity)


def verify_ledger(db):
    """Validate the personal v2 journal, including the constraints checked by journal.verify."""
    tables = {r[1] for r in db.execute("PRAGMA main.table_list") if r[2] == "table"}
    require(set("control accounts policies operations plans tickets holds attempts commands events entries "
                "reviews payments legacy_map migration_receipt".split()) <= tables, "ledger")
    triggers = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
    require(all(f"{table}_no_{op}" in triggers for table in
                ("commands", "events", "entries", "policies", "plans", "migration_receipt")
                for op in ("update", "delete")), "ledger")
    receipt = db.execute("SELECT id,source_kind,source_sha256,created_us,report,report_sha256 "
                         "FROM migration_receipt").fetchmany(2)
    require(len(receipt) == 1, "ledger")
    key, kind, source, created, text, sha = receipt[0]
    report = decode(text.encode())
    require(key == 1 and is_digest(source) and hashlib.sha256(text.encode()).hexdigest() == sha
            and report["source_sha256"] == source and report["source_kind"] == kind
            and number(report["created_us"], MAX_INT) and report["created_us"] == created, "ledger")
    for sql in (
        "SELECT 1 FROM events WHERE reverses >= seq",
        """SELECT 1 FROM tickets t LEFT JOIN attempts a ON a.ticket=t.id
           WHERE t.submission IN ('attempted','intent_recorded') AND a.ticket IS NULL
           OR t.submission='accepted' AND (t.accepted_minor <= 0 OR t.accepted_minor IS NULL
           OR t.accepted_us IS NULL OR t.external_id IS NULL OR t.accepted_odds IS NULL)""",
        """SELECT 1 FROM accounts a LEFT JOIN entries e ON a.id=e.account GROUP BY a.id
           HAVING COALESCE(SUM(e.held),0)<>COALESCE((SELECT SUM(h.amount) FROM holds h JOIN tickets t
           ON t.id=h.ticket WHERE t.account=a.id),0) OR SUM(e.open_cost)<0 OR SUM(e.held)<0
           OR MAX(ABS(SUM(e.cash)),SUM(e.open_cost),SUM(e.held),ABS(SUM(e.cash-e.held)))>9007199254740991""",
        """SELECT 1 FROM tickets t LEFT JOIN entries e ON t.id=e.ticket LEFT JOIN holds h ON t.id=h.ticket
           GROUP BY t.id HAVING COALESCE(SUM(e.held),0)<>COALESCE(h.amount,0) OR SUM(e.open_cost)<0
           OR MAX(e.account<>t.account) OR SUM(e.open_cost)>COALESCE(t.accepted_minor,0)""",
    ):
        require(db.execute(sql + " LIMIT 1").fetchone() is None, "ledger")
    return sha


def journal_prefix(db, receipt, boundaries):
    """Stream ordered insert-only records. Retain one digest per requested event boundary."""
    h = hashlib.sha256(receipt.encode())
    result = {0: h.hexdigest()} if 0 in boundaries else {}
    entries = iter(db.execute("SELECT * FROM entries ORDER BY seq,line"))
    entry = next(entries, None)
    for n, event in enumerate(db.execute(
            "SELECT e.*,c.* FROM events e JOIN commands c USING(request_id) ORDER BY e.seq"), 1):
        require(event[0] == n, "ledger")
        h.update(canonical(["event", event]) + b"\n")
        while entry and entry[0] == n:
            h.update(canonical(["entry", entry]) + b"\n")
            entry = next(entries, None)
        if n in boundaries:
            result[n] = h.hexdigest()
    require(entry is None and result.keys() == boundaries, "ledger")
    return result


def application(doc, source, state, sidecar):
    app = doc["app"]
    seq, control, _ = state
    report = app["restore"]
    require(app["source"] == dict(id=source["id"], sha256=source["sha256"])
            and is_digest(report["sha256"]) and number(report["size"], GIB) and report["size"]
            and app["restored_sha256"] not in (report["sha256"], source["sha256"]), "app")
    data = decode(sidecar)
    require(sidecar == canonical(app["backup"]) and number(data["size"], GIB) and data["size"]
            and sidecar == canonical(dict(
        sha256=report["sha256"], size=data["size"], last_seq=seq, application_id=APP_ID, user_version=2)),
        "app")
    expected = dict(sha256=report["sha256"], backup_last_seq=seq, last_seq=seq+1,
                    control_version=control["version"]+1, size=report["size"], user_version=2,
                    application_id=APP_ID, stopped=True, restore_pending=True)
    require(canonical(report) == canonical(expected), "app")


def check_producer(backup, observed, *, entry=False):
    """Only the deployed ad37de08 pair and 67f7d55f triplet wire formats."""
    db = backup.db
    seq, control, journal = observed[db["id"]]
    path = db["original"]
    name = os.path.basename(path)
    checksum = observed[backup.checksum["id"]]
    report = dict(sha256=db["sha256"], size=db["size"], last_seq=seq,
                  user_version=2, application_id=APP_ID)
    zone = ZoneInfo(LOCAL)
    if backup.meta is None:
        midnight = datetime.fromisoformat(backup.day).replace(tzinfo=zone)
        day_us = int(midnight.timestamp()) * 1_000_000
        uuid4 = r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
        require(re.fullmatch(rf"bettracker-{day_us}-{uuid4}\.sqlite", name)
                and journal == b"\2\2" and checksum == canonical(report), "manifest" if entry else "inspector")
        return

    reason = "manifest" if entry else "timer"
    us = decode(checksum)["created_us"]
    require(number(us, 2**63 - 1) and (backup.created_us is None or us == backup.created_us),
            reason)
    utc = datetime.fromtimestamp(us // 1_000_000, timezone.utc)
    stamp = utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    prefix = f"bettracker-{utc:%Y%m%dT%H%M%SZ}-seq{seq}-"
    require(utc.astimezone(zone).date().isoformat() == backup.day and journal == b"\1\1"
            and re.fullmatch(prefix + r"[0-9a-f]{8}\.sqlite3", name), reason)
    report.update(created_us=us, created_at=stamp, size_bytes=db["size"], schema_version=2, seq=seq)
    require(checksum == canonical(report) + b"\n", reason)
    common = dict(filename=name, backup_path=path, manifest_path=backup.checksum["original"],
                  verified_at=stamp, verified_at_us=us, sha256=db["sha256"],
                  sha256_prefix=db["sha256"][:12], size_bytes=db["size"], seq=seq,
                  last_seq=seq, schema_version=2, application_id=APP_ID)
    checks = dict.fromkeys(("path", "no_sidecars", "manifest", "size", "sha256", "restore_stage",
                            "sqlite_integrity", "foreign_keys", "schema", "ledger_continuity"), True)
    verification = dict(**common, ok=True, checks=checks, immutable_open=True,
                        expected_sha256=db["sha256"], sidecars_found=[], error_codes=[], errors=[],
                        journal_rows=seq, control=control)
    meta = dict(**common, format_version=1, verified=True, created_at=stamp, created_us=us,
                source_db_name=os.path.basename(backup.source["original"]), journal_mode="delete",
                verify_result=verification)
    require(observed[backup.meta["id"]] == canonical(meta) + b"\n", reason)
    if backup.created_us is not None:
        # The current capture follows the pinned timer on the same insert-only ledger.
        source_seq, _, _ = observed[backup.source["id"]]
        require(source_seq >= seq, "source")


def index_rows(rows, reason):
    """Bound the cross-image projections; never serialize them to disk or stdout."""
    result = {}
    length = 0
    for key, *values in rows:
        length += len(canonical([key, *values]))
        require(key and key not in result and len(result) < 100_000 and length <= 16 << 20, reason)
        result[key] = tuple(values)
    return result


def pilot_state(db):
    require(db.execute("SELECT id,live_enabled,active_attempt_id FROM pilot_config").fetchmany(2)
            == [(1, 0, None)], "pilot")
    attempts = index_rows(db.execute(
        "SELECT attempt_id,execution_id,mode,status,execution_state,finished_at,leg1_bt_op_id,"
        "leg1_bt_ticket_id,leg1_ticket_id,leg2_ticket_id FROM pilot_attempts"), "pilot")
    for attempt_id, op in db.execute("SELECT attempt_id,ledger_op_id FROM pilot_decisions "
                                     "WHERE ledger_op_id IS NOT NULL"):
        require(attempt_id in attempts and op and attempts[attempt_id][5] == op, "pilot")
    intents = index_rows(db.execute(
        "SELECT intent_id,attempt_id,phase,outcome FROM pilot_submit_intents"), "pilot")
    return attempts, intents


def pilot_journal(db):
    executions = index_rows(db.execute("SELECT execution_id,state,version FROM executions"), "pilot")
    states = set("PLANNED LEG1_SUBMITTING LEG1_CONFIRMED LEG1_CAPPED LEG1_REJECTED LEG1_UNCERTAIN "
                 "LEG2_RECALC LEG2_REJECTED_STORNO_NEEDED LEG2_SUBMITTING LEG2_UNCERTAIN HEDGED "
                 "STORNO_SUBMITTING STORNO_UNCERTAIN STORNO_CONFIRMED ABORTED".split())
    last = {}
    for key, before, after, at in db.execute(
            "SELECT execution_id,from_state,to_state,recorded_at FROM journal_entries ORDER BY seq"):
        state, version, previous = last.get(key, (None, 0, 0))
        require(key in executions and before == state and after in states and at >= previous
                and (version or after == "PLANNED"), "pilot")
        last[key] = after, version + 1, at
    require(executions == {k:v[:2] for k, v in last.items()}, "pilot")
    require(db.execute("SELECT 1 FROM intents WHERE resolved_seq IS NULL OR resolved_seq<=created_seq "
                       "LIMIT 1").fetchone() is None, "pilot")
    intents = index_rows(db.execute(
        """SELECT i.intent_id,i.execution_id,i.phase,i.status,a.execution_id,b.execution_id,a.to_state
           FROM intents i LEFT JOIN journal_entries a ON i.created_seq=a.seq
           LEFT JOIN journal_entries b ON i.resolved_seq=b.seq"""), "pilot")
    for execution, phase, status, start, end, created in intents.values():
        require(execution in executions and start == execution == end
                and created == phase + "_SUBMITTING"
                and status in ("CONFIRMED", "REJECTED", "RECONCILED", "CAPPED"), "pilot")
    return executions, intents


def ledger_links(db):
    links = {}
    for ticket, op, parent, ext, native, submission in db.execute(
            "SELECT t.id,o.id,o.parent,t.external_id,t.native,t.submission FROM tickets t "
            "JOIN operations o ON t.op=o.id"):
        conditions = decode(native.encode()).get("conditions", "")
        if isinstance(conditions, str) and conditions.startswith("pilot"):
            parts = conditions.split("|")
            require(len(parts) >= 3 and parts[0] == "pilot" and parts[1].startswith("attempt=")
                    and parts[1][8:] and submission == "accepted" and ext and ticket not in links
                    and len(links) < 100_000, "pilot")
            links[ticket] = (parts[1][8:], op, parent, ext)
    proofs = {}
    for kind, ticket, op, data in db.execute(
            "SELECT kind,ticket,op,data FROM events WHERE kind GLOB 'pilot_*' ORDER BY seq"):
        require(ticket in links and links[ticket][1] == op, "pilot")
        if kind in ("pilot_postponed", "pilot_settlement"):
            continue
        evidence = decode(data.encode())
        attempt, _, parent, external = links[ticket]
        require(evidence["audit_attempt_id"] == attempt and (kind, attempt) not in proofs, "pilot")
        if kind == "pilot_meta":
            require(parent is None and evidence["phase"] == "LEG1" and evidence["external_id"] == external,
                    "pilot")
        elif kind == "pilot_arb_complete":
            first = evidence["leg1_bt_ticket_id"]
            require(parent and parent == evidence["leg1_op_id"] and parent != op
                    and links.get(first) == (attempt, parent, None, evidence["leg1_external_id"])
                    and (evidence["leg2_op_id"], evidence["leg2_bt_ticket_id"], evidence["leg2_external_id"])
                    == (op, ticket, external), "pilot")
        elif kind == "pilot_storno_confirmed":
            require(parent is None and evidence["cancellation_ref"] and evidence["ledger_refund_ref"]
                    and evidence["cancellation_ref"] != evidence["ledger_refund_ref"], "pilot")
        else:
            raise Refused("pilot")
        proofs[kind, attempt] = ticket
    return links, proofs


def compare_pilots(pairs, observed, ledger):
    links, proofs = ledger
    seen = set()
    tickets = {}
    for ticket, (attempt, op, parent, ext) in links.items():
        require((attempt, ext) not in tickets, "pilot")
        tickets[attempt, ext] = ticket, op, parent
    for pair in pairs:
        attempts, submits = observed[pair["state"]]
        executions, intents = observed[pair["journal"]]
        phases = {}
        for key, (attempt, phase, outcome) in submits.items():
            require(attempt in attempts and key in intents and (attempt, phase) not in phases, "pilot")
            execution, leg, status, *_ = intents.pop(key)
            require((execution, leg) == (attempts[attempt][0], phase) and phase in ("LEG1", "LEG2")
                    and (outcome, status) in {("ACCEPTED", "CONFIRMED"), ("REJECTED", "REJECTED"),
                                              ("ACCEPTED", "RECONCILED")}, "pilot")
            phases[attempt, phase] = outcome
        for attempt, (exe, mode, status, state, finished, op, ticket, ext1, ext2) in attempts.items():
            require(attempt not in seen and finished is not None and exe in executions
                    and executions.pop(exe)[0] == state and mode in ("LIVE", "DRY_RUN")
                    and status in ("DRY_RUN_COMPLETE", "ABORTED", "FAILED", "HEDGED", "STORNO_CONFIRMED"),
                    "pilot")
            seen.add(attempt)
            if status in ("HEDGED", "STORNO_CONFIRMED"):
                require(mode == "LIVE" and status == state and op and ticket and ext1
                        and phases.get((attempt, "LEG1")) == "ACCEPTED"
                        and tickets.pop((attempt, ext1), None) == (ticket, op, None)
                        and proofs.pop(("pilot_meta", attempt), None) == ticket,
                        "pilot")
                if status == "HEDGED":
                    second = tickets.pop((attempt, ext2), None)
                    require(ext2 and phases.get((attempt, "LEG2")) == "ACCEPTED" and second
                            and second[2] == op and proofs.pop(("pilot_arb_complete", attempt), None) == second[0],
                            "pilot")
                else:
                    require(ext2 is None and proofs.pop(("pilot_storno_confirmed", attempt), None) == ticket
                            and any(v[:2] == (exe, "STORNO") and v[2] in ("CONFIRMED", "RECONCILED")
                                    for v in intents.values()), "pilot")
                    intents = {k:v for k, v in intents.items() if v[:2] != (exe, "STORNO")}
            else:
                require(op is None and ticket is None and ext1 is None and ext2 is None
                        and ((mode == "DRY_RUN" and state in ("PLANNED", "ABORTED"))
                             or (state == "ABORTED" and status != "DRY_RUN_COMPLETE"))
                        and phases.get((attempt, "LEG1")) != "ACCEPTED"
                        and (attempt, "LEG2") not in phases, "pilot")
        require(not executions and not intents, "pilot")
    require(not tickets and not proofs, "pilot")


def reviews(db, expected):
    # A missing proposal never proves a decision was withdrawn.
    require(db.execute("SELECT 1 FROM review_audit a LEFT JOIN review_proposal p USING(proposal_id) "
                       "WHERE p.proposal_id IS NULL LIMIT 1").fetchone() is None, "review")
    h = hashlib.sha256()
    decisions = {}
    actions = {"approve": ("approved", "VERIFIED"), "correct": ("corrected", "VERIFIED"),
               "reject": ("rejected", "REJECTED"), "distinct": ("distinct", "REJECTED"),
               "quarantine": ("quarantined", "QUARANTINED"), "revoke": ("revoked", "QUARANTINED")}
    for pid, rev, status, category, action, entity, book, src, sport, raw, when, corrected in db.execute(
            "SELECT proposal_id,decision_revision,status,category,decision,entity_type,bookmaker,source,"
            "sport,native_identifiers_json,decided_at,corrected_canonical FROM review_proposal ORDER BY proposal_id"):
        h.update(canonical([pid, rev, status]) + b"\n")
        if category != "identity" or status in ("pending", "deferred"):
            continue
        require(action in actions and actions[action][0] == status, "review")
        audit = db.execute("SELECT action,old_revision,new_revision,detail_json,at FROM review_audit "
                           "WHERE proposal_id=? AND new_revision=?", (pid, rev)).fetchmany(2)
        require(len(audit) == 1 and audit[0][:3] == ("import:" + action, rev-1, rev)
                and audit[0][4] == when, "review")
        native = decode(raw.encode())
        key = (native.get("kind") or entity, book, src, sport, native.get("native"))
        target = decode(audit[0][3].encode()).get("target_canonical")
        require(key[-1] and key not in decisions and len(decisions) < 100_000
                and (action != "correct" or corrected == target), "review")
        decisions[key] = actions[action][1], target, when
    require(h.hexdigest() == expected, "review")
    return decisions


def registry(db, decisions, expected_digest):
    h = hashlib.sha256()
    for row in db.execute(
            """SELECT m.kind,m.bookmaker,m.source,m.sport,m.native,m.state,m.canonical,m.revision,
                      m.provenance,m.updated_at,b.canonical,b.revoked_at
               FROM mapping_lifecycle m LEFT JOIN verified_binding b
               USING(kind,bookmaker,source,sport,native)
               ORDER BY m.kind,m.bookmaker,m.source,m.sport,m.native"""):
        h.update(canonical(row) + b"\n")
        key = row[:5]
        state, canon, rev, provenance, updated, bound, revoked = row[5:]
        if key not in decisions:
            require(provenance != "manual_review:xlsx_import", "review")
            continue
        expected, target, decided = decisions.pop(key)
        require(rev >= 1 and updated == decided and expected == state, "review")
        if state == "VERIFIED":
            require(target and canon == target == bound and revoked is None, "review")
        else:
            require(bound is None or revoked is not None, "review")
    require(not decisions and h.hexdigest() == expected_digest, "review")


class EntryCheck:
    """Checks on the independently restored images; no SQL or paths from evidence."""

    def __init__(self, doc, auth, items, backups):
        check_cut(doc, auth)
        self.doc, self.items, self.backups = doc, items, backups
        self.source = backups[0].source
        self.labels = source_map(doc, items, self.source)
        self.points = {b.db["id"] for b in backups}
        self.prefixes = {}
        self.manifest = doc["app"]["manifest"]["id"]
        self.captures = {f["proof"]["id"]: k for k, f in doc["map"]["files"].items() if "proof" in f}
        self.companions = {r["original"]:r for r in items.values() if r["role"] == "legacy_file"}
        require(all(r["size"] <= 65536 for r in self.companions.values())
                and items[self.manifest]["size"] <= 65536
                and all(items[k]["size"] <= 65536 for k in self.captures), "size")
        self.saved = {}

    def order(self, key):
        # Dependencies: all five archives precede the ledger, and review precedes registry.
        return {"tracker": 1, "registry": 2}.get(self.labels.get(key), 0)

    def observe(self, key, db, journal):
        schema = db.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name").fetchall()
        require(digest(schema) == self.doc["map"]["files"][key]["schema_sha256"], "schema")
        tables = {r[1] for r in schema if r[0] == "table"}
        label = self.labels.get(key)
        archived = self.items[key]["role"] == "legacy_db"
        if not archived:
            f = self.doc["map"]["files"][key]
            require(number(f["page_size"], 65536) and f["page_size"] == db.execute("PRAGMA page_size").fetchone()[0]
                    and (f["method"] == "closed" or journal == b"\1\1"), "capture")
        for role, table in (("state", "pilot_attempts"), ("journal", "journal_entries"),
                            ("pending", "archive_pending"), ("history", "history_replays"),
                            ("registry", "mapping_lifecycle"), ("review", "review_proposal")):
            require((table in tables) == (role == label), "graph")
        require((db.execute("PRAGMA application_id").fetchone()[0] == APP_ID)
                == (archived or label == "tracker"), "graph")
        cut = self.doc["cut"]
        if archived or label == "tracker":
            state = tracker_state(db, journal)
            seq = state[0]
            receipt = verify_ledger(db)
            if key in self.points:
                self.prefixes[key] = seq, journal_prefix(db, receipt, {seq})[seq]
            if label == "tracker":
                boundaries = {n for n, _ in self.prefixes.values()}
                require(self.prefixes.keys() == self.points and seq >= max(boundaries), "source")
                actual = journal_prefix(db, receipt, boundaries | {seq})
                require(all(actual[n] == h for n,h in self.prefixes.values()), "ledger")
                self.links = ledger_links(db)
            return state
        if label == "state":
            return pilot_state(db)
        if label == "journal":
            return pilot_journal(db)
        if label == "pending":
            require(db.execute("SELECT 1 FROM archive_pending LIMIT 1").fetchone() is None
                    and db.execute("SELECT 1 FROM archive_quarantine LIMIT 1").fetchone() is None, "archive")
        if label == "history":
            h = hashlib.sha256()
            for row in db.execute("SELECT batch_id FROM history_replays ORDER BY batch_id"):
                require(row[0], "archive")
                h.update(canonical(row) + b"\n")
            require(h.hexdigest() == cut["replays_sha256"], "archive")
        if label == "review":
            return reviews(db, cut["review_sha256"])
        if label == "registry":
            registry(db, self.saved[self.doc["map"]["graph"]["review"]], cut["registry_sha256"])

    def finish(self):
        identities = {(f["device"], f["inode"]) for f in self.doc["map"]["files"].values()}
        for key, db in self.captures.items():
            capture(self.items[db], self.doc["map"]["files"][db], self.saved[key], identities)
        ordered = self.backups[2:] + self.backups[:2]
        seqs = [self.prefixes[b.db["id"]][0] for b in ordered]
        require(seqs == sorted(seqs), "daily")
        for key, row in self.items.items():
            if row["role"] != "legacy_db" or key in self.points:
                continue
            checksum = self.companions[row["original"] + ".sha256"]
            side = self.saved[checksum["id"]]
            meta = self.companions.get(row["original"] + ".meta.json")
            if meta:
                us = decode(side)["created_us"]
                require(number(us, MAX_INT), "manifest")
                day = datetime.fromtimestamp(us // 1_000_000, ZoneInfo(LOCAL)).date().isoformat()
                require(day <= HISTORY[-1], "daily")
                check_producer(Backup(day, row, checksum, meta, self.source, None), self.saved, entry=True)
            else:
                require(side == canonical(dict(application_id=APP_ID, user_version=2, size=row["size"],
                                               sha256=row["sha256"], last_seq=self.saved[key][0])), "manifest")
        compare_pilots(self.doc["map"]["graph"]["pilots"], self.saved, self.links)
        application(self.doc, self.source, self.saved[self.source["id"]], self.saved[self.manifest])


def restore(stream, size, unchanged, tracker):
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
            if callable(tracker):
                result = tracker(target, header[18:20])
            else:
                result = tracker_state(target, header[18:20]) if tracker else None
    unchanged()
    return result


def verify_item(stream, row, snapshot_id, unchanged, selected):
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
        return restore(stream, size, unchanged, selected)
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
    return data if selected else None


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


def run(root, payload, seal, authority=None):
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
    snapshot_id, items, daily_count, backups, doc = inventory(raw, cwd, authority)
    files = audit(root, payload, items)
    selected = {row["id"] for b in backups for row in (b.db, b.checksum, b.meta, b.source) if row}
    entry = EntryCheck(doc, authority, items, backups) if authority else None
    observed = entry.saved if entry else {}
    if entry:
        selected.update(k for k, r in items.items() if r["role"] in DB_ROLES | {"legacy_file"})
        selected.add(entry.manifest)
        selected.update(entry.captures)

    def unchanged(key=None):
        require(stamp(os.fstat(root)) == root_before and os.getcwd() == cwd, "race")
        require(stamp(state(root, "payload")) == payload_before, "race")
        require(stamp(state(root, "inventory.json")) == manifest_before, "race")
        if key is not None:
            require(stamp(state(payload, key)) == files[key], "race")
        if not seal:
            require(stamp(state(root, "rollback.py")) == script_before, "race")

    restored = 0
    for key in (sorted(items, key=entry.order) if entry else items):
        row = items[key]
        unchanged()
        if authority:
            authority.check()
        with reading(payload, key, files[key]) as stream:
            inspect = key in selected
            if entry and row["role"] in DB_ROLES:
                def inspect(db, journal, key=key):
                    return entry.observe(key, db, journal)
            result = verify_item(stream, row, snapshot_id, lambda key=key: unchanged(key), inspect)
            if key in selected:
                observed[key] = result
        restored += row["role"] in DB_ROLES
    for backup in backups:
        check_producer(backup, observed, entry=bool(entry))
    if entry:
        entry.finish()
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
    if entry:
        require(restored == 95, "sqlite")
        return (f"ENTRY_ONLY_CHECKED sqlite=95 files={len(items)} historical=3 additions=2 "
                "authority=SHUTDOWN_ONLY")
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
        context = "RECOVERY_PURPOSE" in os.environ or any(k.startswith("RECOVERY_ENTRY_") for k in os.environ)
        authority = Authority() if context else None
        reserve(GIB // 2)
        with directory(os.getcwd()) as root:
            payload = os.open("payload", DIR_FLAGS, dir_fd=root)
            try:
                status = run(root, payload, sys.argv[1] == "--seal", authority)
            finally:
                os.close(payload)
        require(time.monotonic() < deadline, "deadline")
        if authority:
            authority.check()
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
