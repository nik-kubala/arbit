"""Offline only: isolated pilot files and synthetic journal facts."""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from .pilot_contracts import PilotUnavailableError
from .pilot_store import PilotStore, _PILOT_DDL


class MigrationTests(unittest.TestCase):
    def test_incomplete_or_unknown_schema_never_bootstraps_empty_quota(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "pilot.db"
            with PilotStore(path) as store:
                store._conn.execute("CREATE TABLE pilot_finance_v9_future(id INTEGER)")
            with self.assertRaises(PilotUnavailableError):
                with PilotStore(path):
                    pass

    def test_legacy_migration_preserves_history_and_detects_table_loss(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "pilot.db"
            with closing(sqlite3.connect(path, isolation_level=None)) as db:
                for ddl in _PILOT_DDL:
                    db.execute(ddl)
                before = db.execute(
                    "INSERT INTO pilot_config_events VALUES(NULL,'legacy',1,'{}')").lastrowid
            with PilotStore(path) as store:
                db = store._conn
                self.assertEqual(db.execute(
                    "SELECT event_type FROM pilot_config_events WHERE seq=?", (before,)).fetchone()[0], "legacy")
                self.assertIsNotNone(db.execute(
                    "SELECT 1 FROM sqlite_schema WHERE name='pilot_finance_v1_reservations'").fetchone())
                self.assertFalse(store.get_config().live_enabled)
                db.execute("DROP TABLE pilot_finance_v1_reservations")
            with self.assertRaises(PilotUnavailableError):
                with PilotStore(path):
                    pass
