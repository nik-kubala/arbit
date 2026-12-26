"""Offline: python -m surebet.inspector.tests_history_page_queue"""
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch

from .history import History


def _row(q, live=0, kind="price_up"):
    return (q, 1.0, kind, "src", f"f{q % 2}", "soccer", live, f'{{"q":{q}}}')


def _want(*seq):
    return [(q, f'{{"q":{q}}}') for q in seq]


class HistoryPageQueue(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.h = History(str(Path(tmp.name) / "synthetic.sqlite"), min_free_mb=0)
        self.addCleanup(self.h.close)

    def test_stops_at_last_required_match(self):
        reads = []

        class Row(tuple):
            def __getitem__(self, column):
                if column == 4:
                    reads.append(self[0])
                return super().__getitem__(column)

        for q in range(1, 1001):
            self.h.add(Row(_row(q)))
        self.assertEqual(self.h.page(None, 2, fixture="f1"), _want(999, 997))
        self.assertEqual(reads, [1000, 999, 998, 997])

    def test_filters_limits_and_gap_across_sql_boundary(self):
        h = self.h
        h.add(_row(1, None))
        h.add(_row(2))
        h.add(_row(3, 1))
        h.flush()
        h.add(_row(5, None, "src_resync"))
        h.add(_row(6))
        h.add(_row(7, 1))
        self.assertEqual(h.page(None, 1), _want(7))
        self.assertEqual(h.page(None, 0), [])
        self.assertEqual(h.page(None, -1), _want(7, 6))
        # Až po odpočítaní troch zhôd v RAM sa limit zmestí do SQLite INTEGER.
        self.assertEqual(h.page(None, 2**63), _want(7, 6, 5, 3, 2, 1))
        self.assertEqual(h.page(6, 2), _want(5, 3))
        self.assertEqual(h.page(4, 2), _want(3, 2))
        self.assertEqual(h.page(None, 10, live=False), _want(6, 5, 2))  # RAM: bool(None); SQL: NULL != 0
        self.assertEqual(h.page(None, 10, {"price_up"}, "f1", "soccer", True, "src"), _want(7, 3))
        for filters in ({"source": "other"}, {"sport": "other"}, {"kinds": {"absent"}}, {"fixture": "other"}):
            self.assertEqual(h.page(None, 10, **filters), [])

        class SliceOnly:
            def __index__(self):
                return 0

        for bad in (0.0, 1.0, "2", None, SliceOnly()):
            with self.assertRaises(TypeError):
                h.page(None, bad)

    def test_transient_rollback_preserves_reverse_order_and_duplicates(self):
        h = self.h
        h.add(_row(1))
        h.flush()
        # Po obnove _pending, ešte pred vyprázdnením _flushing vo finally.
        with h._cond:
            h._flushing = [_row(2), _row(3)]
            h._pending = h._flushing + [_row(5)]
        self.assertEqual(h.page(None, 10), _want(5, 3, 2, 3, 2, 1))
        self.assertEqual(h.page(None, 4), _want(5, 3, 2, 3))

    @contextmanager
    def _paused_page(self):
        """Zastav čitateľa hneď po uvoľnení _cond, pred prvým riadkom."""
        ready, resume = threading.Event(), threading.Event()

        class PauseOnce(threading.Condition):
            def __exit__(self, *args):
                super().__exit__(*args)
                if not ready.is_set():
                    ready.set()
                    if not resume.wait(5):
                        raise TimeoutError("page")

        with patch.object(self.h, "_cond", PauseOnce()), ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.h.page, None, 10)
            try:
                self.assertTrue(ready.wait(5))
                yield resume, future
            finally:
                resume.set()

    def test_append_and_move_to_flushing_after_snapshot(self):
        h = self.h
        h.add(_row(1))
        h.add(_row(2))
        encode = h._encode
        with self._paused_page() as (resume, page):
            h.add(_row(3))

            def during_flush(rows):
                resume.set()
                self.assertEqual(page.result(5), _want(2, 1))
                return encode(rows)

            with patch.object(h, "_encode", during_flush):
                h.flush()
        self.assertEqual(h.page(None, 10), _want(3, 2, 1))

    def _finish_between_snapshot_and_sql(self, rollback):
        h = self.h
        h.add(_row(1))
        h.flush()
        h.add(_row(2))
        encode = h._encode
        with ExitStack() as stack:
            snapshot = None

            def during_flush(rows):
                nonlocal snapshot
                h.add(_row(3))
                snapshot = stack.enter_context(self._paused_page())
                if rollback:
                    raise sqlite3.OperationalError("synthetic rollback")
                return encode(rows)

            with patch.object(h, "_encode", during_flush):
                if rollback:
                    with self.assertRaises(sqlite3.OperationalError):
                        h.flush()
                else:
                    self.assertEqual(h.flush(), 1)
            resume, page = snapshot
            resume.set()
            self.assertEqual(page.result(5), _want(3, 2, 1))
        self.assertEqual(h.page(None, 10), _want(3, 2, 1))

    def test_commit_overlap(self):
        self._finish_between_snapshot_and_sql(False)

    def test_rollback_overlap(self):
        self._finish_between_snapshot_and_sql(True)


if __name__ == "__main__":
    unittest.main()
