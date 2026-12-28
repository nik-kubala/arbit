"""Offline manual import regressions. Only synthetic session evidence and RAM databases.

The route handlers, session store, keeper, ledger transaction and journal are real.
Authorization and transport are simulated. Never render a session or journal row
in a failure message, including in subTest parameters.
"""
import json
import sqlite3
import threading
import unittest
from contextlib import ExitStack, closing
from string import digits
from types import SimpleNamespace
from unittest.mock import patch

from ..bookmaker_registry import PROBE_URLS
from ..inspector import pilot_routes
from ..inspector.redesign import bettracker_schema
from ..inspector.redesign.bettracker_journal import verify
from ..inspector.redesign.bettracker_store import Ledger
from ..inspector.server import RouteRegistry
from .adapters.fortuna import FORTUNA_ACTIVE_SELECTORS, FortunaSKAdapter
from .adapters.tests_adapters import FakeDriver, FakeElement
from .pilot_ledger import PilotLedgerBridge
from .pilot_session_keeper import PilotSessionKeeper
from .pilot_store import PilotStore
from .readers.models import parse_eur_cents


_BOOK = "FortunaSK"
_BARE = f"{digits[1:3]},{digits[3:5]}"
_EXPLICIT = f"{_BARE} EUR"
_EXPECTED = int(digits[1:5])


class _MemoryLedger(Ledger):
    """Use Ledger.locked and the v2 constraints without opening a writer path."""

    def __init__(self, now):
        self.now = now
        self._lock = threading.RLock()
        self._locks = ExitStack()
        self._db = sqlite3.connect(":memory:", isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys=ON")
        for ddl in (*bettracker_schema._DDL, *bettracker_schema._TRIGGER_DDL):
            self._db.execute(ddl)
        self._db.execute("INSERT INTO control VALUES (1,0,0,0)")
        verify(self._db)


class _SyncImportCase(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000.0
        self.clock = lambda: self.now
        self._prepare_storage()
        self.store = self._open()
        self.store.update_config({"mode": "dry_run"})
        self.now += 10
        ledger = self.enterContext(_MemoryLedger(lambda: round(self.now * 1_000_000)))
        self.db = ledger._db
        self.bridge = PilotLedgerBridge(ledger)

    def _prepare_storage(self):
        # A non-writer connection keeps the same in-memory DB alive across
        # close/open. Each PilotStore still executes its own real boot logic.
        self.uri = f"file:s6c-{id(self)}?mode=memory&cache=shared"
        self.anchor = self.enterContext(closing(self._connect()))

    def _connect(self):
        return sqlite3.connect(self.uri, uri=True, isolation_level=None, check_same_thread=False)

    def _open(self):
        # PilotStore accepts :memory: but does not request SQLite URI parsing.
        db = self._connect()
        with patch.object(sqlite3, "connect", return_value=db):
            store = self.enterContext(PilotStore(":memory:", clock=self.clock, env={"PHASE_B_LIVE_EXECUTION": "0"}))
        self.assertFalse(store.get_config().live_enabled or store.get_config().auto_relogin_enabled)
        return store

    def _row(self):
        return self.anchor.execute("SELECT * FROM pilot_sessions WHERE bookmaker=?", (_BOOK,)).fetchone()

    def _reopen(self):
        epoch, row = self.store.sync_epoch, self._row()
        self.assertTrue(row is not None and epoch < self.store.get_session(_BOOK).checked_at)
        self.store.close()
        self.now += 1
        self.store = self._open()
        self.assertTrue(self.store.sync_epoch == epoch and self._row() == row)
        self.assertTrue(self.store.get_config().dry_run)
        self._logged_in()

    def _health(self, *labels, at=None):
        driver = FakeDriver(url=PROBE_URLS[_BOOK], elements={
            "div#user-box-view": [FakeElement()],
            FORTUNA_ACTIVE_SELECTORS.balance_display[0]: [FakeElement(text=text) for text in labels],
        })
        health = FortunaSKAdapter(driver).check_session_health(
            observed_at=self.now if at is None else at, record_audit=False)
        self.assertTrue(health.logged_in and health.healthy and not health.needs_attention)
        return dict(bookmaker=health.bookmaker, status=health.status.value, logged_in=health.logged_in,
                    healthy=health.healthy, checked_at=health.checked_at, currency=health.currency,
                    balance_minor=health.balance_minor, needs_attention=health.needs_attention,
                    gate=health.gate.value, anomaly_code=health.anomaly_code.value)

    def _legacy(self, store):
        # Simulate the former Fortuna adapter boundary only: parse_eur_cents
        # accepted unlabelled text; the surrounding health envelope supplied EUR.
        raw = self._health(_BARE)
        self.assertTrue(raw["balance_minor"] is None and raw["currency"] == "EUR")
        raw["balance_minor"] = parse_eur_cents(_BARE)
        self.assertTrue(raw["balance_minor"] == _EXPECTED)
        snapshot = pilot_routes.normalize_check_session_payload(_BOOK, raw, now_ts=self.now)
        store.update_session_state(_BOOK, snapshot)
        self.assertTrue(store.get_session(_BOOK).balance_minor == _EXPECTED)

    def _post(self, path, body, *, store=None, warm=None, cold=None, status=200):
        store = store or self.store
        self.assertFalse(store.get_config().live_enabled or store.get_config().auto_relogin_enabled)
        service = SimpleNamespace(store=store, build_status=store.build_status,
                                  update_session_state=store.update_session_state, ledger_bridge=self.bridge)

        def route_status(request, *, timeout_sec):
            self.assertEqual(request["action"], "status")
            return dict(ok=True, routes={_BOOK: dict(slot="ready", stopped=False, observed_after=0)})

        client = SimpleNamespace(call=route_status)
        if warm:
            client.health = lambda **kw: dict(ok=True, warm_pool={"browsers": {_BOOK: {"state": "ready"}}})
            client.check_session_health = warm
        if cold:
            client.warm_teardown = lambda **kw: dict(ok=True, torn_down=list(pilot_routes.ALLOWED_BOOKMAKERS))
        routes = RouteRegistry()
        pilot_routes.register_pilot_routes(
            routes, service, "http://localhost", "unused", clock=self.clock,
            exec_client=client, session_bridge=SimpleNamespace(check=cold))
        handle, _, _, preflight = routes.post_handler("/api/pilot/" + path)
        data = json.dumps(body).encode()
        headers = {"Content-Type": "application/json", "Content-Length": str(len(data))}
        with patch.object(pilot_routes, "_is_authorized", return_value=True):
            self.assertTrue(preflight({}, headers) is None)
            code, response, *_ = handle(data, {}, headers)
        self.assertEqual(code, status)
        return json.loads(response)

    def _check(self, raw=None, *, elapsed=0, store=None):
        raw = self._health(_EXPLICIT) if raw is None else raw

        def reply(book, *, timeout_sec):
            self.assertEqual(book, _BOOK)
            self.now += elapsed
            return dict(ok=True, health=raw)

        self._post(f"session/{_BOOK}/check", {}, warm=reply, store=store)
        self._logged_in(store)

    def _logged_in(self, store=None):
        session = (store or self.store).get_session(_BOOK)
        self.assertTrue(session.logged_in and not session.needs_attention and not session.login_active)
        return session

    def _keepalive(self, read, *, store=None):
        keeper = PilotSessionKeeper(store or self.store, SimpleNamespace(keepalive=read), clock=self.clock)
        result = keeper.run_cycle(force=True, bookmakers=[_BOOK])[_BOOK]
        self.assertFalse(result["relogin_attempted"])
        self._logged_in(store)
        return result["outcome"]

    def _sync(self, store=None):
        result = self._post("sync-accounts", {"book": _BOOK}, store=store)["results"][_BOOK]
        verify(self.db)
        return result

    def _active(self):
        return bool(self.db.execute("SELECT 1 FROM accounts WHERE status='active'").fetchone())

    def _assert_blocked(self):
        before = self.db.total_changes
        row = self._row()
        result = self._sync()
        self.assertTrue(self._row() == row, "import modified session history")
        self._assert_no_effect(result == "skipped", before)

    def _assert_no_effect(self, refused, before):
        if not refused or self._active() or self.db.total_changes != before:
            self.fail(f"refused={refused} active={self._active()} journal_changed={self.db.total_changes != before}")

    def _assert_imported(self, observed, store=None):
        self.assertEqual(self._sync(store), "active")
        self.assertTrue(self._active())
        self.assertTrue(self.db.execute("SELECT reconciled_us FROM accounts").fetchone()[0]
                        == round(observed * 1_000_000))
        self.assertTrue(self.db.execute("SELECT sum(cash) FROM entries").fetchone()[0] == _EXPECTED)
        self.assertEqual(self.db.execute("SELECT count(*) FROM commands").fetchone()[0], 1)


class SyncHistoryTests(_SyncImportCase):
    def test_legacy_and_explicit_eur_can_round_trip_to_identical_sessions(self):
        with PilotStore(":memory:", env={}, clock=self.clock) as strict:
            self.now += 1
            self._legacy(self.store)
            self._check(store=strict)
            self.assertTrue(strict.sync_epoch < self.now and self.store.sync_epoch < self.now)
            self.assertTrue(strict.get_session(_BOOK) == self._logged_in())
            self.assertTrue(strict._conn.execute(
                "SELECT * FROM pilot_sessions WHERE bookmaker=?", (_BOOK,)).fetchone()[:] == self._row())

    def test_existing_epoch_does_not_authorize_legacy_after_reopen(self):
        self._legacy(self.store)
        self._reopen()
        self._assert_blocked()

    def test_direct_bridge_rejects_reopened_legacy_without_route(self):
        self._legacy(self.store)
        self._reopen()
        before = self.db.total_changes
        try:
            self.bridge.sync_live_account(self._logged_in())
        except ValueError:
            refused = True
        else:
            refused = False
        verify(self.db)
        self._assert_no_effect(refused, before)

    def test_fresh_recheck_after_reopen_and_idempotent_replay(self):
        self._legacy(self.store)
        self._reopen()
        self.now += 1
        observed = self.now + 2
        self._check(self._health(_EXPLICIT, at=observed), elapsed=3)
        self.assertTrue(self._logged_in().checked_at == observed)
        self._assert_imported(observed)
        before = self.db.total_changes
        self.now += 1
        self._assert_imported(observed)
        self.assertEqual(self.db.total_changes, before)

    def test_current_eur_at_age_limit_then_expiry_without_journal_rewrite(self):
        self._check()
        observed = self.now
        self.now += 600
        self._assert_imported(observed)
        before = self.db.total_changes
        self.now += 1
        self.assertEqual(self._sync(), "skipped")
        self.assertTrue(self._active() and self.db.total_changes == before)

    def test_partial_or_ambiguous_success_keeps_login_but_clears_previous_value(self):
        for case in ("bare", "duplicate", "missing_currency", "missing_owner"):
            with self.subTest(case=case):
                self._check()
                self.assertTrue(self._logged_in().balance_minor == _EXPECTED)
                self.now += 1
                raw = self._health(_BARE) if case == "bare" else self._health(_EXPLICIT)
                if case == "duplicate":
                    raw = self._health(_EXPLICIT, _EXPLICIT)
                elif case == "missing_currency":
                    del raw["currency"]
                elif case == "missing_owner":
                    del raw["bookmaker"]
                self._check(raw)
                self.assertTrue(self._logged_in().balance_minor is None)
                self._assert_blocked()
                self.now += 1

    def test_inspector_cannot_replay_pre_call_read_after_partial_success(self):
        raw = self._health(_EXPLICIT)
        self._check(raw)
        self.now += 1
        self._check(self._health(_BARE))
        self._assert_blocked()
        self.now += 2
        self._check(raw)
        self._assert_blocked()

    def test_future_inspector_read_stays_ineligible_when_clock_catches_up(self):
        self._check(self._health(_EXPLICIT, at=self.now + 5))
        self._assert_blocked()
        self.now += 5
        self._assert_blocked()

    def test_keeper_rejects_out_of_call_times_then_accepts_fresh_read(self):
        for offset in (-3, 5, 0):
            raw = self._health(_EXPLICIT, at=self.now + offset)
            self.assertEqual(self._keepalive(lambda book: raw), "ok")
            if offset:
                self.assertTrue(self._logged_in().balance_minor is None)
                self.now += 6
                self._assert_blocked()
        self._assert_imported(self.now)

    def test_inspector_helper_timeout_revokes_import_without_redating_login(self):
        self._check()
        previous = self._logged_in()
        self.now += 1

        def timeout(book):
            # UnixSocketSessionBridge maps socket timeouts to this error.
            raise pilot_routes.PilotApiError(503, "vnc_helper_unavailable") from TimeoutError()

        error = self._post(f"session/{_BOOK}/check", {}, cold=timeout, status=503)
        self.assertEqual(error["error"], "vnc_helper_unavailable")
        self.assertTrue(self._logged_in().checked_at == previous.checked_at)
        self._assert_blocked()

    def test_wrong_book_reply_cannot_leave_previously_importable_value(self):
        self._check()
        self.now += 1

        def wrong_book(book):
            return dict(self._health(_EXPLICIT), bookmaker="NikeSK")

        error = self._post(f"session/{_BOOK}/check", {}, cold=wrong_book, status=503)
        self.assertEqual(error["error"], "wrong_bookmaker_reply")
        self._logged_in()
        self._assert_blocked()

    def test_keeper_timeout_revokes_import_without_redating_login(self):
        self._check()
        previous = self._logged_in()
        self.now += 1

        def timeout(book):
            raise TimeoutError()

        self.assertEqual(self._keepalive(timeout), "error")
        self.assertTrue(self._logged_in().checked_at == previous.checked_at)
        self._assert_blocked()

    def test_deferred_probe_timeout_is_a_failed_read(self):
        self._check()
        self.now += 1
        outcome = self._keepalive(lambda book: dict(bookmaker=book, ok=False, error="probe_timeout"))
        self.assertIn(outcome, ("deferred_busy", "error"))
        self._assert_blocked()

    def test_clean_skip_after_inconclusive_read_cannot_restore_eligibility(self):
        self._check()
        self.now += 1
        outcome = self._keepalive(lambda book: dict(bookmaker=book, status="needs_attention",
                                                    attention_reason="probe_inconclusive"))
        self.assertEqual(outcome, "deferred_busy")
        self.now += 1
        self.assertEqual(self._keepalive(lambda book: dict(deferred=True, defer_reason="lock_busy")), "deferred_busy")
        self._assert_blocked()

    def test_clean_busy_skip_preserves_original_eligibility_without_renewal(self):
        self._check()
        previous = self._logged_in()
        self.now += 1
        outcome = self._keepalive(lambda book: dict(bookmaker=book, deferred=True, defer_reason="lock_busy"))
        self.assertEqual(outcome, "deferred_busy")
        session = self._logged_in()
        self.assertTrue(session.balance_minor == _EXPECTED and session.checked_at == previous.checked_at)
        self._assert_imported(previous.checked_at)

    def test_independent_writer_respects_active_claim_then_can_recheck(self):
        peer = self._open()
        self._check()
        row = self._row()
        with self.store.session_action():
            self._post(f"session/{_BOOK}/check", {}, store=peer, status=409)
            self._post("sync-accounts", {"book": _BOOK}, store=peer, status=409)
        self.assertTrue(self._row() == row and not self._active())
        self._assert_imported(self.now)
        self.now += 1
        self._check(store=peer)
        self.assertTrue(self._logged_in().checked_at == self.now)
        self.assertEqual(self._sync(peer), "active")
        self.assertEqual(self.db.execute("SELECT count(*) FROM commands").fetchone()[0], 2)

    def test_peer_replacing_identical_row_cannot_inherit_previous_proof(self):
        peer = self._open()
        self._check()
        row = self._row()
        # Two commits in the same clock tick. A value/time fingerprint alone
        # cannot detect that an independent writer replaced the observation.
        self._check(self._health(_BARE), store=peer)
        self.assertTrue(self._logged_in().balance_minor is None)
        self._legacy(peer)
        self.assertTrue(self._row() == row)
        self._assert_blocked()
