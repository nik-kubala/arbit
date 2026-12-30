"""SQLite /recent: only a private WAL reader may materialize the terminal transitions."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from unittest.mock import patch

from .arb_history import ArbHistory
from .tests_arb_history import META, _Clock, _db, _rec


class RecentSnapshotTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.h = self.enterContext(closing(ArbHistory(_db(tmp), clock=_Clock())))
        self.assertTrue(self.h._use_reader)
        self.h.write([("A", "run1", _rec(key=f"ver:{i}", last=last, state=state), META)
                      for i, (last, state) in enumerate(((150, "invalid"), (200, "interrupted"),
                                                         (200, "invalid"), (250, "active"), (300, "invalid")))])
        # A legacy terminal and an active import; only the former belongs on the page.
        self.h._con.execute("UPDATE transitions SET kind='imported' WHERE id IN (1, 4)")

    @contextmanager
    def reader(self, before=None):
        """Observe the real reader through rollback/close; never wrap or replace the writer."""
        connect = sqlite3.connect
        opened, statements = [], []

        class Reader(sqlite3.Connection):
            def execute(con, sql, args=()):
                statements.append(sql)
                if before:
                    before(con, sql)
                return super().execute(sql, args)

        def open_reader(database, **kwargs):
            self.assertTrue(kwargs["uri"] and database.endswith("?mode=ro"))
            con = connect(database, factory=Reader, **kwargs)
            opened.append(con)
            return con

        with patch.object(sqlite3, "connect", open_reader):
            yield statements
        self.assertEqual(len(opened), 1)
        with self.assertRaises(sqlite3.ProgrammingError):
            opened[0].cursor()
        self.assertFalse(self.h._con.in_transaction)
        self.assertEqual(self.h._con.execute("SELECT name FROM sqlite_temp_master").fetchall(), [])
        self.assertEqual(self.h._con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0], 0)

    def test_one_anchor_per_page_and_full_fallback_parity(self):
        group = self.h._con.execute("SELECT group_key FROM episodes WHERE id=1").fetchone()[0]
        filters = dict(producer="inspector", lane="A", run="run1", sport="soccer", live=False,
                       bookmaker="Tipos", q="ver:", group_key=group, min_profit=4.0)
        for kw, ids in (({}, [5, 3, 2, 1]), (filters, [5, 3, 2, 1]), ({"q": "absent"}, [])):
            cursor, seen = None, []
            while True:
                with self.h._transaction(immediate=False):
                    expected = self.h.recent_episodes(limit=1, cursor=cursor, **kw)
                with self.reader() as sql:
                    page = self.h.recent_episodes(limit=1, cursor=cursor, **kw)
                self.assertEqual(json.dumps(page), json.dumps(expected))
                self.assertEqual(page["total"], len(ids))
                self.assertEqual(page["returned"], len(page["rows"]))
                self.assertEqual(sum("GROUP BY e.id" in s for s in sql), 1)
                self.assertEqual(sum(s.startswith("CREATE TEMP TABLE") for s in sql), 1)
                self.assertEqual(sum(s.startswith("DROP TABLE") for s in sql), 1)
                seen.extend(r["id"] for r in page["rows"])
                cursor = page["next_cursor"]
                if not cursor:
                    break
                self.assertEqual(json.loads(cursor), ["recent", seen[-1], 5, 0])
                self.assertLess(len(seen), len(ids))
            self.assertEqual(seen, ids)

    def test_shared_non_wal_and_caller_transactions_keep_both_selects(self):
        def check(h, total):
            statements = []
            h._con.set_trace_callback(statements.append)
            try:
                self.assertEqual(h.recent_episodes()["total"], total)
            finally:
                h._con.set_trace_callback(None)
            self.assertEqual(sum("GROUP BY e.id" in s for s in statements), 2)
            self.assertFalse(any(s.startswith(("CREATE", "DROP")) for s in statements))

        for path in (":memory:", ""):
            with closing(ArbHistory(path)) as h:
                check(h, 0)
        h = self.h
        for i, immediate in enumerate((True, False)):
            with h._transaction(immediate=immediate):
                h.write([("A", "run1", _rec(key=f"pending:{i}", state="invalid"), META)])
                with h._transaction():
                    check(h, 5 + i)
                    for target in ("SELECT COUNT(*)", "SELECT a.eid"):
                        with self.assertRaises(sqlite3.OperationalError) as error:
                            self.interrupt_shared_select(target)
                        self.assertEqual(error.exception.sqlite_errorcode, sqlite3.SQLITE_INTERRUPT)
                        self.assertTrue(h._con.in_transaction)
                        check(h, 5 + i)
            self.assertEqual(h.recent_episodes()["total"], 5 + i)
        # _use_reader describes the mode at init, which can subsequently change.
        self.assertEqual(h._con.execute("PRAGMA journal_mode=DELETE").fetchone()[0], "delete")
        with self.reader() as sql:
            self.assertEqual(h.recent_episodes()["total"], 6)
        self.assertEqual(sum("GROUP BY e.id" in s for s in sql), 2)
        self.assertFalse(any(s.startswith(("CREATE", "DROP")) for s in sql))

    def interrupt_shared_select(self, target):
        con = self.h._con
        statements = []
        con.set_trace_callback(statements.append)
        con.set_progress_handler(lambda: int(bool(statements) and statements[-1].startswith(target)), 1)
        try:
            self.h.recent_episodes(limit=1)
        finally:
            con.set_progress_handler(None, 0)
            con.set_trace_callback(None)

    def test_sqlite_interrupts_close_reader_and_allow_exact_retry(self):
        for cursor in (None, self.h.recent_episodes(limit=1)["next_cursor"]):
            expected = self.h.recent_episodes(limit=1, cursor=cursor)
            for prefix, step in (("CREATE TEMP TABLE", 50), ("SELECT COUNT(*)", 1),
                                 ("SELECT a.eid", 10), ("DROP TABLE", 1)):
                with self.subTest(cursor=cursor, statement=prefix):
                    def interrupt(con, sql):
                        if sql.startswith(prefix):
                            con.set_progress_handler(lambda: 1, step)
                        else:
                            con.set_progress_handler(None, 0)

                    with self.reader(interrupt), self.assertRaises(sqlite3.OperationalError) as error:
                        self.h.recent_episodes(limit=1, cursor=cursor)
                    self.assertEqual(error.exception.sqlite_errorcode, sqlite3.SQLITE_INTERRUPT)
                    self.assertEqual(self.h.recent_episodes(limit=1, cursor=cursor), expected)

    def test_failed_rollback_does_not_mask_page_exception_or_pin_wal(self):
        denied = []

        def deny_rollback(action, name, *_):
            if action == sqlite3.SQLITE_TRANSACTION and name == "ROLLBACK":
                denied.append(name)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        def abort(con, sql):
            if sql.startswith("SELECT a.eid"):
                self.assertEqual(con.cursor().execute("SELECT COUNT(*) FROM sqlite_temp_master").fetchone()[0], 1)
                con.set_authorizer(deny_rollback)
                raise KeyboardInterrupt

        expected = self.h.recent_episodes()
        with self.reader(abort), self.assertRaises(KeyboardInterrupt):
            self.h.recent_episodes()
        self.assertEqual(denied, ["ROLLBACK"])
        self.assertEqual(self.h.recent_episodes(), expected)

    def test_writer_can_commit_between_materialization_and_page(self):
        h = self.h
        expected = h.recent_episodes(limit=2)
        with ThreadPoolExecutor(1) as pool:
            def write(con, sql):
                if sql.startswith("SELECT COUNT(*)"):
                    self.assertTrue(con.in_transaction)
                    self.assertEqual(con.cursor().execute("SELECT COUNT(*) FROM sqlite_temp_master").fetchone()[0], 1)
                    row = ("A", "run1", _rec(key="new", last=500, state="invalid"), META)
                    pool.submit(h.write, [row]).result(timeout=5)

            with self.reader(write):
                self.assertEqual(h.recent_episodes(limit=2), expected)
        self.assertEqual(h.recent_episodes()["total"], 5)
        self.assertEqual(h.recent_episodes(cursor=expected["next_cursor"])["total"], 4)
        h.clear(["A"])
        with self.reader() as sql, self.assertRaisesRegex(ValueError, "cursor"):
            h.recent_episodes(cursor=expected["next_cursor"])
        self.assertFalse(any(s.startswith("CREATE") for s in sql))


def run() -> None:
    unittest.defaultTestLoader.loadTestsFromTestCase(RecentSnapshotTests).debug()


if __name__ == "__main__":
    unittest.main()
