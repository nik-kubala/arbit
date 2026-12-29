"""Offline: meranie zápisov nesmie rozhodovať o výsledku transakcie ani o ACK."""
from __future__ import annotations

from contextlib import closing
import json
import logging
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from . import arb_history as history
from .archive_writer import ArchiveWriter
from .tests_history_atomic import _db, _rec


class WriteDiagnostics(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = _db(tmp)
        self.h = self.enterContext(closing(history.ArbHistory(self.path, timeout=0)))
        self.generation = self.h.write_generation
        self.pending = self.enterContext(patch.object(history, "_pending_writes", {}, create=True))
        self.enterContext(patch.object(history, "_last_write_log", {}, create=True))
        self.logs = []
        handler = logging.Handler()
        handler.emit = self.logs.append
        self.enterContext(patch.object(history.log, "handlers", [handler]))
        self.enterContext(patch.object(history.log, "propagate", False))
        self.enterContext(patch.object(history.log, "disabled", False))
        self.addCleanup(history.log.setLevel, history.log.level)
        history.log.setLevel(logging.WARNING)
        self.rows = [("A", "private-run", _rec(key="private-key"), {})]

    def events(self):
        events = []
        for record in self.logs:
            msg = record.getMessage()
            if msg.startswith("arb_history_write "):
                self.assertIsNone(record.exc_info)
                self.assertIsNone(record.stack_info)
                self.assertNotIn("private", msg)
                self.assertLess(len(msg), 500)
                events.append(json.loads(msg.split(" ", 1)[1]))
        return events

    def tick(self):
        from .. import main
        with patch.object(main, "_DIAG", {"snaps": {"pre": None, "live": None}}):
            self.assertFalse(main._diag_tick())

    def one(self):
        self.tick()
        events = self.events()
        self.assertEqual(len(events), 1)
        return events[0]

    def test_scanner_busy_and_exactly_once_replay(self):
        from ..scanner_arb_history import HistorySink
        sink = self.enterContext(closing(HistorySink(self.path, self.path + ".spool", "r", min_free_mb=0)))
        sink.write([])
        self.pending.clear()  # Úvodná recovery môže na vyťaženom stroji sama prekročiť prah.
        generation = sink.db.write_generation
        with closing(sqlite3.connect(self.path)) as holder:
            holder.execute("BEGIN IMMEDIATE")
            with self.assertLogs("surebet.scanner_arb_history", level="WARNING"):
                sink.write([("scanner", "r", _rec(), {})])
            self.assertEqual(sink.db.write_generation, generation)
            self.assertEqual(sink.health()["spool_pending_batches"], 1)
            self.assertFalse(sink.db._con.in_transaction)
            self.assertEqual(self.events(), [])
            event = self.one()
            self.assertEqual((event["producer"], event["operation"], event["items"]), ("scanner", "write", 1))
            self.assertEqual((event["result"], event["phase"], event["sqlite_errorname"]),
                             ("error", "begin", "SQLITE_BUSY"))
            self.assertGreater(event["begin_ms"], 0)
            for name in ("transaction_ms", "commit_ms", "thread_cpu_ms"):
                self.assertIsNone(event[name])
        self.assertTrue(sink.can_admit_scan())
        self.assertTrue(sink.drain())
        self.assertEqual(sink.health()["quarantined_batches"], 0)
        self.assertEqual(sink.db.write_generation, generation + 1)
        self.assertEqual(self.h._con.execute("SELECT COUNT(*) FROM history_replays").fetchone(), (1,))
        self.assertEqual(self.h._con.execute("SELECT seen_count FROM episodes").fetchall(), [(1,)])

    def test_slow_intervals_and_outer_rlock(self):
        with patch.object(history, "time") as clock:
            clock.monotonic_ns.side_effect = [t * 10**6 for t in (0, 70, 100, 205, 212, 220)]
            clock.thread_time_ns.side_effect = [10**6, 4 * 10**6]
            with self.h._lock:
                self.assertTrue(self.h.write(iter(self.rows), batch_id="private-batch"))
                self.assertFalse(self.events())
            self.assertEqual(self.one(), {
                "producer": "inspector", "operation": "write", "items": 1,
                "rlock_ms": 70, "begin_ms": 30, "transaction_ms": 112, "commit_ms": 7,
                "thread_cpu_ms": 3, "age_ms": 8, "result": "ok", "phase": "commit",
                "sqlite_errorname": None,
            })
        self.assertFalse(self.h.write(self.rows, batch_id="private-batch"))
        self.assertEqual(self.h.write_generation, self.generation + 2)
        self.assertEqual(self.h.written, 1)

    def test_commit_failure_rolls_back(self):
        con = self.h._con
        con.execute("PRAGMA foreign_keys=ON")
        con.execute("CREATE TABLE parent (n INTEGER PRIMARY KEY)")
        con.execute("CREATE TABLE child (n INTEGER REFERENCES parent(n) DEFERRABLE INITIALLY DEFERRED)")
        with self.assertRaises(sqlite3.IntegrityError) as raised:
            with self.h._transaction():
                con.execute("INSERT INTO child VALUES (1)")
        self.assertEqual(raised.exception.sqlite_errorname, "SQLITE_CONSTRAINT_FOREIGNKEY")
        self.assertFalse(con.in_transaction)
        self.assertEqual(con.execute("SELECT * FROM child").fetchall(), [])
        self.assertEqual(self.h.write_generation, self.generation)
        event = self.one()
        self.assertEqual((event["result"], event["phase"], event["sqlite_errorname"]),
                         ("error", "commit", "SQLITE_CONSTRAINT_FOREIGNKEY"))
        self.assertGreaterEqual(event["transaction_ms"], event["commit_ms"])
        self.assertIsNone(event["items"])

    def test_no_read_fast_or_nested_sample_and_outer_rollback(self):
        with patch.object(history, "time") as clock:
            clock.monotonic_ns.return_value = clock.thread_time_ns.return_value = 1
            self.h.write(self.rows)
            self.h.save_run({"id": "private", "started": 1})
            with self.h._transaction(immediate=False):
                self.h.page("A")
                clock.monotonic_ns.return_value = 10**9
            self.assertFalse(self.pending)
            original = RuntimeError("private")
            with self.assertRaises(RuntimeError) as raised:
                with self.h._transaction():
                    self.h.clear(["A"])
                    with self.h._transaction(immediate=False):
                        clock.monotonic_ns.return_value = 2 * 10**9
                    self.assertFalse(self.pending)
                    raise original
        self.assertIs(raised.exception, original)
        self.assertEqual(self.h.write_generation, self.generation + 1)
        self.assertEqual(len(self.h.page("A")), 1)
        event = self.one()
        self.assertEqual((event["phase"], event["result"]), ("body", "error"))
        self.assertIsNone(event["commit_ms"])
        self.assertIsNone(event["sqlite_errorname"])

    def test_clock_outage_does_not_change_success_or_failure(self):
        with patch.object(history, "time") as clock:
            clock.monotonic_ns.side_effect = OSError("private")
            clock.thread_time_ns.side_effect = AttributeError("private")
            self.assertTrue(self.h.write(self.rows))
            with self.assertRaises(KeyError):
                self.h.write([("A", "private", {}, {})], batch_id="private")
            self.tick()
            self.assertFalse(self.events())
        self.assertFalse(self.h._con.in_transaction)
        self.assertEqual(self.h.write_generation, self.generation + 1)
        self.assertEqual(self.h._con.execute("SELECT COUNT(*) FROM history_replays").fetchone(), (0,))
        event = self.one()
        self.assertEqual(event["phase"], "body")
        for name in ("rlock_ms", "begin_ms", "transaction_ms", "thread_cpu_ms", "age_ms"):
            self.assertIsNone(event[name])

    def test_untrusted_labels_and_exception_are_not_formatted(self):
        class Unsafe(str):
            def __hash__(self):
                raise AssertionError("private")

        self.h.producer = Unsafe("scanner")
        original = sqlite3.OperationalError("private")
        original.sqlite_errorname = Unsafe("SQLITE_BUSY")
        with self.assertRaises(sqlite3.OperationalError) as raised:
            with self.h._transaction(operation="private", items=True):
                raise original
        self.assertIs(raised.exception, original)
        event = self.one()
        for name in ("operation", "producer", "items", "sqlite_errorname"):
            self.assertIsNone(event[name])

    def test_slow_recovery_without_thread_clock(self):
        with patch.object(history, "time") as clock:
            clock.monotonic_ns.side_effect = [0, 0, 0, 60_000_000, 61_000_000]
            clock.thread_time_ns.side_effect = OSError("private")
            self.h._finish_interrupted(force=True)
        event = self.one()
        self.assertEqual((event["operation"], event["transaction_ms"]), ("recovery", 61))
        self.assertIsNone(event["thread_cpu_ms"])
        self.assertIsNone(event["items"])

    def test_flood_bounded_with_distinct_success_and_failure(self):
        with patch.object(history, "time") as clock:
            clock.thread_time_ns.return_value = 1
            for window in (0, 11 * 10**9):
                for i in range(100):
                    start = window + i * 60_000_000
                    clock.monotonic_ns.return_value = start
                    with self.h._transaction():
                        clock.monotonic_ns.return_value = start + 55_000_000
                    with self.assertRaises(ValueError):
                        with self.h._transaction():
                            raise ValueError("private")
                    self.assertLessEqual(len(self.pending), 2)
                    if i % 10 == 0:
                        self.tick()
            self.assertEqual(sorted(e["result"] for e in self.events()), ["error", "error", "ok", "ok"])

    def test_inspector_output_failure_outside_writer_and_archive(self):
        from .__main__ import _archive_replay
        w = self.enterContext(closing(ArchiveWriter(self.h, self.path + ".pending")))
        self.assertTrue(w.recover())
        self.pending.clear()
        lock_states = []

        def broken(*args, **kwargs):
            lock_states.append((self.h._lock._is_owned(), w._lock._is_owned(), self.h._con.in_transaction))
            raise OSError("private")

        with closing(sqlite3.connect(self.path)) as holder:
            holder.execute("BEGIN IMMEDIATE")
            self.assertFalse(w.write(self.rows))
            self.assertEqual(w.pending, 1)
            self.assertFalse(self.events())
        with patch.object(history.log, "warning", broken), patch.object(history, "time") as clock:
            clock.monotonic_ns.return_value = clock.thread_time_ns.return_value = 1
            _archive_replay(w, Mock(wait=Mock(side_effect=[False, True])))
        self.assertEqual(lock_states, [(False, False, False)])
        self.assertFalse(self.pending)
        self.assertEqual(w.pending, 0)
        self.assertEqual(self.h.written, 1)
        self.assertEqual(self.h._con.execute("SELECT seen_count FROM episodes").fetchall(), [(1,)])


def run():
    unittest.defaultTestLoader.loadTestsFromTestCase(WriteDiagnostics).debug()


if __name__ == "__main__":
    unittest.main()
