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
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from ..ingestion.contract import Batch, Health, SNAPSHOT, to_json
from ..ingestion.store import REJECTED
from .history import History
from .hub import Endpoint, Hub
from .server import make_server
from .tracker import Tracker


def _emit(tracker, msg="test"):
    tracker.source_event("BookA", "pre", "src_error", msg)


def _read(tracker, after, limit=500):
    rows, lost, upto = tracker.since(after, limit)
    return [json.loads(row)["x"] for row in rows], lost, upto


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
            self.assertEqual(_read(tr, 0), (["1", "2"], False, 2))
            self.assertEqual(_read(tr, 2), (["test"] * 4, True, 6))  # aj cez _recent
            self.assertEqual(_read(tr, 3), (["test"] * 3, False, 6))
            self.assertNotEqual(epoch, tr.epoch)  # aj keď je staré after=5 už v rozsahu
            resumed = tr.epoch
        with closing(History(self.path, min_free_mb=0)) as h:
            self.assertEqual((h.epoch, h.restored), (resumed, 6))
            tr = Tracker(h)
            self.assertEqual(_read(tr, 0), (["1", "2"], False, 2))
            self.assertEqual(_read(tr, 2), (["test"] * 4, True, 6))
            st = h.stats()
            self.assertEqual((st["rows"], st["holes"], st["missing"], st["breaks"]), (6, 0, 0, [2]))

    def test_multiple_dirty_restarts_preserve_each_boundary_and_legacy_cursor(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT NOT NULL);"
                             "INSERT INTO meta VALUES('epoch','legacy'), ('issued','7');")
        for i in range(3):
            h = History(self.path, min_free_mb=0)
            try:
                tr = Tracker(h, clock=lambda: i + 1)
                if i == 0:
                    self.assertEqual((tr.epoch, tr.seq), ("legacy", 7))
                _emit(tr, str(i))
                h.flush()
                _emit(tr, "pending")
            finally:
                h._w.close()
                h._r.close()  # bez _finish, podobne ako strata procesu
        with closing(History(self.path, min_free_mb=0)) as h:
            tr = Tracker(h, clock=lambda: 4)
            _emit(tr, "3")
            for i in range(4):
                self.assertEqual(_read(tr, 7 + i), ([str(i)], i > 0, 8 + i))
            self.assertEqual(h.stats()["breaks"], [8, 9, 10])
            h.flush()
            h.prune(now=h.retain_days * 86400 + 3)
        with closing(History(self.path, min_free_mb=0)) as h:
            # Aj po odstránení riadka 9 je after=9 platný kurzor tesne pred prvým riadkom.
            self.assertEqual(h.oldest(), 10)
            self.assertEqual(_read(Tracker(h), 9), (["2"], True, 10))
            self.assertEqual(h.stats()["breaks"], [9, 10])

    def _handler(self, hub):
        # Skutočný handler aj smerovanie, bez počúvania na porte.
        with patch.object(ThreadingHTTPServer, "server_bind"), patch.object(ThreadingHTTPServer, "server_activate"):
            server = make_server(hub, None)
        self.addCleanup(server.server_close)
        cls = server.RequestHandlerClass
        handler = cls.__new__(cls)
        handler.headers = {"Host": "localhost"}
        handler.path = "/api/feed?bk=BookA"
        handler._send = lambda code, body: json.loads(body)
        return handler

    def _stream(self, hub, epoch, after, last_id=None):
        handler = self._handler(hub)
        handler.path = f"/api/stream?bk=BookA&epoch={epoch}&after={after}"
        if last_id is not None:
            handler.headers["Last-Event-ID"] = str(last_id)
        handler.send_response = handler.send_header = handler.end_headers = lambda *args: None
        events = []
        handler._event = lambda name, data, eid: events.append((name, json.loads(data), eid))
        with patch.object(hub.lane("BookA").tracker, "wait", side_effect=BrokenPipeError):
            handler.do_GET()
        return events

    def test_partial_sigkill_stream_and_feed_expose_unknown_gap(self):
        old = self._restart(signal.SIGKILL, persisted=2)
        with closing(Hub([], {}, history_dir=self.directory, min_free_mb=0)) as hub:
            tr = hub.lane("BookA").tracker
            for i in range(1, 5):
                _emit(tr, f"new{i}")
            self.assertEqual(self._stream(hub, old, 0, 5),
                             [("hello", {"epoch": tr.epoch, "seq": 6, "after": 6}, None)])
            events = self._stream(hub, tr.epoch, 0)
            self.assertEqual([(k, eid) for k, _, eid in events],
                             [("hello", None), ("entries", 2), ("gap", None), ("entries", 6)])
            self.assertEqual(events[2][1], {"after": 2, "oldest": 3, "reason": "unclean_restart"})
            self.assertEqual(self._stream(hub, tr.epoch, 0, 2)[1:], events[2:])
            self.assertEqual([e["x"] for _, batch, eid in events if eid for e in batch],
                             ["1", "2", "new1", "new2", "new3", "new4"])
            with patch("surebet.inspector.server.SSE_CATCHUP", 2):
                skipped = self._stream(hub, tr.epoch, 0)
                self.assertEqual(skipped[1], ("gap", {"after": 0, "oldest": 5, "reason": "unclean_restart"}, None))
                self.assertEqual([e["q"] for e in skipped[2][1]], [5, 6])
            handler = self._handler(hub)
            page = handler.do_GET()
            self.assertEqual([e["q"] for e in page["entries"]], [6, 5, 4, 3, 2, 1])
            self.assertEqual([e["q"] for e in page["entries"] if e.get("gap_after")], [2])
            handler.path += "&before=3&limit=1"
            self.assertEqual(handler.do_GET()["entries"], page["entries"][4:5])

    def _check_handoff(self, hub, page):
        events = self._stream(hub, page["epoch"], page["seq"])
        q = [e["q"] for e in reversed(page["entries"])]
        q.extend(e["q"] for k, batch, _ in events if k == "entries" for e in batch)
        self.assertEqual(q, [1, 2])  # presne raz: stránka + SSE
        self.assertEqual(page["seq"], 1)

    def test_feed_does_not_expose_pending_publication_twice(self):
        with closing(Hub([], {}, min_free_mb=0)) as hub, ThreadPoolExecutor(1) as pool:
            lane = hub.lane("BookA")
            _emit(lane.tracker)
            handler = self._handler(hub)
            handler.path += "&before=100"
            add = lane.history.add
            ready, resume = threading.Event(), threading.Event()

            def paused_add(row):
                result = add(row)
                ready.set()
                if not resume.wait(5):
                    raise TimeoutError("add")
                return result

            with patch.object(lane.history, "add", paused_add):
                job = pool.submit(_emit, lane.tracker)
                try:
                    self.assertTrue(ready.wait(5))
                    page = handler.do_GET()
                finally:
                    resume.set()
                job.result(5)
            self._check_handoff(hub, page)

    def test_feed_does_not_skip_publication_after_page_read(self):
        with closing(Hub([], {}, min_free_mb=0)) as hub:
            lane = hub.lane("BookA")
            _emit(lane.tracker)
            page = lane.history.page

            def publish_after_read(*args, **kwargs):
                rows = page(*args, **kwargs)
                _emit(lane.tracker)
                return rows

            with patch.object(lane.history, "page", publish_after_read):
                response = self._handler(hub).do_GET()
            self._check_handoff(hub, response)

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
        statements = []
        b.history._w.set_trace_callback(statements.append)
        with self.assertRaises(sqlite3.IntegrityError):
            hub.close()
        self.assertIn("ROLLBACK", statements)
        with closing(Hub([], {}, history_dir=self.directory, min_free_mb=0)) as restarted:
            restarted.lane("BookB").history._w.execute("DROP TRIGGER fail")
            self.assertEqual(restarted.lane("BookA").tracker.epoch, a.tracker.epoch)
            self.assertNotEqual(restarted.lane("BookB").tracker.epoch, b.tracker.epoch)
            self.assertEqual(restarted.lane("BookB").tracker.seq, 1)

    def test_failed_temporary_hub_close_still_cleans_up(self):
        hub = Hub([], {}, min_free_mb=0)
        self.addCleanup(hub.close)
        a = hub.lane("BookA")
        b = hub.lane("BookB")
        with patch.object(b.history, "_finish", side_effect=sqlite3.OperationalError("full")):
            with self.assertRaises(sqlite3.OperationalError):
                hub.close()
        self.assertIsNone(hub.lane("BookA"))
        with self.assertRaises(sqlite3.ProgrammingError):
            a.history._w.execute("SELECT 1")
        self.assertFalse(Path(hub.history_dir).exists())
        self.assertTrue(hub._closed)

    def test_old_owner_cannot_write_into_new_epoch(self):
        stale = History(self.path, min_free_mb=0)
        self.addCleanup(stale.close)
        _emit(Tracker(stale), "old")
        with closing(History(self.path, min_free_mb=0)) as current:
            self.assertNotEqual(current.epoch, stale.epoch)
            _emit(Tracker(current), "new")
            with self.assertRaises(sqlite3.OperationalError):
                stale.close()
            current.flush()
            self.assertEqual(_read(Tracker(current), 0), (["new"], False, 1))
        with closing(History(self.path, min_free_mb=0)) as reopened:
            self.assertEqual(reopened.epoch, current.epoch)
            self.assertEqual(_read(Tracker(reopened), 0), (["new"], False, 1))

    def test_old_owner_cannot_prune_new_epoch(self):
        stale = History(self.path, min_free_mb=0)
        with closing(History(self.path, min_free_mb=0)) as current:
            _emit(Tracker(current, clock=lambda: 1), "new")
            current.flush()
            try:
                with self.assertRaises(sqlite3.OperationalError):
                    stale.prune(now=10**9)
            finally:
                with self.assertRaises(sqlite3.OperationalError):
                    stale.close()
            self.assertEqual(_read(Tracker(current), 0), (["new"], False, 1))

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
        catalogue = [{"bookmaker": pair[0], "source": pair[1]}]
        batch = to_json(Batch(*pair, "e1", 1, SNAPSHOT, 10.0, Health(True, "connected", (), ttl=30)))
        hub = Hub([ep], {}, history_dir=self.directory, clock=lambda: 10.0, min_free_mb=0, http=object())
        lane = hub.lane("BookA")
        ready, resume = threading.Barrier(3), threading.Event()

        def room(timeout):
            ready.wait(5)
            return resume.wait(5)

        with closing(hub), patch.object(lane.history, "room", room), \
                patch.object(hub, "_get", side_effect=[(catalogue, 1), (batch, 1)]), ThreadPoolExecutor(2) as pool:
            self.assertEqual(hub._list(ep), [pair])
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
