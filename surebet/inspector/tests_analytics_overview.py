"""Offline regression tests for the two aggregate projections."""
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

from ..bookmaker_registry import BOOK_KEYS, SK_BOOKS
from . import analytics_overview as analytics
from .redesign.server import _pilot_get_target, _preview_upstream_get_spec
from .tests_arb_analytics import _seed
from .tests_pilot_routes import GET_CREDS, _call, _running_server
from .server import RouteRegistry


class AnalyticsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "history #1.sqlite3"

    def test_production_scope_and_windows(self):
        _seed(str(self.path))
        before = self.path.read_bytes()
        data = analytics.overview(self.path, None, "24h", 200)
        stats = data["opportunities"]
        self.assertEqual(stats["count"], 5)
        self.assertEqual(stats["roi_count"], 5)
        self.assertEqual(stats["best_roi"], 10)
        self.assertEqual(stats["pairs"][0]["count"], 2)
        self.assertEqual(analytics.overview(self.path, None, "24h", 90000)["opportunities"]["count"], 0)
        self.assertEqual(analytics.overview(self.path, None, "30d", 90000)["opportunities"], stats)
        self.assertEqual(before, self.path.read_bytes())

    def test_missing_database_stop_and_freshness(self):
        book, other = SK_BOOKS[:2]
        sample = dict(bookmaker=book, source="prematch", mode="prematch", stale=False,
                      freshness={"market": {"newest_at": 180}}, coverage={"received": 42})
        ops = dict(quality={"rows": [sample, dict(sample, mode="live", freshness={"market": {"newest_at": 199}})]},
                   bookmaker_states={BOOK_KEYS[other]: {"state": "blocked", "access_state": "access_stop"}},
                   ops=["PRIVATE_DETAIL"])
        data = analytics.overview(self.path, SimpleNamespace(ops_view=lambda: ops), "7d", 200)
        self.assertIsNone(data["opportunities"])
        self.assertFalse(self.path.exists())
        self.assertNotIn("PRIVATE", json.dumps(data))
        rows = data["collectors"]
        self.assertEqual(tuple(r["bookmaker"] for r in rows), SK_BOOKS)
        self.assertEqual((rows[0]["events"], rows[0]["age_seconds"]), (42, 20))
        self.assertEqual(rows[1]["state"], "access_stop")
        self.assertIsNone(rows[1]["age_seconds"])
        for newest, age in ((203, 0), (300, None)):
            sample["freshness"] = {"market": {"newest_at": newest}}
            ops["quality"]["rows"] = [sample]
            row = analytics.overview(self.path, SimpleNamespace(ops_view=lambda: ops), "7d", 200)["collectors"][0]
            self.assertEqual(row["age_seconds"], age)

    def test_text_profit_does_not_break_the_overview(self):
        _seed(str(self.path))
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("UPDATE episodes SET profit='broken'")
            db.commit()
        self.assertIsNone(analytics.overview(self.path, None, "24h", 200)["opportunities"]["best_roi"])

    def test_counts_only_ended_episodes_without_a_submission(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
                CREATE TABLE pilot_attempts(status,finished_at,attempt_id);
                CREATE TABLE pilot_decisions(episode_id,attempt_id,last_at,status,reason);
                CREATE TABLE pilot_submit_intents(attempt_id);
                INSERT INTO pilot_attempts VALUES ('HEDGED', 120000, 'h'), ('DRY_RUN_COMPLETE', 120000, 'd'),
                    ('FAILED', 119000, 'f'), ('HEDGED', 1, 'o');
                INSERT INTO pilot_decisions VALUES ('old','a',1,'ATTEMPT',''),
                    ('tested','d',119999,'ATTEMPT',''), ('tested','',120001,'ENDED',''),
                    ('old','',120000,'ENDED',''), ('new','',120000,'ENDED',''),
                    ('new','',120001,'ENDED',''), ('other','',120002,'SKIP','PRIVATE_DETAIL');
                INSERT INTO pilot_submit_intents VALUES ('a');
            """)
        data = analytics.automation(self.path, '24h', 120002)
        self.assertEqual((data['completed'], data['skipped'], data['ended_before_submit']), (2, 1, 1))
        self.assertNotIn('PRIVATE', json.dumps(data))

    def test_origin_and_preview_allowlists(self):
        url = "/api/analytics/overview"
        with _running_server(RouteRegistry()) as port:
            self.assertEqual(_call(port, "GET", url)[0], 403)
            self.assertEqual(_call(port, "GET", url, headers=GET_CREDS)[0], 200)
            self.assertEqual(_call(port, "GET", url+"?window=all", headers=GET_CREDS)[0], 400)
        for path, validate in [(url, _preview_upstream_get_spec), ("/api/pilot/analytics", _pilot_get_target)]:
            for window in analytics.WINDOWS:
                target = path + "?window=" + window
                self.assertEqual(validate(target)[0], target)
            for query in ("window=all", "window=24h&window=30d", "raw=1", "window="):
                with self.assertRaises(ValueError):
                    validate(path + "?" + query)
