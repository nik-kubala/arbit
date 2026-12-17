"""Lokálne regresie pre WAL, overiteľné zálohy a zlyhania pri otváraní DB."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from .. import history
from . import bettracker_backup as cli
from . import bettracker_schema as schema
from . import bettracker_store as store
from .tests_bettracker_backup import NOW_US, _make_v1_betstore, _make_v2_ledger


class SnapshotContracts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = root = Path(tmp.name).resolve()
        src = root / "legacy" / "v1.sqlite3"
        self.path = root / "db" / "ledger.sqlite3"
        self.dest = root / "snapshots"
        self.dest.mkdir(mode=0o700)
        _make_v1_betstore(src)
        self.seq = _make_v2_ledger(src, self.path)
        self.ledger = store.Ledger(self.path, now=lambda: NOW_US, backup_dir=self.dest)
        self.addCleanup(self.ledger.close)

    def test_daily_proof_requires_standalone_files(self):
        self.ledger.daily_backup(NOW_US)
        self.assertTrue(self.ledger.backed_up(NOW_US))
        snapshot = self.ledger._backup
        self.dest.chmod(0o750)
        self.assertFalse(self.ledger.backed_up(NOW_US))
        self.dest.chmod(0o700)
        for suffix in ("-wal", "-shm", "-journal"):
            with self.subTest(suffix=suffix):
                companion = Path(str(snapshot) + suffix)
                companion.touch(mode=0o600)
                self.assertFalse(self.ledger.backed_up(NOW_US))
                companion.unlink()
                self.assertTrue(self.ledger.backed_up(NOW_US))
        schema._sidecar_path(snapshot).unlink()
        self.assertFalse(self.ledger.backed_up(NOW_US))

    def test_restore_needs_complete_integer_metadata(self):
        snapshot = self.dest / "day.sqlite"
        report = schema.backup(self.path, snapshot)
        manifest = schema._sidecar_path(snapshot)
        restored = self.root / "restore" / "target.sqlite"
        for field in ("last_seq", "user_version", "size", "application_id"):
            for value in (None, float(report[field]), True):
                with self.subTest(field=field, value=value):
                    edited = dict(report)
                    if value is None:
                        del edited[field]
                    else:
                        edited[field] = value
                    manifest.write_text(json.dumps(edited), encoding="utf-8")
                    with self.assertRaises(store.BetError):
                        schema.restore(snapshot, restored, now=NOW_US + 1)
                    self.assertFalse(restored.exists())
        manifest.write_text(json.dumps(report), encoding="utf-8")
        restored_report = schema.restore(snapshot, restored, now=NOW_US + 1)
        self.assertEqual(restored_report["last_seq"], self.seq + 1)
        self.assertTrue(restored_report["stopped"] and restored_report["restore_pending"])

    def test_target_must_be_clean_before_publication(self):
        snapshot = self.dest / "day.sqlite"
        schema.backup(self.path, snapshot)
        for operation, source in ((schema.backup, self.path), (schema.restore, snapshot)):
            target = self.dest / "another.sqlite"
            for suffix in ("-wal", "-shm", "-journal"):
                with self.subTest(operation=operation.__name__, suffix=suffix):
                    companion = Path(str(target) + suffix)
                    companion.touch(mode=0o600)
                    with self.assertRaises(store.BetError):
                        operation(source, target)
                    self.assertFalse(target.exists())
                    self.assertTrue(companion.exists())
                    companion.unlink()
        orphan = schema._sidecar_path(target)
        orphan.write_text("existing", encoding="utf-8")
        with self.assertRaises(store.BetError):
            schema.backup(self.path, target)
        self.assertFalse(target.exists())
        self.assertEqual(orphan.read_text(encoding="utf-8"), "existing")

    def test_partial_initialization_closes_handles_and_cleans_temp_files(self):
        snapshot = self.dest / "day.sqlite"
        schema.backup(self.path, snapshot)
        existing = set(self.dest.iterdir())
        connect = sqlite3.connect
        for operation, source in ((schema.backup, self.path), (schema.restore, snapshot)):
            handles = []

            def track(*args, **kwargs):
                handles.append(connect(*args, **kwargs))
                return handles[-1]

            with self.subTest(operation=operation.__name__):
                with patch.object(schema.sqlite3, "connect", track), \
                     patch.object(schema, "_connect_rw", side_effect=sqlite3.OperationalError("open")):
                    with self.assertRaises(sqlite3.OperationalError):
                        operation(source, self.dest / "new.sqlite")
                self.assertTrue(handles)
                for db in handles:
                    with self.assertRaises(sqlite3.ProgrammingError):
                        db.execute("SELECT 1")
                self.assertEqual(set(self.dest.iterdir()), existing)
        with patch.object(schema, "_fsync_file", side_effect=OSError("fsync")):
            with self.assertRaises(OSError):
                schema._write_sidecar(self.dest / "new.sqlite", {})
        self.assertEqual(set(self.dest.iterdir()), existing)

    def test_writer_requires_confirmed_wal(self):
        db = Mock()
        db.execute.return_value.fetchone.return_value = ("delete",)
        with patch.object(store, "_connect_rw", return_value=db), \
             patch.object(schema, "_read_v2_receipt", return_value=("ok", {})):
            with self.assertRaises(store.BetError):
                store.open_writer(self.path)
        db.close.assert_called_once()

    def test_validated_cli_timeout(self):
        for timeout in (True, 0, float("inf"), float("nan"), 2_147_484):
            with self.subTest(timeout=timeout), self.assertRaises(cli.BackupError) as error:
                cli.create_verified_backup(self.path, self.dest, busy_timeout_s=timeout)
            self.assertEqual(error.exception.code, "invalid_timeout")
        self.assertFalse(list(self.dest.iterdir()))

    def test_wal_readers_writers_and_snapshot(self):
        # Dlhé čítania držia rovnaký snímok aj počas commitov; nový čitateľ
        # a záloha musia vidieť všetky commity. Zápisy idú výlučne cez Ledger.
        readers, writers, updates = 4, 3, 24
        rendezvous = threading.Barrier(readers + writers, timeout=15)
        finish = threading.Event()
        sql = "SELECT version FROM control WHERE id=1"
        with self.ledger.locked() as db:
            base = db.execute(sql).fetchone()[0]
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            self.assertEqual(db.execute("PRAGMA busy_timeout").fetchone()[0], 2000)
            self.assertEqual(db.execute("PRAGMA synchronous").fetchone()[0], 2)
            self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        end = base + writers * updates

        def reader():
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
                db.execute("BEGIN")
                self.assertEqual(db.execute(sql).fetchone()[0], base)
                rendezvous.wait()
                self.assertTrue(finish.wait(20))
                self.assertEqual(db.execute(sql).fetchone()[0], base)
                db.rollback()
                self.assertEqual(db.execute(sql).fetchone()[0], end)

        def writer():
            rendezvous.wait()
            for _ in range(updates):
                with self.ledger.locked(write=True) as db:
                    db.execute("UPDATE control SET version=version+1 WHERE id=1")

        with ThreadPoolExecutor(max_workers=readers + writers) as pool:
            reads = [pool.submit(reader) for _ in range(readers)]
            writes = [pool.submit(writer) for _ in range(writers)]
            try:
                for future in writes:
                    future.result(timeout=20)
                result = cli.create_verified_backup(self.path, self.dest, now_us=NOW_US, backup_pages=4)
                self.assertTrue(result["ok"])
                snapshot = Path(result["backup_path"])
                self.assertEqual(schema._verify_v2_file(snapshot)["control_version"], end)
                self.assertEqual(schema._verify_v2_file(snapshot)["last_seq"], self.seq)
            finally:
                finish.set()
            for future in reads:
                future.result(timeout=20)
        with self.ledger.locked() as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")


class LifetimeContracts(unittest.TestCase):
    def test_legacy_read_does_not_hold_a_write_transaction(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "tracker.sqlite"
            legacy = Path(root) / "tracker.json"
            store.BetStore(path)
            # Pri chybe čítania nesmie byť otvorený ani krátky zápis.
            with patch.object(store, "transaction", wraps=store.transaction) as start, \
                 patch.object(Path, "read_bytes", side_effect=OSError("I/O")):
                legacy.touch()
                with self.assertRaises(OSError):
                    store.BetStore(path, legacy_path=legacy)
                start.assert_not_called()

    def test_journal_setup_error_releases_its_connection(self):
        from ..incorrect_match_journal import IncorrectMatchJournal
        con = Mock()
        con.execute.side_effect = sqlite3.OperationalError("configuration")
        with tempfile.TemporaryDirectory() as root, patch.object(sqlite3, "connect", return_value=con):
            with self.assertRaises(sqlite3.OperationalError):
                IncorrectMatchJournal(str(Path(root) / "journal.sqlite"))
        con.close.assert_called_once()

    def test_route_setup_failure_stops_maintenance(self):
        from .. import __main__ as inspector
        from .. import bettracker
        args = SimpleNamespace(bettracker_db="db", bettracker_scanner_state="state",
                               bettracker_auth_file="fixture", bettracker_backups=None)
        with patch.object(store, "Ledger"), patch.object(bettracker, "Coordinator") as coordinator, \
             patch.object(bettracker, "register_bettracker_routes", side_effect=ValueError("route")):
            with self.assertRaisesRegex(ValueError, "route"):
                inspector._setup_bettracker(args, Mock(), "http://127.0.0.1:8790", "127.0.0.1", Mock(), Mock())
            coordinator.return_value.start.assert_called_once()
            coordinator.return_value.close.assert_called_once()

    def test_busy_and_locked_stalls_are_bounded(self):
        for code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            def stalled(dst, *, pages, progress, sleep):
                progress(code, 1, 1)
                progress(code, 1, 1)

            src = Mock(backup=stalled)
            with self.subTest(code=code), patch.object(schema.time, "monotonic", side_effect=[0, 0.1, 0.25]):
                with self.assertRaises(sqlite3.OperationalError):
                    schema._copy_snapshot(src, None, busy_timeout_s=0.25)

    def test_real_exclusive_lock_times_out_and_next_snapshot_succeeds(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "busy.sqlite"

            def snapshot():
                with closing(sqlite3.connect(path, timeout=0)) as source, \
                     closing(sqlite3.connect(":memory:")) as target:
                    schema._copy_snapshot(source, target, busy_timeout_s=0.05)
                    return target.execute("SELECT COUNT(*) FROM sample").fetchone()[0]

            with closing(sqlite3.connect(path)) as writer, ThreadPoolExecutor(max_workers=1) as pool:
                writer.execute("PRAGMA journal_mode=DELETE")
                writer.execute("CREATE TABLE sample(id INTEGER)")
                writer.execute("BEGIN EXCLUSIVE")
                writer.execute("INSERT INTO sample VALUES (1)")
                try:
                    with self.assertRaisesRegex(sqlite3.OperationalError, "zámok"):
                        pool.submit(snapshot).result(timeout=5)
                finally:
                    # Aj pri regresii uvoľni čakajúci worker, aby test nezostal visieť.
                    writer.rollback()
                self.assertEqual(snapshot(), 0)

    def test_advancing_backup_does_not_time_out(self):
        def advancing(dst, *, pages, progress, sleep):
            progress(sqlite3.SQLITE_OK, 2, 3)
            progress(sqlite3.SQLITE_BUSY, 2, 3)
            progress(sqlite3.SQLITE_OK, 1, 3)
            progress(sqlite3.SQLITE_DONE, 0, 3)

        with patch.object(schema.time, "monotonic", side_effect=[0, 1, 1.1, 2, 3]):
            schema._copy_snapshot(Mock(backup=advancing), None, busy_timeout_s=0.25, pages=1)

    def test_history_closes_all_partial_connections(self):
        for phase in ("bootstrap", "pragma", "reader", "schema"):
            bootstrap, writer, reader = Mock(), Mock(), Mock()
            error = sqlite3.OperationalError("init")
            if phase == "bootstrap":
                bootstrap.execute.side_effect = error
            elif phase == "pragma":
                writer.execute.side_effect = error
            elif phase == "schema":
                writer.executescript.side_effect = error
            opened = [bootstrap, writer, error if phase == "reader" else reader]
            with self.subTest(phase=phase), patch.object(history.sqlite3, "connect", side_effect=opened):
                with self.assertRaises(sqlite3.OperationalError):
                    history.History(":memory:")
                bootstrap.close.assert_called_once()
                if phase != "bootstrap":
                    writer.close.assert_called_once()
                if phase == "schema":
                    reader.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
