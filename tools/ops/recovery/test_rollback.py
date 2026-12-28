"""Disposable unprivileged tests. Only the ENTRY fixture imports the offline Ledger."""

import hashlib
import io
import json
import os
import runpy
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch


SCRIPT = Path(__file__).with_name("rollback.py")
COUNTS = dict(
    sqlite=24, pilot_a=1, pilot_b=1, legacy_db=67, legacy_file=72, helper=92,
    reverse=1, offline=1, config=1, learned=1, history=1, metadata=1, pin=1,
    acl=1, link=1, artifact=1,
)

# Only the privilege gate is outside this subprocess entry point. The verifier
# validates the real uid, modes, paths and descriptors of the test user's files.
RUN = """
import runpy, sys
sys.argv = sys.argv[1:]
command = runpy.run_path(sys.argv[0])["_command"]
%s
raise SystemExit(command())
"""


def digest(data):
    return hashlib.sha256(data).hexdigest()


def write(path, data):
    path.write_bytes(data)
    path.chmod(0o600)
    return digest(data)


def database(path, *, wal=False, orphan=False):
    with closing(sqlite3.connect(path)) as db:
        if wal:
            db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
            PRAGMA foreign_keys=OFF;
            CREATE TABLE parent(k TEXT PRIMARY KEY);
            CREATE TABLE child(k TEXT REFERENCES parent(k));
            INSERT INTO child VALUES('fixture');
        """)
        if not orphan:
            db.execute("INSERT INTO parent VALUES('fixture')")
            db.commit()
    return path.read_bytes()


class Authentication(unittest.TestCase):
    """Run the actual shell function, substituting only stat ownership for root."""

    def setUp(self):
        self.assertNotEqual(os.getuid(), 0)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name).resolve() / "rollback.py"
        self.pin = write(self.path, SCRIPT.read_bytes())
        block = SCRIPT.with_name("README.md").read_text().split("```sh\n", 1)[1]
        self.function = block.split('authenticate "$TRUSTED"', 1)[0]

    def authenticate(self, *, code="", uid=0, gid=0, pin=None):
        prelude = f"""
import os, sys
from types import SimpleNamespace
def owned(s):
    values = {{k: getattr(s, k) for k in dir(s) if k.startswith("st_")}}
    return SimpleNamespace(**dict(values, st_uid={uid}, st_gid={gid}))
real_stat, real_fstat = os.stat, os.fstat
os.stat = lambda *a, **kw: owned(real_stat(*a, **kw))
os.fstat = lambda fd: owned(real_fstat(fd))
{code}
"""
        start = "python3.13 -ISB -c '\n"
        function = self.function.replace(start, start + prelude, 1)
        result = subprocess.run(
            ["/bin/sh", "-c", function + 'authenticate "$1"\n', "test", str(self.path)],
            env={"PATH": os.environ["PATH"], "SNAPSHOT": str(self.path.parent),
                 "RECOVERY_VERIFIER_SHA256": pin if pin is not None else self.pin},
            capture_output=True, timeout=5, check=False,
        )
        self.assertEqual((result.stdout, result.stderr), (b"", b""))
        return result.returncode

    def test_exact_bytes_and_private_single_link_are_required(self):
        self.assertEqual(self.authenticate(), 0)
        self.assertNotEqual(self.authenticate(uid=1), 0)
        self.assertNotEqual(self.authenticate(gid=1), 0)
        self.assertNotEqual(self.authenticate(pin=""), 0)
        self.path.chmod(0)
        self.assertNotEqual(self.authenticate(), 0)
        self.path.chmod(0o640)
        self.assertNotEqual(self.authenticate(), 0)
        self.path.chmod(0o600)
        alias = self.path.with_name("alias")
        os.link(self.path, alias)
        self.assertNotEqual(self.authenticate(), 0)
        self.path.unlink()
        self.path.symlink_to(alias)
        self.assertNotEqual(self.authenticate(), 0)

    def test_short_read_never_authenticates_only_a_pinned_prefix(self):
        self.assertNotEqual(self.authenticate(pin=digest(self.path.read_bytes()[:8]), code="""
read = os.read
os.read = lambda fd, n: read(fd, min(n, 8)) if os.lseek(fd, 0, os.SEEK_CUR) == 0 else b""
"""), 0)
        self.assertEqual(self.authenticate(code="""
read = os.read
os.read = lambda fd, n: read(fd, min(n, 128))
"""), 0)
        self.path.write_bytes(self.path.read_bytes()[:8])
        self.assertNotEqual(self.authenticate(), 0)

    def test_identity_change_while_reading_rejects_even_the_expected_bytes(self):
        self.assertNotEqual(self.authenticate(code="""
read = os.read
def exchange(fd, n):
    block = read(fd, n)
    if block:
        os.rename(sys.argv[1], "prior")
        with open(sys.argv[1], "wb") as out:
            out.write(block)
        os.read = read
    return block
os.read = exchange
"""), 0)


class Fixture(unittest.TestCase):
    def setUp(self):
        self.assertNotEqual(os.getuid(), 0, "only unprivileged disposable fixtures")
        self.assertTrue(SCRIPT.is_file(), "missing standalone verifier")
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name).resolve()
        self.root = home / "snapshot"
        self.payload = self.root / "payload"
        self.trusted = home / "trusted" / "rollback.py"
        self.installed = self.root / "rollback.py"
        for directory in (self.root, self.payload, self.trusted.parent):
            directory.mkdir(mode=0o700)
        self.pins = {"RECOVERY_VERIFIER_SHA256": write(self.trusted, SCRIPT.read_bytes())}
        self.items = {}
        self.doc = dict(version=1, root=str(self.root), snapshot_id="a" * 32,
                        counts=COUNTS.copy(), items=[], daily=[])
        regular = database(home / "ordinary")
        wal = database(home / "closed", wal=True)
        self.assertEqual(wal[18:20], b"\x02\x02")
        for role, count in COUNTS.items():
            for n in range(count):
                key = f"{role}_{n}"
                original = "/unmounted/" + key
                data = b"private fixture"
                if role in {"sqlite", "pilot_a", "pilot_b", "legacy_db"}:
                    data = wal if role == "pilot_b" else regular
                if role == "legacy_file":
                    if n < 67:
                        original = f"/unmounted/legacy_db_{n}.sha256"
                    else:
                        original = f"/unmounted/legacy_db_{n - 67}.meta.json"
                    data = json.dumps({"sha256": digest(regular)}).encode()
                if role == "helper":
                    original += "-shm" if n % 2 else "-wal"
                    if n % 2 == 0:
                        data = b""
                if role == "offline":
                    data = json.dumps(dict(snapshot_id=self.doc["snapshot_id"], closed=True,
                                           offline=True, collection=False, live=False)).encode()
                row = dict(id=key, role=role, original=original, uid=0, gid=0, mode="0640",
                           mtime_ns=1, size=len(data), sha256=write(self.payload / key, data))
                if role in {"metadata", "acl", "pin", "link", "offline"}:
                    row.update(original=None, uid=None, gid=None, mode=None, mtime_ns=None)
                self.items[key] = row
                self.doc["items"].append(row)
        for n in range(3):
            db, meta = f"legacy_db_{n}", f"legacy_file_{67 + n}"
            self.doc["daily"].append(dict(date=f"2026-01-0{n + 1}", db=db, meta=meta,
                                          sha256=self.items[db]["sha256"],
                                          meta_sha256=self.items[meta]["sha256"]))
        self.pin()

    def pin(self, data=None):
        if data is None:
            data = json.dumps(self.doc).encode()
        self.pins["RECOVERY_INVENTORY_SHA256"] = write(self.root / "inventory.json", data)

    def invoke(self, *, check=False, cli=False, inject="", action=None, stdin=None):
        command = [sys.executable, "-ISB"]
        if not cli:
            command.extend(["-c", RUN % inject])
        command += ["rollback.py" if check else str(self.trusted),
                    action or ("--check" if check else "--seal")]
        return subprocess.run(command, cwd=self.root, env=self.pins, capture_output=True,
                              text=True, timeout=15, check=False, stdin=stdin)

    def success(self, **kwargs):
        result = self.invoke(**kwargs)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stderr, "")
        self.assertEqual(result.stdout, "CHECKED sqlite=93 files=267 daily=3\n"
                         if kwargs.get("check") else "SEALED\n")

    def denied(self, **kwargs):
        result = self.invoke(**kwargs)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertRegex(result.stderr, r"\AFAIL [a-z_]+\n\Z")


class Recovery(Fixture):
    def test_entry_purpose_and_orphan_entry_pins_refuse_v1(self):
        for key in ("RECOVERY_PURPOSE", "RECOVERY_ENTRY_AUTH_SHA256"):
            with patch.dict(self.pins, {key: "ENTRY_ONLY"}):
                self.denied()
                self.assertFalse(self.installed.exists())

    def test_seal_then_fresh_standalone_restore_without_repository(self):
        self.success()
        self.assertEqual(self.installed.read_bytes(), SCRIPT.read_bytes())
        self.assertEqual(self.installed.stat().st_mode & 0o7777, 0o600)
        self.denied()  # exclusive, cannot reseal
        shutil.rmtree(self.trusted.parent)
        before = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.root.rglob("*")
                  if p.is_file()}
        self.success(check=True)
        self.assertEqual(before, {p: (p.stat().st_mtime_ns, p.read_bytes())
                                  for p in self.root.rglob("*") if p.is_file()})
        write(self.payload / "config_0", b"changed fixture")
        self.denied(check=True)

    def test_public_cli_refuses_unprivileged_user_and_other_actions(self):
        self.denied(cli=True)
        self.denied(action="--restore")
        self.assertFalse(self.installed.exists())

    def test_changed_or_absent_external_pins_cannot_authenticate(self):
        self.success()
        for name in self.pins.copy():
            original = self.pins.pop(name)
            self.denied(check=True)
            self.pins[name] = "b" * 64
            self.denied(check=True)
            self.pins[name] = original
        write(self.installed, self.installed.read_bytes() + b"\n")
        self.denied(check=True)
        write(self.installed, SCRIPT.read_bytes())
        self.doc["items"][-1]["uid"] = 1
        write(self.root / "inventory.json", json.dumps(self.doc).encode())
        self.denied(check=True)

    def test_v2_trust_context_cannot_authorize_a_valid_v1_snapshot(self):
        for key in ("W0B", "BASELINE", "INSPECTOR", "TIMER"):
            pin = f"RECOVERY_{key}_SHA256"
            self.pins[pin] = "d" * 64
            self.denied()
            del self.pins[pin]

    def test_inventory_can_only_describe_this_snapshot(self):
        raw = json.dumps(self.doc).encode()
        self.pin(b'{"version":1,' + raw[1:])
        self.denied()
        for key, wrong in (("root", str(self.root) + "/."), ("snapshot_id", "b" * 32),
                           ("version", True), ("counts", {**COUNTS, "helper": 91})):
            self.pin(json.dumps({**self.doc, key: wrong}).encode())
            self.denied()
        self.doc["items"].pop()
        self.pin()
        self.denied()
        self.assertFalse(self.installed.exists())

    def test_no_aliases_or_ambiguous_destinations(self):
        row = self.items["pilot_b_0"]
        original = row.copy()
        for key, wrong in (("original", self.items["pilot_a_0"]["original"]),
                           ("original", "/a/../b"), ("original", "/a//b"),
                           ("original", str(self.root / "payload" / "config_0")),
                           ("original", "/unmounted/config_0/leaf"),
                           ("original", "relative"), ("original", None),
                           ("id", "../outside"), ("role", "sqlite"),
                           ("mode", "4755"), ("size", True), ("uid", -1)):
            row[key] = wrong
            self.pin()
            self.denied()
            row.update(original)

    def test_daily_must_bind_distinct_archive_files_dates_and_digest_pairs(self):
        day = self.doc["daily"][1]
        original = day.copy()
        for key, wrong in (("date", "2026-01-01"), ("date", "2026-02-31"),
                           ("db", "legacy_db_0"), ("db", "sqlite_0"),
                           ("meta", "legacy_file_69"), ("meta", "legacy_file_1"),
                           ("meta_sha256", "d" * 64), ("sha256", "e" * 64)):
            day[key] = wrong
            self.pin()
            self.denied()
            day.update(original)
        self.items["legacy_file_66"]["original"] += ".extra"
        self.pin()
        self.denied()

    def test_missing_timer_metadata_cannot_fall_back_to_checksum(self):
        self.items["legacy_file_68"]["original"] = "/unmounted/legacy_db_5.meta.json"
        self.doc["daily"][1].update(meta="legacy_file_1",
                                    meta_sha256=self.items["legacy_file_1"]["sha256"])
        self.pin()
        self.denied()

    def test_all_five_metadata_files_must_belong_to_archive_databases(self):
        row = self.items["legacy_file_71"]
        for wrong in ("/unmounted/other.meta.json", "/unmounted/legacy_db_4.unrelated",
                      "/unmounted/legacy_db_3.meta.json"):
            row["original"] = wrong
            self.pin()
            self.denied()

    def test_different_dates_do_not_allow_reusing_a_pair_or_omitting_a_day(self):
        points = self.doc["daily"]
        self.doc["daily"] = points[:2]
        self.pin()
        self.denied()
        self.doc["daily"] = [*points[:2], {**points[1], "date": points[2]["date"]}]
        self.pin()
        self.denied()

    def test_even_pinned_bad_foreign_keys_or_corrupt_pages_fail_restore(self):
        self.success()
        bad = database(self.root.parent / "orphan", orphan=True)
        for key, data in (("legacy_db_66", bad), ("pilot_a_0", bad),
                          ("sqlite_23", bad[:100] + bytes(len(bad) - 100)),
                          ("sqlite_23", b"not a database")):
            path = self.payload / key
            good = path.read_bytes()
            self.items[key].update(sha256=write(path, data), size=len(data))
            self.pin()
            self.denied(check=True)
            self.items[key].update(sha256=write(path, good), size=len(good))

    def test_inventory_and_files_are_closed_sets(self):
        self.success()
        for path in (self.root / "extra", self.payload / "sqlite_0-wal",
                     self.payload / "sqlite_0-journal", self.payload / "extra"):
            write(path, b"")
            self.denied(check=True)
            path.unlink()
        (self.payload / "helper_0").unlink()
        self.denied(check=True)

    def test_permissions_links_fifo_and_alias_outside_snapshot(self):
        entry = self.payload / "pin_0"
        for obj in (self.root, self.payload, self.root / "inventory.json", entry):
            mode = obj.stat().st_mode
            obj.chmod(mode | 0o040)
            self.denied()
            obj.chmod(mode)
        outside = self.root.parent / "outside"
        os.link(entry, outside)
        self.denied()
        entry.unlink()
        entry.symlink_to(outside)
        self.denied()
        entry.unlink()
        os.mkfifo(entry, mode=0o600)
        self.denied()
        self.assertFalse(self.installed.exists())

    def test_every_restored_database_is_readable_and_checked_in_isolation(self):
        self.success()
        self.success(check=True, inject="""
import sqlite3
connect = sqlite3.connect
restores = []
class Observed(sqlite3.Connection):
    def backup(self, target, **kwargs):
        if target.execute("PRAGMA database_list").fetchone()[2] != "":
            raise RuntimeError
        super().backup(target, **kwargs)
        if target.execute("SELECT k FROM child").fetchone() != ("fixture",):
            raise RuntimeError
        checks = []
        target.set_trace_callback(checks.append)
        restores.append(checks)
def observed(database, **kwargs):
    if database != ":memory:" and not database.endswith("?mode=ro&immutable=1"):
        raise RuntimeError
    return connect(database, factory=Observed, **kwargs)
sqlite3.connect = observed
invoke = command
def command():
    rc = invoke()
    if len(restores) != 93 or not all("PRAGMA integrity_check" in c and
                                     "PRAGMA foreign_key_check" in c for c in restores):
        return 2
    return rc
""")

    def test_uncheckpointed_snapshot_with_pending_wal_is_rejected(self):
        self.success()
        path = self.payload / "pilot_b_0"
        with closing(sqlite3.connect(path)) as writer:
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("INSERT INTO parent VALUES('pending')")
            writer.commit()
            wal = self.payload / "pilot_b_0-wal"
            self.assertGreater(wal.stat().st_size, 32)
            before = wal.read_bytes()
            self.denied(check=True)
            self.assertEqual(wal.read_bytes(), before)

    def test_named_inode_exchange_and_in_place_rewrite_are_detected(self):
        self.success()
        for mutation in ("p.write_bytes(p.read_bytes())", "p.replace('old'); p.write_bytes(data); p.chmod(0o600)"):
            self.denied(check=True, inject=f"""
from pathlib import Path
g = command.__globals__
verify = g["verify_item"]
def mutate(stream, row, *args):
    verify(stream, row, *args)
    if row["id"] == "artifact_0":
        p = Path("payload/sqlite_0")
        data = p.read_bytes()
        {mutation}
g["verify_item"] = mutate
""")

    def test_marker_requires_explicit_offline_evidence_for_this_snapshot(self):
        path = self.payload / "offline_0"
        marker = json.loads(path.read_bytes())
        for field, wrong in (("live", True), ("closed", False), ("offline", 1),
                             ("collection", 0), ("snapshot_id", "f" * 32)):
            data = json.dumps({**marker, field: wrong}).encode()
            self.items["offline_0"].update(sha256=write(path, data), size=len(data))
            self.pin()
            self.denied()

    def test_hard_deadline_and_size_limits_stop_before_install(self):
        result = self.invoke(inject="""
import signal
signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})
command.__globals__["verify_item"] = lambda *a: signal.raise_signal(signal.SIGALRM)
""")
        self.assertEqual(result.returncode, -signal.SIGALRM)
        self.assertEqual((result.stdout, result.stderr), ("", ""))
        row = self.items["config_0"]
        row["size"] = (1 << 30) + 1
        self.pin()
        self.assertEqual(self.invoke().stderr, "FAIL size\n")
        for row in self.doc["items"][:17]:
            row["size"] = 1 << 30
        self.items["config_0"]["size"] = 1
        self.pin()
        self.assertEqual(self.invoke().stderr, "FAIL size\n")
        self.assertFalse(self.installed.exists())

    def test_even_a_resealed_inventory_cannot_omit_a_whole_required_role(self):
        self.doc["counts"].pop("link")
        self.doc["items"].remove(self.items["link_0"])
        (self.payload / "link_0").unlink()
        self.pin()
        self.denied()

    def test_derived_evidence_cannot_have_a_restore_destination(self):
        for role in ("metadata", "pin", "link", "acl", "offline"):
            row = self.items[role + "_0"]
            original = row.copy()
            row.update(original="/unmounted/invented", uid=0, gid=0, mode="0600", mtime_ns=1)
            self.pin()
            self.denied()
            row.update(original)

    def test_empty_inert_artifact_does_not_count_as_a_database(self):
        path = self.payload / "artifact_0"
        self.items["artifact_0"].update(original="/unmounted/inert.db", size=0,
                                        sha256=write(path, b""))
        self.pin()
        self.success()
        self.success(check=True)
        db = self.items["sqlite_0"]
        db.update(size=0, sha256=write(self.payload / db["id"], b""))
        self.pin()
        self.denied(check=True)

    def test_consistent_but_excess_helper_count_is_not_accepted(self):
        self.items["artifact_0"]["role"] = "helper"
        self.doc["counts"].pop("artifact")
        self.doc["counts"]["helper"] += 1
        self.pin()
        self.denied()

    def test_hardlinked_sidecar_and_aliased_pilot_copies_are_rejected(self):
        self.success()
        path = self.payload / "pilot_b_0"
        sibling = self.payload / "pilot_b_0-shm"
        os.link(path, sibling)
        self.denied(check=True)
        sibling.unlink()
        replacement = self.payload / "pilot_a_0"
        replacement.unlink()
        os.link(path, replacement)
        self.items["pilot_a_0"].update(sha256=digest(path.read_bytes()))
        self.pin()
        self.denied(check=True)

    def test_linux_memory_telemetry_and_exact_reserve_boundary(self):
        reserve = runpy.run_path(str(SCRIPT))["reserve"]

        def check(data, extra=0):
            with patch.object(sys, "platform", "linux"), \
                    patch.dict(reserve.__globals__, open=lambda *a: io.BytesIO(data)):
                reserve(extra)

        floor = b"MemAvailable: 8388608 kB\n"
        check(floor)
        check(b"MemFree: 1 kB\nMemAvailable: 8912897 kB\n", (1 << 29) + 1024)
        for data, extra in ((b"", 0), (b"MemAvailable: ? kB\n", 0), (floor, 1),
                            (b"MemAvailable: 8388607 kB\n", 0),
                            (b"MemAvailable: 8912897 kB\n", (1 << 29) + 1025),
                            (b"MemAvailable: 8388608 MB\n", 0),
                            (b"MemAvailable: +8388608 kB\n", 0),
                            (b"MemAvailable:bad 8388608 kB\n", 0), (floor + floor, 0)):
            with self.subTest(data=data, extra=extra), self.assertRaisesRegex(
                    reserve.__globals__["Refused"], "^memory$"):
                check(data, extra)

    def test_invalid_linux_memory_telemetry_stops_cli_before_reading_payload(self):
        result = self.invoke(inject="""
import io
sys.platform = "linux"
command.__globals__["open"] = lambda *a: io.BytesIO(b"")
""")
        self.assertEqual((result.returncode, result.stdout, result.stderr), (1, "", "FAIL memory\n"))
        self.assertFalse(self.installed.exists())

    def test_fail_closed_on_unexpected_interruption_without_traceback(self):
        self.denied(inject="""
def interrupt(*args):
    raise KeyboardInterrupt("private fixture")
command.__globals__["verify_item"] = interrupt
""")
        self.assertFalse(self.installed.exists())

    def test_corrupt_database_with_valid_foreign_keys_or_extra_bytes_is_not_restorable(self):
        self.success()
        key = "sqlite_0"
        path = self.payload / key
        good = path.read_bytes()
        for data in (good[:100] + bytes(len(good) - 100), good + b"trailing",
                     good[:18] + b"\x01\x02" + good[20:]):
            self.items[key].update(sha256=write(path, data), size=len(data))
            self.pin()
            self.denied(check=True)

    def test_relabelled_database_and_sidecar_even_with_correct_digest_fail(self):
        key = "history_0"
        path = self.payload / key
        good = path.read_bytes()
        data = (self.payload / "sqlite_0").read_bytes()
        self.items[key].update(size=len(data), sha256=write(path, data))
        self.pin()
        self.denied()
        self.items[key].update(size=len(good), sha256=write(path, good),
                               original="/unmounted/sqlite_0-wal")
        self.pin()
        self.denied()

    def test_tampering_with_control_directory_or_issuer_script_fails(self):
        write(self.trusted, self.trusted.read_bytes() + b"\n")
        self.denied()
        write(self.trusted, SCRIPT.read_bytes())
        for path in (self.trusted, self.root / "inventory.json", self.payload):
            other = path.with_name("relocated")
            path.rename(other)
            path.symlink_to(other)
            self.denied()
            path.unlink()
            other.rename(path)

    def test_replacement_during_sqlite_open_fails_before_integrity_query(self):
        self.success()
        result = self.invoke(check=True, inject="""
from pathlib import Path
import sqlite3
connect = sqlite3.connect
def race(database, **kwargs):
    db = connect(database, **kwargs)
    Path("payload/sqlite_0").write_bytes(Path("payload/sqlite_0").read_bytes())
    return db
def unexpected(*args):
    raise SystemExit(2)
sqlite3.connect = race
command.__globals__["integrity"] = unexpected
""")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr, "FAIL race\n")


def canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


class V2Fixture(Fixture):
    """Synthetic evidence, including the two different deployed sidecar formats."""

    def put(self, key, role, original, data):
        row = self.items.get(key)
        if row is None:
            row = self.items[key] = dict(id=key, role=role, uid=1, gid=1, mode="0600", mtime_ns=1)
            self.doc["items"].append(row)
            self.doc["counts"][role] += 1
        if role == "metadata":
            row.update(uid=None, gid=None, mode=None, mtime_ns=None)
        row.update(original=original, size=len(data), sha256=write(self.payload / key, data))
        return row

    def evidence(self, key):
        row = self.put(key, "metadata", None, b"synthetic independent record: " + key.encode())
        return dict(id=key, sha256=row["sha256"])

    def tracker(self, key, name, seq, *, wal=False):
        path = self.root.parent / key
        database(path, wal=wal)
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                PRAGMA application_id=0x42545452;
                PRAGMA user_version=2;
                CREATE TABLE events(seq INTEGER PRIMARY KEY);
                CREATE TABLE control(id INTEGER PRIMARY KEY, stopped, version, restore_pending);
                INSERT INTO control VALUES(1,1,7,0);
            """)
            db.executemany("INSERT INTO events VALUES(?)", ((i,) for i in range(1, seq + 1)))
            db.commit()
        return self.put(key, "legacy_db", "/archive/" + name, path.read_bytes())

    def scheduled(self, day, us, seq, db_id, sha_id, meta_id):
        name = f"bettracker-202612{day}T021905Z-seq{seq}-a123b456.sqlite3"
        db = self.tracker(db_id, name, seq)
        stamp = f"2026-12-{day}T02:19:05Z"
        shared = dict(application_id=0x42545452, schema_version=2, seq=seq, last_seq=seq,
                      sha256=db["sha256"], size_bytes=db["size"])
        manifest = dict(**shared, user_version=2, created_at=stamp, created_us=us, size=db["size"])
        sha = self.put(sha_id, "legacy_file", db["original"] + ".sha256", canonical(manifest) + b"\n")
        common = dict(**shared, filename=name, backup_path=db["original"], manifest_path=sha["original"],
                      verified_at=stamp, verified_at_us=us, sha256_prefix=db["sha256"][:12])
        verify = dict(**common, ok=True, immutable_open=True, expected_sha256=db["sha256"],
                      sidecars_found=[], error_codes=[], errors=[], journal_rows=seq,
                      control=dict(stopped=True, version=7, restore_pending=False),
                      checks=dict.fromkeys("path no_sidecars manifest size sha256 restore_stage "
                                           "sqlite_integrity foreign_keys schema ledger_continuity".split(), True))
        meta = dict(**common, format_version=1, verified=True, created_at=stamp, created_us=us,
                    source_db_name="tracker.db", journal_mode="delete", verify_result=verify)
        aux = self.put(meta_id, "legacy_file", db["original"] + ".meta.json", canonical(meta) + b"\n")
        point = dict(date=f"2026-12-{day}", db=db_id, meta=meta_id, sha256=db["sha256"],
                     meta_sha256=aux["sha256"])
        return [db, sha, aux], point

    def online_source(self, seed, *, advance=False):
        # Exercise SQLite backup from an open WAL ledger, closing a DELETE copy as in #77.
        with tempfile.TemporaryDirectory() as tmp:
            live, copy = Path(tmp) / "live", Path(tmp) / "closed"
            shutil.copyfile(self.payload / seed, live)
            with closing(sqlite3.connect(live)) as src, closing(sqlite3.connect(copy)) as dst:
                self.assertEqual(src.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
                if advance:
                    src.execute("INSERT INTO events DEFAULT VALUES")
                    src.commit()
                src.backup(dst)
                self.assertEqual(dst.execute("PRAGMA journal_mode=DELETE").fetchone(), ("delete",))
                self.assertGreater(dst.execute("SELECT MAX(seq) FROM events").fetchone()[0], 0)
            return copy.read_bytes()

    def setUp(self):
        super().setUp()
        for row in self.items.values():
            if row["role"] in {"legacy_db", "legacy_file"}:
                row["original"] = row["original"].replace("/unmounted/", "/archive/")
        prior = []
        for i, us in enumerate((1798165145100000, 1798251545200000, 1798337945300000)):
            _, point = self.scheduled(25 + i, us, i + 1, f"legacy_db_{i}", f"legacy_file_{i}",
                                      f"legacy_file_{67 + i}")
            prior.append(point)
        frozen = [r for r in self.items.values()
                  if r["role"] in {"legacy_db", "legacy_file", "helper", "reverse"}]
        base = dict(date="2026-12-27", timezone="Europe/Bratislava", items=deepcopy(frozen),
                    daily=prior, evidence=self.evidence("w0b"), schedule=self.evidence("historical"))
        self.pins["RECOVERY_W0B_SHA256"] = base["evidence"]["sha256"]
        inspector = self.tracker(
            "midnight", "bettracker-1798412400000000-a1234567-89ab-4cde-8fed-0123456789ab.sqlite",
            4, wal=True)
        report = dict(sha256=inspector["sha256"], size=inspector["size"],
                      application_id=0x42545452, user_version=2, last_seq=4)
        check = self.put("midnight_sha", "legacy_file", inspector["original"] + ".sha256",
                         canonical(report))
        timer, point = self.scheduled(28, 1798424345123456, 5, "timer_db", "timer_sha", "timer_meta")
        self.put("sqlite_0", "sqlite", "/source/tracker.db", self.online_source("timer_db", advance=True))
        common = dict(snapshot_id=self.doc["snapshot_id"], baseline_sha256=digest(canonical(base)),
                      date="2026-12-28", timezone="Europe/Bratislava", source="/source/tracker.db")
        self.doc.update(
            version=2, baseline=base, daily=deepcopy(prior[1:] + [point]),
            inspector=dict(**common, writer="inspector", revision="ad37de08e4dbf666de8a57cb6d772682dfa7c59b",
                           evidence=self.evidence("inspector_record"), items=deepcopy([inspector, check])),
            timer=dict(**common, writer="surebet-server-bettracker-backup.timer",
                       revision="67f7d55f6ca09331488c68fc9f65c6267cf3643e", created_us=1798424345123456,
                       evidence=self.evidence("timer_record"), items=deepcopy(timer)))
        self.approve()

    def approve(self, *, link_baseline=True):
        # Test-only issuer. Negative cases can independently re-pin malformed input.
        if link_baseline:
            for group in ("inspector", "timer"):
                self.doc[group]["baseline_sha256"] = digest(canonical(self.doc["baseline"]))
        for key in ("baseline", "inspector", "timer"):
            self.pins[f"RECOVERY_{key.upper()}_SHA256"] = digest(canonical(self.doc[key]))
        self.pin()

class VersionTwo(V2Fixture):
    def test_entry_context_cannot_authorize_v2(self):
        self.success()
        for key in ("RECOVERY_PURPOSE", "RECOVERY_ENTRY_CUT_SHA256"):
            with patch.dict(self.pins, {key: "ENTRY_ONLY"}):
                self.denied(check=True)

    def test_seal_then_standalone_check_reads_all_95_restores(self):
        self.assertEqual((self.doc["counts"]["legacy_db"], self.doc["counts"]["legacy_file"]), (69, 75))
        for check in (False, True):
            if check:
                shutil.rmtree(self.trusted.parent)
            result = self.invoke(check=check, inject="""
import sqlite3
connect = sqlite3.connect
readbacks = []
class Observed(sqlite3.Connection):
    def backup(self, target, **kw):
        super().backup(target, **kw)
        if target.execute("SELECT k FROM child").fetchall() != [("fixture",)]:
            raise RuntimeError
        calls = []
        target.set_trace_callback(calls.append)
        readbacks.append(calls)
sqlite3.connect = lambda *a, **kw: connect(*a, **kw, factory=Observed)
invoke = command
def command():
    rc = invoke()
    if rc == 0 and (len(readbacks) != 95 or not all("PRAGMA integrity_check" in c and
                         "PRAGMA foreign_key_check" in c for c in readbacks)):
        return 2
    return rc
""")
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            self.assertEqual(result.stdout, "CHECKED sqlite=95 files=276 daily=3\n"
                             if check else "SEALED\n")

    def test_no_extension_authorized_by_inventory_alone_or_stale_pins(self):
        for check in (False, True):
            if check:
                self.success()
            for name in ("W0B", "BASELINE", "INSPECTOR", "TIMER"):
                key = f"RECOVERY_{name}_SHA256"
                trusted = self.pins.pop(key)
                self.denied(check=check)
                self.pins[key] = "b" * 64
                self.denied(check=check)
                self.pins[key] = trusted
            for key in ("baseline", "inspector", "timer"):
                self.doc[key]["items"].reverse()
                self.pin()  # only authorize the new inventory
                self.denied(check=check)
                self.doc[key]["items"].reverse()
                self.pin()

    def test_pinned_partitions_dates_writers_and_references_are_exact(self):
        self.success()
        base, inspector, timer = (self.doc[k] for k in ("baseline", "inspector", "timer"))
        prior = base["daily"]
        for obj, key, wrong in (
                (self.doc, "daily", prior), (self.doc, "daily", [prior[0], *self.doc["daily"][1:]]),
                (prior[0], "date", "2026-12-24"), (prior[1], "db", prior[0]["db"]),
                (prior[0], "meta", prior[1]["meta"]), (prior[0], "sha256", prior[1]["sha256"]),
                (self.doc["daily"][2], "date", "2026-12-29"),
                (self.doc["daily"][2], "meta", "timer_sha"),
                (self.doc["daily"][2], "meta_sha256", "0" * 64),
                (base, "items", base["items"][:-1]), (base, "items", base["items"] + base["items"][:1]),
                (base, "schedule", base["evidence"]), (base, "date", "2026-12-26"),
                (inspector, "writer", timer["writer"]), (timer, "revision", inspector["revision"]),
                (inspector, "date", "2026-12-27"), (timer, "timezone", "UTC"),
                (timer, "source", "/unmounted/sqlite_1"), (timer, "items", inspector["items"]),
                (inspector, "items", [inspector["items"][0], timer["items"][1]]),
                (timer, "created_us", 1798424345123457), (timer, "baseline_sha256", "0" * 64),
                (inspector, "snapshot_id", "b" * 32), (inspector, "evidence", timer["evidence"]),
                (timer["evidence"], "sha256", "1" * 64), (inspector["evidence"], "id", "config_0"),
                (timer["items"][0], "size", True), (timer["items"][0], "role", "sqlite"),
                (inspector["items"][1], "sha256", timer["items"][1]["sha256"])):
            with self.subTest(field=key):
                old = obj[key]
                obj[key] = wrong
                self.approve(link_baseline=key != "baseline_sha256")
                self.denied(check=True)
                obj[key] = old

    def test_inventory_cannot_replace_frozen_files_or_either_extension(self):
        self.success()
        for key in ("legacy_db_66", "legacy_file_70", "helper_0", "reverse_0", "midnight",
                    "midnight_sha", "timer_db", "timer_sha", "timer_meta"):
            self.items[key]["uid"] += 1
            self.pin()
            self.denied(check=True)
            self.items[key]["uid"] -= 1
        self.pin()
        for key in ("w0b", "historical", "inspector_record", "timer_record", "timer_meta"):
            path = self.payload / key
            data = path.read_bytes()
            write(path, b"x" * len(data))
            self.denied(check=True)
            write(path, data)
        path = self.payload / "midnight"
        path.unlink()
        os.link(self.payload / "timer_db", path)
        self.denied(check=True)

    def test_no_omissions_extra_files_or_partial_day(self):
        self.success()
        extra = self.put("extra", "artifact", "/archive/unlisted.sha256", b"unlisted")
        self.pin()
        self.denied(check=True)
        (self.payload / "extra").unlink()
        self.doc["items"].remove(extra)
        self.doc["counts"]["artifact"] -= 1
        for row in reversed(self.doc["timer"]["items"]):
            (self.payload / row["id"]).unlink()
            self.doc["items"].remove(row)
            self.doc["counts"][row["role"]] -= 1
            self.pin()
            self.denied(check=True)
        del self.doc["timer"]
        self.doc["daily"] = self.doc["baseline"]["daily"]
        self.pins.pop("RECOVERY_TIMER_SHA256")
        self.pin()
        self.denied(check=True)

    def repin_file(self, key, data):
        row = self.items[key]
        self.put(key, row["role"], row["original"], data)
        for group in ("baseline", "inspector", "timer"):
            for member in self.doc[group]["items"]:
                if member["id"] == key:
                    member.update(row)
        for point in self.doc["daily"] + self.doc["baseline"]["daily"]:
            if key == point["meta"]:
                point["meta_sha256"] = row["sha256"]
            if key == point["db"]:
                point["sha256"] = row["sha256"]
        self.approve()

    def test_swapping_two_current_sqlite_destinations_breaks_tracker_binding(self):
        self.success()
        tracker, other = self.items["sqlite_0"], self.items["sqlite_1"]
        tracker["original"], other["original"] = other["original"], tracker["original"]
        self.approve()
        self.denied(check=True)

    def test_online_source_cannot_predate_the_new_timer_point(self):
        self.repin_file("sqlite_0", self.online_source("midnight"))  # seq 4 vs 5
        self.denied()
        self.assertFalse(self.installed.exists())

    def test_closed_delete_copy_at_the_timer_sequence_is_accepted(self):
        self.repin_file("sqlite_0", self.online_source("timer_db"))  # seq 5 vs 5
        self.success()

    def refused_as(self, reason):
        result = self.invoke()
        self.assertEqual((result.returncode, result.stdout, result.stderr),
                         (1, "", f"FAIL {reason}\n"))
        self.assertFalse(self.installed.exists())

    def revise_archive(self, keys, *changes):
        # Keep names, embedded references, file digests, daily points and pins in sync.
        for key in keys:
            row = self.items[key]
            data = (self.payload / key).read_bytes()
            for old, new in changes:
                row["original"] = row["original"].replace(old, new)
                if row["role"] == "legacy_file":
                    data = data.replace(old.encode(), new.encode())
            self.repin_file(key, data)

    def test_timer_one_second_late_even_with_consistent_name_and_both_manifests(self):
        self.doc["timer"]["created_us"] = 1798424346123456
        self.revise_archive(("timer_db", "timer_sha", "timer_meta"),
                            ("1798424345123456", "1798424346123456"),
                            ("T021905Z", "T021906Z"), ("T02:19:05Z", "T02:19:06Z"))
        self.refused_as("daily")

    def test_historical_timer_dated_25_utc_but_26_in_bratislava(self):
        self.revise_archive(("legacy_db_0", "legacy_file_0", "legacy_file_67"),
                            ("1798165145100000", "1798239600000000"),
                            ("T021905Z", "T230000Z"), ("T02:19:05Z", "T23:00:00Z"))
        self.refused_as("timer")

    def test_timer_name_with_noncanonical_sequence_even_when_meta_agrees(self):
        self.revise_archive(("timer_db", "timer_sha", "timer_meta"), ("-seq5-", "-seq05-"))
        self.refused_as("timer")

    def test_tracker_must_have_personal_application_id_and_schema_v2(self):
        path = self.payload / "sqlite_0"
        original = path.read_bytes()
        for setting in ("application_id=0x4254444D", "user_version=1"):
            with self.subTest(setting=setting):
                with closing(sqlite3.connect(path)) as db:
                    db.execute("PRAGMA " + setting)
                self.repin_file("sqlite_0", path.read_bytes())
                self.refused_as("tracker")
                self.repin_file("sqlite_0", original)

    def test_archived_journal_modes_cannot_be_interchanged_even_with_updated_digests(self):
        for key, mode, sidecars, reason in (
                ("midnight", "delete", ("midnight_sha",), "inspector"),
                ("timer_db", "wal", ("timer_sha", "timer_meta"), "timer")):
            with self.subTest(key=key):
                path = self.payload / key
                original, old = path.read_bytes(), self.items[key]["sha256"]
                with closing(sqlite3.connect(path)) as db:
                    self.assertEqual(db.execute("PRAGMA journal_mode=" + mode).fetchone(), (mode,))
                self.assertEqual(path.stat().st_size, len(original))
                self.repin_file(key, path.read_bytes())
                new = self.items[key]["sha256"]
                self.revise_archive(sidecars, (old, new), (old[:12], new[:12]))
                self.refused_as(reason)
                self.repin_file(key, original)
                self.revise_archive(sidecars, (new, old), (new[:12], old[:12]))

    def test_distinct_evidence_ids_cannot_share_the_same_bytes(self):
        data = (self.payload / "inspector_record").read_bytes()
        self.doc["timer"]["evidence"]["sha256"] = digest(data)
        self.repin_file("timer_record", data)
        self.refused_as("evidence")

    def test_both_proofs_agreeing_on_absent_source_with_right_basename_is_insufficient(self):
        for group in ("inspector", "timer"):
            self.doc[group]["source"] = "/missing/tracker.db"
        self.approve()
        self.refused_as("source")

    def test_manifest_size_cap_precedes_canonical_format_check(self):
        for key in ("timer_sha", "timer_meta"):
            raw = (self.payload / key).read_bytes()
            for size, reason in ((65536, "timer"), (65537, "size")):
                with self.subTest(key=key, size=size):
                    self.repin_file(key, raw.ljust(size))
                    self.refused_as(reason)
            self.repin_file(key, raw)

    def test_timer_with_matching_digests_but_invalid_first_sequence_is_not_verified(self):
        old = self.items["timer_db"]["sha256"]
        path = self.payload / "timer_db"
        with closing(sqlite3.connect(path)) as db:
            db.execute("UPDATE events SET seq=0 WHERE seq=1")
            db.commit()
        self.repin_file("timer_db", path.read_bytes())
        new = self.items["timer_db"]["sha256"]
        self.assertNotEqual(old, new)
        for key in ("timer_sha", "timer_meta"):
            raw = (self.payload / key).read_bytes()
            self.repin_file(key, raw.replace(old.encode(), new.encode())
                            .replace(old[:12].encode(), new[:12].encode()))
        self.denied()
        self.assertFalse(self.installed.exists())

    def test_swapping_pinned_files_or_relabeling_current_inventory_cannot_recombine_evidence(self):
        for left, right in (("timer_db", "midnight"), ("midnight_sha", "timer_sha"),
                            ("legacy_file_68", "timer_meta")):
            first, second = self.payload / left, self.payload / right
            a, b = first.read_bytes(), second.read_bytes()
            self.repin_file(left, b)
            self.repin_file(right, a)
            self.denied()
            self.repin_file(left, a)
            self.repin_file(right, b)
        self.doc["version"] = 1
        self.pin()
        self.denied()
        self.assertFalse(self.installed.exists())

    def test_even_reapproved_sidecars_must_match_real_producer_and_db(self):
        self.success()
        for key, path, value in (
                ("midnight_sha", "last_seq", 3), ("midnight_sha", "user_version", 1),
                ("midnight_sha", "sha256", self.items["timer_db"]["sha256"]),
                ("midnight_sha", "size", 1), ("midnight_sha", "created_us", 1798412400000000),
                ("timer_sha", "size_bytes", 1), ("timer_sha", "seq", 4),
                ("timer_sha", "created_at", "2026-12-28T03:19:05Z"),
                ("timer_meta", "verified", 1), ("timer_meta", "source_db_name", "other.db"),
                ("timer_meta", "verify_result.checks.schema", False),
                ("timer_meta", "verify_result.control.version", 8),
                ("timer_meta", "verify_result.ok", False),
                ("timer_meta", "verify_result.sha256", self.items["midnight"]["sha256"]),
                ("timer_meta", "manifest_path", self.items["midnight_sha"]["original"]),
                ("legacy_file_67", "verified", False), ("legacy_file_68", "created_us", 1)):
            with self.subTest(key=key, field=path):
                data = (self.payload / key).read_bytes()
                obj = dest = json.loads(data)
                *parents, field = path.split(".")
                for parent in parents:
                    dest = dest[parent]
                dest[field] = value
                self.repin_file(key, canonical(obj) + (b"" if key == "midnight_sha" else b"\n"))
                self.denied(check=True)
                self.repin_file(key, data)
        raw = (self.payload / "midnight_sha").read_bytes()
        self.repin_file("midnight_sha", b'{"last_seq":4,' + raw[1:])
        self.denied(check=True)

    def test_no_midnight_aliases_wrong_uuid_or_recombined_directory(self):
        self.success()
        for old, new in (("1798412400000000", "1798416000000000"), ("-4cde-", "-1cde-"),
                         ("/archive/", "/other/"), (".sqlite", ".sqlite3")):
            for row in self.doc["inspector"]["items"]:
                row["original"] = row["original"].replace(old, new)
                self.items[row["id"]].update(row)
            self.approve()
            self.denied(check=True)
            for row in self.doc["inspector"]["items"]:
                row["original"] = row["original"].replace(new, old)
                self.items[row["id"]].update(row)


class EntryOnly(V2Fixture):
    """Issue synthetic evidence independently, including a real backup/restore pair."""

    @classmethod
    def setUpClass(cls):
        if os.getuid() == 0:
            raise RuntimeError("unprivileged fixtures only")
        sys.path.insert(0, str(SCRIPT.resolve().parents[3]))
        try:
            from surebet.inspector.redesign import bettracker_schema, bettracker_journal
            cls.schema, cls.journal = bettracker_schema, bettracker_journal
        finally:
            sys.path.pop(0)

    def tracker(self, key, name, seq, *, wal=False):
        dbfile = self.root.parent / key
        self.schema.migrate(None, dbfile, now=1)
        with closing(sqlite3.connect(dbfile)) as db:
            db.execute("PRAGMA journal_mode=" + ("WAL" if wal else "DELETE"))
            db.execute("UPDATE control SET stopped=1,version=7")
            req = db.execute("SELECT request_id FROM commands").fetchone()[0]
            for n in range(seq):
                db.execute("INSERT INTO events VALUES(?,?,?,?, 'stop','system',NULL,NULL,NULL,"
                           "1,1,'{}','{}',NULL)", (n+1, f"event{n}", req, n))
            db.commit()
        return self.put(key, "legacy_db", "/archive/" + name, dbfile.read_bytes())

    def online_source(self, seed, *, advance=False):
        data = super().online_source(seed)
        path = self.root.parent / "ledger"
        write(path, data)
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("INSERT INTO operations(id,origin,state,version,created_us,snapshot,parent) "
                       "VALUES('op','external','all_accepted',1,1,'{}',NULL),"
                       "('second','external','all_accepted',1,1,'{}','op')")
            req = db.execute("SELECT request_id FROM commands").fetchone()[0]
            for n, book in enumerate(self.schema.V2_BOOK_KEYS[:2]):
                op = "second" if n else "op"
                db.execute("INSERT INTO accounts VALUES(?,?,'test','EUR',2,'active',1,NULL)",
                           (str(n), book))
                native = json.dumps(dict(conditions=f"pilot|attempt=a|unverified_pilot_override=0|leg{n+1}"))
                db.execute("INSERT INTO tickets(id,op,ordinal,account,native,submission,result,"
                           "external_id,accepted_us,accepted_minor,accepted_odds,version) "
                           "VALUES(?,?,0,?,?,'accepted','open',?,1,1,'2',1)",
                           (f"ticket{n}", op, str(n), native, f"ext{n}"))
                event = dict(audit_attempt_id="a", phase="LEG1", external_id="ext0")
                if n:
                    event = dict(audit_attempt_id="a", leg1_op_id="op", leg1_bt_ticket_id="ticket0",
                                 leg1_external_id="ext0", leg2_op_id=op, leg2_bt_ticket_id="ticket1",
                                 leg2_external_id="ext1")
                self.schema._event(db, req, 5+n, "pilot_arb_complete" if n else "pilot_meta",
                                   "system", event, op=op, ticket=f"ticket{n}", account=str(n), effective_us=2+n)
            db.commit()
        return path.read_bytes()

    def replace(self, key, data):
        self.items[key].update(sha256=write(self.payload / key, data), size=len(data))

    def edit_db(self, key, sql):
        path = self.payload / key
        with closing(sqlite3.connect(path)) as db:
            db.executescript(sql)
        self.replace(key, path.read_bytes())

    def graph(self):
        self.edit_db("pilot_a_0", """
            CREATE TABLE pilot_config(id,live_enabled,active_attempt_id);
            INSERT INTO pilot_config VALUES(1,0,NULL);
            CREATE TABLE pilot_attempts(attempt_id,execution_id,mode,status,execution_state,
                finished_at,leg1_bt_op_id,leg1_bt_ticket_id,leg1_ticket_id,leg2_ticket_id);
            INSERT INTO pilot_attempts VALUES('a','exec','LIVE','HEDGED','HEDGED',2,
                'op','ticket0','ext0','ext1');
            CREATE TABLE pilot_decisions(attempt_id,ledger_op_id);
            INSERT INTO pilot_decisions VALUES('a','op');
            CREATE TABLE pilot_submit_intents(attempt_id,phase,intent_id,outcome);
            INSERT INTO pilot_submit_intents VALUES('a','LEG1','i','ACCEPTED');
            INSERT INTO pilot_submit_intents VALUES('a','LEG2','j','ACCEPTED');
        """)
        self.edit_db("pilot_b_0", """
            CREATE TABLE executions(execution_id,state,version);
            INSERT INTO executions VALUES('exec','HEDGED',6);
            CREATE TABLE journal_entries(seq,execution_id,from_state,to_state,recorded_at);
            INSERT INTO journal_entries VALUES(1,'exec',NULL,'PLANNED',1),
                (2,'exec','PLANNED','LEG1_SUBMITTING',1),(3,'exec','LEG1_SUBMITTING','LEG1_CONFIRMED',1),
                (4,'exec','LEG1_CONFIRMED','LEG2_RECALC',1),(5,'exec','LEG2_RECALC','LEG2_SUBMITTING',2),
                (6,'exec','LEG2_SUBMITTING','HEDGED',2);
            CREATE TABLE intents(intent_id,execution_id,phase,status,created_seq,resolved_seq);
            INSERT INTO intents VALUES('i','exec','LEG1','CONFIRMED',2,3),('j','exec','LEG2','CONFIRMED',5,6);
        """)
        self.edit_db("sqlite_1", """
            CREATE TABLE archive_pending(op_id,kind,payload);
            CREATE TABLE archive_quarantine(op_id);
        """)
        self.edit_db("sqlite_2", """
            CREATE TABLE history_replays(batch_id PRIMARY KEY, applied_at);
            INSERT INTO history_replays VALUES('batch',1);
        """)
        self.edit_db("sqlite_3", """
            CREATE TABLE review_proposal(proposal_id,category,entity_type,bookmaker,source,sport,
                native_identifiers_json,status,decision,decision_revision,decided_at,corrected_canonical);
            INSERT INTO review_proposal VALUES('p','identity','participant','b','s','sport',
                '{"native":"n"}','approved','approve',2,1,NULL);
            CREATE TABLE review_audit(id,proposal_id,action,old_revision,new_revision,detail_json,at);
            INSERT INTO review_audit VALUES(1,'p','import:approve',1,2,'{"target_canonical":"c"}',1);
        """)
        self.edit_db("sqlite_4", """
            CREATE TABLE mapping_lifecycle(kind,bookmaker,source,sport,native,canonical,state,revision,
                provenance,updated_at);
            INSERT INTO mapping_lifecycle VALUES('participant','b','s','sport','n','c','VERIFIED',3,
                'manual_review:xlsx_import',1);
            CREATE TABLE verified_binding(kind,bookmaker,source,sport,native,canonical,revoked_at);
            INSERT INTO verified_binding VALUES('participant','b','s','sport','n','c',NULL);
        """)
        return dict(tracker="sqlite_0", pending="sqlite_1", history="sqlite_2",
                    review="sqlite_3", registry="sqlite_4",
                    pilots=[dict(state="pilot_a_0", journal="pilot_b_0")])

    def application(self):
        private = self.root.parent / "app"
        private.mkdir(mode=0o700)
        src, bak, dst = (private / k for k in ("input", "backup", "restore"))
        write(src, (self.payload / "sqlite_0").read_bytes())
        backup = self.schema.backup(src, bak)
        report = self.schema.restore(bak, dst, now=self.start + 5)
        with closing(sqlite3.connect(dst)) as db:
            self.journal.verify(db)
        sidecar = self.put("real_sidecar", "metadata", None, (private / "backup.sha256").read_bytes())
        return dict(snapshot_id=self.doc["snapshot_id"], source=self.ref("sqlite_0"),
                    started_us=self.start+4, finished_us=self.start+6,
                    manifest=self.ref(sidecar["id"]), backup=backup, restore=report,
                    code=dict(backup=digest(Path(self.schema.__file__).read_bytes()),
                              restore=digest(Path(self.schema.__file__).read_bytes()),
                              journal=digest(Path(self.journal.__file__).read_bytes())),
                    restored_sha256=digest(dst.read_bytes()), journal_verified=True,
                    evidence=self.evidence("application_record"))

    def ref(self, key):
        return dict(id=key, sha256=self.items[key]["sha256"])

    def setUp(self):
        super().setUp()
        self.pins = {"RECOVERY_VERIFIER_SHA256": write(self.installed, SCRIPT.read_bytes()),
                     "RECOVERY_PURPOSE": "ENTRY_ONLY"}
        d = self.doc
        d.update(version="ENTRY_ONLY/1", pair=d.pop("inspector"), triple=d.pop("timer"))
        d.pop("daily")
        for name in ("pair", "triple"):
            group = d[name]
            group.update(writer="unknown", revision="unknown", scheduled="unknown")
        d["items"].remove(self.items.pop("metadata_0"))
        d["counts"]["metadata"] -= 1
        (self.payload / "metadata_0").unlink()
        self.items["midnight"]["mtime_ns"] = 1798412401000000000
        for i in (3, 4):
            self.scheduled(27-i, 1798337945300000-i*86400000000, 1, f"legacy_db_{i}",
                           f"legacy_file_{i}", f"legacy_file_{67+i}")
        for i in range(5, 67):
            key = f"legacy_db_{i}"
            self.replace(key, (self.payload / "midnight").read_bytes())
            self.replace(f"legacy_file_{i}", (self.payload / "midnight_sha").read_bytes())
        for role, n in (("config", 412), ("history", 51)):
            for i in range(1, n):
                self.put(f"{role}_{i}", role, f"/inputs/{role}_{i}", b"synthetic")
        self.replace("artifact_0", b"")
        self.start = time.time_ns() // 1000 - 20_000_000
        identity = dict(uid=1, gid=1, mtime_ns=1, mode="0700", acl_sha256=digest(b"acl"))
        d["map"] = dict(snapshot_id=d["snapshot_id"], graph=self.graph(), files={},
                        directories=[dict(identity, path=f"/dir/{i}") for i in range(59)],
                        symlinks=[dict(identity, path=f"/links/{i}", target=f"../inputs/config_{i%104+1}",
                                       resolved=f"config_{i%104+1}") for i in range(122)])
        self.replace("acl_0", b"acl records")
        self.replace("link_0", b"link records")
        self.replace("pin_0", b"revision pins")
        d["map"].update(acl=self.ref("acl_0"), links=self.ref("link_0"), pin=self.ref("pin_0"))
        for i, (k, r) in enumerate(list(self.items.items()), 1):
            if not r["original"]:
                continue
            aliases = ["/outside/"+k] if r["role"] == "config" and int(k.split("_")[1]) < 46 else []
            f = dict(device=1, inode=i, nlink=1+len(aliases), aliases=aliases, acl_sha256=digest(b"acl"))
            if r["role"] in ("sqlite", "pilot_a", "pilot_b", "legacy_db"):
                with closing(sqlite3.connect(f"file:{self.payload/k}?immutable=1&mode=ro", uri=True)) as db:
                    schema = db.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name").fetchall()
                    page_size = db.execute("PRAGMA page_size").fetchone()[0]
                f["schema_sha256"] = digest(canonical(schema))
                if r["role"] != "legacy_db":
                    f.update(method="closed", proof=self.evidence("capture_"+k),
                             from_us=self.start+1, to_us=self.start+2, page_size=page_size)
            d["map"]["files"][k] = f
        d["cut"] = dict(snapshot_id=d["snapshot_id"], window_us=self.start, quiet_us=self.start+1,
                        captured_us=self.start+3, confirmed_us=self.start+7, ram_pending=0,
                        in_flight=0, automatic_writers=0, manual_writers=0, live=False,
                        replays_sha256=digest(b'["batch"]\n'),
                        review_sha256=digest(b'["p",2,"approved"]\n'),
                        registry_sha256=digest(b'["participant","b","s","sport","n","VERIFIED","c",3,'
                                               b'"manual_review:xlsx_import",1,"c",null]\n'),
                        inactive_artifact=self.ref("artifact_0"),
                        proofs={k:self.evidence("proof_"+k) for k in
                                ("before","after","drain","barrier","pilot","ledger","review","archive",
                                 "quarantine","artifact","state")})
        d["app"] = self.application()
        self.auth = dict(snapshot_id=d["snapshot_id"], root=str(self.root), purpose="ENTRY_ONLY",
                         authority="SHUTDOWN_ONLY", command="rollback.py --check", nonce="b"*32,
                         start_us=self.start, start_mono_ns=time.monotonic_ns()-20_000_000_000,
                         expires_us=self.start+900_000_000)
        self.permit = self.root.parent / "authorization"
        self.issue()

    def issue(self, *, rows=True):
        d = self.doc
        if rows:
            for k, f in d["map"]["files"].items():
                f["row_sha256"] = digest(canonical(self.items[k]))
                if "proof" in f:
                    row = self.items[k]
                    source = dict(device=f["device"], inode=f["inode"], uid=row["uid"], gid=row["gid"],
                                  mtime_ns=row["mtime_ns"], permissions=int(row["mode"], 8), bytes=row["size"])
                    proof = dict(source=source, source_after=source, output=dict(bytes=row["size"]),
                                 page_size=f["page_size"], page_count=row["size"]//f["page_size"],
                                 status="ok", rc=0, sha256=row["sha256"], integrity_check="ok",
                                 foreign_key_errors=0, sidecars={}, mode="CLOSED")
                    self.replace("capture_"+k, canonical(proof))
                    f["proof"] = self.ref("capture_"+k)
            for name in ("baseline", "pair", "triple"):
                d[name]["items"] = [deepcopy(self.items[r["id"]]) for r in d[name]["items"]]
        for name in ("pair", "triple"):
            d[name]["baseline_sha256"] = digest(canonical(d["baseline"]))
        d["cut"]["map_sha256"] = digest(canonical(d["map"]))
        d["app"]["cut_sha256"] = digest(canonical(d["cut"]))
        self.pin()
        self.pins["RECOVERY_ENTRY_W0B_SHA256"] = d["baseline"]["evidence"]["sha256"]
        for name in ("baseline", "pair", "triple", "map", "cut", "app"):
            self.pins[f"RECOVERY_ENTRY_{name.upper()}_SHA256"] = digest(canonical(d[name]))
        self.auth["pins"] = {k:v for k,v in self.pins.items() if k.endswith("_SHA256")
                             and k != "RECOVERY_ENTRY_AUTH_SHA256"}
        self.pins["RECOVERY_ENTRY_AUTH_SHA256"] = write(self.permit, canonical(self.auth))

    def check(self, **kwargs):
        with self.permit.open("rb") as stream:
            return self.invoke(check=True, stdin=stream, **kwargs)

    def refusal(self, reason=None, **kwargs):
        result = self.check(**kwargs)
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertRegex(result.stderr, r"\AFAIL [a-z_]+\n\Z")
        if reason:
            self.assertEqual(result.stderr, f"FAIL {reason}\n")

    def test_entry_standalone_recovers_all_images_once_and_only_for_shutdown(self):
        shutil.rmtree(self.trusted.parent)
        result = self.check(inject="""
import sqlite3
count = 0
class Traced(sqlite3.Connection):
    def backup(self, target, **kw):
        global count
        super().backup(target, **kw)
        count += 1
connect = sqlite3.connect
sqlite3.connect = lambda *a, **kw: connect(*a, factory=Traced, **kw)
real = command
def command():
    rc = real()
    return rc if rc or count == 95 else 2
""")
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(result.stdout, f"ENTRY_ONLY_CHECKED sqlite=95 files={len(self.items)} "
                         "historical=3 additions=2 authority=SHUTDOWN_ONLY\n")

    def test_entry_refuses_seal_missing_or_mixed_pins(self):
        self.installed.unlink()
        with self.permit.open("rb") as stream:
            self.denied(stdin=stream)
        self.assertFalse(self.installed.exists())
        write(self.installed, SCRIPT.read_bytes())
        for key in tuple(self.pins):
            with self.subTest(key=key), patch.dict(self.pins):
                del self.pins[key]
                self.refusal()
        with patch.dict(self.pins, RECOVERY_TIMER_SHA256="f"*64):
            self.refusal()
        self.denied(check=True, stdin=subprocess.DEVNULL)
        with patch.dict(self.pins, RECOVERY_PURPOSE="SHUTDOWN_ONLY"):
            self.refusal("authority")
        for key in ("RECOVERY_VERIFIER_SHA256", "RECOVERY_INVENTORY_SHA256", "RECOVERY_ENTRY_APP_SHA256"):
            with patch.dict(self.pins, {key:"c"*64}):
                self.refusal("authority")

    def test_entry_consumption_is_external_but_withdrawal_and_deadline_are_checked(self):
        for field, value in (("expires_us", self.start+900_000_001), ("expires_us", self.start+10),
                             ("authority", "DEPLOY"), ("nonce", ""), ("command", "rollback.py --seal"),
                             ("start_mono_ns", time.monotonic_ns()-901_000_000_000)):
            with self.subTest(field=field), patch.dict(self.auth, {field:value}):
                self.issue()
                self.refusal("authority")
        self.issue()
        self.refusal("authority", inject="""
import os
g = command.__globals__
real = g['run']
def run(*a, **kw):
    result = real(*a, **kw)
    os.unlink('../authorization')
    return result
g['run'] = run
""")
        self.issue()
        self.refusal("authority", inject="""
import time
g = command.__globals__
real = g['run']
def run(*a, **kw):
    result = real(*a, **kw)
    now = time.monotonic_ns()
    time.monotonic_ns = lambda: now + 901_000_000_000
    return result
g['run'] = run
""")
        self.refusal("authority", inject="""
import time
g = command.__globals__
real = g['run']
def run(*a, **kw):
    result = real(*a, **kw)
    now = time.time_ns()
    time.time_ns = lambda: now - 10_000_000_000
    return result
g['run'] = run
""")

    def test_entry_reapproved_graph_or_proofs_cannot_be_ambiguous(self):
        d = self.doc
        m, c, app = d["map"], d["cut"], d["app"]
        for record, changes, reason in (
                (d["pair"], dict(writer="inspector"), "addition"),
                (d["triple"], dict(scheduled=True), "addition"),
                (d["pair"], dict(items=d["triple"]["items"][:2]), "partition"),
                (d["pair"], dict(evidence=d["triple"]["evidence"]), "evidence"),
                (m["graph"], dict(registry="sqlite_3"), "graph"),
                (m, dict(directories=m["directories"][:-1]), "map"),
                (m["symlinks"][0], dict(resolved="config_2"), "map"),
                (m["symlinks"][0], dict(target="../links/1/../../inputs/config_1"), "map"),
                (m["files"]["config_0"], dict(aliases=["/inputs/config_1"]), "map"),
                (m["files"]["config_0"], dict(inode=m["files"]["config_1"]["inode"]), "map"),
                (m["files"]["sqlite_0"], dict(proof=m["files"]["sqlite_1"]["proof"]), "evidence"),
                (m["files"]["sqlite_0"], dict(to_us=self.start+4), "cut"),
                (m["files"]["sqlite_0"], dict(schema_sha256="b"*64), "schema"),
                (c, dict(ram_pending=False), "cut"), (c, dict(automatic_writers=1), "cut"),
                (c, dict(inactive_artifact=None), "map"),
                (c, dict(confirmed_us=self.start+4), "cut"),
                (c, dict(replays_sha256=digest(b"")), "archive"),
                (c, dict(review_sha256=digest(b"")), "review"),
                (app, dict(source=self.ref("sqlite_1")), "app"),
                (app["backup"], dict(size=1), "app"),
                (app["restore"], dict(stopped=False), "app"),
                (app["restore"], dict(last_seq=5), "app"),
                (app, dict(journal_verified=False), "app")):
            with self.subTest(reason=reason, fields=list(changes)), patch.dict(record, changes):
                self.issue(rows=False)
                self.refusal(reason)

    def test_entry_private_image_and_sidecar_bound_to_actual_ledger(self):
        self.replace("real_sidecar", (self.payload / "midnight_sha").read_bytes())
        self.doc["app"]["manifest"] = self.ref("real_sidecar")
        self.issue()
        self.refusal("evidence")
        src, dst = (self.root.parent / "app" / k for k in ("other", "other_backup"))
        self.schema.migrate(None, src, now=2)
        self.schema.backup(src, dst)
        self.replace("real_sidecar", (self.root.parent / "app" / "other_backup.sha256").read_bytes())
        self.doc["app"]["manifest"] = self.ref("real_sidecar")
        self.issue()
        self.refusal("app")

    def test_entry_pinned_failed_or_reassigned_capture_is_refused(self):
        key = "capture_sqlite_0"
        original = json.loads((self.payload / key).read_bytes())
        for changes in (dict(rc=1), dict(sha256="b"*64), dict(source_after={}),
                        dict(foreign_key_errors=False), dict(sidecars={"wal": {}})):
            self.replace(key, canonical(dict(original, **changes)))
            self.doc["map"]["files"]["sqlite_0"]["proof"] = self.ref(key)
            self.issue(rows=False)
            self.refusal("capture")

    def test_entry_online_capture_checks_source_and_wal_identity(self):
        key = "capture_sqlite_0"
        image = self.doc["map"]["files"]["sqlite_0"]
        row = self.items["sqlite_0"]
        row.update(uid=1, gid=1)
        image.update(method="sqlite_snapshot", row_sha256=digest(canonical(row)))
        data = json.loads((self.payload / key).read_bytes())
        data.pop("source_after")
        data["source"].update(uid=1, gid=1)
        data.update(mode="WAL", sidecars={"wal":dict(device=1, inode=5000, uid=1, gid=1),
                                          "shm":dict(device=1, inode=5001, uid=1, gid=1)})

        def reissue():
            self.replace(key, canonical(data))
            image["proof"] = self.ref(key)
            self.issue(rows=False)
        reissue()
        self.assertEqual(self.check().returncode, 0)
        for inode in (5001, image["inode"], self.doc["map"]["files"]["sqlite_1"]["inode"]):
            data["sidecars"]["wal"]["inode"] = inode
            reissue()
            self.refusal("capture")

    def test_entry_without_explicitly_mapped_whole_state_is_refused(self):
        del self.doc["map"]["files"]["history_1"]
        self.issue()
        self.refusal("map")

    def test_entry_extra_source_and_invented_roles_are_not_permitted(self):
        self.put("additional", "config", "/extra", b"extra")
        self.issue()
        self.refusal("map")

    def test_entry_five_points_and_all_companions_are_checked(self):
        for key in ("midnight_sha", "timer_meta", "legacy_file_2", "legacy_file_58"):
            with self.subTest(key=key):
                data = (self.payload / key).read_bytes()
                try:
                    self.replace(key, data+b" ")
                    self.issue()
                    self.refusal()
                finally:
                    self.replace(key, data)
        self.doc["triple"]["created_us"] += 1_000_000
        self.issue()
        self.refusal("daily")

    def test_entry_pair_cannot_advance_past_current_or_be_misdated(self):
        self.items["midnight"]["mtime_ns"] = 1
        self.issue()
        self.refusal("daily")
        self.items["midnight"]["mtime_ns"] = 1798412401000000000
        self.edit_db("midnight", """
            INSERT INTO events SELECT 5,'e5',request_id,4,'stop','system',NULL,NULL,NULL,
                1,1,'{}','{}',NULL FROM commands;
            INSERT INTO events SELECT 6,'e6',request_id,5,'stop','system',NULL,NULL,NULL,
                1,1,'{}','{}',NULL FROM commands;
            INSERT INTO events SELECT 7,'e7',request_id,6,'stop','system',NULL,NULL,NULL,
                1,1,'{}','{}',NULL FROM commands;
            INSERT INTO events SELECT 8,'e8',request_id,7,'stop','system',NULL,NULL,NULL,
                1,1,'{}','{}',NULL FROM commands;
        """)
        checksum = json.loads((self.payload / "midnight_sha").read_bytes())
        checksum.update(last_seq=8, sha256=self.items["midnight"]["sha256"],
                        size=self.items["midnight"]["size"])
        self.replace("midnight_sha", canonical(checksum))
        self.issue()
        self.refusal("source")

    def test_entry_real_cross_database_inconsistencies_survive_repinning(self):
        for key, sql, reason in (
            ("pilot_a_0", "UPDATE pilot_config SET active_attempt_id='a'", "pilot"),
            ("pilot_a_0", "UPDATE pilot_attempts SET leg1_bt_ticket_id='ticket1'", "pilot"),
            ("pilot_b_0", "UPDATE executions SET version=3", "pilot"),
            ("pilot_b_0", "UPDATE intents SET status='UNCERTAIN'", "pilot"),
            ("pilot_b_0", "UPDATE intents SET resolved_seq=1", "pilot"),
            ("pilot_b_0", "UPDATE journal_entries SET to_state='OTHER' WHERE seq=4;"
             "UPDATE journal_entries SET from_state='OTHER' WHERE seq=5", "pilot"),
            ("pilot_b_0", "UPDATE journal_entries SET to_state='OTHER' WHERE seq=1;"
             "UPDATE journal_entries SET from_state='OTHER' WHERE seq=2", "pilot"),
            ("sqlite_0", "UPDATE operations SET parent=NULL WHERE id='second'", "pilot"),
            ("sqlite_0", "UPDATE tickets SET native='{}' WHERE id='ticket1'", "pilot"),
            ("sqlite_1", "INSERT INTO archive_pending VALUES('batch','write','[]')", "archive"),
            ("sqlite_2", "DELETE FROM history_replays", "archive"),
            ("sqlite_3", "DELETE FROM review_proposal", "review"),
            ("sqlite_4", "UPDATE mapping_lifecycle SET state='REJECTED'", "review"),
            ("sqlite_4", "UPDATE mapping_lifecycle SET revision=4", "review"),
            ("sqlite_4", "UPDATE verified_binding SET revoked_at=2", "review"),
            ("sqlite_0", "UPDATE tickets SET accepted_us=NULL", "ledger"),
            ("sqlite_0", "INSERT INTO holds VALUES('ticket0','reserved',1,1,NULL)", "ledger"),
            ("sqlite_0", "DROP TRIGGER events_no_update; UPDATE events SET data='[1]' WHERE seq=2;"
             "CREATE TRIGGER events_no_update BEFORE UPDATE ON events "
             "BEGIN SELECT RAISE(ABORT, 'events je insert-only'); END;", "ledger")):
            with self.subTest(key=key, sql=sql):
                data = (self.payload / key).read_bytes()
                try:
                    self.edit_db(key, sql)
                    self.doc["app"]["source"] = self.ref("sqlite_0")
                    self.issue()
                    self.refusal(reason)
                finally:
                    self.replace(key, data)


if __name__ == "__main__":
    unittest.main()
