"""Read-only backup diagnostics against real publication receipts from an empty temporary store."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from . import bettracker_backup as bt_backup
from .bettracker_store import BetStore
from .resource_files import backup_summary

NOW_US = 1_750_000_000_000_000          # whole-second epoch microseconds
NOW_S = NOW_US / 1_000_000            # 1750000000.0
T2_US = NOW_US + 3_600_000_000         # +1 h
T2_S = T2_US / 1_000_000              # 1750003600.0
HOUR_S = 3600.0

SUMMARY_KEYS = frozenset({"state", "count", "verified", "latest_at", "retention"})


class BackupSummaryContracts(unittest.TestCase):
    """Black-box contract tests for `resource_files.backup_summary`."""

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
        results = [
            bt_backup.create_verified_backup(db_path, bak_dir, now_us=ts)
            for ts in timestamps_us
        ]
        return bak_dir, results

    def test_unconfigured_directory(self):
        s = backup_summary(None, now=NOW_S, retention=None)
        self.assertEqual(frozenset(s), SUMMARY_KEYS)
        self.assertEqual(s["state"], "unconfigured")
        self.assertIsNone(s["count"])
        self.assertIsNone(s["verified"])
        self.assertIsNone(s["latest_at"])
        self.assertIsNone(s["retention"])

    def test_empty_directory(self):
        bak_dir = self.root / "empty_backups"
        bak_dir.mkdir(mode=0o700)

        s = backup_summary(bak_dir, now=NOW_S, retention=None)
        self.assertEqual(frozenset(s), SUMMARY_KEYS)
        self.assertEqual(s["state"], "empty")
        self.assertEqual(s["count"], 0)
        self.assertEqual(s["verified"], 0)
        self.assertIsNone(s["latest_at"])
        self.assertIsNone(s["retention"])

    def test_two_fresh_verified_backups(self):
        db_path = self._empty_db()
        bak_dir, _ = self._verified_backups(db_path, NOW_US, T2_US)

        s = backup_summary(bak_dir, now=T2_S + 2 * HOUR_S, retention=5)
        self.assertEqual(frozenset(s), SUMMARY_KEYS)
        self.assertEqual(s["state"], "verified")
        self.assertEqual(s["count"], 2)
        self.assertEqual(s["verified"], 2)
        self.assertEqual(float(s["latest_at"]), T2_S)
        self.assertEqual(s["retention"], 5)

    def test_stale_when_latest_older_than_36h(self):
        db_path = self._empty_db()
        bak_dir, _ = self._verified_backups(db_path, NOW_US, T2_US)

        # control: 35 h old is still inside the 36 h freshness window
        fresh = backup_summary(bak_dir, now=T2_S + 35 * HOUR_S, retention=None)
        self.assertEqual(fresh["state"], "verified")

        s = backup_summary(bak_dir, now=T2_S + 37 * HOUR_S, retention=None)
        self.assertEqual(frozenset(s), SUMMARY_KEYS)
        self.assertEqual(s["state"], "stale")
        self.assertEqual(s["count"], 2)
        self.assertEqual(s["verified"], 2)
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
        self.assertEqual(s["verified"], 2)
        rogue.unlink()

        # (b) SQLite sidecar next to a verified backup -> partial
        sidecar = Path(str(Path(results[-1]["backup_path"])) + "-wal")
        sidecar.write_bytes(b"rogue-wal")
        os.chmod(sidecar, 0o600)
        s = backup_summary(bak_dir, now=now, retention=None)
        self.assertEqual(s["state"], "partial")
        self.assertEqual(s["count"], 2)
        self.assertEqual(s["verified"], 1)
        self.assertEqual(s["latest_at"], NOW_S)

    def test_symlink_directory_unavailable(self):
        real = self.root / "real_backups"
        real.mkdir(mode=0o700)
        link = self.root / "link_backups"
        link.symlink_to(real)

        s = backup_summary(link, now=NOW_S, retention=None)
        self.assertEqual(frozenset(s), SUMMARY_KEYS)
        self.assertEqual(s["state"], "unavailable")
        self.assertIsNone(s["count"])
        self.assertIsNone(s["verified"])
        self.assertIsNone(s["latest_at"])

    def test_conflicting_post_publish_checks_are_not_verified(self):
        bak_dir, results = self._verified_backups(self._empty_db(), NOW_US)
        path = Path(results[0]["meta_path"])
        receipt = json.loads(path.read_text())
        receipt["verify_result"]["checks"]["sqlite_integrity"] = False
        path.write_text(json.dumps(receipt))
        s = backup_summary(bak_dir, now=NOW_S, retention=14)
        self.assertEqual((s["state"], s["verified"], s["latest_at"]), ("partial", 0, None))


if __name__ == "__main__":
    unittest.main()
