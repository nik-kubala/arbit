"""Synthetic WAL interleavings. Only the PilotStore uses throwaway files.

The journal is in RAM. The two independent writers share no connection and
the clock stays fixed during each race. No access to application state.
"""
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path
from string import digits
from types import SimpleNamespace
from unittest.mock import patch

from ..inspector.redesign.bettracker_journal import verify
from . import pilot_store
from .pilot_contracts import PilotConflictError, PilotUnavailableError
from .pilot_session_keeper import PilotSessionKeeper
from .pilot_store import PilotStore
from .tests_s6c_sync_history import _BOOK, _EXPLICIT, _SyncImportCase


class _InterruptedRead(BaseException):
    """Unwind past ordinary exception handling without sending a process signal."""


def _interrupted(book):
    raise _InterruptedRead()


def _busy(book):
    return dict(bookmaker=book, deferred=True, defer_reason="lock_busy")


class SyncWalEvidenceTests(_SyncImportCase):
    def _prepare_storage(self):
        private = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(private).resolve() / "synthetic.db"

    def _open(self):
        store = self.enterContext(PilotStore(self.path, clock=self.clock, env={"PHASE_B_LIVE_EXECUTION": "0"}))
        self.assertEqual(store.journal_mode, "wal")
        self.assertFalse(store.get_config().live_enabled or store.get_config().auto_relogin_enabled)
        # Contention must fail immediately in the serial interleavings below.
        store._conn.execute("PRAGMA busy_timeout=0")
        return store

    def _row(self):
        return tuple(self.store._conn.execute("SELECT * FROM pilot_sessions WHERE bookmaker=?", (_BOOK,)).fetchone())

    def _rewrite(self, peer):
        result = peer._conn.execute("UPDATE pilot_sessions SET currency=currency WHERE bookmaker=?", (_BOOK,))
        self.assertTrue(result.rowcount == 1 and not peer._conn.in_transaction)

    def test_open_peer_unrelated_commit_and_clean_skip_preserve_original_read(self):
        self._check()
        original = self._logged_in()
        peer = self._open()
        self.assertIsNot(peer._conn, self.store._conn)
        peer.update_session_state("NikeSK", dict(status="logged_out", logged_in=False))
        peer.record_keepalive_defer("NikeSK", status="deferred_busy", reason="lock_busy")
        self.assertEqual(self._keepalive(_busy, store=peer), "deferred_busy")
        self.assertTrue(self._logged_in().checked_at == original.checked_at)
        self.assertTrue(self._logged_in().balance_minor == original.balance_minor)
        self._assert_imported(original.checked_at)
        before = self.db.total_changes
        self._assert_imported(original.checked_at)
        self.assertEqual(self.db.total_changes, before)

    def test_open_peer_cannot_borrow_the_issuers_read(self):
        self._check()
        peer = self._open()
        self.assertTrue(self._logged_in(peer) == self._logged_in())
        before = self.db.total_changes
        self._assert_no_effect(self._sync(peer) == "skipped", before)
        self._assert_imported(self.now)

    def test_explicit_zero_is_valid_and_replays_without_an_adjustment(self):
        self._check(self._health(f"{digits[0]} EUR"))
        value = self._logged_in().balance_minor
        self.assertTrue(type(value) is int and value == int(digits[0]))
        self.assertEqual(self._sync(), "active")
        self.assertTrue(self._active())
        self.assertFalse(self.db.execute("SELECT 1 FROM events WHERE kind='adjust'").fetchone())
        self.assertEqual(self.db.execute("SELECT count(*) FROM commands").fetchone()[0], 1)
        before = self.db.total_changes
        self.assertEqual(self._sync(), "active")
        self.assertEqual(self.db.total_changes, before)

    def test_same_observation_time_different_value_cannot_rewrite_command(self):
        self._check()
        self._assert_imported(self.now)
        peer = self._open()
        self._check(self._health(f"{digits[0]} EUR"), store=peer)
        self.assertTrue(self._logged_in(peer).balance_minor == int(digits[0]))
        before = self.db.total_changes
        self.assertEqual(self._sync(peer), "skipped")
        self.assertTrue(self._active() and self.db.total_changes == before)

    def test_fresh_peer_read_after_interruption_supplies_its_own_evidence(self):
        peer = self._open()
        self._check()
        with self.assertRaises(_InterruptedRead):
            self._keepalive(_interrupted)
        self.now += 1
        self._check(store=peer)
        self._assert_imported(self.now, store=peer)

    def test_reopen_requires_new_read_even_for_previous_strict_observation(self):
        self._check()
        self._reopen()
        self._assert_blocked()

    def _open_prior_registry(self):
        # A previous release had the same evidence schema but one fewer session.
        self.store.close()
        self._prepare_storage()
        books = pilot_store.SESSION_BOOKMAKERS
        added = next(book for book in reversed(books) if book != _BOOK)
        prior = tuple(book for book in books if book != added)
        schema = pilot_store._SESSION_SCHEMA.replace(", ".join(map(repr, books)), ", ".join(map(repr, prior)))
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE pilot_sessions " + schema)
        with patch.object(pilot_store, "SESSION_BOOKMAKERS", prior):
            self.store = self._open()
            self.store.update_config({"mode": "dry_run"})
            self.now += 1
            self._check()

    def test_registry_growth_preserves_session_but_revokes_import_and_restores_triggers(self):
        self._open_prior_registry()
        revision, grant = self.store._sync_state_tx(_BOOK)
        self.assertIsNotNone(grant)
        self._reopen()
        current, grant = self.store._sync_state_tx(_BOOK)
        self.assertTrue(current > revision and grant is None)
        self._assert_blocked()
        self._check()
        self._rewrite(self._open())
        self._assert_blocked()
        self.now += 1
        self._check()
        self._assert_imported(self.now)

    def test_registry_growth_rejects_already_missing_trigger(self):
        self._open_prior_registry()
        self.store._conn.execute("DROP TRIGGER pilot_sync_v1_update")
        with self.assertRaises(PilotUnavailableError):
            self._open()

    def test_restart_with_persisted_dry_run_skips_expired_evidence(self):
        self._check()
        observed = self._logged_in().checked_at
        self.now += 601
        self._reopen()
        self.assertEqual(self._logged_in().checked_at, observed)
        self._assert_blocked()

    def test_restoring_pre_failure_backup_cannot_resurrect_permission(self):
        self._check()
        original, epoch = self._row(), self.store.sync_epoch
        restored = self.path.with_name("restored.db")
        with closing(sqlite3.connect(restored)) as target:
            self.store._conn.backup(target)
        with self.assertRaises(_InterruptedRead):
            self._keepalive(_interrupted)
        self.store.close()
        self.path = restored
        self.store = self._open()
        self.assertTrue(self._row() == original and self.store.sync_epoch == epoch)
        self._logged_in()
        self._assert_blocked()

    def test_same_store_unverified_identical_rewrite_revokes(self):
        self._check()
        before = self._row()
        self._legacy(self.store)
        self.assertTrue(self._row() == before)
        self._assert_blocked()

    def test_peer_exact_rewrite_without_intermediate_change_revokes(self):
        peer = self._open()
        self._check()
        before = self._row()
        self._legacy(peer)
        self.assertTrue(self._row() == before)
        self._assert_blocked()

    def test_older_sql_writer_without_application_evidence_revokes_even_on_noop(self):
        peer = self._open()
        self._check()
        before = self._row()
        self._rewrite(peer)
        self.assertTrue(self._row() == before)
        self._assert_blocked()

    def test_identical_sql_replace_cannot_inherit_the_replaced_observation(self):
        peer = self._open()
        self._check()
        before = self._row()
        replaced = peer._conn.execute(
            "INSERT OR REPLACE INTO pilot_sessions SELECT * FROM pilot_sessions WHERE bookmaker=?", (_BOOK,))
        self.assertTrue(replaced.rowcount == 1 and not peer._conn.in_transaction)
        self.assertTrue(self._row() == before)
        self._assert_blocked()

    def test_clean_skip_cannot_undo_a_peer_rewrite_during_the_attempt(self):
        peer = self._open()
        self._check()
        completed = []

        def delayed_skip(book):
            self._rewrite(peer)
            completed.append(book)
            return _busy(book)

        self.assertEqual(self._keepalive(delayed_skip), "deferred_busy")
        self.assertEqual(completed, [_BOOK])
        self._assert_blocked()

    def test_interrupted_manual_read_cannot_leave_permission_in_another_store(self):
        peer = self._open()
        self._check()
        before = self._row()
        with self.assertRaises(_InterruptedRead):
            self._post(f"session/{_BOOK}/check", {}, store=peer, cold=_interrupted)
        self.assertFalse(self.store.session_action_active())
        self.assertTrue(self._row() == before)
        self._logged_in()
        self._assert_blocked()

    def test_interrupted_keeper_then_clean_skip_cannot_revive_permission(self):
        peer = self._open()
        self._check()
        with self.assertRaises(_InterruptedRead):
            self._keepalive(_interrupted, store=peer)
        self.assertEqual(self._keepalive(_busy), "deferred_busy")
        self._assert_blocked()

    def test_warm_failure_then_busy_fallback_is_not_a_clean_skip(self):
        self._check()
        attempted = []

        def timeout(book):
            attempted.append("warm")
            raise TimeoutError()

        def fallback(book):
            attempted.append("fallback")
            return _busy(book)

        slot = {"state": "ready", "browser_mode": "warm"}
        client = SimpleNamespace(
            warm_status=lambda **kw: dict(ok=True, warm_pool={"browsers": {_BOOK: slot}}),
            check_session_health=timeout,
        )
        keeper = PilotSessionKeeper(self.store, SimpleNamespace(keepalive=fallback),
                                    exec_client=client, clock=self.clock)
        keeper.run_cycle(force=True, bookmakers=[_BOOK])
        self.assertEqual(attempted, ["warm", "fallback"])
        self._logged_in()
        self._assert_blocked()

    def test_peer_rewrite_during_read_prevents_late_success_from_certifying_it(self):
        self._check()
        peer = self._open()
        raw = self._health(_EXPLICIT)
        completed = []

        def delayed(book):
            in_tx = self.store._conn.in_transaction
            self._legacy(peer)
            completed.append((book, in_tx))
            return raw

        self._keepalive(delayed)
        self.assertEqual(completed, [(_BOOK, False)])
        self._assert_blocked()

    def test_busy_before_keeper_claim_must_prevent_read(self):
        self._check()
        peer = self._open()
        calls = []

        def read(book):
            calls.append("read")
            return self._health(_EXPLICIT)

        keeper = PilotSessionKeeper(self.store, SimpleNamespace(keepalive=read), clock=self.clock)
        peer._conn.execute("BEGIN IMMEDIATE")
        try:
            try:
                keeper.run_cycle(force=True, bookmakers=[_BOOK])
            except sqlite3.OperationalError as exc:
                self.assertEqual(exc.sqlite_errorcode, sqlite3.SQLITE_BUSY)
        finally:
            peer._conn.rollback()
        self._assert_imported(self.now)
        if calls:
            self.fail("session read started without a durable reservation")

    def test_failed_keeper_read_with_busy_diagnostics_stays_revoked(self):
        self._check()
        peer = self._open()

        def read(book):
            peer._conn.execute("BEGIN IMMEDIATE")
            raise TimeoutError()

        try:
            try:
                self._keepalive(read)
            except sqlite3.OperationalError as exc:
                self.assertEqual(exc.sqlite_errorcode, sqlite3.SQLITE_BUSY)
            self.assertTrue(peer._conn.in_transaction)
        finally:
            peer._conn.rollback()
        self._logged_in()
        self._assert_blocked()

    def test_nested_session_action_cannot_rollback_its_callers_transaction(self):
        self._check()
        db = self.store._conn
        db.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaises((sqlite3.OperationalError, PilotConflictError, PilotUnavailableError)):
                with self.store.session_action():
                    self.fail("session action used an ambient transaction")
            self.assertTrue(db.in_transaction, "caller transaction ended")
        finally:
            db.rollback()
        self.assertFalse(self.store.session_action_active())
        self._assert_imported(self.now)

    def test_busy_before_final_validation_allows_retry_without_partial_journal(self):
        self._check()
        peer = self._open()
        ledger = self.bridge._ledger
        locked = ledger.locked
        entered = []

        @contextmanager
        def contend(*, write=False):
            with locked(write=write) as db:
                if write:
                    peer._conn.execute("BEGIN IMMEDIATE")
                    entered.append(True)
                try:
                    yield db
                finally:
                    if write:
                        peer._conn.rollback()

        before = self.db.total_changes
        with patch.object(ledger, "locked", contend):
            outcome = self._sync()
        self.assertTrue(entered and not self.store.session_action_active())
        self._assert_no_effect(outcome == "unavailable", before)
        self._assert_imported(self.now)
        after = self.db.total_changes
        self._assert_imported(self.now)
        self.assertEqual(after, self.db.total_changes)

    def test_peer_cannot_rewrite_after_validation_before_journal_commit(self):
        self._check()
        peer = self._open()
        ledger = self.bridge._ledger
        locked = ledger.locked
        attempts = []

        @contextmanager
        def race(*, write=False):
            with locked(write=write) as db:
                yield db
                if write and db.execute("SELECT 1 FROM commands").fetchone():
                    try:
                        self._rewrite(peer)
                    except sqlite3.OperationalError as exc:
                        attempts.append(exc.sqlite_errorcode)
                    else:
                        attempts.append(sqlite3.SQLITE_OK)

        with patch.object(ledger, "locked", race):
            self._assert_imported(self.now)
        if attempts == [sqlite3.SQLITE_OK]:
            self.fail("peer rewrite committed before journal commit")
        self.assertEqual(attempts, [sqlite3.SQLITE_BUSY])
        self._rewrite(peer)
        before = self.db.total_changes
        self.assertEqual(self._sync(), "skipped")
        self.assertTrue(self._active() and self.db.total_changes == before)

    def test_interrupt_before_journal_commit_rolls_back_then_allows_retry(self):
        self._check()
        ledger = self.bridge._ledger
        locked = ledger.locked

        @contextmanager
        def interrupt(*, write=False):
            with locked(write=write) as db:
                yield db
                if write and db.execute("SELECT 1 FROM commands").fetchone():
                    raise _InterruptedRead()

        with patch.object(ledger, "locked", interrupt), self.assertRaises(_InterruptedRead):
            self._sync()
        self.assertFalse(self.db.in_transaction or self.store._conn.in_transaction)
        self.assertFalse(self.store.session_action_active() or self._active())
        self.assertFalse(self.db.execute("SELECT 1 FROM commands").fetchone())
        verify(self.db)
        self._assert_imported(self.now)

    def test_interrupt_after_journal_commit_before_pilot_release_preserves_command(self):
        self._check()
        peer = self._open()
        ledger = self.bridge._ledger
        locked = ledger.locked
        guarded = []

        @contextmanager
        def interrupt(*, write=False):
            with locked(write=write) as db:
                yield db
            if write:
                try:
                    peer._conn.execute("BEGIN IMMEDIATE")
                except sqlite3.OperationalError as exc:
                    guarded.append(exc.sqlite_errorcode == sqlite3.SQLITE_BUSY)
                else:
                    peer._conn.rollback()
                    guarded.append(False)
                raise _InterruptedRead()

        with patch.object(ledger, "locked", interrupt), self.assertRaises(_InterruptedRead):
            self._sync()
        self.assertFalse(self.db.in_transaction or self.store._conn.in_transaction)
        self.assertFalse(self.store.session_action_active())
        self.assertTrue(self._active())
        self.assertEqual(self.db.execute("SELECT count(*) FROM commands").fetchone()[0], 1)
        verify(self.db)
        before = self.db.total_changes
        self._check()
        self._assert_imported(self.now)
        self.assertEqual(self.db.total_changes, before)
        self.assertEqual(guarded, [True], "pilot guard absent at journal commit")

    def test_journal_commit_survives_busy_session_action_release_and_reopen(self):
        peer = self._open()
        self._check()
        sync = self.bridge.sync_live_account

        def hold_after_sync(*args, **kwargs):
            sync(*args, **kwargs)
            peer._conn.execute("BEGIN IMMEDIATE")

        # A writer enters between bridge return and the route's reservation DELETE.
        try:
            with patch.object(self.bridge, "sync_live_account", hold_after_sync):
                self._post("sync-accounts", {"book": _BOOK}, status=503)
            self.assertTrue(peer._conn.in_transaction and not self.db.in_transaction)
        finally:
            peer._conn.rollback()
        self.assertTrue(self.store.session_action_active() and self._active())
        self._reopen()
        self.assertTrue(self.store.session_action_active())
        before = self.db.total_changes
        self._post("sync-accounts", {"book": _BOOK}, status=409)
        self.assertTrue(self.db.total_changes == before and self._active())
        self.assertEqual(self.db.execute("SELECT count(*) FROM commands").fetchone()[0], 1)
        verify(self.db)
