"""Offline snapshots v1/v2 and fresh cold captures v3. Authenticate externally first."""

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
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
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
V3_PINS = {key: f"RECOVERY_{key.upper()}_SHA256"
           for key in ("cold", "history", "current", "timers")}
TIMER = "surebet-server-bettracker-backup.timer"
TIMER_REVISION = "67f7d55f6ca09331488c68fc9f65c6267cf3643e"
TIMER_START = (3, 15)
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
    source_identity: list | None = None  # only metadata format 2


def check_baseline(base):
    require(set(base) == {"date", "timezone", "items", "daily", "evidence", "schedule"}
            and base["date"] == HISTORY[-1] and base["timezone"] == LOCAL, "baseline")


def check_references(items, refs):
    # Source evidence is opaque. Its authenticity and interpretation require the
    # independent operator handoff. Never derive any of these pins from the copy.
    digests = Counter(row["sha256"] for row in items.values())
    seen = set()
    for ref in refs:
        require(set(ref) == {"id", "sha256"} and ref["id"] not in seen, "evidence")
        row = items[ref["id"]]
        require(row["role"] == "metadata" and row["sha256"] == ref["sha256"]
                and digests[row["sha256"]] == 1, "evidence")
        seen.add(row["id"])


def check_evidence(doc, items):
    """Verify the externally approved projections and their source evidence."""
    pins = {key: os.environ[name] for key, name in V2_PINS.items()}
    for key in ("baseline", "inspector", "timer"):
        require(hashlib.sha256(canonical(doc[key])).hexdigest() == pins[key], "pin")
    base, inspector, timer = doc["baseline"], doc["inspector"], doc["timer"]
    check_baseline(base)
    check_references(items, (base["evidence"], base["schedule"], inspector["evidence"], timer["evidence"]))
    require(base["evidence"]["sha256"] == pins["w0b"], "pin")
    return pins["baseline"]


def partition(remaining, proof, count):
    rows = proof["items"]
    require(type(rows) is list and len(rows) == count, "partition")
    for row in rows:
        # Compare exact JSON types as well (True == 1 in Python).
        require(canonical(remaining.pop(row["id"], None)) == canonical(row), "partition")
    return rows


def split_archive(base, items):
    roles = {"legacy_db", "legacy_file", "helper", "reverse"}
    remaining = {k: r for k, r in items.items() if r["role"] in roles}
    expected = {role: FIXED[role] for role in roles}
    frozen = {r["id"]: r for r in partition(remaining, base, sum(expected.values()))}
    require(Counter(r["role"] for r in frozen.values()) == expected, "baseline")
    check_archive(base["daily"], frozen)
    return frozen, remaining


def check_group(group):
    db = group[0]
    require(db["role"] == "legacy_db", "archive")
    for row, suffix in zip(group[1:], (".sha256", ".meta.json")):
        require(row["role"] == "legacy_file" and row["original"] == db["original"] + suffix,
                "archive")


def check_folder(items, folder):
    for row in items.values():
        if row["role"] in {"legacy_db", "legacy_file"}:
            require(os.path.dirname(row["original"]) == folder, "archive")
        elif row["original"] and row["role"] != "helper":
            require(not row["original"].casefold().startswith(folder.casefold() + "/"), "archive")


def with_history(backups, prior, frozen, source):
    paths = {r["original"]: r for r in frozen.values() if r["role"] == "legacy_file"}
    for point in prior:
        db = frozen[point["db"]]
        backups.append(Backup(point["date"], db, paths[db["original"] + ".sha256"],
                              frozen[point["meta"]], source, None))
    require(all(b.checksum["size"] <= 65536 and (not b.meta or b.meta["size"] <= 65536)
                for b in backups), "size")
    return backups


def extension(doc, items):
    baseline_pin = check_evidence(doc, items)
    base, inspector, timer = doc["baseline"], doc["inspector"], doc["timer"]
    frozen, remaining = split_archive(base, items)
    prior = base["daily"]
    require([p["date"] for p in prior] == HISTORY and doc["daily"][:2] == prior[1:], "daily")

    source = next((r for r in items.values()
                   if r["role"] == "sqlite" and r["original"] == inspector["source"]), None)
    require(source is not None, "source")
    fields = {"date", "timezone", "source", "snapshot_id", "baseline_sha256",
              "items", "writer", "revision", "evidence"}
    for proof, writer, revision in (
            (inspector, "inspector", "ad37de08e4dbf666de8a57cb6d772682dfa7c59b"),
            (timer, TIMER, TIMER_REVISION)):
        require(set(proof) == (fields | {"created_us"} if proof is timer else fields)
                and proof["writer"] == writer and proof["revision"] == revision
                and proof["snapshot_id"] == doc["snapshot_id"] and proof["source"] == source["original"]
                and proof["baseline_sha256"] == baseline_pin
                and proof["timezone"] == LOCAL and proof["date"] == DAY, "writer")

    pair, triple = partition(remaining, inspector, 2), partition(remaining, timer, 3)
    require(not remaining, "partition")
    for group in (pair, triple):
        check_group(group)
    check_folder(items, os.path.dirname(pair[0]["original"]))
    last = doc["daily"][-1]
    require(last["date"] == DAY and last["db"] == triple[0]["id"]
            and last["meta"] == triple[2]["id"], "daily")
    us = timer["created_us"]
    require(number(us, 2**63 - 1), "daily")
    local = datetime.fromtimestamp(us // 1_000_000, ZoneInfo(LOCAL))
    require(local.isoformat() == "2026-12-28T03:19:05+01:00", "daily")
    backups = [Backup(DAY, *pair, None, source, None), Backup(DAY, *triple, source, us)]
    return with_history(backups, prior, frozen, source)


def digest(obj):
    return hashlib.sha256(canonical(obj)).hexdigest()


def local_time(us):
    return datetime.fromtimestamp(us // 1_000_000, ZoneInfo(LOCAL))


def publications(doc, refs):
    """Classify every managed publication, including those retired by rotation."""
    history, base = doc["history"], doc["baseline"]
    revisions = history["revisions"]
    require(type(revisions) is dict and revisions.get(TIMER_REVISION) == 1 and all(
        re.fullmatch("[0-9a-f]{40}", rev) and rev != "0" * 40 and type(fmt) is int and fmt in (1, 2)
        for rev, fmt in revisions.items()), "revision")
    prior = {p["db"]: p["date"] for p in base["daily"]}
    require(list(prior.values()) == HISTORY and type(history["publications"]) is list, "daily")
    by_id, scheduled = {}, []
    by_day = defaultdict(list)
    last = -1
    for proof in history["publications"]:
        require(set(proof) == {"db", "writer", "purpose", "revision", "created_us", "evidence"}, "writer")
        key, writer, purpose = proof["db"], proof["writer"], proof["purpose"]
        us, fmt = proof["created_us"], revisions.get(proof["revision"])
        require(number(us, doc["cold"]["closed_us"]) and us > last and key not in by_id, "writer")
        last = us
        local = local_time(us)
        day = local.date().isoformat()
        require(fmt and ((writer == TIMER and purpose == "scheduled") or
                         (writer == "ledger" and purpose == "scheduled" and fmt == 2) or
                         (writer == "cli" and (purpose == "manual" or
                                               (purpose == "predeploy" and fmt == 2)))), "writer")
        if key in prior:
            require(proof["evidence"] == base["schedule"] and writer == TIMER and
                    prior[key] == day and fmt == 1, "baseline")
        else:
            refs.append(proof["evidence"])
        if purpose == "scheduled":
            require(not scheduled or scheduled[-1][0] < day, "daily")
            # With shared receipts, any earlier publication in this destination
            # forces a recheck (or refusal), never a second creation.
            require(fmt == 1 or not by_day[day], "daily")
            if day == DAY:
                require(writer == TIMER and proof["revision"] == TIMER_REVISION and
                        local.isoformat() == "2026-12-28T03:19:05+01:00", "timer")
            scheduled.append((day, key))
        by_id[key] = proof
        by_day[day].append(proof)
    require(any(day == DAY for day, _ in scheduled), "daily")
    require([(p["date"], p["db"]) for p in doc["daily"]] == scheduled[-3:], "daily")
    check_activations(doc, by_day, refs)
    return by_id


def check_activations(doc, by_day, refs):
    """Persistent timers can catch up before the day's regular activation."""
    closed = doc["cold"]["closed_us"]
    first, end = date.fromisoformat(DAY), local_time(closed).date()
    timers, revisions = doc["timers"]["days"], doc["history"]["revisions"]
    require(type(timers) is list and len(timers) == (end - first).days + 1, "daily")

    def recheck(record, day, proofs):
        require(set(record) == {"db", "checked_us", "revision", "evidence"} and
                revisions.get(record["revision"]) == 2, "timer")
        us = record["checked_us"]
        require(number(us, closed) and local_time(us).date().isoformat() == day, "timer")
        latest = next((p for p in reversed(proofs) if p["created_us"] <= us), None)
        require(latest and latest["db"] == record["db"] and revisions[latest["revision"]] == 2, "timer")
        refs.append(record["evidence"])
        return us

    for i, record in enumerate(timers):
        day = (first + timedelta(days=i)).isoformat()
        require(record["date"] == day, "daily")
        proofs = by_day[day]
        timer = next((p for p in proofs if p["writer"] == TIMER), None)
        if timer or record["outcome"] == "rechecked":
            primary = {k: v for k, v in record.items() if k not in ("date", "outcome", "later_recheck")}
            if timer:
                # The publication already carries the independent activation proof.
                require(record["outcome"] == "created" and primary == {"db": timer["db"]}, "timer")
                activated = timer["created_us"]
            else:
                activated = recheck(primary, day, proofs)
            if "later_recheck" in record:
                require(recheck(record["later_recheck"], day, proofs) > activated, "timer")
            continue
        refs.append(record["evidence"])
        fields = {"date", "outcome", "evidence"}
        if record["outcome"] == "pending":
            due = record["due_us"]
            require(set(record) == fields | {"due_us"} and day == end.isoformat()
                    and number(due, 2**63 - 1) and due > closed, "timer")
            local = local_time(due)
            start = int(local.replace(hour=TIMER_START[0], minute=TIMER_START[1], second=0).timestamp()) * 1_000_000
            require(local.date() == end and start <= due <= start + 600_000_000, "timer")
        else:
            require(set(record) == fields and record["outcome"] == "downtime", "timer")


def check_current(current, backups):
    """Match the separately inventoried destination to the producer's retention."""
    # Original paths are publication metadata. Archived bytes are always in
    # payload, including copies no longer present in the three-day destination.
    rotated = any(b.source_identity is not None for b in backups)
    if rotated:
        # _retention uses manifest microseconds, falling back to legacy mtime.
        newest = {}
        for b in backups:
            us = b.created_us if b.meta else b.db["mtime_ns"] // 1000
            if b.day in newest:
                require(us != newest[b.day][0], "archive")
                if us < newest[b.day][0]:
                    continue
            newest[b.day] = us, b
        backups = [newest[d][1] for d in sorted(newest)[-3:]]
    expected = {r["id"] for b in backups for r in (b.db, b.checksum, b.meta) if r}
    ids = current["items"]
    require(type(ids) is list and len(ids) == len(expected) and set(ids) == expected, "current")


def cold_extension(doc, items):
    """Bind the independent archive and current inventory to one closed capture."""
    base, cold, history, current = (doc[k] for k in ("baseline", "cold", "history", "current"))
    pins = {k: os.environ[name] for k, name in dict(V3_PINS, baseline=V2_PINS["baseline"]).items()}
    require(all(digest(doc[k]) == pin for k, pin in pins.items()), "pin")
    check_baseline(base)
    require(base["evidence"]["sha256"] == os.environ[V2_PINS["w0b"]], "pin")
    closed, identity = cold["closed_us"], cold["source_identity"]
    require(number(closed, time.time_ns() // 1000) and all(
        r["mtime_ns"] <= closed * 1000 for r in items.values() if r["original"]), "cold")
    require(type(identity) is list and len(identity) == 2 and identity[1] != 0 and
            all(number(n, 2**64 - 1) for n in identity), "source")
    source = next((r for r in items.values()
                   if r["role"] == "sqlite" and r["original"] == cold["source"]), None)
    require(source is not None, "source")
    common = dict(timezone=LOCAL, source=cold["source"], source_identity=identity,
                  baseline_sha256=pins["baseline"])
    require(cold == dict(**common, root=doc["root"], snapshot_id=doc["snapshot_id"],
                         closed_us=closed, evidence=cold["evidence"], items_sha256=digest(doc["items"]),
                         history_sha256=pins["history"], current_sha256=pins["current"],
                         timers_sha256=pins["timers"]), "cold")
    archive = [r for r in items.values() if r["role"] in ("legacy_db", "legacy_file")]
    require(canonical(history) == canonical(dict(
        **common, items_sha256=digest(archive), revisions=history["revisions"],
        publications=history["publications"])), "archive")
    binding = dict(snapshot_id=doc["snapshot_id"], history_sha256=pins["history"])
    require(doc["timers"] == dict(**binding, days=doc["timers"]["days"]), "timer")
    folder = current["directory"]
    require(folder != "/" and current == dict(**binding, directory=folder, items=current["items"],
                                               evidence=current["evidence"]), "current")
    check_folder(items, folder)
    # W0B is a subset of the independent history, never a quota for current.
    frozen, _ = split_archive(base, items)
    refs = [base["evidence"], base["schedule"], cold["evidence"], current["evidence"]]
    proofs = publications(doc, refs)
    check_references(items, refs)
    paths = {r["original"]: r for r in archive if r["role"] == "legacy_file"}
    backups = []
    for db in archive:
        if db["role"] != "legacy_db":
            continue
        checksum = paths.pop(db["original"] + ".sha256")
        meta = paths.pop(db["original"] + ".meta.json", None)
        require(checksum["size"] <= 65536 and (not meta or meta["size"] <= 65536), "size")
        proof = proofs.pop(db["id"], None)
        require(bool(meta) == bool(proof), "partition")
        us = proof["created_us"] if proof else None
        day = local_time(us if proof else db["mtime_ns"] // 1000).date().isoformat()
        require((db["id"] in frozen) == (day < DAY), "baseline")
        modern = proof and history["revisions"][proof["revision"]] == 2
        backups.append(Backup(day, db, checksum, meta, source, us, identity if modern else None))
    require(not paths and not proofs, "partition")
    # Preserve the known transition pair, without inventing a daily legacy writer.
    require(any(b.day == DAY and not b.meta for b in backups), "archive")
    check_current(current, backups)
    return backups


def inventory(data, root):
    doc = decode(data)
    fields = {"version", "root", "snapshot_id", "counts", "items", "daily"}
    version = doc["version"]
    require(type(version) is int and version in (1, 2, 3) and doc["root"] == root)
    if version != 3:
        require(not any(name in os.environ for name in V3_PINS.values()), "pin")
    if version == 1:
        require(not any(name in os.environ for name in V2_PINS.values()), "pin")
        fixed = FIXED
    elif version == 2:
        fields.update(("baseline", "inspector", "timer"))
        fixed = V2_FIXED
    else:
        require(not any(V2_PINS[k] in os.environ for k in ("inspector", "timer")), "pin")
        fields.update(("baseline", *V3_PINS))
        fixed = {k: v for k, v in FIXED.items() if k not in ("legacy_db", "legacy_file")}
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
    daily_count = check_archive(doc["daily"], items)
    backups = []
    if version == 2:
        backups = extension(doc, items)
    elif version == 3:
        backups = cold_extension(doc, items)
    return doc["snapshot_id"], items, daily_count, backups, version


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


def integrity(db, size, cold):
    db.execute("PRAGMA query_only=ON")
    page_size = db.execute("PRAGMA page_size").fetchone()[0]
    pages = db.execute("PRAGMA page_count").fetchone()[0]
    require(pages > 0 and pages * page_size == size, "geometry")
    if cold:
        require(db.execute("PRAGMA quick_check").fetchmany(2) == [("ok",)], "quick_check")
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


def check_producer(backup, observed):
    """Reconstruct the exact legacy pair or approved managed publication."""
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
                and journal == b"\2\2" and checksum == canonical(report), "inspector")
        return

    us = decode(checksum)["created_us"]
    require(number(us, 2**63 - 1) and (backup.created_us is None or us == backup.created_us),
            "timer")
    utc = datetime.fromtimestamp(us // 1_000_000, timezone.utc)
    stamp = utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    prefix = f"bettracker-{utc:%Y%m%dT%H%M%SZ}-seq{seq}-"
    require(utc.astimezone(zone).date().isoformat() == backup.day and journal == b"\1\1"
            and re.fullmatch(prefix + r"[0-9a-f]{8}\.sqlite3", name), "timer")
    report.update(created_us=us, created_at=stamp, size_bytes=db["size"], schema_version=2, seq=seq)
    require(checksum == canonical(report) + b"\n", "timer")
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
    if backup.source_identity is not None:
        meta.update(format_version=2, source_identity=backup.source_identity)
    require(observed[backup.meta["id"]] == canonical(meta) + b"\n", "timer")
    if backup.created_us is not None:
        # The current capture follows the pinned timer on the same insert-only ledger.
        source_seq, _, _ = observed[backup.source["id"]]
        require(source_seq >= seq, "source")


def check_sequence(backups, observed):
    """One attested insert-only ledger. Pair mtime proves only the local day."""
    days = defaultdict(list)
    for backup in backups:
        days[backup.day].append(backup)
    previous = 0
    for day in sorted(days):
        highest = previous
        # Compare pairs to surrounding days, never infer their intraday order.
        for b in sorted(days[day], key=lambda b: b.created_us or 0):
            seq = observed[b.db["id"]][0]
            require(previous <= seq <= observed[b.source["id"]][0], "sequence")
            highest = max(highest, seq)
            if b.meta:
                previous = seq
        previous = highest


def restore(stream, size, unchanged, tracker, cold):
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
        page_size = integrity(source, size, cold)
        with closing(sqlite3.connect(":memory:")) as target:
            configure(target)
            target.execute(f"PRAGMA page_size={page_size}")

            def progress(status, remaining, total):
                require(status in (sqlite3.SQLITE_OK, sqlite3.SQLITE_DONE), "backup")
                require(total * page_size == size, "geometry")
                reserve(0)

            source.backup(target, pages=2048, progress=progress, sleep=0)
            require(integrity(target, size, cold) == page_size, "backup")
            result = tracker_state(target, header[18:20]) if tracker else None
    unchanged()
    return result


def verify_item(stream, row, snapshot_id, unchanged, selected, cold):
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
        return restore(stream, size, unchanged, selected, cold)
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


def run(root, payload, action):
    seal = action != "--check"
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
    snapshot_id, items, daily_count, backups, version = inventory(raw, cwd)
    cold = version == 3
    require(not seal or (action == "--seal-cold") == cold, "cli")
    files = audit(root, payload, items)
    selected = {row["id"] for b in backups for row in (b.db, b.checksum, b.meta, b.source) if row}
    observed = {}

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
            result = verify_item(stream, row, snapshot_id, lambda key=key: unchanged(key),
                                 key in selected, cold)
            if key in selected:
                observed[key] = result
        restored += row["role"] in DB_ROLES
    for backup in backups:
        check_producer(backup, observed)
    if cold:
        check_sequence(backups, observed)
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
        require(sys.argv[1:] in (["--seal"], ["--seal-cold"], ["--check"]), "cli")
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        signal.signal(signal.SIGALRM, signal.SIG_DFL)
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGALRM})
        signal.alarm(MAX_SECONDS)
        deadline = time.monotonic() + MAX_SECONDS
        reserve(GIB // 2)
        with directory(os.getcwd()) as root:
            payload = os.open("payload", DIR_FLAGS, dir_fd=root)
            try:
                status = run(root, payload, sys.argv[1])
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
