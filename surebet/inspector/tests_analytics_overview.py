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
                    ('paused','',120000,'INTERRUPTED',''), ('administrative','',120000,'CENSORED',''),
                    ('tested','',120001,'INTERRUPTED',''), ('new','',120001,'CENSORED',''),
                    ('new','',120001,'ENDED',''), ('other','',120002,'SKIP','PRIVATE_DETAIL');
                INSERT INTO pilot_submit_intents VALUES ('a');
            """)
        data = analytics.automation(self.path, '24h', 120002)
        self.assertEqual((data['completed'], data['skipped'], data['ended_before_submit']), (2, 1, 3))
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

    def test_reconciles_active_books_while_preserving_stops_and_outages(self):
        ops = {
            "quality": {
                "rows": [
                    dict(bookmaker="Tipos", mode="prematch", state="ok", stale=True,
                         freshness={"market": {"newest_at": 150}}, coverage={"received": 0}),
                    dict(bookmaker="TipsportSK", mode="prematch", state="denied", stale=False,
                         freshness={"market": {"newest_at": 195}}, coverage={"received": 50}),
                ],
            },
            "bookmaker_states": {
                "fortuna": {"state": "healthy", "access_state": None},
                "nike": {"state": "unavailable", "access_state": None},
                "tipos": {"state": "unavailable", "access_state": None},
                "tipsport": {"state": "unavailable", "access_state": None},
                "synottip": {"state": "unavailable", "access_state": None},
                "monacobet": {"state": "blocked", "access_state": "access_stop"},
            },
        }
        books = {
            "books": [
                {
                    "bookmaker": "FortunaSK",
                    "state": "ok",
                    "sources": [{"source": "prematch", "available": True, "reachable": True, "prematch": 900, "state": "ok"}],
                    "endpoint": "http://PRIVATE_HOST:1234",
                    "endpoint_error": "PRIVATE_ERR",
                },
                {
                    "bookmaker": "NikeSK",
                    "state": "degraded",
                    "sources": [{"source": "prematch", "available": False, "reachable": True, "prematch": 300, "state": "degraded"}],
                },
                {
                    "bookmaker": "Tipos",
                    "state": "ok",
                    "sources": [
                        {"source": "prematch", "available": True, "reachable": True, "prematch": 1200, "state": "ok"},
                        {"source": "prematch-alt", "available": True, "reachable": True, "prematch": 400, "state": "ok"},
                    ],
                },
                {
                    "bookmaker": "TipsportSK",
                    "state": "ok",
                    "sources": [{"source": "prematch", "available": True, "reachable": True, "prematch": 800, "state": "ok"}],
                },
                {
                    "bookmaker": "Synottip",
                    "state": "partial",
                    "sources": [
                        {"source": "prematch", "available": True, "reachable": True, "prematch": 650, "state": "ok"},
                        {"source": "live", "available": True, "reachable": True, "prematch": 0, "state": "ok"},
                    ],
                },
                {
                    "bookmaker": "MonacoBetSK",
                    "state": "ok",
                    "sources": [{"source": "prematch", "available": True, "reachable": True, "prematch": 120, "state": "ok"}],
                },
            ]
        }
        hub = SimpleNamespace(ops_view=lambda: ops, books=lambda: books)
        data = analytics.overview(self.path, hub, "24h", 200)
        self.assertNotIn("PRIVATE", json.dumps(data))
        by_book = {r["bookmaker"]: r for r in data["collectors"]}
        self.assertEqual((by_book["FortunaSK"]["state"], by_book["FortunaSK"]["events"]), ("available", 900))
        self.assertEqual((by_book["Tipos"]["state"], by_book["Tipos"]["events"], by_book["Tipos"]["age_seconds"]), ("available", 1200, 50))
        self.assertEqual((by_book["Synottip"]["state"], by_book["Synottip"]["events"]), ("available", 650))
        self.assertEqual(by_book["TipsportSK"]["state"], "unavailable")
        self.assertEqual((by_book["NikeSK"]["state"], by_book["NikeSK"]["events"]), ("unavailable", 300))
        self.assertEqual(by_book["MonacoBetSK"]["state"], "access_stop")

        # Hard states (blocked/disabled/stopped) are never overridden by active books.
        for hard in ("blocked", "disabled", "stopped"):
            hard_ops = {"quality": {"rows": []}, "bookmaker_states": {"tipos": {"state": hard, "access_state": None}}}
            row = analytics.overview(
                self.path,
                SimpleNamespace(ops_view=lambda o=hard_ops: o, books=lambda: books),
                "24h",
                200,
            )["collectors"]
            self.assertEqual({r["bookmaker"]: r["state"] for r in row}["Tipos"], hard)

        # Fresh prematch quality rows reconcile "unavailable" even without hub.books(); live-only never does.
        fresh_ops = {
            "quality": {
                "rows": [dict(bookmaker="TipsportSK", mode="prematch", state="ok", stale=False,
                              freshness={"market": {"newest_at": 190}}, coverage={"received": 420})],
            },
            "bookmaker_states": {"tipsport": {"state": "unavailable"}, "synottip": {"state": "unavailable"}},
        }
        live_only_books = {
            "books": [{"bookmaker": "Synottip", "state": "ok", "sources": [
                {"source": "live", "available": True, "reachable": True, "prematch": 0, "state": "ok"},
            ]}]
        }
        res = {r["bookmaker"]: r for r in analytics.overview(
            self.path,
            SimpleNamespace(ops_view=lambda: fresh_ops, books=lambda: live_only_books),
            "24h",
            200,
        )["collectors"]}
        self.assertEqual((res["TipsportSK"]["state"], res["TipsportSK"]["events"], res["TipsportSK"]["age_seconds"]), ("available", 420, 10))
        self.assertEqual(res["Synottip"]["state"], "unavailable")

    def test_rejects_empty_and_live_only_sources_and_isolates_terminal_sources(self):
        # P1-2: connected empty source (prematch=0, state=ok) and fresh degraded row with received=0 stay unavailable.
        ops = {
            "quality": {
                "rows": [
                    dict(bookmaker="Tipos", source="prematch", mode="prematch", state="ok", stale=False,
                         freshness={"market": {"newest_at": None}}, coverage={"received": 0}),
                    dict(bookmaker="NikeSK", source="prematch", mode="prematch", state="degraded", stale=False,
                         freshness={"market": {"newest_at": None}}, coverage={"received": 0}),
                    # P2-3: terminal row on an old source must NOT block a separate healthy prematch source
                    # nor dominate its event count (even when the dead source had more rows).
                    dict(bookmaker="FortunaSK", source="old", mode="prematch", state="off", stale=True,
                         freshness={"market": {"newest_at": None}}, coverage={"received": 1000}),
                    # Terminal row on the same source still blocks reconciliation.
                    dict(bookmaker="TipsportSK", source="prematch", mode="prematch", state="denied", stale=False,
                         freshness={"market": {"newest_at": 190}}, coverage={"received": 50}),
                ],
            },
            "bookmaker_states": {
                "tipos": {"state": "unavailable"},
                "nike": {"state": "unavailable"},
                "fortuna": {"state": "unavailable"},
                "tipsport": {"state": "unavailable"},
                "synottip": {"state": "unavailable"},
            },
        }
        books = {
            "books": [
                {"bookmaker": "Tipos", "state": "ok", "sources": [
                    {"source": "prematch", "available": True, "reachable": True, "prematch": 0, "state": "ok"},
                ]},
                {"bookmaker": "FortunaSK", "state": "partial", "sources": [
                    {"source": "old", "available": False, "reachable": True, "prematch": 1000, "state": "off"},
                    {"source": "prematch", "available": True, "reachable": True, "prematch": 800, "state": "ok"},
                ]},
                {"bookmaker": "TipsportSK", "state": "ok", "sources": [
                    {"source": "prematch", "available": True, "reachable": True, "prematch": 400, "state": "ok"},
                ]},
                # P1-3: live-only naming variants (browser-live, server/instance/live) never turn available or stale.
                {"bookmaker": "Synottip", "state": "ok", "sources": [
                    {"source": "browser-live", "available": True, "reachable": True, "prematch": 0, "state": "ok"},
                    {"source": "srv1/inst1/live", "native": "live", "available": True, "reachable": True, "prematch": 0, "state": "ok"},
                ]},
            ],
        }
        by_book = {r["bookmaker"]: r for r in analytics.overview(
            self.path, SimpleNamespace(ops_view=lambda: ops, books=lambda: books), "24h", 200
        )["collectors"]}
        self.assertEqual(by_book["Tipos"]["state"], "unavailable")
        self.assertEqual(by_book["NikeSK"]["state"], "unavailable")
        self.assertEqual((by_book["FortunaSK"]["state"], by_book["FortunaSK"]["events"]), ("available", 800))
        self.assertEqual(by_book["TipsportSK"]["state"], "unavailable")
        self.assertEqual(by_book["Synottip"]["state"], "unavailable")

        # Without unavailable raw_state, live-only sources still stay unknown (never stale/available).
        unknown_by_book = {r["bookmaker"]: r for r in analytics.overview(
            self.path,
            SimpleNamespace(ops_view=lambda: {"quality": {"rows": []}, "bookmaker_states": {}}, books=lambda: {
                "books": [{"bookmaker": "FortunaSK", "state": "ok", "sources": [
                    {"source": "browser-live", "available": True, "reachable": True, "prematch": 0, "state": "ok"},
                    {"source": "srv1/inst1/live", "available": True, "reachable": True, "prematch": 0, "state": "ok"},
                ]}],
            }),
            "24h",
            200,
        )["collectors"]}
        self.assertEqual(unknown_by_book["FortunaSK"]["state"], "unknown")

    def test_dead_source_cannot_refresh_or_stale_a_healthy_catalogue(self):
        old = dict(bookmaker="Tipos", source="old", mode="prematch", state="off", stale=True,
                   freshness={"market": {"newest_at": 199}}, coverage={"received": 800})
        active = dict(bookmaker="Tipos", source="current", mode="prematch", state="ok", stale=False,
                      freshness={"market": {"newest_at": 170}}, coverage={"received": 20})
        book = {"sources": [{"source": "current", "available": True, "reachable": True, "prematch": 20}]}
        for source in (book, None):
            with self.subTest(books=bool(source)):
                row = analytics._collector("Tipos", {"quality": {"rows": [old, active]}}, 200, source)
                self.assertEqual((row["state"], row["events"], row["age_seconds"]), ("available", 20, 30))
        # A healthy catalogue alone supplies no market timestamp. With only a
        # terminal source, retain its last known age and stale status.
        ops = {"quality": {"rows": [old]}}
        self.assertIsNone(analytics._collector("Tipos", ops, 200, book)["age_seconds"])
        dead = analytics._collector("Tipos", ops, 200)
        self.assertEqual((dead["state"], dead["age_seconds"]), ("stale", 1))

    def test_books_runtime_error_is_contained_without_leaking_message(self):
        def boom():
            raise RuntimeError("PRIVATE_BOOM")

        data = analytics.overview(
            self.path,
            SimpleNamespace(ops_view=lambda: {"quality": {"rows": []}, "bookmaker_states": {}}, books=boom),
            "24h",
            200,
        )
        self.assertEqual(len(data["collectors"]), len(SK_BOOKS))
        self.assertNotIn("PRIVATE_BOOM", json.dumps(data))
