"""Disposable, unprivileged integration tests; no project imports or live inputs."""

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


class Recovery(unittest.TestCase):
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
                    action or ("--check" if check else "--seal")]
        return subprocess.run(command, cwd=self.root, env=self.pins, capture_output=True,
                              text=True, timeout=15, check=False)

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


if __name__ == "__main__":
    unittest.main()
