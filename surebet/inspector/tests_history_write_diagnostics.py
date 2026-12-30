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
from .tests_history_atomic import _db, _raw, _rec


class WriteDiagnostics(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = _db(tmp)
        self.pending = self.enterContext(patch.object(history, "_pending_writes", {}))
        self.enterContext(patch.object(history, "_last_write_log", {}))
        self.logs = []
        handler = logging.Handler()
        handler.emit = self.logs.append
        self.enterContext(patch.object(history.log, "handlers", [handler]))
        self.enterContext(patch.object(history.log, "propagate", False))
        self.enterContext(patch.object(history.log, "disabled", False))
        self.addCleanup(history.log.setLevel, history.log.level)
        history.log.setLevel(logging.WARNING)
        self.h = self.enterContext(closing(history.ArbHistory(self.path, timeout=0)))
        self.generation = self.h.write_generation
        self.pending.clear()  # Pomalá inicializácia tiež patrí iba tomuto testu.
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

    def test_interrupted_finish_after_body_failure_keeps_fifo(self):
        outbox = self.path + ".pending"
        writer = self.enterContext(closing(ArchiveWriter(self.h, outbox, timeout=0)))
        self.assertTrue(writer.recover())
        con = self.h._con
        con.execute("CREATE TEMP TRIGGER fail BEFORE INSERT ON episodes BEGIN SELECT RAISE(ABORT,'test'); END")
        observed = []

        def stop():
            observed.append((self.h._txn_depth, con.in_transaction, self.h._lock._is_owned()))
            raise KeyboardInterrupt

        with patch.object(history._WriteTiming, "finish", side_effect=stop):
            with self.assertRaises(KeyboardInterrupt):
                writer.write(self.rows, batch_id="first")
        self.assertEqual(observed, [(0, False, False)])
        self.assertEqual(_raw(outbox, "SELECT op_id FROM archive_pending"), [("first",)])
        self.assertEqual(_raw(self.path, "SELECT batch_id FROM history_replays"), [])
        with closing(sqlite3.connect(self.path, timeout=0)) as other:
            other.execute("BEGIN IMMEDIATE")
            other.rollback()
        con.execute("DROP TRIGGER fail")
        self.assertTrue(writer.write([("A", "r", _rec("next"), {})], batch_id="next"))
        self.assertEqual(_raw(outbox, "SELECT COUNT(*) FROM archive_pending"), [(0,)])
        self.assertEqual(_raw(outbox, "SELECT COUNT(*) FROM archive_quarantine"), [(0,)])
        self.assertEqual(_raw(self.path, "SELECT batch_id FROM history_replays ORDER BY rowid"),
                         [("first",), ("next",)])
        self.assertEqual(_raw(self.path, "SELECT key,seen_count FROM episodes ORDER BY id"),
                         [("private-key", 1), ("next", 1)])

    def test_interrupted_commit_failure_preserves_spool_and_normal_shutdown(self):
        from ..scanner_arb_history import HistorySink
        spool = self.path + ".spool"
        sink = self.enterContext(closing(HistorySink(self.path, spool, "r", min_free_mb=0)))
        self.assertTrue(sink.can_admit_scan())
        with closing(sqlite3.connect(self.path)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            sink.write([("scanner", "r", _rec("one"), {})])
        [(batch,)] = _raw(spool, "SELECT batch FROM pending")
        con = sink.db._con
        con.execute("PRAGMA foreign_keys=ON")
        con.execute("CREATE TEMP TABLE p (n INTEGER PRIMARY KEY)")
        con.execute("CREATE TEMP TABLE c (n INTEGER REFERENCES p(n) DEFERRABLE INITIALLY DEFERRED)")
        con.execute("CREATE TEMP TRIGGER fail AFTER INSERT ON episodes BEGIN INSERT INTO c VALUES(1); END")
        generation = sink.db.write_generation
        with patch.object(history, "time") as clock:
            clock.monotonic_ns.side_effect = [0, 1, 2, 3, KeyboardInterrupt()]
            with self.assertRaises(KeyboardInterrupt):
                sink.drain()
        self.assertEqual((sink.db._txn_depth, con.in_transaction, sink.db.write_generation), (0, False, generation))
        self.assertEqual(_raw(self.path, "SELECT batch_id FROM history_replays"), [])
        self.assertEqual(_raw(spool, "SELECT batch FROM pending"), [(batch,)])
        with self.assertRaises(RuntimeError):
            sink.interrupt_run("shutdown")
        con.execute("DROP TRIGGER fail")
        sink.write([("scanner", "r", _rec("two"), {})])
        self.assertTrue(sink.drain())
        sink.interrupt_run("shutdown")
        self.assertTrue(sink.close())
        self.assertEqual(sink.lost_batches, 0)
        self.assertEqual(_raw(spool, "SELECT COUNT(*) FROM pending"), [(0,)])
        self.assertEqual(_raw(spool, "SELECT COUNT(*) FROM quarantine"), [(0,)])
        self.assertEqual(_raw(self.path, "SELECT COUNT(*) FROM history_replays"), [(2,)])
        self.assertEqual(_raw(self.path, "SELECT key,state FROM episodes ORDER BY id"),
                         [("one", "interrupted"), ("two", "interrupted")])
        self.assertEqual(_raw(self.path, "SELECT key FROM opps ORDER BY key"), [("one",), ("two",)])
        self.assertEqual(_raw(self.path, "SELECT COUNT(*) FROM transitions"), [(4,)])

    def test_postcommit_cpu_interrupt_preserves_receipt_without_error(self):
        writer = self.enterContext(closing(ArchiveWriter(self.h, self.path + ".pending", timeout=0)))
        self.assertTrue(writer.recover())
        self.pending.clear()
        generation = self.h.write_generation
        stop = KeyboardInterrupt()
        with patch.object(history, "time") as clock:
            clock.monotonic_ns.side_effect = [0, 1, 2, 3, 60_000_000]
            clock.thread_time_ns.side_effect = [0, stop]
            with self.assertRaises(KeyboardInterrupt) as raised:
                writer.write(self.rows, batch_id="one")
        self.assertIs(raised.exception, stop)
        self.assertEqual((self.h._txn_depth, self.h._con.in_transaction, writer.pending), (0, False, 1))
        self.assertEqual(self.h.write_generation, generation + 1)
        self.assertEqual(_raw(self.path, "SELECT batch_id FROM history_replays"), [("one",)])
        self.assertNotIn("error", self.pending)
        self.assertTrue(writer.flush())
        self.assertEqual(writer.pending, 0)
        self.assertEqual(_raw(self.path, "SELECT seen_count FROM episodes"), [(1,)])

    def test_unknown_commit_and_failed_rollback_do_not_publish_a_verdict(self):
        class NoReply(sqlite3.Connection):
            def execute(self, sql, parameters=(), /):
                cursor = super().execute(sql, parameters)
                if sql == "COMMIT":
                    raise KeyboardInterrupt
                return cursor

        with (closing(sqlite3.connect(self.path, isolation_level=None, factory=NoReply)) as con,
              patch.object(self.h, "_con", con), self.assertRaises(KeyboardInterrupt)):
            with self.h._transaction():
                con.execute("INSERT INTO history_replays VALUES ('one',1)")
        self.assertEqual(_raw(self.path, "SELECT batch_id FROM history_replays"), [("one",)])
        self.assertFalse(self.pending)

        def deny_rollback(action, name, *_):
            if action == sqlite3.SQLITE_TRANSACTION and name == "ROLLBACK":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        con = self.h._con
        con.set_authorizer(deny_rollback)
        try:
            with self.assertRaisesRegex(ValueError, "original"), self.h._transaction():
                raise ValueError("original")
            self.assertTrue(con.in_transaction)
            self.assertEqual(self.h._txn_depth, 0)
            self.assertFalse(self.pending)
        finally:
            con.set_authorizer(None)
            con.rollback()

    def test_diagnostic_exceptions_cannot_quarantine_valid_writes(self):
        outbox = self.path + ".pending"
        writer = self.enterContext(closing(ArchiveWriter(self.h, outbox, timeout=0)))
        self.assertTrue(writer.recover())
        for owner, name in ((history, "_WriteTiming"), (history._WriteTiming, "finish"),
                            (history._WriteTiming, "sample")):
            with self.subTest(hook=name), patch.object(owner, name, side_effect=ValueError("private")):
                self.assertTrue(writer.write([("A", "r", _rec(name), {})], batch_id=name))
        self.assertEqual(_raw(outbox, "SELECT COUNT(*) FROM archive_quarantine"), [(0,)])
        self.assertEqual(_raw(self.path, "SELECT COUNT(*) FROM history_replays"), [(3,)])
        self.assertEqual(self.h.written, 3)

    def test_clock_helper_failure_cannot_replace_sql_or_change_the_batch(self):
        for index in range(7):
            with self.subTest(index=index), patch.object(history, "_ns") as ns:
                ns.side_effect = [0] * index + [ValueError("private")] + [1] * 6
                self.assertTrue(self.h.write(self.rows, batch_id=str(index)))
        self.assertEqual(_raw(self.path, "SELECT COUNT(*) FROM history_replays"), [(7,)])
        self.assertEqual(_raw(self.path, "SELECT seen_count FROM episodes"), [(7,)])
        with patch.object(history._WriteTiming, "finish", side_effect=ValueError("private")):
            with self.assertRaises(sqlite3.OperationalError) as raised, self.h._transaction():
                self.h._con.execute("SELECT * FROM missing_table")
        self.assertEqual(raised.exception.sqlite_errorname, "SQLITE_ERROR")
        self.assertFalse(self.h._con.in_transaction)

    def test_clock_interrupts_after_begin_and_before_commit_are_body_failures(self):
        for site, wall, cpu in (("after_begin", [0, 1, 2, 5], [KeyboardInterrupt(), 0]),
                                ("before_commit", [0, 1, 2, KeyboardInterrupt(), 5], [1, 2])):
            with self.subTest(site=site), patch.object(history, "time") as clock:
                clock.monotonic_ns.side_effect = [t * 10**6 if type(t) is int else t for t in wall]
                clock.thread_time_ns.side_effect = cpu
                with self.assertRaises(KeyboardInterrupt):
                    self.h.write(self.rows, batch_id="one")
                self.assertFalse(self.h._con.in_transaction)
                self.assertEqual(_raw(self.path, "SELECT batch_id FROM history_replays"), [])
                event = self.pending.pop("error")[1]
                self.assertEqual((event["phase"], event["begin_ms"], event["transaction_ms"], event["commit_ms"]),
                                 ("body", 1, 3, None))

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

    def test_stranded_sample_lock_cannot_stop_replay_or_scanner_tick(self):
        from .__main__ import _archive_replay

        class InterruptedLock:
            held = False

            def acquire(self, blocking=True):
                if blocking:
                    raise AssertionError("diagnostika čaká na zámok")
                if self.held:
                    return False
                self.held = True
                raise KeyboardInterrupt  # Po získaní, pred vstupom do try/finally.

            __enter__ = acquire

            def release(self):
                self.held = False

            def __exit__(self, *_):
                self.release()

        writer = self.enterContext(closing(ArchiveWriter(self.h, self.path + ".pending", timeout=0)))
        self.assertTrue(writer.recover())
        lock = InterruptedLock()
        with patch.object(history, "_write_sample_lock", lock):
            with closing(sqlite3.connect(self.path)) as holder:
                holder.execute("BEGIN IMMEDIATE")
                with self.assertRaises(KeyboardInterrupt):
                    writer.write(self.rows)
                self.assertEqual(writer.pending, 1)
            with patch.object(writer, "flush", wraps=writer.flush) as flush:
                _archive_replay(writer, Mock(wait=Mock(side_effect=[False, False, False, True])))
                self.assertEqual(flush.call_count, 3)
            self.tick()
            self.assertTrue(lock.held)
        self.assertFalse(self.events())
        self.assertEqual(writer.pending, 0)
        self.assertEqual(_raw(self.path, "SELECT seen_count FROM episodes"), [(1,)])
        self.assertEqual(_raw(self.path, "SELECT COUNT(*) FROM history_replays"), [(1,)])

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
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(WriteDiagnostics)
    if not unittest.TextTestRunner().run(suite).wasSuccessful():
        raise AssertionError("Zlyhalo overenie diagnostiky zápisov")


if __name__ == "__main__":
    unittest.main()
