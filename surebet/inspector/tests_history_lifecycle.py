"""Offline: python -m unittest surebet.inspector.tests_history_lifecycle"""
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from ..ingestion.contract import Batch, Health, SNAPSHOT, to_json
from ..ingestion.store import REJECTED
from .history import History
from .hub import Endpoint, Hub
from .tracker import Tracker


def _emit(tracker, msg="test"):
    tracker.source_event("BookA", "pre", "src_error", msg)


def _signal_child(directory, sig, persisted):
    """Signalizujeme výlučne tento testovací proces po sprístupnení piatich udalostí."""
    from .__main__ import _interrupt

    hub = Hub([], {}, history_dir=directory, min_free_mb=0)
    tr = hub.lane("BookA").tracker
    signal.signal(signal.SIGTERM, _interrupt)
    try:
        for i in range(1, 6):
            _emit(tr, str(i))
            if i == persisted:
                hub.flush()
        rows, lost, upto = tr.since(0)
        print(json.dumps([tr.epoch, [json.loads(row)["q"] for row in rows], lost, upto]), flush=True)
        os.kill(os.getpid(), sig)
        raise AssertionError("signal")
    except KeyboardInterrupt:
        pass
    finally:
        hub.close()


class HistoryLifecycle(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = tmp.name
        self.path = str(Path(tmp.name) / "BookA.sqlite")

    def _restart(self, sig, persisted=0):
        child = subprocess.run(
            [sys.executable, "-B", "-c",
             "import sys\nfrom surebet.inspector.tests_history_lifecycle import _signal_child\n"
             "_signal_child(sys.argv[1], int(sys.argv[2]), int(sys.argv[3]))",
             self.directory, str(int(sig)), str(persisted)],
            text=True, stdout=subprocess.PIPE, timeout=20)
        self.assertEqual(child.returncode, 0 if sig == signal.SIGTERM else -signal.SIGKILL)
        epoch, rows, lost, upto = json.loads(child.stdout)
        self.assertEqual((rows, lost, upto), ([1, 2, 3, 4, 5], False, 5))
        return epoch

    def test_sigkill_cannot_reuse_a_published_cursor(self):
        first = self._restart(signal.SIGKILL)
        second = self._restart(signal.SIGKILL)
        with closing(History(self.path, min_free_mb=0)) as h:
            tr = Tracker(h)
            _emit(tr)
            self.assertEqual(len({first, second, tr.epoch}), 3)
            self.assertEqual(tr.since(5), ([], True, 1))

    def test_sigkill_keeps_committed_prefix_even_after_catching_up(self):
        epoch = self._restart(signal.SIGKILL, persisted=2)
        with closing(History(self.path, min_free_mb=0)) as h:
            tr = Tracker(h)
            self.assertEqual(h.restored, 2)
            for _ in range(4):
                _emit(tr)
            self.assertEqual([json.loads(r)["x"] for r in tr.since(0)[0]], ["1", "2"] + ["test"] * 4)
            self.assertNotEqual(epoch, tr.epoch)  # aj keď je staré after=5 už v rozsahu
            resumed = tr.epoch
        with closing(History(self.path, min_free_mb=0)) as h:
            self.assertEqual((h.epoch, h.restored), (resumed, 6))

    def test_sigterm_keeps_cursor_and_drains_pending(self):
        epoch = self._restart(signal.SIGTERM, persisted=2)
        with closing(History(self.path, min_free_mb=0)) as h:
            tr = Tracker(h)
            self.assertEqual((tr.epoch, h.restored, h.stats()["rows"]), (epoch, 5, 5))
            _emit(tr)
            rows, lost, upto = tr.since(5)
            self.assertEqual(([json.loads(r)["q"] for r in rows], lost, upto), ([6], False, 6))

    def test_failed_flush_does_not_certify_clean_close(self):
        h = History(self.path, min_free_mb=0)
        _emit(Tracker(h))
        h._w.execute("CREATE TRIGGER fail BEFORE INSERT ON entries BEGIN SELECT RAISE(FAIL,'full'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            h.close()
        with closing(History(self.path, min_free_mb=0)) as reopened:
            self.assertNotEqual(reopened.epoch, h.epoch)

    def test_failed_cursor_commit_keeps_crash_marker_and_other_lane_closes(self):
        hub = Hub([], {}, history_dir=self.directory, min_free_mb=0)
        a = hub.lane("BookA")
        b = hub.lane("BookB")
        _emit(a.tracker)
        b.tracker.source_event("BookB", "pre", "src_error", "test")
        b.history._w.execute("CREATE TRIGGER fail BEFORE INSERT ON meta WHEN NEW.k='issued' "
                             "BEGIN SELECT RAISE(FAIL,'full'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            hub.close()
        with closing(Hub([], {}, history_dir=self.directory, min_free_mb=0)) as restarted:
            restarted.lane("BookB").history._w.execute("DROP TRIGGER fail")
            self.assertEqual(restarted.lane("BookA").tracker.epoch, a.tracker.epoch)
            self.assertNotEqual(restarted.lane("BookB").tracker.epoch, b.tracker.epoch)
            self.assertEqual(restarted.lane("BookB").tracker.seq, 1)

    def test_late_event_cannot_escape_after_final_flush(self):
        h = History(self.path, min_free_mb=0)
        tr = Tracker(h)
        _emit(tr)
        h.close()
        _emit(tr, "late")
        self.assertEqual((tr.seq, h.last_q, h.queue_view()["pending"]), (1, 1, 0))
        with closing(History(self.path, min_free_mb=0)) as reopened:
            self.assertEqual((reopened.epoch, reopened.restored), (tr.epoch, 1))

    def test_close_cannot_reopen_lane_and_other_hubs_are_independent(self):
        hub = Hub([], {}, history_dir=self.directory, min_free_mb=0)
        lane = hub.lane("BookA")
        _emit(lane.tracker)
        entered, resume = threading.Event(), threading.Event()
        close = lane.history.close

        def delayed_close():
            entered.set()
            if not resume.wait(5):
                raise TimeoutError("close")
            close()

        with closing(hub), patch.object(lane.history, "close", delayed_close), ThreadPoolExecutor(2) as pool:
            done = pool.submit(hub.close)
            try:
                self.assertTrue(entered.wait(5))
                again = pool.submit(hub.close)
                self.assertIsNone(hub.lane("BookA"))
                self.assertIsNone(hub.admit("BookB", 2))
                self.assertFalse(hub._active)
                self.assertEqual(hub.push("BookA", "pre", {}).status, REJECTED)
                self.assertFalse(hub.lanes())
                with closing(Hub([], {}, min_free_mb=0)) as isolated:
                    other = isolated.lane("BookA")
                    _emit(other.tracker)
                    self.assertEqual(other.tracker.seq, 1)
                    self.assertNotEqual(other.tracker.epoch, lane.tracker.epoch)
            finally:
                resume.set()
            done.result(5)
            again.result(5)
        with closing(History(self.path, min_free_mb=0)) as reopened:
            self.assertEqual((reopened.epoch, reopened.restored), (lane.tracker.epoch, 1))

    def test_inflight_pull_and_push_cannot_commit_after_shutdown(self):
        ep = Endpoint("http://one.test", "synthetic")
        pair = ("BookA", "pre")
        ep.listed.add(pair)
        batch = to_json(Batch(*pair, "e1", 1, SNAPSHOT, 10.0, Health(True, "connected", (), ttl=30)))
        hub = Hub([ep], {}, history_dir=self.directory, clock=lambda: 10.0, min_free_mb=0, http=object())
        lane = hub.lane("BookA")
        ready, resume = threading.Barrier(3), threading.Event()

        def room(timeout):
            ready.wait(5)
            return resume.wait(5)

        with closing(hub), patch.object(lane.history, "room", room), \
                patch.object(hub, "_get", return_value=(batch, 1)), ThreadPoolExecutor(2) as pool:
            push = pool.submit(hub.push, *pair, batch)
            pull = pool.submit(hub._read_source, ep, pair)
            try:
                ready.wait(5)
                hub.close()
            finally:
                resume.set()
            self.assertEqual(push.result(5).status, REJECTED)
            self.assertEqual(pull.result(5), (False, None))
            self.assertFalse(ep.cursor)
            self.assertEqual((lane.batches, lane.tracker.seq, lane.history.last_q), (0, 0, 0))
            self.assertFalse(lane.store.sources())

    def test_concurrent_lifecycle_is_terminal(self):
        with ThreadPoolExecutor(4) as pool:
            for _ in range(12):
                hub = Hub([], {}, min_free_mb=0)
                lane = hub.lane("BookA")
                lane.history.start()
                gate = threading.Barrier(4)

                def stop():
                    gate.wait(5)
                    hub.close()

                jobs = [pool.submit(stop) for _ in range(4)]
                for job in jobs:
                    job.result(5)
                self.assertFalse(lane.history._thread.is_alive())
                self.assertFalse(Path(hub.history_dir).exists())
                try:
                    reopened = hub.lane("BookA")
                except sqlite3.Error as exc:
                    self.fail(f"Zatvorený Hub znovu otvára SQLite: {exc}")
                self.assertIsNone(reopened)

    def test_history_starts_one_writer_and_cannot_restart_after_close(self):
        h = History(self.path, min_free_mb=0)
        with closing(h):
            h.start()
            writer = h._thread
            h.start()
            self.assertIs(h._thread, writer)
        h.start()
        h.close()
        self.assertIs(h._thread, writer)
        self.assertFalse(writer.is_alive())


def run():
    unittest.defaultTestLoader.loadTestsFromTestCase(HistoryLifecycle).debug()


if __name__ == "__main__":
    unittest.main()
