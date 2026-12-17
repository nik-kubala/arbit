"""Offline broker lifetime regressions: no listener, browser, profile or file lock."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from io import BytesIO
from itertools import product
import json
from pathlib import Path
import signal
from subprocess import TimeoutExpired
from threading import Barrier, Event
import time
import unittest
from unittest.mock import Mock, call, patch, sentinel

from surebet.execution.adapters import driver


BROKER_PATH = Path(__file__).resolve().parents[2] / "deploy/phase-b/pilot-broker/phaseb-exec-broker"
loader = SourceFileLoader("_test_exit_broker", str(BROKER_PATH))
broker = module_from_spec(spec_from_loader(loader.name, loader))
loader.exec_module(broker)

A = "20261217-200000_aaaaaaaa"
B = "20261217-200001_bbbbbbbb"
BOOK = "FortunaSK"


def _pool(launch):
    pool = broker._WarmBrowserPoolManager(
        profiles_dir=Path("/synthetic-only"), proxy_config="", slot_launcher=launch, warm_stagger_sec=0,
    )
    pool.check_host_guard = Mock(return_value=(True, "", ""))
    return pool


def _handler(pool):
    handler = broker.ExecBrokerHandler(browser_manager=pool, lock_file="", env={})
    handler._audit_store = Mock()
    handler._audit_store.start_attempt.side_effect = lambda **kw: Mock(attempt_dir=kw["attempt_id"])
    return handler


@contextmanager
def _during(obj, method, operation, *, skip=0):
    """Stop the owner at the I/O boundary; never delay a competing call."""
    gate = Barrier(2, timeout=3)
    original = getattr(obj, method)

    def pause(*args, **kwargs):
        nonlocal skip
        if skip:
            skip -= 1
        else:
            gate.wait()
            gate.wait()
        return original(*args, **kwargs)

    with ThreadPoolExecutor(max_workers=1) as worker:
        with patch.object(obj, method, pause):
            future = worker.submit(operation)
            gate.wait()
        try:
            yield future
        finally:
            gate.wait()
        future.result()


class TestBrokerDrain(unittest.TestCase):
    """Use the real accept loop and executor without sockets or OS signals."""

    def setUp(self):
        self.launch = Mock()
        self.handler = _handler(_pool(self.launch))
        self.handle = self.handler.handle
        self.dispatch = self.enterContext(patch.object(self.handler, "handle", wraps=self.handle))
        self.callbacks = {}
        signals = self.enterContext(patch.object(broker, "signal", SIGTERM=signal.SIGTERM, SIGINT=signal.SIGINT))
        signals.signal.side_effect = self.callbacks.__setitem__
        self.enterContext(patch.object(broker, "_check_peer_cred", return_value=(True, "")))
        self.request = json.dumps({"op": "start_attempt", "attempt_id": A, "dry_run": True}).encode()
        self.recv = self.enterContext(patch.object(broker, "_recv_json_line", return_value=(self.request, None)))
        self.send = self.enterContext(patch.object(broker, "_sendall_bounded", return_value=True))
        self.gate = Barrier(2, timeout=3)
        self.closed = Event()
        self.timed_out = Event()
        self.listener = Mock()
        self.listener.close.side_effect = self.closed.set

    def _pause_until_close(self):
        self.gate.wait()
        if not self.closed.wait(3):
            self.timed_out.set()

    def _serve(self, *, count=1, stop_in_accept=False):
        clients = [BytesIO() for _ in range(count)]
        incoming = iter(clients)

        def accept():
            client = next(incoming, None)
            if client is not None and not stop_in_accept:
                return client, None
            if not stop_in_accept:
                self.gate.wait()
            self.callbacks[signal.SIGTERM](signal.SIGTERM, None)
            if client is not None:
                return client, None
            raise OSError("listener interrupted")

        self.listener.accept.side_effect = accept
        cleanup = self.handler.cleanup_all
        drained = []

        def record_cleanup(**kwargs):
            drained.append((self.closed.is_set(), all(c.closed for c in clients), self.send.call_count))
            cleanup(**kwargs)

        with patch.object(self.handler, "cleanup_all", side_effect=record_cleanup) as shutdown:
            self.assertEqual(broker.serve_forever(self.listener, self.handler, set()), 0)
        shutdown.assert_called_once_with(reason="broker_exit")
        self.launch.assert_not_called()
        self.assertFalse(self.timed_out.is_set())
        self.assertIsNone(self.handler._active_attempt_id)
        self.assertIsNone(self.handler._active_audit_session)
        self.assertEqual(drained, [(True, True, self.send.call_count)], "cleanup ran before drain")

    def _assert_rejected(self):
        self.dispatch.assert_not_called()
        self.handler._audit_store.start_attempt.assert_not_called()
        self.send.assert_not_called()

    def test_stop_during_accept_closes_returned_client_without_reading(self):
        with patch.object(broker.ThreadPoolExecutor, "submit") as submit:
            self._serve(stop_in_accept=True)
        submit.assert_not_called()
        self.recv.assert_not_called()
        self._assert_rejected()

    def _paused_read(self, conn):
        if not self.closed.is_set():
            self._pause_until_close()
        return self.request, None

    def test_stop_during_recv_cannot_start_after_cleanup(self):
        self.recv.side_effect = self._paused_read
        self._serve()
        self._assert_rejected()

    def test_queued_client_is_closed_before_recv(self):
        # Four blocked workers leave the fifth accepted connection in the queue.
        self.gate = Barrier(5, timeout=3)
        self.recv.side_effect = self._paused_read
        self._serve(count=5)
        self.assertEqual(self.recv.call_count, 4)
        self._assert_rejected()

    def test_stop_during_json_decode_prevents_dispatch(self):
        def loads(data):
            request = json.loads(data)
            self._pause_until_close()
            return request

        with patch.object(broker, "json", wraps=json) as codec:
            codec.loads.side_effect = loads
            self._serve()
        self._assert_rejected()

    def _admitted_reply(self, *, fail=False):
        session = Mock(attempt_dir=A)
        self.handler._audit_store.start_attempt.side_effect = lambda **kw: session

        def handle(req):
            reply = self.handle(req)
            self._pause_until_close()
            if fail:
                raise RuntimeError("handler failed")
            return reply

        self.dispatch.side_effect = handle
        self._serve()
        session.close.assert_called_once_with()
        self.send.assert_called_once()
        return json.loads(self.send.call_args.args[1])

    def test_admitted_attempt_finishes_reply_before_cleanup(self):
        reply = self._admitted_reply()
        self.assertTrue(reply["ok"])
        self.assertEqual(reply["attempt_id"], A)

    def test_admitted_exception_finishes_error_reply_before_cleanup(self):
        reply = self._admitted_reply(fail=True)
        self.assertEqual((reply["http_status"], reply["error"]), (503, "broker_error"))

    def test_cleanup_failure_after_interrupted_accept_propagates(self):
        def interrupt():
            self.callbacks[signal.SIGTERM](signal.SIGTERM, None)
            raise OSError("listener interrupted")

        self.listener.accept.side_effect = interrupt
        failure = RuntimeError("cleanup failed")
        with (
            patch.object(self.handler, "cleanup_all", side_effect=failure) as shutdown,
            self.assertRaises(RuntimeError) as raised,
        ):
            broker.serve_forever(self.listener, self.handler, set())
        self.assertIs(raised.exception, failure)
        self.assertTrue(self.closed.is_set())
        shutdown.assert_called_once_with(reason="broker_exit")
        self._assert_rejected()

    def test_failed_submit_closes_client_and_wins_over_cleanup_error(self):
        client = BytesIO()
        self.listener.accept.side_effect = [(client, None)]
        primary = RuntimeError("submit failed")
        with (
            patch.object(broker.ThreadPoolExecutor, "submit", side_effect=primary),
            patch.object(self.handler, "cleanup_all", side_effect=RuntimeError("private-detail")) as shutdown,
            self.assertRaises(RuntimeError) as raised,
        ):
            broker.serve_forever(self.listener, self.handler, set())
        self.assertIs(raised.exception, primary)
        self.assertTrue(primary.__notes__)
        self.assertNotIn("private-detail", "\n".join(primary.__notes__))
        self.assertTrue(client.closed)
        self.assertTrue(self.closed.is_set())
        shutdown.assert_called_once_with(reason="broker_exit")
        self._assert_rejected()


class _PublicationLock:
    """Expose the first actual unlock with a published owner, not a line number."""

    def __init__(self, handler):
        self.handler = handler
        self.lock = handler._state_lock
        self.published = Mock()

    def __enter__(self):
        return self.lock.__enter__()

    def __exit__(self, *exc):
        active = self.handler._active_attempt_id
        self.lock.__exit__(*exc)
        if active is not None:
            self.published()


class TestFinishOwnership(unittest.TestCase):
    def setUp(self):
        self.clock = self.enterContext(patch.object(broker, "time", wraps=time)).monotonic
        self.clock.return_value = 1000.0
        self.park = Mock(return_value="about:blank")
        self.adapter = Mock()
        self.adapter.check_session_health.return_value = object()
        self.pool = _pool(lambda *a, **kw: {"adapter": self.adapter, "driver": Mock(park_blank=self.park)})
        self.pool.warm_sync(True, blocking=True)
        self.handler = _handler(self.pool)
        self.store = self.handler._audit_store

    def start(self, aid=A):
        return self.handler.handle({"op": "start_attempt", "attempt_id": aid, "dry_run": True})

    def open_attempt(self, aid=A):
        self.assertTrue(self.start(aid)["ok"])
        return self.handler._active_audit_session

    def finish(self, aid=A, **options):
        return self.handler.handle({"op": "finish_attempt", "attempt_id": aid, "summary": {}, **options})

    def rejected(self, result, code, status=409):
        self.assertFalse(result["ok"])
        self.assertEqual((result["http_status"], result["error"]), (status, code))

    def assert_slots(self, state):
        browsers = self.pool.warm_status()["browsers"]
        self.assertEqual({bk: s["state"] for bk, s in browsers.items()}, {"FortunaSK": state, "NikeSK": state})

    def test_bad_or_missing_id_cannot_finish_owner(self):
        session = self.open_attempt()
        for fields in ({}, {"attempt_id": None}, {"attempt_id": "../other"}, {"attempt_id": 7}):
            with self.subTest(fields=fields):
                result = self.handler.handle({"op": "finish_attempt", "teardown_warm": True, **fields})
                self.rejected(result, "invalid_request", 400)
        session.close.assert_not_called()
        self.assertTrue(self.finish()["ok"])
        self.assert_slots("ready")

    def test_ownerless_halt_cannot_close_slots(self):
        self.rejected(self.finish(teardown_warm=True), "no_active_attempt")
        self.assert_slots("ready")

    def test_foreign_halt_cannot_close_slots_or_consume_attempt(self):
        session = self.open_attempt()
        self.rejected(self.finish(B, summary={"halt_triggered": True}), "attempt_id_mismatch")
        self.assertIs(self.handler._active_audit_session, session)
        session.write_summary.assert_not_called()
        session.close.assert_not_called()
        self.store.enforce_retention.assert_not_called()
        self.assertTrue(self.finish(summary={"result": "done"})["ok"])
        self.rejected(self.finish(teardown_warm=True), "no_active_attempt")
        session.write_summary.assert_called_once_with({"result": "done"})
        self.store.enforce_retention.assert_called_once_with(protect_attempt_ids={A})
        self.assert_slots("ready")

    def test_only_accepted_starts_consume_an_id(self):
        self.pool.check_host_guard.return_value = (False, "cpu_psi_guard", "hold")
        self.rejected(self.start(), "cpu_psi_guard", 503)
        self.pool.check_host_guard.return_value = (True, "", "")
        with patch.object(self.store, "start_attempt", side_effect=OSError):
            self.rejected(self.start(), "audit_init_failed", 503)
        session = self.open_attempt()
        self.rejected(self.start(), "single_flight_busy")
        self.rejected(self.start(B), "single_flight_busy")
        self.assertIs(self.handler._active_audit_session, session)
        self.assertTrue(self.finish()["ok"])
        self.rejected(self.start(), "attempt_id_reused")
        self.open_attempt(B)
        self.rejected(self.finish(A, teardown_warm=True), "attempt_id_mismatch")
        self.assertTrue(self.finish(B)["ok"])
        self.rejected(self.start(A), "attempt_id_reused")
        self.assertEqual(self.store.start_attempt.call_count, 2)
        self.assert_slots("ready")

    def test_start_rechecks_owner_after_pausing_background_warmup(self):
        with _during(self.pool, "pause_background_warmup", self.start) as delayed:
            session = self.open_attempt()
        self.rejected(delayed.result(), "single_flight_busy")
        self.assertIs(self.handler._active_audit_session, session)
        self.store.start_attempt.assert_called_once()

    def test_start_rechecks_reuse_even_if_winner_already_finished(self):
        with _during(self.pool, "pause_background_warmup", self.start) as delayed:
            self.open_attempt()
            self.assertTrue(self.finish()["ok"])
        self.rejected(delayed.result(), "attempt_id_reused")
        self.store.start_attempt.assert_called_once()

    def stop_warm(self):
        return self.handler.handle({"op": "warm_sync", "desired_warm": False})

    def test_warm_off_before_id_is_busy_and_not_deferred(self):
        with _during(self.store, "start_attempt", self.start) as first:
            self.rejected(self.stop_warm(), "single_flight_busy")
        self.assertTrue(first.result()["ok"])
        self.assertTrue(self.finish()["ok"])
        self.assert_slots("ready")

    def test_cleanup_before_publication_closes_without_consuming_id(self):
        with _during(self.store, "start_attempt", self.start) as first:
            self.handler.cleanup_all()
        self.rejected(first.result(), "single_flight_busy")
        self.assert_slots("off")
        self.open_attempt()
        self.assertTrue(self.finish()["ok"])

    def test_publication_is_atomic_and_start_cannot_report_a_retired_owner(self):
        for cleanup in (False, True):
            with self.subTest(cleanup=cleanup):
                self.pool.warm_sync(True, blocking=True)
                self.handler = _handler(self.pool)
                lock = _PublicationLock(self.handler)
                with patch.object(self.handler, "_state_lock", lock), _during(lock, "published", self.start) as first:
                    starting = self.handler._starting_attempt
                    if cleanup:
                        self.handler.cleanup_all()
                    else:
                        self.assertTrue(self.stop_warm()["deferred_for_active_attempt"])
                if cleanup:
                    self.rejected(first.result(), "single_flight_busy")
                else:
                    self.assertTrue(first.result()["ok"])
                    self.assertEqual(self.handler._active_attempt_id, A)
                    self.assertTrue(self.finish()["ok"])
                self.assertFalse(starting)
                self.assert_slots("off")
                self.rejected(self.start(), "attempt_id_reused")

    def test_cleanup_after_park_commit_keeps_ownership_through_shutdown(self):
        self.open_attempt()
        close = self.pool.warm_sync

        def check_owner(desired, **kw):
            self.rejected(self.start(B), "single_flight_busy")
            return close(desired, **kw)

        with patch.object(self.pool, "warm_sync", side_effect=check_owner) as shutdown:
            with _during(self.handler, "_release_lock", self.finish) as first:
                self.assertIsNone(self.handler._active_attempt_id)
                self.handler.cleanup_all()
                self.rejected(self.start(B), "single_flight_busy")
            shutdown.assert_called_once()
        self.assertTrue(first.result()["ok"])
        self.assert_slots("off")
        self.open_attempt(B)
        self.assertTrue(self.finish(B)["ok"])

    def test_standalone_check_never_leaves_a_stop_for_the_next_attempt(self):
        def check():
            return self.handler.handle({"op": "check_session_health", "bookmaker": BOOK, "url": "about:blank"})

        with _during(self.adapter, "check_session_health", check) as probe:
            stop = self.stop_warm()
            self.assertTrue(stop["ok"])
            self.assertTrue(stop["deferred_for_active_attempt"])
            self.rejected(self.start(B), "single_flight_busy")
        self.assertTrue(probe.result()["ok"], probe.result())
        self.assert_slots("off")
        self.pool.warm_sync(True, blocking=True)
        self.open_attempt(B)
        self.assertTrue(self.finish(B)["ok"])
        self.assert_slots("ready")

    def test_stop_deferred_during_failed_park_cannot_recover_the_pool(self):
        def fail_park(*args, **kwargs):
            self.handler.cleanup_all(reason="shutdown")
            raise OSError("park failed")

        with patch.object(self.pool, "park_slot", side_effect=fail_park), self.assertRaisesRegex(OSError, "park failed"):
            self.handler.handle({"op": "check_session_health", "bookmaker": BOOK, "url": "about:blank"})
        self.assert_slots("off")
        self.assertEqual(self.pool.warm_status()["state"], "degraded")
        self.rejected(self.start(B), "browser_close_unconfirmed", 503)
        self.handler.cleanup_all(reason="attempt_finished")
        self.assertEqual(self.pool.warm_status()["state"], "off")
        self.open_attempt(B)

    def test_automatic_cleanup_does_not_clear_a_concurrent_close_failure(self):
        for op in ("idle", "start_cancelled", "finish"):
            with self.subTest(op=op):
                self.handler = _handler(self.pool)
                if op == "start_cancelled":
                    with _during(self.handler._audit_store, "start_attempt", self.start) as first:
                        self.handler._set_close_failed(True)
                    self.rejected(first.result(), "single_flight_busy")
                else:
                    self.open_attempt()
                    self.handler._set_close_failed(True)
                    if op == "idle":
                        self.clock.return_value += broker.DEFAULT_ATTEMPT_IDLE_SEC + 1
                        self.handler.check_idle_expiry()
                    else:
                        self.rejected(self.finish(teardown_warm=True, teardown_reason="shutdown"),
                                      "browser_close_unconfirmed", 503)
                self.rejected(self.stop_warm(), "browser_close_unconfirmed", 503)
                self.rejected(self.start(B), "browser_close_unconfirmed", 503)
                self.assertTrue(self.handler.handle({"op": "warm_teardown", "reason": "idle_timeout"})["ok"])
                self.assertEqual(self.pool.warm_status()["state"], "off")

    def test_warmup_during_explicit_teardown_remains_deferred(self):
        def teardown():
            return self.handler.handle({"op": "warm_teardown"})

        with _during(self.pool, "warm_teardown", teardown) as first:
            result = self.handler.handle({"op": "warm_sync", "desired_warm": True, "blocking": True})
            self.assertTrue(result["ok"])
            self.assertTrue(result["deferred_for_active_attempt"])
        self.assertTrue(first.result()["ok"])
        self.assert_slots("off")

    def test_halt_closes_both_slots_despite_audit_failure(self):
        for fault in ("write_summary", "close", "enforce_retention"):
            for halt in ({"summary": {"halt_triggered": True}}, {"teardown_warm": True}):
                with self.subTest(fault=fault, halt=halt):
                    self.pool.warm_sync(True, blocking=True)
                    self.park.reset_mock()
                    self.handler = _handler(self.pool)
                    session = self.open_attempt()
                    target = self.handler._audit_store if fault == "enforce_retention" else session
                    getattr(target, fault).side_effect = OSError(fault)
                    with self.assertRaisesRegex(OSError, fault):
                        self.finish(**halt)
                    self.park.assert_not_called()
                    self.assert_slots("off")
                    self.assertFalse(self.pool.desired_warm)
                    self.open_attempt(B)

    def test_finish_excludes_idle_second_finish_and_start_before_audit_io(self):
        session = self.open_attempt()
        with _during(session, "write_summary", self.finish) as first:
            self.clock.return_value += broker.DEFAULT_ATTEMPT_IDLE_SEC + 1
            self.handler.check_idle_expiry()
            self.rejected(self.finish(), "single_flight_busy")
            self.rejected(self.start(B), "single_flight_busy")
            session.close.assert_not_called()
        self.assertTrue(first.result()["ok"])
        session.write_summary.assert_called_once_with({})
        self.store.enforce_retention.assert_called_once()
        self.assert_slots("ready")
        self.open_attempt(B)

    def test_idle_claim_is_exclusive_only_past_deadline(self):
        session = self.open_attempt()
        self.clock.return_value += broker.DEFAULT_ATTEMPT_IDLE_SEC
        self.handler.check_idle_expiry()
        session.close.assert_not_called()
        self.clock.return_value += 0.001
        self.rejected(self.start(B), "single_flight_busy")
        session.close.assert_not_called()
        with _during(session, "close", self.handler.check_idle_expiry):
            self.rejected(self.finish(), "single_flight_busy")
            self.rejected(self.start(B), "single_flight_busy")
            self.handler.check_idle_expiry()
        session.close.assert_called_once()
        session.write_summary.assert_not_called()
        self.assert_slots("off")
        self.rejected(self.start(), "attempt_id_reused")
        second = self.open_attempt(B)
        self.handler.check_idle_expiry()
        second.close.assert_not_called()
        self.rejected(self.finish(), "attempt_id_mismatch")
        self.clock.return_value += broker.DEFAULT_ATTEMPT_IDLE_SEC + 1
        self.handler.check_idle_expiry()
        second.close.assert_called_once()
        session.close.assert_called_once()

    def test_stale_cleanup_cannot_consume_next_claim(self):
        self.open_attempt()
        cleanup = self.handler._finish_attempt_cleanup
        with patch.object(self.handler, "_finish_attempt_cleanup", wraps=cleanup) as first_cleanup:
            self.assertTrue(self.finish()["ok"])
        second = self.open_attempt(B)
        with _during(second, "write_summary", lambda: self.finish(B)) as finishing:
            # Replay the first owner's actual cleanup arguments, not just its ID.
            cleanup(**first_cleanup.call_args.kwargs)
            second.close.assert_not_called()
            self.rejected(self.start("20261217-200002_cccccccc"), "single_flight_busy")
        self.assertTrue(finishing.result()["ok"])
        second.write_summary.assert_called_once_with({})
        self.assert_slots("ready")

    def test_late_halt_during_audit_must_win_without_a_second_writer(self):
        session = self.open_attempt()
        with _during(session, "write_summary", self.finish):
            self.rejected(self.finish(teardown_warm=True), "single_flight_busy")
        session.write_summary.assert_called_once_with({})
        self.assert_slots("off")

    def test_next_owner_must_wait_until_teardown_finishes(self):
        self.open_attempt()
        with _during(self.pool, "warm_sync", lambda: self.finish(teardown_warm=True)) as first:
            self.rejected(self.start(B), "single_flight_busy")
            self.store.start_attempt.assert_called_once()
        self.assertTrue(first.result()["ok"])
        self.assert_slots("off")
        self.open_attempt(B)

    def test_late_halt_during_last_park_closes_only_for_same_owner(self):
        for aid, code, state in ((B, "attempt_id_mismatch", "ready"), (A, "single_flight_busy", "off")):
            with self.subTest(aid=aid):
                self.handler = _handler(self.pool)
                session = self.open_attempt()
                with _during(self.pool, "park_slot", self.finish, skip=1) as first:
                    self.rejected(self.finish(aid, summary={"halt_triggered": True}), code)
                    self.rejected(self.start(B), "single_flight_busy")
                self.assertTrue(first.result()["ok"])
                session.write_summary.assert_called_once_with({})
                self.assert_slots(state)


class _Process:
    def __init__(self, timeouts):
        self.timeouts = timeouts
        self.exited = False
        self.poll_error = False
        self.trace = []

    def poll(self):
        if self.poll_error and not self.exited:
            raise OSError("unknown process state")
        return 0 if self.exited else None

    def send_signal(self, sig):
        self.trace.append(sig)

    def terminate(self):
        self.trace.append("TERM")

    def kill(self):
        self.trace.append("KILL")

    def wait(self, timeout):
        self.trace.append(timeout)
        if self.timeouts:
            self.timeouts -= 1
            raise TimeoutExpired("synthetic", timeout)
        self.exited = True
        return 0


class TestBrowserExit(unittest.TestCase):
    escalation = [signal.SIGINT, 6, "TERM", 2, "KILL", 1]
    path = Path("/synthetic-only") / BOOK

    def setUp(self):
        self.cleared = []
        self.enterContext(patch.object(driver, "clear_saved_session_tabs", self.record_clear))

    def record_clear(self, path):
        self.cleared.append((path, self.procs[path.name].exited))

    def acquire(self, timeouts=3, *, both=False):
        books = (BOOK, "NikeSK") if both else (BOOK,)
        self.procs = {bk: _Process(timeouts) for bk in books}
        self.launch = Mock(side_effect=lambda bk, **kw: {
            "adapter": object(), "proc": self.procs[bk], "profile_path": self.path.parent / bk, "rss_fn": lambda: 1,
        })
        self.pool = _pool(self.launch)
        for bk in books:
            self.pool.acquire_slot_adapter(bk)
        self.slot = self.pool._slots[BOOK]
        self.proc = self.procs[BOOK]

    def assert_unconfirmed(self, result):
        self.assertFalse(result["ok"])
        self.assertEqual((result["http_status"], result["error"]), (503, "browser_close_unconfirmed"))
        self.assertFalse(result.get("torn_down"))

    def assert_quarantined(self):
        snapshot = self.pool.warm_status()
        self.assertEqual(snapshot["state"], "degraded")
        for bk, proc in self.procs.items():
            status = snapshot["browsers"][bk]
            self.assertEqual((status["state"], status["last_error"]), ("error", "browser_close_unconfirmed"))
            self.assertIs(self.pool._slots[bk].proc, proc)
            self.assertEqual(self.pool._slots[bk].profile_path, self.path.parent / bk)
            self.assertFalse(proc.exited)
            self.assertEqual(proc.trace, [] if proc.poll_error else self.escalation)
        self.assertEqual(self.cleared, [])
        self.assertEqual(self.launch.call_count, len(self.procs))

    def assert_closed_once(self):
        self.assertEqual(self.cleared, [(self.path, True)])
        self.assertEqual(self.slot.state, "off")
        self.assertIsNone(self.slot.proc)
        self.assertIsNone(self.slot.profile_path)

    def test_exit_on_int_term_or_kill_clears_once_and_only_after_exit(self):
        for timeouts in range(3):
            with self.subTest(timeouts=timeouts):
                self.cleared.clear()
                self.acquire(timeouts)
                self.pool.close_slot(BOOK)
                self.assert_closed_once()
                self.pool.close_slot(BOOK)
                self.assert_closed_once()
                self.assertEqual(self.proc.trace, self.escalation[:2 * (timeouts + 1)])

    def test_timeout_keeps_handle_until_late_exit_without_repeated_signals(self):
        self.acquire()
        self.pool.close_slot(BOOK)
        self.assert_quarantined()
        self.pool.close_slot(BOOK)
        with self.assertRaisesRegex(RuntimeError, "browser_close_unconfirmed"):
            self.pool.acquire_slot_adapter(BOOK)
        self.assert_quarantined()
        self.proc.exited = True
        self.pool.close_slot(BOOK)
        self.pool.close_slot(BOOK)
        self.assert_closed_once()
        self.assertEqual(self.proc.trace, self.escalation)
        self.procs[BOOK] = _Process(0)
        self.pool.acquire_slot_adapter(BOOK)
        self.assertIs(self.slot.proc, self.procs[BOOK])
        self.assertEqual(self.launch.call_count, 2)

    def test_poll_error_is_not_proof_of_exit(self):
        self.acquire()
        self.proc.poll_error = True
        self.pool.close_slot(BOOK)
        self.assert_quarantined()
        self.proc.exited = True
        self.pool.close_slot(BOOK)
        self.assert_closed_once()

    def test_warm_sync_cannot_restart_quarantined_slots(self):
        self.acquire(both=True)
        self.pool.close_browser()
        handler = _handler(self.pool)
        for _ in range(2):
            self.pool.warm_sync(True, blocking=True)
            self.assert_unconfirmed(handler.handle({"op": "warm_sync", "desired_warm": True, "blocking": True}))
            self.assert_quarantined()

    def test_quarantine_blocks_attempt_before_audit_without_consuming_id(self):
        self.acquire()
        self.pool.close_slot(BOOK)
        handler = _handler(self.pool)
        req = {"op": "start_attempt", "attempt_id": A}
        self.assert_unconfirmed(handler.handle(req))
        handler._audit_store.start_attempt.assert_not_called()
        self.assert_quarantined()
        self.proc.exited = True
        self.assertTrue(handler.handle({"op": "warm_teardown", "bookmaker": BOOK})["ok"])
        self.assertTrue(handler.handle(req)["ok"])

    def test_warm_teardown_reports_failure_until_confirmed(self):
        self.acquire()
        handler = _handler(self.pool)
        req = {"op": "warm_teardown", "bookmaker": BOOK}
        for _ in range(2):
            self.assert_unconfirmed(handler.handle(req))
            self.assert_quarantined()
        self.proc.exited = True
        self.assertTrue(handler.handle(req)["ok"])
        self.assert_closed_once()

    @contextmanager
    def held_locks(self, handler):
        with patch.object(broker, "fcntl") as flock, patch.object(broker, "os") as os_api:
            handler._lock_fd, handler._warm_lock_fd = sentinel.attempt, sentinel.warm

            def assert_held():
                self.assertIs(handler._lock_fd, sentinel.attempt)
                self.assertIs(handler._warm_lock_fd, sentinel.warm)
                flock.flock.assert_not_called()
                os_api.close.assert_not_called()

            yield assert_held
            self.assertIsNone(handler._lock_fd)
            self.assertIsNone(handler._warm_lock_fd)
            self.assertCountEqual(os_api.close.call_args_list, [call(sentinel.attempt), call(sentinel.warm)])
            self.assertCountEqual(flock.flock.call_args_list, [
                call(sentinel.attempt, flock.LOCK_UN), call(sentinel.warm, flock.LOCK_UN),
            ])

    def assert_blocked(self, handler):
        before = {bk: list(proc.trace) for bk, proc in self.procs.items()}
        pool = handler.handle({"op": "warm_status"})["warm_pool"]
        self.assertEqual(pool["state"], "degraded")
        for bk in self.procs:
            slot = pool["browsers"][bk]
            self.assertEqual((slot["state"], slot["last_error"]), ("error", "browser_close_unconfirmed"))
            with self.assertRaisesRegex(RuntimeError, "browser_close_unconfirmed"):
                self.pool.acquire_slot_adapter(bk)
        for desired in (True, False):
            self.assert_unconfirmed(handler.handle({"op": "warm_sync", "desired_warm": desired, "blocking": True}))
        self.assert_unconfirmed(handler.handle({"op": "start_attempt", "attempt_id": B}))
        self.assertEqual(self.launch.call_count, len(self.procs))
        self.assertEqual({bk: proc.trace for bk, proc in self.procs.items()}, before)

    def test_legacy_close_failure_also_blocks_start_until_explicit_teardown(self):
        legacy = Mock(spec=["close_browser", "check_host_guard", "active_bookmaker"])
        legacy.check_host_guard.return_value = (True, "", "")
        handler = _handler(legacy)
        with self.held_locks(handler) as held:
            legacy.close_browser.side_effect = OSError("legacy close")
            self.assert_unconfirmed(handler.handle({"op": "warm_teardown"}))
            self.assert_unconfirmed(handler.handle({"op": "start_attempt", "attempt_id": B}))
            for desired in (False, True):
                self.assert_unconfirmed(handler.handle({"op": "warm_sync", "desired_warm": desired}))
            legacy.close_browser.assert_called_once()
            held()
            legacy.close_browser.side_effect = None
            self.assert_unconfirmed(handler.handle({"op": "warm_teardown", "bookmaker": BOOK}))
            held()
            self.assertTrue(handler.handle({"op": "warm_teardown"})["ok"])
            self.assertEqual(legacy.close_browser.call_count, 3)
        self.assertTrue(handler.handle({"op": "start_attempt", "attempt_id": B})["ok"])

    def test_failed_stop_does_not_replace_the_original_audit_exception(self):
        for fault in ("write_summary", "enforce_retention"):
            with self.subTest(fault=fault):
                self.cleared.clear()
                self.acquire(both=True)
                handler = _handler(self.pool)
                self.assertTrue(handler.handle({"op": "start_attempt", "attempt_id": A})["ok"])
                target = handler._audit_store if fault == "enforce_retention" else handler._active_audit_session
                primary = OSError(fault)
                getattr(target, fault).side_effect = primary
                with self.held_locks(handler) as held:
                    with patch.object(self.pool, "warm_sync", side_effect=OSError("stop")) as stop:
                        with self.assertRaises(OSError) as caught:
                            handler.handle({"op": "finish_attempt", "attempt_id": A, "summary": {"halt_triggered": True}})
                    self.assertIs(caught.exception, primary)
                    stop.assert_called_once()
                    self.assert_blocked(handler)
                    held()
                    # A timed-out global recovery must not downgrade the fault to one slot.
                    self.proc.exited = True
                    if fault == "write_summary":
                        handler.cleanup_all()
                    else:
                        self.assert_unconfirmed(handler.handle({"op": "warm_teardown"}))
                    held()
                    self.assert_closed_once()
                    nike = self.procs["NikeSK"]
                    self.assertEqual(nike.trace, self.escalation)
                    nike.exited = True
                    self.assert_unconfirmed(handler.handle({"op": "warm_teardown", "bookmaker": "NikeSK"}))
                    held()
                    self.assert_unconfirmed(handler.handle({"op": "start_attempt", "attempt_id": B}))
                    self.assertTrue(handler.handle({"op": "warm_teardown"})["ok"])
                    self.assertEqual(nike.trace, self.escalation)
                    self.assertEqual(self.pool.warm_status()["state"], "off")

    def test_close_exception_requires_full_explicit_teardown(self):
        for op, fault in product(("finish", "idle", "cleanup", "warm_teardown", "warm_sync"), ("warm_sync", "close_browser")):
            with self.subTest(op=op, fault=fault):
                self.cleared.clear()
                self.acquire(both=True)
                handler = _handler(self.pool)
                if op in ("finish", "idle", "cleanup"):
                    self.assertTrue(handler.handle({"op": "start_attempt", "attempt_id": A})["ok"])
                with self.held_locks(handler) as held:
                    with (
                        patch.object(self.pool, fault, side_effect=OSError(fault)) as failed,
                        patch.object(self.pool, "park_slot") as park,
                    ):
                        if op == "finish":
                            self.assert_unconfirmed(handler.handle({
                                "op": "finish_attempt", "attempt_id": A, "summary": {"halt_triggered": True},
                            }))
                        elif op == "idle":
                            with patch.object(broker, "time", wraps=time) as clock:
                                clock.monotonic.return_value = time.monotonic() + broker.DEFAULT_ATTEMPT_IDLE_SEC + 1
                                handler.check_idle_expiry()
                                handler.check_idle_expiry()
                        elif op == "cleanup":
                            handler.cleanup_all()
                        else:
                            self.assert_unconfirmed(handler.handle({"op": op, "desired_warm": False, "blocking": True}))
                        failed.assert_called_once()
                        park.assert_not_called()
                    self.assert_blocked(handler)
                    held()
                    self.assertFalse(self.cleared)
                    self.proc.exited = True
                    self.assert_unconfirmed(handler.handle({"op": "warm_teardown", "bookmaker": BOOK}))
                    held()
                    self.assert_unconfirmed(handler.handle({"op": "start_attempt", "attempt_id": B}))
                    self.procs["NikeSK"].exited = True
                    if op == "cleanup":
                        handler.cleanup_all()
                    else:
                        self.assertTrue(handler.handle({"op": "warm_teardown"})["ok"])
                    self.assertCountEqual(self.cleared, [(self.path, True), (self.path.parent / "NikeSK", True)])
                    self.assertEqual(self.pool.warm_status()["state"], "off")
                self.assertTrue(handler.handle({"op": "start_attempt", "attempt_id": B})["ok"])

    def test_direct_stop_cannot_acknowledge_unconfirmed_exit(self):
        for op in ("warm_sync", "warm_teardown"):
            with self.subTest(op=op):
                self.cleared.clear()
                self.acquire(both=True)
                handler = _handler(self.pool)
                with self.held_locks(handler) as held:
                    self.assert_unconfirmed(handler.handle({"op": op, "desired_warm": False, "blocking": True}))
                    self.assert_blocked(handler)
                    self.assert_quarantined()
                    held()
                    self.proc.exited = True
                    self.assert_unconfirmed(handler.handle({"op": "warm_teardown", "bookmaker": BOOK}))
                    self.assert_closed_once()
                    held()
                    self.procs["NikeSK"].exited = True
                    self.assertTrue(handler.handle({"op": "warm_teardown"})["ok"])
                    for proc in self.procs.values():
                        self.assertEqual(proc.trace, self.escalation)

    def test_unconfirmed_exit_retains_held_locks(self):
        # Opaque sentinels only: even a broken release cannot touch an OS descriptor.
        for field, poll_error in product(("_lock_fd", "_warm_lock_fd"), (False, True)):
            with (
                self.subTest(field=field, poll_error=poll_error),
                patch.object(broker, "fcntl") as flock,
                patch.object(broker, "os") as os_api,
            ):
                self.cleared.clear()
                self.acquire(both=True)
                handler = _handler(self.pool)
                if field == "_lock_fd":
                    self.assertTrue(handler.handle({"op": "start_attempt", "attempt_id": A})["ok"])
                setattr(handler, field, sentinel.held)
                for proc in self.procs.values():
                    proc.poll_error = poll_error
                if field == "_lock_fd":
                    finish = handler.handle({"op": "finish_attempt", "attempt_id": A, "teardown_warm": True})
                    self.assert_unconfirmed(finish)
                else:
                    handler.cleanup_all()
                self.assertIs(getattr(handler, field), sentinel.held)
                os_api.close.assert_not_called()
                flock.flock.assert_not_called()
                self.assert_quarantined()
                self.proc.exited = True
                self.assert_unconfirmed(handler.handle({"op": "warm_teardown", "bookmaker": BOOK}))
                self.assert_closed_once()
                self.assertIs(getattr(handler, field), sentinel.held)
                os_api.close.assert_not_called()
                flock.flock.assert_not_called()
                self.procs["NikeSK"].exited = True
                self.assertTrue(handler.handle({"op": "warm_teardown", "bookmaker": "NikeSK"})["ok"])
                self.assertEqual(self.cleared, [(self.path, True), (self.path.parent / "NikeSK", True)])
                for proc in self.procs.values():
                    self.assertEqual(proc.trace, [] if poll_error else self.escalation)
                self.assertIsNone(getattr(handler, field))
                os_api.close.assert_called_once_with(sentinel.held)
                flock.flock.assert_called_once_with(sentinel.held, flock.LOCK_UN)
