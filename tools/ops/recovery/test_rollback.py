"""Disposable, unprivileged integration tests; only synthetic inputs."""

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
import unittest
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo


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
    seal_action = "--seal"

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

    def invoke(self, *, check=False, cli=False, inject="", action=None):
        command = [sys.executable, "-ISB"]
        if not cli:
            command.extend(["-c", RUN % inject])
        command += ["rollback.py" if check else str(self.trusted),
                    action or ("--check" if check else self.seal_action)]
        return subprocess.run(command, cwd=self.root, env=self.pins, capture_output=True,
                              text=True, timeout=15, check=False)

    def success(self, **kwargs):
        result = self.invoke(**kwargs)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(result.stdout, "CHECKED sqlite=93 files=267 daily=3\n"
                         if kwargs.get("check") else "SEALED\n")

    def denied(self, **kwargs):
        result = self.invoke(**kwargs)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertRegex(result.stderr, r"\AFAIL [a-z_]+\n\Z")


class Recovery(Fixture):
    def test_cold_context_never_seals_or_checks_v1(self):
        self.denied(action="--seal-cold")
        self.success()
        for key in ("RECOVERY_COLD_SHA256", "RECOVERY_TIMERS_SHA256",
                    "RECOVERY_HISTORY_SHA256", "RECOVERY_CURRENT_SHA256"):
            self.pins[key] = "d" * 64
            self.denied(check=True)
            del self.pins[key]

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


class ArchiveFixture(Fixture):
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
        self.handoff(base, common, inspector, check, timer, point)


class VersionTwo(ArchiveFixture):
    def handoff(self, base, common, inspector, check, timer, point):
        self.doc.update(
            version=2, baseline=base, daily=deepcopy(base["daily"][1:] + [point]),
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

    def test_cold_context_never_replaces_v2_writer_evidence(self):
        self.denied(action="--seal-cold")
        self.success()
        for key in ("RECOVERY_COLD_SHA256", "RECOVERY_TIMERS_SHA256",
                    "RECOVERY_HISTORY_SHA256", "RECOVERY_CURRENT_SHA256"):
            self.pins[key] = "d" * 64
            self.denied(check=True)
            del self.pins[key]
        self.doc["inspector"].pop("evidence")
        self.approve()
        result = self.invoke(check=True)
        self.assertEqual((result.returncode, result.stderr), (1, "FAIL verification\n"))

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


class ColdCapture(ArchiveFixture):
    """A fresh independent inventory, without any inspector attestation."""

    seal_action = "--seal-cold"
    timer = "surebet-server-bettracker-backup.timer"
    old = "67f7d55f6ca09331488c68fc9f65c6267cf3643e"
    current = "b" * 40  # independently approved synthetic release

    def invoke(self, *, inject="", **kwargs):
        # The synthetic calendar extends through Jan 2, regardless of the CI clock.
        return super().invoke(inject="import time; time.time_ns = lambda: 1798930800000000000\n"
                              + inject, **kwargs)

    def tracker(self, *args, **kwargs):
        row = super().tracker(*args, **kwargs)
        self.folder = self.root.parent / "rotation"
        row["original"] = str(self.folder / Path(row["original"]).name)
        return row

    def test_one_nanosecond_after_close_is_too_late(self):
        closed = self.doc["cold"]["closed_us"]
        self.items["sqlite_0"]["mtime_ns"] = closed * 1000 + 1
        self.approve()
        self.denied()
        self.items["sqlite_0"]["mtime_ns"] -= 1
        self.approve()
        self.success()

    def test_closure_in_future_even_on_same_day_is_refused(self):
        now = self.doc["cold"]["closed_us"] - 1
        self.denied(inject=f"import time; time.time_ns = lambda: {now * 1000}")

    def handoff(self, base, common, inspector, check, timer, point):
        inspector["mtime_ns"] = check["mtime_ns"] = 1798412410000000000
        # Give all five original triples and all 62 pairs genuine wire formats.
        publications = []
        for i, us in enumerate((1797992345000000, 1798078745000000), start=3):
            db = f"legacy_db_{i}"
            self.scheduled(20 + i, us, 0, db, f"legacy_file_{i}", f"legacy_file_{67+i}")
            publications.append(dict(db=db, created_us=us, writer="cli", purpose="manual",
                                     revision=self.old, evidence=self.evidence(f"manual_{i}")))
        for p in base["daily"] + [point]:
            us = json.loads((self.payload / p["meta"]).read_bytes())["created_us"]
            publications.append(dict(db=p["db"], created_us=us, writer=self.timer,
                                     purpose="scheduled", revision=self.old,
                                     evidence=base["schedule"] if p != point else self.evidence("timer_record")))
        self.tracker("legacy_db_5", "template", 0, wal=True)
        content = (self.payload / "legacy_db_5").read_bytes()
        start = datetime(2026, 10, 23, tzinfo=ZoneInfo("Europe/Bratislava"))
        for i in range(5, 67):
            us = int((start + timedelta(days=i - 5)).timestamp()) * 1_000_000
            name = f"bettracker-{us}-a1234567-89ab-4cde-8fed-0123456789ab.sqlite"
            db = self.put(f"legacy_db_{i}", "legacy_db", str(self.folder / name), content)
            report = dict(sha256=db["sha256"], size=db["size"], application_id=0x42545452,
                          user_version=2, last_seq=0)
            sha = self.put(f"legacy_file_{i}", "legacy_file", db["original"] + ".sha256", canonical(report))
            sha["mtime_ns"] = db["mtime_ns"] = us * 1000
        base["items"] = [self.items[r["id"]].copy() for r in base["items"]]
        common["baseline_sha256"] = digest(canonical(base))
        self.doc.update(version=3, baseline=base, daily=deepcopy(base["daily"][1:] + [point]),
                        history=dict(source=common["source"], source_identity=[1, 2],
                                     baseline_sha256=common["baseline_sha256"], timezone=common["timezone"],
                                     revisions={self.old: 1}, publications=publications),
                        current=dict(directory=str(self.folder), snapshot_id=common["snapshot_id"],
                                     evidence=self.evidence("current_record"), items=self.archive_ids()),
                        timers=dict(snapshot_id=common["snapshot_id"],
                                    days=[dict(date=point["date"], outcome="created", db=point["db"])]))
        self.days = self.doc["timers"]["days"]
        self.doc["cold"] = dict(root=self.doc["root"], snapshot_id=common["snapshot_id"],
                                timezone=common["timezone"], source=common["source"], source_identity=[1, 2],
                                baseline_sha256=common["baseline_sha256"], closed_us=1798425000000000,
                                evidence=self.evidence("cold_record"))
        self.approve()

    def archive_ids(self):
        return [r["id"] for r in self.doc["items"] if r["role"] in ("legacy_db", "legacy_file")]

    def approve(self):
        # Test-only independent authorizations, also used to exercise structural refusals.
        self.doc["history"]["items_sha256"] = digest(canonical([self.items[k] for k in self.archive_ids()]))
        self.doc["current"]["history_sha256"] = digest(canonical(self.doc["history"]))
        self.doc["timers"]["history_sha256"] = digest(canonical(self.doc["history"]))
        self.doc["cold"].update(items_sha256=digest(canonical(self.doc["items"])),
                                history_sha256=digest(canonical(self.doc["history"])),
                                current_sha256=digest(canonical(self.doc["current"])),
                                timers_sha256=digest(canonical(self.doc["timers"])))
        for key in ("baseline", "history", "current", "timers", "cold"):
            self.pins[f"RECOVERY_{key.upper()}_SHA256"] = digest(canonical(self.doc[key]))
        self.pin()

    def test_explicit_cold_seal_and_standalone_check_quick_check_every_db(self):
        self.denied(action="--seal")
        self.assertNotIn("inspector_record", self.items)
        for check in (False, True):
            if check:
                shutil.rmtree(self.trusted.parent)
            result = self.invoke(check=check, inject="""
import sqlite3
connect = sqlite3.connect
checks = []
def observe(*args, **kwargs):
    db = connect(*args, **kwargs)
    queries = []
    db.set_trace_callback(queries.append)
    checks.append(queries)
    return db
sqlite3.connect = observe
invoke = command
def command():
    rc = invoke()
    required = {"PRAGMA quick_check", "PRAGMA integrity_check", "PRAGMA foreign_key_check"}
    if not rc and (len(checks) != 2 * 95 or not all(required <= set(q) for q in checks)):
        return 2
    return rc
""")
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            self.assertEqual(result.stdout, "CHECKED sqlite=95 files=279 daily=3\n"
                             if check else "SEALED\n")

    def add_next_pair(self):
        day_us = 1798498800000000
        row = self.tracker("next_pair", f"bettracker-{day_us}-a1234567-89ab-4cde-8fed-0123456789ab.sqlite",
                           5, wal=True)
        row["mtime_ns"] = day_us * 1000
        report = dict(sha256=row["sha256"], size=row["size"], application_id=0x42545452,
                      user_version=2, last_seq=5)
        self.put("next_sha", "legacy_file", row["original"] + ".sha256", canonical(report))
        self.doc["current"]["items"] = self.archive_ids()
        self.doc["cold"]["closed_us"] = day_us + 60_000_000

    def test_midnight_pair_is_not_a_new_scheduled_point(self):
        self.add_next_pair()
        self.approve()
        self.denied()  # even a partial day needs an independent record
        self.days.append(dict(date="2026-12-29", outcome="pending", due_us=1798510745000000,
                              evidence=self.evidence("pending")))
        self.approve()
        self.success()

    def next_timer(self, seq):
        _, point = self.scheduled(29, 1798510745123456, seq, "next_db", "next_sum", "next_meta")
        self.days.append(dict(date=point["date"], outcome="created", db="next_db"))
        self.doc["history"]["publications"].append(dict(
            db="next_db", created_us=1798510745123456, writer=self.timer, purpose="scheduled",
            revision=self.old, evidence=self.evidence("next_record")))
        self.doc["current"]["items"] = self.archive_ids()
        self.doc["cold"]["closed_us"] = 1798511000000000
        return point

    def test_later_timer_moves_last_three_without_daily_pair(self):
        point = self.next_timer(6)
        self.approve()
        self.denied()  # complete archive but stale daily list
        self.doc["daily"] = self.doc["daily"][1:] + [point]
        self.approve()
        self.success()
        result = self.invoke(check=True)
        self.assertEqual((result.returncode, result.stdout, result.stderr),
                         (0, "CHECKED sqlite=96 files=283 daily=3\n", ""))
        self.days.pop()
        self.doc["daily"] = self.doc["baseline"]["daily"][1:] + [self.doc["daily"][1]]
        self.approve()
        self.denied(check=True)  # cannot leave the later triplet unclassified

    def test_regression_between_publications_even_below_current_seq(self):
        point = self.next_timer(4)  # 5 → 4 → current 6
        self.doc["daily"] = self.doc["daily"][1:] + [point]
        self.approve()
        self.assertEqual(self.invoke().stderr, "FAIL sequence\n")

    def test_documented_downtime_preserves_last_three_and_cannot_mask_a_gap(self):
        self.doc["cold"]["closed_us"] = 1798597145000000
        self.days.extend([
            dict(date="2026-12-29", outcome="downtime", evidence=self.evidence("stop")),
            dict(date="2026-12-30", outcome="pending", due_us=1798597200000000,
                 evidence=self.evidence("delay"))])
        self.approve()
        self.success()
        for due in (self.doc["cold"]["closed_us"], 1798597500000001):  # 03:25:00 + 1 µs
            self.days[2]["due_us"] = due
            self.approve()
            self.denied(check=True)
        self.days[2]["due_us"] = 1798597200000000
        for key, wrong in (("evidence", self.doc["cold"]["evidence"]), ("outcome", "pending"),
                           ("date", "2026-12-30"), ("outcome", "failed")):
            row = self.days[1]
            old, row[key] = row[key], wrong
            self.approve()
            self.denied(check=True)
            row[key] = old
        self.days.pop(1)
        self.approve()
        self.denied(check=True)

    def rotated(self, *, catchup=None, later=False):
        # Only the test process imports the real producer. The sealed verifier
        # has neither a repository nor an import path.
        with patch.object(sys, "path", [str(SCRIPT.resolve().parents[3]), *sys.path]):
            from surebet.inspector.redesign import bettracker_backup as producer
            from surebet.inspector.redesign import bettracker_schema as schema
            from surebet.inspector.redesign.bettracker_store import Ledger

        self.folder.mkdir(mode=0o700)
        src = self.root.parent / "source" / "tracker.db"
        midnight = 1798498800000000  # Dec 29, 00:00 local
        day = 86_400_000_000
        schema.migrate(None, src, now=midnight)
        with closing(sqlite3.connect(src)) as db:
            request_id, = db.execute("SELECT request_id FROM commands").fetchone()
            for n in range(6):
                schema._event(db, request_id, n, "fixture", "system", {}, effective_us=midnight)
            db.commit()
        history = self.doc["history"]
        history["revisions"][self.current] = 2
        files = {}

        def preserve(key, writer, purpose, result, *, date=None):
            self.assertIs(result["verified"], True)
            for suffix, role, field in (("", "legacy_db", "backup_path"),
                                        ("_sum", "legacy_file", "manifest_path"),
                                        ("_meta", "legacy_file", "meta_path")):
                path = Path(result[field])
                self.put(key + suffix, role, str(path), path.read_bytes())
                files[path.name] = key + suffix
            history["publications"].append(dict(
                db=key, writer=writer, purpose=purpose, revision=self.current,
                evidence=self.evidence(key + "_record"), created_us=result["created_us"]))
            if purpose == "scheduled":
                self.doc["daily"] = self.doc["daily"][1:] + [dict(
                    date=date,
                    db=key, meta=key + "_meta", sha256=result["sha256"],
                    meta_sha256=self.items[key + "_meta"]["sha256"])]

        def take(now, scheduled=False):
            return producer.create_verified_backup(src, self.folder, now_us=now, scheduled=scheduled)

        with Ledger(src, backup_dir=self.folder) as ledger:
            ledger.daily_backup(midnight + 1_000_000)
            self.assertTrue(ledger.backed_up(midnight + 1_000_000))
            receipt = json.loads(Path(str(src) + ".backup.json").read_bytes())
            self.assertEqual(receipt["scheduled"], midnight + 1_000_000)
            path = self.folder / receipt["proofs"][0]["filename"]
            meta_path = producer.meta_path_for(path)
            meta = json.loads(meta_path.read_bytes())
            self.assertEqual(meta["format_version"], 2)
            preserve("ledger", "ledger", "scheduled", dict(meta, meta_path=meta_path), date="2026-12-29")
            for offset, key in enumerate(("ledger", "manual")):
                start = midnight + offset * day
                if offset:
                    manual = take(start + 1_000_000)
                    self.assertIs(manual["created"], True)
                    preserve("manual", "cli", "manual", manual)
                checked = start + 11_945_000_000  # 03:19:05
                recheck = take(checked, scheduled=True)
                self.assertIs(recheck["created"], False)
                self.assertEqual(files[recheck["filename"]], key)
                self.days.append(dict(
                    date=f"2026-12-{29+offset}", outcome="rechecked", checked_us=checked,
                    db=key, revision=self.current, evidence=self.evidence(key + "_recheck")))
                if not offset:
                    predeploy = take(checked + 1_000_000)
                    self.assertIs(predeploy["created"], True)
                    preserve("deploy", "cli", "predeploy", predeploy)
                    self.assertFalse(path.exists())  # rotated; the independent copy must survive
            now = midnight + 2 * day + 11_945_000_000
            latest = take(now, scheduled=True)
            self.assertIs(latest["created"], True)
            preserve("recent", self.timer, "scheduled", latest, date="2026-12-31")
            self.days.append(dict(date="2026-12-31", outcome="created", db="recent"))
            kept = ("deploy", "manual", "recent")
            if catchup:
                self.days.append(dict(date="2027-01-01", outcome="downtime", evidence=self.evidence("outage")))
                now = 1798846800000000  # Jan 2, 00:40 local, after a missed Jan 1 activation
                if catchup == "rechecked":
                    manual = take(now - 60_000_000)
                    self.assertIs(manual["created"], True)
                    preserve("early", "cli", "manual", manual)
                latest = take(now, scheduled=True)
                self.assertIs(latest["created"], catchup == "created")
                self.assertIs(latest["verified"], True)
                record = dict(date="2027-01-02", outcome=catchup, db="early")
                if latest["created"]:
                    preserve("early", self.timer, "scheduled", latest, date=record["date"])
                else:
                    self.assertEqual(files[latest["filename"]], "early")
                    record.update(checked_us=now, revision=self.current, evidence=self.evidence("early_check"))
                if later:
                    now = 1798856345000000  # regular activation at 03:19:05
                    second = take(now, scheduled=True)
                    self.assertIs(second["created"], False)
                    self.assertIs(second["verified"], True)
                    self.assertEqual((second["filename"], second["sha256"], second["created_us"]),
                                     (latest["filename"], latest["sha256"], latest["created_us"]))
                    record["later_recheck"] = dict(db="early", revision=self.current, checked_us=now,
                                                   evidence=self.evidence("regular_check"))
                self.days.append(record)
                kept = ("manual", "recent", "early")
        status = producer.inspect_backup_readiness(self.folder, db_path=src, verify_all=True, now_us=now)
        self.assertIs(status["ready"], True)
        self.assertEqual((status["total_verified_count"], status["total_backup_count"]), (3, 3))
        self.assertEqual((status["latest_filename"], status["sha256"]), (latest["filename"], latest["sha256"]))
        self.assertEqual(src.read_bytes()[18:20], b"\2\2")
        for suffix in ("-wal", "-shm", "-journal"):
            self.assertFalse(Path(str(src) + suffix).exists())
        self.put("sqlite_0", "sqlite", str(src), src.read_bytes())
        for obj in (history, self.doc["cold"]):
            obj.update(source=str(src), source_identity=[src.stat().st_dev, src.stat().st_ino])
        self.doc["cold"]["closed_us"] = now + 60_000_000
        self.doc["current"]["items"] = [files[p.name] for p in self.folder.iterdir()]
        self.assertCountEqual(self.doc["current"]["items"],
                              [k + s for k in kept for s in ("", "_sum", "_meta")])
        self.approve()

    def test_persistent_timer_creates_before_calendar_time(self):
        self.rotated(catchup="created")
        self.assertEqual([p["db"] for p in self.doc["daily"]], ["ledger", "recent", "early"])
        self.success()
        self.days.pop(-2)  # a catch-up never fills the missing day's evidence
        self.approve()
        self.denied(check=True)

    def test_persistent_timer_rechecks_before_calendar_time(self):
        self.rotated(catchup="rechecked")
        self.assertEqual([p["db"] for p in self.doc["daily"]], ["timer_db", "ledger", "recent"])
        self.success()
        self.days[-1]["evidence"] = self.days[-2]["evidence"]
        self.approve()
        self.denied(check=True)

    def test_persistent_creation_then_regular_recheck_counts_once(self):
        self.rotated(catchup="created", later=True)
        self.success()
        result = self.invoke(check=True)
        self.assertEqual((result.returncode, result.stdout, result.stderr),
                         (0, "CHECKED sqlite=100 files=303 daily=3\n", ""))
        row = self.days[-1]
        later = row["later_recheck"]
        original_pin = self.pins["RECOVERY_TIMERS_SHA256"]
        for field, wrong in (("db", "recent"), ("checked_us", 1798846800000000),
                             ("checked_us", self.doc["cold"]["closed_us"] + 1),
                             ("revision", self.old), ("outcome", "created"),
                             ("evidence", self.doc["history"]["publications"][-1]["evidence"])):
            with self.subTest(field=field):
                row["later_recheck"] = dict(later, **{field: wrong})
                self.approve()
                self.denied(check=True)
        row["later_recheck"] = dict(later, checked_us=later["checked_us"] - 1)
        self.approve()
        self.pins["RECOVERY_TIMERS_SHA256"] = original_pin
        self.denied(check=True)

    def test_persistent_and_regular_rechecks_require_distinct_ordered_proofs(self):
        self.rotated(catchup="rechecked", later=True)
        self.success()
        result = self.invoke(check=True)
        self.assertEqual((result.returncode, result.stdout, result.stderr),
                         (0, "CHECKED sqlite=100 files=304 daily=3\n", ""))
        row = self.days[-1]
        later = row["later_recheck"]
        for wrong in (None, {}, dict(later, evidence=row["evidence"]),
                      dict(later, checked_us=row["checked_us"] - 1)):
            row["later_recheck"] = wrong
            self.approve()
            self.denied(check=True)

    def test_real_rotation_rechecks_and_closed_wal_are_repeatable_offline(self):
        self.rotated()
        self.assertEqual([p["db"] for p in self.doc["daily"]], ["timer_db", "ledger", "recent"])
        self.success()
        shutil.rmtree(self.folder)
        shutil.rmtree(self.trusted.parent)

        def state():
            return {p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                    for p in [self.root, *self.root.rglob("*")]}

        before = state()
        for _ in range(2):
            result = self.invoke(check=True)
            self.assertEqual((result.returncode, result.stdout, result.stderr),
                             (0, "CHECKED sqlite=99 files=297 daily=3\n", ""))
            self.assertEqual(state(), before)

    def test_current_producer_requires_exact_evidence_identity_and_history(self):
        self.rotated()
        self.success()
        history, current = self.doc["history"], self.doc["current"]
        publications = history["publications"]
        recheck = self.days[1]
        for obj, field, wrong in (
                (history, "revisions", {self.old: 1}), (history, "revisions", {self.old: 1, self.current: 1}),
                (history, "source_identity", [True, 1]), (publications[-1], "revision", "c" * 40),
                (publications[-2], "purpose", "scheduled"), (publications[-3], "writer", "ledger"),
                (publications[-3], "evidence", publications[-2]["evidence"]),
                (history, "publications", publications[:-3] + publications[-2:]),
                (recheck, "db", "deploy"), (recheck, "checked_us", 1798498800000000),
                (recheck, "revision", self.old), (recheck, "outcome", "created"),
                (self.days[2], "db", "ledger"),
                (current, "items", [key.replace("deploy", "ledger") for key in current["items"]]),
                (current, "items", self.archive_ids()), (current, "directory", "/other"),
                (self.doc["daily"][1], "db", "manual")):
            with self.subTest(field=field):
                old, obj[field] = obj[field], wrong
                self.approve()
                self.denied(check=True)
                obj[field] = old
        for key in ("ledger_meta", "deploy_meta", "manual_meta", "recent_meta"):
            row = self.items[key]
            old = (self.payload / key).read_bytes()
            meta = json.loads(old)
            meta["source_identity"][1] += 1
            self.put(key, "legacy_file", row["original"], canonical(meta) + b"\n")
            for p in self.doc["daily"]:
                if p["meta"] == key:
                    p["meta_sha256"] = row["sha256"]
            self.approve()
            self.denied(check=True)
            self.put(key, "legacy_file", row["original"], old)
            for p in self.doc["daily"]:
                if p["meta"] == key:
                    p["meta_sha256"] = row["sha256"]

    def test_existing_receipt_cannot_be_followed_by_new_scheduled_publication(self):
        self.rotated()
        early, late = self.doc["history"]["publications"][-4:-2]
        early.update(writer="cli", purpose="manual")
        late.update(writer="ledger", purpose="scheduled")
        self.doc["daily"][1].update(db="deploy", meta="deploy_meta",
                                    sha256=self.items["deploy"]["sha256"],
                                    meta_sha256=self.items["deploy_meta"]["sha256"])
        self.approve()
        self.denied()  # a verified same-day receipt already existed at the timer recheck

    def test_no_missing_stale_or_mixed_pins_on_either_action(self):
        for check in (False, True):
            if check:
                self.success()
            for name in self.pins.copy():
                saved = self.pins.pop(name)
                self.denied(check=check)
                self.pins[name] = "d" * 64
                self.denied(check=check)
                self.pins[name] = saved
            for key in ("RECOVERY_INSPECTOR_SHA256", "RECOVERY_TIMER_SHA256"):
                self.pins[key] = "d" * 64
                self.denied(check=check)
                del self.pins[key]

    def test_cold_pin_binds_complete_rows_even_with_new_inventory_pin(self):
        self.success()
        for key in ("config_0", "sqlite_0", "midnight", "midnight_sha", "timer_db",
                    "legacy_db_66", "helper_0", "reverse_0", "pilot_b_0"):
            self.items[key]["uid"] += 1
            self.pin()
            self.denied(check=True)
            self.items[key]["uid"] -= 1

    def test_no_reapproved_unbound_evidence_timer_or_capture(self):
        self.success()
        cold, timer = self.doc["cold"], self.doc["history"]["publications"][-1]
        for obj, key, wrong in (
                (cold, "source", "/unmounted/sqlite_1"), (cold, "snapshot_id", "b" * 32),
                (cold, "root", "/other"), (cold, "closed_us", timer["created_us"] - 1),
                (cold, "closed_us", 1798510500000000),  # no evidence for the next local day
                (self.items["sqlite_0"], "mtime_ns", (cold["closed_us"] + 1) * 1000),
                (cold, "baseline_sha256", "0" * 64), (cold, "evidence", timer["evidence"]),
                (cold["evidence"], "id", "metadata_0"), (cold, "timezone", "UTC"),
                (self.doc["current"], "snapshot_id", "b" * 32),
                (self.doc["history"], "source", "/other/tracker.db"),
                (timer, "writer", "inspector"), (timer, "created_us", timer["created_us"] + 1),
                (timer, "evidence", self.doc["baseline"]["schedule"]),
                (timer, "purpose", "manual"), (timer, "db", "midnight"),
                (self.doc["current"], "items", self.archive_ids()[:-1]),
                (self.doc["current"], "items", self.archive_ids() + ["timer_db"]),
                (self.doc["history"], "publications", self.doc["history"]["publications"][1:]),
                (self.doc["history"], "revisions", {self.old: True}),
                (self.doc["timers"], "snapshot_id", "c" * 32),
                (self.doc["timers"], "days", []), (self.doc["timers"], "days", self.days * 2),
                (self.doc, "daily", self.doc["baseline"]["daily"]),
                (self.items["legacy_db_66"], "mode", "0600"),
                (self.items["midnight"], "mtime_ns", 1),
                (self.items["midnight"], "original", "/other/legacy.sqlite")):
            with self.subTest(field=key):
                old, obj[key] = obj[key], wrong
                self.approve()
                self.denied(check=True)
                obj[key] = old

    def test_known_pair_cannot_disappear_from_current_inventory(self):
        for key in ("midnight_sha", "midnight"):
            row = self.items.pop(key)
            self.doc["items"].remove(row)
            self.doc["counts"][row["role"]] -= 1
            (self.payload / key).unlink()
            self.doc["current"]["items"] = self.archive_ids()
            self.approve()
            self.denied()

    def test_manifest_and_current_ledger_really_match_restored_state(self):
        self.success()
        for key, data in (("midnight_sha", b"{}"), ("sqlite_0", self.online_source("midnight")),
                          ("pilot_b_0", database(self.root.parent / "bad", orphan=True))):
            row = self.items[key]
            old = (self.payload / key).read_bytes()
            self.put(key, row["role"], row["original"], data)
            self.approve()
            self.denied(check=True)
            self.put(key, row["role"], row["original"], old)
        row = self.items["timer_sha"]
        self.put("timer_sha", row["role"], row["original"], b'{"created_us":1798424345123456}')
        self.approve()
        self.denied(check=True)

    def test_quick_check_failure_missing_files_sidecars_and_digest_mismatch_stop(self):
        self.denied(inject="""
import sqlite3
connect = sqlite3.connect
class Broken(sqlite3.Connection):
    def execute(self, query, *args):
        if query == "PRAGMA quick_check":
            return super().execute("SELECT 'bad'")
        return super().execute(query, *args)
sqlite3.connect = lambda *a, **kw: connect(*a, **kw, factory=Broken)
""")
        self.success()
        for suffix in ("-wal", "-shm", "-journal"):
            path = self.payload / ("sqlite_0" + suffix)
            write(path, b"preserve")
            self.denied(check=True)
            self.assertEqual(path.read_bytes(), b"preserve")
            path.unlink()
        path = self.payload / "cold_record"
        write(path, b"x" * path.stat().st_size)
        self.denied(check=True)
        path.unlink()
        self.denied(check=True)


if __name__ == "__main__":
    unittest.main()
