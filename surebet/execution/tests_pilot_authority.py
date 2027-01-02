"""Offline Unix socket and real SQLite WAL tests for the pilot reservation reader."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import socket
from types import SimpleNamespace
from unittest.mock import patch

from .tests_pilot_limits_v2 import Lab, PilotGrant, PilotConflictError, broker


class Authority(Lab):
    def setUp(self):
        super().setUp()
        self.arm()
        self.granted = self.grant()
        self.reserve(self.granted)
        self.listener = self.enterContext(socket.socket(socket.AF_UNIX))
        self.endpoint = str(self.root / "read.sock")
        self.listener.bind(self.endpoint)
        self.listener.listen(2)
        self.listener.settimeout(2)
        self.uri = "unix:" + self.endpoint

    def test_broker_recognizes_only_the_configured_authority_uri(self):
        key = broker.financial_preflight.PILOT_DB_ENV
        endpoint = "unix:/run/surebet-phase-b-pilot-authorization.sock"
        self.assertEqual(broker._pilot_store_path({key: endpoint}), endpoint)
        for bad in ("unix:", "unix:relative", "unix:/untrusted", "unix://hostname/socket", "",
                    "unix:/run/surebet-phase-b/pilot-authorization.sock"):
            self.assertIsNone(broker._pilot_store_path({key: bad}))
        with patch.dict(os.environ, {key: str(self.path)}):
            self.assertIsNone(broker._pilot_store_path())

    def test_production_history_uses_the_authority_store_and_refuses_a_split(self):
        from . import pilot_authority as auth
        from ..inspector import __main__ as inspector

        args = SimpleNamespace(history_dir=str(self.root / "history"), pilot_state_db=None)
        store = self.root / "pilot" / "pilot_state.sqlite3"
        shadow = self.root / "history" / "pilot" / "pilot_state.sqlite3"
        with patch.object(auth, "STORE", store), patch.dict(os.environ, {}, clear=True):
            self.assertEqual(inspector._pilot_state_path(args), store)
            os.environ["SUREBET_PILOT_STATE_DB"] = str(store)
            self.assertEqual(inspector._pilot_state_path(args), store)
            args.pilot_state_db = str(shadow)
            with self.assertRaises(ValueError):
                inspector._pilot_state_path(args)
            args.pilot_state_db = None
            os.environ["SUREBET_PILOT_STATE_DB"] = str(shadow)
            with self.assertRaises(ValueError):
                inspector._pilot_state_path(args)
            del os.environ["SUREBET_PILOT_STATE_DB"]
            shadow.parent.mkdir(parents=True)
            shadow.touch()
            with self.assertRaises(ValueError):
                inspector._pilot_state_path(args)
            import logging
            from unittest.mock import Mock
            args.bettracker_auth_file = str(self.root / "auth")
            routes = Mock()
            logger = logging.getLogger("test.pilot.authority")
            with self.assertLogs(logger, level="ERROR") as warnings:
                ctx = inspector._setup_pilot(args, routes, "http://localhost", "127.0.0.1", logger, True)
            self.assertIsNone(ctx)
            self.assertFalse(routes.mock_calls)
            self.assertFalse(store.exists())
            self.assertTrue(shadow.exists())
            self.assertNotIn(str(self.root), "".join(warnings.output))
            args.history_dir = str(self.root / "other")
            self.assertEqual(inspector._pilot_state_path(args), self.root / "other/pilot/pilot_state.sqlite3")

    def rpc(self, fn, *, allowed=None, local_time=None):
        from . import pilot_authority as auth
        uid = os.geteuid()

        def serve():
            conn, _ = self.listener.accept()
            with conn:
                auth.serve_one(conn, self.path, uid if allowed is None else allowed,
                               clock=lambda: self.now if local_time is None else local_time)

        with ThreadPoolExecutor(max_workers=1) as pool, patch.object(auth, "LISTENER_UID", uid):
            if not hasattr(socket, "SO_PEERCRED"):
                self.enterContext(patch.object(auth, "_peer_uid", return_value=uid))
            task = pool.submit(serve)
            try:
                return fn()
            finally:
                task.result(timeout=3)

    def test_committed_wal_only_and_fresh_halt(self):
        self.assertEqual(self.store.journal_mode, "wal")
        def load():
            return PilotGrant.load(self.uri, "attempt1", self.now)

        def claim(leg):
            return self.granted.claim_current(self.uri, leg, "pilot-attempt1:" + leg, self.now)

        self.assertEqual(self.rpc(load), self.granted)
        self.assertFalse(self.rpc(lambda: claim("LEG1")))
        self.claim(self.granted, "LEG1")
        self.assertTrue(self.rpc(lambda: claim("LEG1")))
        self.assertFalse(self.rpc(lambda: claim("LEG2")))
        self.accept(self.granted, 1)
        self.claim(self.granted, "LEG2")
        self.assertTrue(self.rpc(lambda: claim("LEG2")))
        self.assertFalse(self.rpc(lambda: claim("LEG1")))
        self.store.latch_halt(code="operator_emergency_stop", reason="stop")
        self.assertFalse(self.rpc(lambda: claim("LEG2")))
        with self.assertRaises(PilotConflictError):
            self.rpc(load)

    def test_health_returns_only_availability_and_observes_halt_without_a_grant(self):
        from . import pilot_authority as auth
        self.assertTrue(callable(getattr(auth, "available", None)))
        self.assertTrue(self.rpc(lambda: auth.available(self.uri)))
        self.store.latch_halt(code="operator_emergency_stop", reason="stop")
        self.assertFalse(self.rpc(lambda: auth.available(self.uri)))
        self.assertFalse(auth.available("unix:" + str(self.root / "absent.sock")))

    def test_reader_refuses_foreign_peer_wrong_attempt_and_expiry_on_either_clock(self):
        def load():
            return PilotGrant.load(self.uri, "attempt1", self.now)

        with self.assertRaises((OSError, PilotConflictError)):
            self.rpc(load, allowed=os.geteuid() + 1)
        with self.assertRaises(PilotConflictError):
            self.rpc(load, local_time=self.granted.expires_at)
        with self.assertRaises(PilotConflictError):
            self.rpc(lambda: PilotGrant.load(self.uri, "attempt1", self.granted.expires_at))
        with self.assertRaises(PilotConflictError):
            self.rpc(lambda: PilotGrant.load(self.uri, "other", self.now))

    def test_reader_refuses_ambiguous_or_unbounded_requests(self):
        def exchange():
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(1)
                client.connect(self.endpoint)
                client.sendall(raw)
                client.shutdown(socket.SHUT_WR)
                return client.recv(65536)

        valid = dict(attempt_id="attempt1", phase=None)
        for raw in (b'{"attempt_id":"other","attempt_id":"attempt1","phase":null}', b" " * 2048,
                    *(json.dumps(valid | change, sort_keys=True, separators=(",", ":")).encode()
                      for change in ({"now": self.now}, {"path": "other"}, {"phase": "LEG3"},
                                     {"sql": "SELECT 1"}, {"attempt_id": ["attempt1"]}))):
            with self.subTest(length=len(raw)):
                self.assertIn(self.rpc(exchange), (b"", b"null"))
