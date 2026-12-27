"""Read-only backup diagnostics against real publication receipts from an empty temporary store."""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from . import bettracker_backup as bt_backup
from .bettracker_store import BetStore
from . import resource_files

NOW_US = 1_750_000_000_000_000          # whole-second epoch microseconds
NOW_S = NOW_US / 1_000_000            # 1750000000.0
T2_US = NOW_US + 3_600_000_000         # +1 h
T2_S = T2_US / 1_000_000              # 1750003600.0
HOUR_S = 3600.0

SUMMARY_KEYS = frozenset({"state", "count", "published", "latest_at", "retention",
                          "retention_unit", "published_days", "missing_databases", "latest_stale"})


def backup_summary(directory, now, retention):
    return resource_files.backup_inventory(directory, now, retention)[0]


class BackupSummaryContracts(unittest.TestCase):
    """Publication history and current verification are separate measurements."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="rb-summary-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        os.chmod(self.root, 0o700)

    def _empty_db(self) -> Path:
        """Real empty non-demo BetStore: schema and zero balances only, no accounts, bets or log rows."""
        db_dir = self.root / "db"
        db_dir.mkdir(mode=0o700)
        db_path = db_dir / "tracker.sqlite3"
        BetStore(db_path, now=lambda: NOW_S)
        os.chmod(db_path, 0o600)
        return db_path

    def _verified_backups(self, db_path: Path, *timestamps_us: int):
        """Real `create_verified_backup` artifacts in a private dir separate from the DB dir."""
        bak_dir = self.root / "backups"
        # Publish independently so a same-day duplicate can be inspected even
        # with writers which retain only one snapshot per Bratislava day.
        bak_dir.mkdir(mode=0o700)
        results = []
        for i, ts in enumerate(timestamps_us):
            source = self.root / str(i)
            result = bt_backup.create_verified_backup(db_path, source, now_us=ts)
            for path in source.iterdir():
                if path.name.startswith("."):
                    continue
                path.rename(bak_dir / path.name)
            results.append({k: str(bak_dir / Path(v).name) if k in ("backup_path", "meta_path") else v
                            for k, v in result.items()})
        return bak_dir, results

    def test_unconfigured_directory(self):
        s = backup_summary(None, now=NOW_S, retention=None)
        self.assertEqual(frozenset(s), SUMMARY_KEYS)
        self.assertEqual(s["state"], "unconfigured")
        self.assertIsNone(s["count"])
        self.assertIsNone(s["published"])
        self.assertIsNone(s["latest_at"])
        self.assertIsNone(s["retention"])

    def test_empty_directory(self):
        bak_dir = self.root / "empty_backups"
        bak_dir.mkdir(mode=0o700)

        s = backup_summary(bak_dir, now=NOW_S, retention=None)
        self.assertEqual(frozenset(s), SUMMARY_KEYS)
        self.assertEqual(s["state"], "empty")
        self.assertEqual(s["count"], 0)
        self.assertEqual(s["published"], 0)
        self.assertIsNone(s["latest_at"])
        self.assertIsNone(s["retention"])

    def test_two_fresh_verified_backups(self):
        db_path = self._empty_db()
        bak_dir, _ = self._verified_backups(db_path, NOW_US, T2_US)

        s = backup_summary(bak_dir, now=T2_S + 2 * HOUR_S, retention=5)
        self.assertEqual(frozenset(s), SUMMARY_KEYS)
        self.assertEqual(s["state"], "available")
        self.assertEqual(s["count"], 2)
        self.assertEqual(s["published"], 2)
        self.assertEqual(s["published_days"], 1)
        self.assertEqual(float(s["latest_at"]), T2_S)
        self.assertIsNone(s["retention"])  # configuration conflict

    def test_retention_uses_distinct_bratislava_days_even_without_env(self):
        from .resource_backup import BackupMonitor

        # During summer 22:00 UTC starts a new day in Bratislava.
        day = NOW_US // 86_400_000_000 * 86_400_000_000
        stamps = [day + i * 3_600_000_000 for i in (21, 22, 23)]
        directory, _ = self._verified_backups(self._empty_db(), *stamps)
        now = stamps[-1] / 1e6
        with patch.dict(os.environ):
            os.environ.pop("BETTRACKER_BACKUP_RETENTION", None)
            monitor = BackupMonitor(directory)
        monitor.refresh(now)
        s = monitor.snapshot(now)
        self.assertEqual(s["verify_status"], "ok")
        self.assertEqual((s["published_days"], s["published"], s["retention_unit"], s["retention"]),
                         (2, 3, "days", 3))

    def test_missing_archive_or_verifier_cannot_produce_success(self):
        monitor, directory, _ = self._monitor()
        with patch("sys.executable", str(self.root / "absent")):
            monitor.refresh(T2_S)
        self.assertEqual(monitor.snapshot(T2_S)["verify_status"], "unknown")
        monitor.refresh(T2_S + 600)
        self.assertEqual(monitor.snapshot(T2_S + 600)["verify_status"], "ok")
        directory.rename(self.root / "offline")
        monitor.refresh(T2_S + 660)
        view = monitor.snapshot(T2_S + 660)
        self.assertEqual((view["state"], view["verify_status"], view["checked_at"]),
                         ("unavailable", "unknown", None))

    def test_stale_when_latest_older_than_36h(self):
        db_path = self._empty_db()
        bak_dir, _ = self._verified_backups(db_path, NOW_US, T2_US)

        # control: 35 h old is still inside the 36 h freshness window
        fresh = backup_summary(bak_dir, now=T2_S + 35 * HOUR_S, retention=None)
        self.assertEqual(fresh["state"], "available")

        s = backup_summary(bak_dir, now=T2_S + 37 * HOUR_S, retention=None)
        self.assertEqual(frozenset(s), SUMMARY_KEYS)
        self.assertEqual(s["state"], "stale")
        self.assertEqual(s["count"], 2)
        self.assertEqual(s["published"], 2)
        self.assertEqual(float(s["latest_at"]), T2_S)

    def test_partial_on_unverified_candidate_or_sidecar(self):
        db_path = self._empty_db()
        bak_dir, results = self._verified_backups(db_path, NOW_US, T2_US)
        now = T2_S + 2 * HOUR_S

        # (a) extra candidate without any verification evidence -> partial
        rogue = bak_dir / "rogue.sqlite3"
        rogue.write_bytes(b"unverified-candidate")
        os.chmod(rogue, 0o600)
        s = backup_summary(bak_dir, now=now, retention=None)
        self.assertEqual(s["state"], "partial")
        self.assertEqual(s["count"], 3)
        self.assertEqual(s["published"], 2)
        rogue.unlink()

        # (b) SQLite sidecar next to a verified backup -> partial
        sidecar = Path(str(Path(results[-1]["backup_path"])) + "-wal")
        sidecar.write_bytes(b"rogue-wal")
        os.chmod(sidecar, 0o600)
        s = backup_summary(bak_dir, now=now, retention=None)
        self.assertEqual(s["state"], "partial")
        self.assertEqual(s["count"], 2)
        self.assertEqual(s["published"], 1)
        self.assertEqual(s["latest_at"], T2_S)

    def test_partial_legacy_history_does_not_hide_age_of_verified_latest(self):
        from .resource_backup import BackupMonitor

        directory, results = self._verified_backups(self._empty_db(), NOW_US, T2_US)
        Path(results[0]["meta_path"]).unlink()  # legacy DB and manifest only
        at_limit = backup_summary(directory, T2_S + 36 * HOUR_S, 3)
        self.assertEqual(at_limit["state"], "partial")
        self.assertIs(at_limit.get("latest_stale"), False)
        monitor = BackupMonitor(directory)
        now = T2_S + 5 * 86400
        monitor.refresh(now)
        view = monitor.snapshot(now)
        self.assertEqual((view["state"], view["verify_status"], view["checked_at"]), ("partial", "ok", now))
        self.assertEqual((view["published"], view["count"], view["latest_at"]), (1, 2, T2_S))
        self.assertIs(view["latest_stale"], True)

    def test_symlink_directory_unavailable(self):
        real = self.root / "real_backups"
        real.mkdir(mode=0o700)
        link = self.root / "link_backups"
        link.symlink_to(real)

        s = backup_summary(link, now=NOW_S, retention=None)
        self.assertEqual(frozenset(s), SUMMARY_KEYS)
        self.assertEqual(s["state"], "unavailable")
        self.assertIsNone(s["count"])
        self.assertIsNone(s["published"])
        self.assertIsNone(s["latest_at"])

    def test_conflicting_post_publish_checks_are_not_verified(self):
        bak_dir, results = self._verified_backups(self._empty_db(), NOW_US)
        path = Path(results[0]["meta_path"])
        receipt = json.loads(path.read_text())
        receipt["verify_result"]["checks"]["sqlite_integrity"] = False
        path.write_text(json.dumps(receipt))
        s = backup_summary(bak_dir, now=NOW_S, retention=14)
        self.assertEqual((s["state"], s["published"], s["latest_at"]), ("partial", 0, NOW_S))

    def _monitor(self):
        from .resource_backup import BackupMonitor
        directory, results = self._verified_backups(self._empty_db(), NOW_US, T2_US)
        return BackupMonitor(directory), directory, Path(results[-1]["backup_path"])

    def test_lost_latest_db_remains_partial_after_verifying_survivor(self):
        monitor, directory, path = self._monitor()
        monitor.refresh(T2_S)
        self.assertEqual(monitor.snapshot(T2_S)["state"], "available")
        path.unlink()  # only the newest DB; both real publication records survive
        meta, manifest = bt_backup.meta_path_for(path), bt_backup.manifest_path_for(path)

        def contents():
            return {p.name: (p.stat().st_ctime_ns, hashlib.sha256(p.read_bytes()).digest()) for p in directory.iterdir()}

        before = contents()
        monitor.refresh(T2_S + 60)
        pending = monitor.snapshot(T2_S + 60)
        self.assertEqual((pending["state"], pending["verify_status"], pending["checked_at"]),
                         ("partial", "unknown", None))
        monitor.refresh(T2_S + 300)
        view = monitor.snapshot(T2_S + 300)
        self.assertEqual(contents(), before)
        self.assertEqual((view["state"], view["verify_status"], view["latest_at"]), ("partial", "ok", NOW_S))
        self.assertEqual((view["count"], view["published"], view["missing_databases"]), (1, 1, 1))
        self.assertNotIn(path.name, json.dumps(view))
        # Either artifact suffices. Changes to an orphan also invalidate evidence.
        meta.write_bytes(meta.read_bytes() + b"\n")
        monitor.refresh(T2_S + 360)
        self.assertIsNone(monitor.snapshot(T2_S + 360)["checked_at"])
        for artifact in (meta, manifest):
            moved = self.root / artifact.name
            artifact.rename(moved)
            self.assertEqual(backup_summary(directory, T2_S, 3)["state"], "partial")
            moved.rename(artifact)
        next(directory.glob("*.sqlite3")).unlink()
        view = backup_summary(directory, T2_S, 3)
        self.assertEqual((view["state"], view["count"], view["missing_databases"]), ("partial", 0, 2))
        self.assertIsNone(view["latest_at"])

    def test_orphan_scan_ignores_links_hidden_files_and_unrelated_extensions(self):
        _, directory, path = self._monitor()
        for name in ("lost.sqlite.meta.json", "lost.sqlite3.sha256"):
            (directory / name).symlink_to(bt_backup.meta_path_for(path))
        for name in (".stage.sqlite3.meta.json", "note.sha256", "other.meta.json"):
            (directory / name).touch(mode=0o600)
        view = backup_summary(directory, T2_S, 3)
        self.assertEqual((view["state"], view["missing_databases"]), ("available", 0))
        orphan = directory / "lost.sqlite.sha256"
        orphan.touch(mode=0o600)
        self.assertEqual(backup_summary(directory, T2_S, 3)["missing_databases"], 1)
        orphan.chmod(0o644)
        self.assertEqual(backup_summary(directory, T2_S, 3)["state"], "unavailable")

    def test_real_verification_same_size_corruption_and_orphan_wal(self):
        monitor, directory, path = self._monitor()
        def verify(at, status):
            def stamp():
                return {p.name: (s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
                        for p in [directory, *directory.iterdir()] if (s := p.stat())}
            before = stamp()
            monitor.refresh(at)
            view = monitor.snapshot(at)
            self.assertEqual(before, stamp())
            self.assertEqual(set(view), SUMMARY_KEYS | {"verify_status", "checked_at"})
            self.assertEqual((view["verify_status"], view["checked_at"]), (status, at))
            self.assertEqual(view["published"], 2)
            self.assertNotIn(path.name, json.dumps(view))
        verify(T2_S + 1, "ok")
        content, info = path.read_bytes(), path.stat()
        path.write_bytes(b"X" + content[1:])
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
        monitor.refresh(T2_S + 61)
        self.assertEqual(monitor.snapshot(T2_S + 61)["verify_status"], "unknown")
        verify(T2_S + 601, "failed")
        path.write_bytes(content)
        verify(T2_S + 1201, "ok")
        (directory / "orphan.sqlite-wal").touch(mode=0o600)
        verify(T2_S + 1801, "failed")

    def test_evidence_invalidated_by_replacement_permissions_or_change_during_verification(self):
        monitor, directory, path = self._monitor()
        meta = bt_backup.meta_path_for(path)
        monitor.refresh(T2_S)
        new = self.root / "replacement"
        new.write_bytes(meta.read_bytes())
        new.chmod(0o600)
        new.replace(meta)
        monitor.refresh(T2_S + 60)
        self.assertEqual(monitor.snapshot(T2_S + 60)["verify_status"], "unknown")
        def race(*args):
            bt_backup.manifest_path_for(path).touch()
            return "ok"
        with patch.object(monitor, "_verify", race):
            monitor.refresh(T2_S + 600)
        self.assertEqual(monitor.snapshot(T2_S + 600)["verify_status"], "unknown")
        monitor.refresh(T2_S + 1200)
        self.assertEqual(monitor.snapshot(T2_S + 1200)["verify_status"], "ok")
        meta.chmod(0o644)
        monitor.refresh(T2_S + 1260)
        self.assertEqual(monitor.snapshot(T2_S + 1260)["verify_status"], "unknown")
        self.assertIsNone(monitor.snapshot(T2_S + 1260)["checked_at"])

    def test_isolated_low_frequency_expiry_errors_and_no_get_or_sampler_verification(self):
        from .resources import ResourceDiagnostics
        monitor, directory, path = self._monitor()
        d = ResourceDiagnostics(backups=directory, proc=self.root / "proc")
        started, release = threading.Event(), threading.Event()
        def slow(*args):
            started.set()
            release.wait(3)
            return "ok"
        d._backups = monitor
        with patch.object(monitor, "_verify", side_effect=slow) as verify:
            thread = threading.Thread(target=monitor.refresh, args=(T2_S,))
            thread.start()
            try:
                self.assertTrue(started.wait(1))
                d.sample(T2_S)
                self.assertEqual(d.snapshot(T2_S)["backup"]["verify_status"], "unknown")
                self.assertTrue(thread.is_alive())
            finally:
                release.set()
                thread.join()
            for i in range(0, 900, 15):
                if i % 60 == 0:
                    monitor.refresh(T2_S + i)
                d.sample(T2_S + i)
                self.assertEqual(d.snapshot(T2_S + i)["backup"]["verify_status"], "ok")
            verify.assert_called_once()
            self.assertEqual(monitor.snapshot(T2_S + 1000)["verify_status"], "stale")
        with patch.object(monitor, "_verify", side_effect=OSError("private_marker")):
            monitor.refresh(T2_S + 7200)
        view = monitor.snapshot(T2_S + 7200)
        self.assertEqual(view["verify_status"], "unknown")
        self.assertNotIn("private_marker", json.dumps(view))

    def test_unsafe_oversize_or_archive_as_tmp_never_verified(self):
        monitor, directory, path = self._monitor()
        with patch.dict(os.environ, TMPDIR=str(directory)):
            before = directory.stat().st_ctime_ns
            monitor.refresh(T2_S)
            self.assertEqual(directory.stat().st_ctime_ns, before)
            self.assertEqual(monitor.snapshot(T2_S)["verify_status"], "unknown")
        with path.open("r+b") as f:
            f.truncate(128 * 1024**2)
        with patch.object(monitor, "_verify") as verify:
            monitor.refresh(T2_S + 600)
            path.unlink()
            path.symlink_to(self.root / "db/tracker.sqlite3")
            monitor.refresh(T2_S + 1200)
            verify.assert_not_called()
        self.assertEqual(monitor.snapshot(T2_S + 1200)["verify_status"], "unknown")

    def test_parallel_gets_during_publication_do_not_multiply_verifiers_or_change_readiness(self):
        from ..server import make_server
        from .resources import ResourceDiagnostics

        db, directory = self._empty_db(), self.root / "archive"
        now = int(time.time())
        bt_backup.create_verified_backup(db, directory, now_us=(now - 86400) * 1_000_000)
        d = ResourceDiagnostics(backups=directory, proc=self.root / "proc")
        d.sample(now)
        server = make_server(None, None, port=0, operator_origin="http://localhost:9000", resources=d)
        worker = threading.Thread(target=server.serve_forever, args=(.01,), daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def get(_):
            with closing(http.client.HTTPConnection(*server.server_address, timeout=3)) as c:
                c.request("GET", "/api/resources", headers={"Host": "localhost:9000"})
                response = c.getresponse()
                self.assertEqual(response.status, 200)
                return json.loads(response.read())["backup"]["verify_status"]

        # Keep the real writer in its staging window (including destination
        # lock on daily writers). Run the actual isolated child and UI reads.
        copy = bt_backup._materialize_online_backup

        def during_publication(*args, **kwargs):
            with ThreadPoolExecutor(max_workers=5) as pool:
                check = pool.submit(d._backups.refresh, now)
                statuses = list(pool.map(get, range(24)))
                check.result(timeout=25)
            self.assertTrue(set(statuses) <= {"unknown", "ok", "failed"})
            return copy(*args, **kwargs)

        with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as launches:
            with patch.object(bt_backup, "_materialize_online_backup", during_publication):
                result = bt_backup.create_verified_backup(db, directory, now_us=now * 1_000_000)
            self.assertTrue(result["verified"])
            for offset in range(15, 120, 15):
                d.sample(now + offset)
                if offset == 60:
                    d._backups.refresh(now + offset)
            self.assertEqual(launches.call_count, 1)
            self.assertEqual(d._backups.snapshot(now + 105)["verify_status"], "unknown")
        ready = bt_backup.inspect_backup_readiness(directory, now_us=(now + 105) * 1_000_000, db_path=db)
        self.assertTrue(ready["ready"])
        self.assertEqual(ready["timestamp_us"], now * 1_000_000)
        d._backups.refresh(now + 301)
        self.assertEqual(d._backups.snapshot(now + 301)["verify_status"], "ok")

    def test_newest_candidate_change_and_wrong_filename_never_reuse_success(self):
        monitor, directory, path = self._monitor()
        self.assertEqual(monitor._verify("different.sqlite3", T2_S), "unknown")
        monitor.refresh(T2_S)
        self.assertEqual(monitor.snapshot(T2_S)["verify_status"], "ok")
        bad = directory / "other.sqlite3"
        bad.write_bytes(b"bad")
        bad.chmod(0o600)
        os.utime(bad, (T2_S + 30, T2_S + 30))
        monitor.refresh(T2_S + 60)
        view = monitor.snapshot(T2_S + 60)
        self.assertEqual((view["latest_at"], view["checked_at"], view["verify_status"]),
                         (T2_S + 30, None, "unknown"))
        monitor.refresh(T2_S + 600)
        self.assertEqual(monitor.snapshot(T2_S + 600)["verify_status"], "failed")


if __name__ == "__main__":
    unittest.main()
