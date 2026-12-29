"""Offline account synchronization, with the real v2 journal."""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from dataclasses import replace
from unittest.mock import patch
from ..inspector.redesign.bettracker_schema import migrate
from ..inspector.redesign.bettracker_store import BetError, Ledger, transaction
from ..inspector.redesign.bettracker_journal import verify
from .pilot_ledger import PilotLedgerBridge
from .pilot_contracts import SessionHealthResult, PilotSessionStatus
from .pilot_session_keeper import SessionObservation
from .pilot_store import PilotStore


def verified_check(store, book, raw, clock):
    """Run the same evidence boundary as a manual check, with a synthetic reply."""
    from ..inspector.pilot_routes import normalize_check_session_payload
    with store.session_action():
        observation = SessionObservation(store, book, clock)
        reply = observation.call(lambda requested: raw)
        observation.verify(reply)
        snapshot = normalize_check_session_payload(book, reply, now_ts=clock())
        return store.update_session_state(book, snapshot, now_ts=clock(), observation=observation.read)[0]


class SyncTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        path = Path(d.name).resolve() / 'ledger.db'
        self.now = 1800000000000000
        migrate(None, path, now=self.now)
        self.ledger = Ledger(path, now=lambda: self.now)
        self.bridge = PilotLedgerBridge(self.ledger)
        self.session = SessionHealthResult(bookmaker='NikeSK', status=PilotSessionStatus.LOGGED_IN,
            logged_in=True, checked_at=self.now / 1e6 - 1, currency='EUR', balance_minor=1324)

    def _setup_observation(self):
        self.store = self.enterContext(PilotStore(':memory:', env={}, clock=lambda: self.now / 1e6 - 2))
        self.store.update_config({'mode': 'dry_run'})
        self.session = self._observe(self.session)

    def _observe(self, session):
        raw = dict(bookmaker=session.bookmaker, status='logged_in', logged_in=True,
                   currency=session.currency, checked_at=session.checked_at, balance_minor=session.balance_minor)
        return verified_check(self.store, session.bookmaker, raw, lambda: session.checked_at)

    def test_create_adjust_replay_and_zero(self):
        self._setup_observation()

        def sync(session):
            if session.checked_at > self.store.get_session(session.bookmaker).checked_at:
                session = self._observe(session)
            with self.store.session_action() as owner:
                current = self.store.get_session(session.bookmaker)
                self.bridge.sync_live_account(session, proof=self.store.sync_proof(current, owner, 0))

        sync(self.session)
        sync(self.session)
        self.assertEqual(self.bridge.live_blockers(['NikeSK']), [])
        with self.ledger.locked() as db:
            self.assertTrue(db.execute('SELECT sum(cash) FROM entries').fetchone()[0] == self.session.balance_minor)
            self.assertEqual(db.execute("SELECT count(*) FROM events WHERE kind='adjust'").fetchone()[0], 1)
        self.now += 2000000
        sync(replace(self.session, balance_minor=0, checked_at=self.now / 1e6))
        with self.assertRaises(ValueError):
            sync(self.session)
        with self.ledger.locked() as db:
            verify(db)
            self.assertTrue(db.execute('SELECT sum(cash) FROM entries').fetchone()[0] == 0)
            self.assertTrue(db.execute("SELECT 1 FROM events WHERE json_extract(evidence,'$.source')='live_session_sync'").fetchone())

    def test_interrupted_journal_begin_releases_writer_and_allows_same_proof(self):
        self._setup_observation()
        db = self.ledger._db
        peer = self.enterContext(closing(sqlite3.connect(self.ledger.path, timeout=0, isolation_level=None)))
        interrupted = KeyboardInterrupt('interrupted after BEGIN')
        case = self

        class InterruptAfterBegin:
            def __getattr__(self, name):
                return getattr(db, name)

            def execute(self, sql, *args):
                cursor = db.execute(sql, *args)
                if sql == 'BEGIN IMMEDIATE':
                    case.assertTrue(db.in_transaction)
                    with case.assertRaises(sqlite3.OperationalError) as busy:
                        peer.execute('BEGIN IMMEDIATE')
                    case.assertEqual(busy.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)
                    raise interrupted
                return cursor

        with self.store.session_action() as owner:
            proof = self.store.sync_proof(self.session, owner, 0)
            # migrate(None, ...) already recorded its system command.
            initial = peer.execute('SELECT count(*) FROM commands').fetchone()[0]
            before = db.total_changes
            with patch.object(self.ledger, '_db', InterruptAfterBegin()), self.assertRaises(KeyboardInterrupt) as caught:
                self.bridge.sync_live_account(self.session, proof=proof)
            self.assertIs(caught.exception, interrupted)
            self.assertEqual(db.total_changes, before)
            self.assertFalse(self.store._conn.in_transaction)
            self.assertFalse(db.in_transaction)
            with transaction(peer):
                self.assertEqual(peer.execute('SELECT count(*) FROM commands').fetchone()[0], initial)
            self.bridge.sync_live_account(self.session, proof=proof)
            self.bridge.sync_live_account(self.session, proof=proof)
        self.assertEqual(peer.execute('SELECT count(*) FROM commands').fetchone()[0], initial + 1)
        self.assertEqual(peer.execute(
            "SELECT count(*) FROM commands WHERE actor='owner' AND json_extract(reply,'$.source')='live_session_sync'"
        ).fetchone()[0], 1)
        verify(db)

    def test_busy_journal_begin_does_not_issue_rollback(self):
        peer = self.enterContext(closing(sqlite3.connect(self.ledger.path, timeout=0, isolation_level=None)))
        db = self.ledger._db
        db.execute('PRAGMA busy_timeout=0')
        actions = []

        def record(op, arg, *_):
            if op == sqlite3.SQLITE_TRANSACTION:
                actions.append(arg)
            return sqlite3.SQLITE_OK

        with transaction(peer):
            db.set_authorizer(record)
            try:
                with self.assertRaises(BetError) as caught, self.ledger.locked(write=True):
                    self.fail('busy writer admitted')
            finally:
                db.set_authorizer(None)
            self.assertEqual(caught.exception.__cause__.sqlite_errorcode, sqlite3.SQLITE_BUSY)
            self.assertEqual(actions, ['BEGIN'])
            self.assertFalse(db.in_transaction)
            self.assertTrue(peer.in_transaction)
        with self.ledger.locked(write=True) as writer:
            self.assertTrue(writer.in_transaction)

    def test_nested_begin_leaves_callers_uncommitted_work_intact(self):
        with self.ledger.locked(write=True) as db:
            db.execute('CREATE TEMP TABLE caller_work (marker TEXT)')
            db.execute("INSERT INTO caller_work VALUES ('pending')")
            with self.assertRaises(sqlite3.OperationalError) as caught, transaction(db):
                self.fail('nested writer admitted')
            self.assertEqual(caught.exception.sqlite_errorcode, sqlite3.SQLITE_ERROR)
            self.assertTrue(db.in_transaction)
            self.assertEqual(db.execute('SELECT marker FROM caller_work').fetchone()[0], 'pending')
        self.assertFalse(db.in_transaction)

    def test_journal_body_interrupt_and_denied_commit_release_writer(self):
        db = self.ledger._db
        db.execute('CREATE TEMP TABLE pending_work (marker TEXT)')
        with self.assertRaises(KeyboardInterrupt), transaction(db):
            db.execute("INSERT INTO pending_work VALUES ('interrupted')")
            raise KeyboardInterrupt
        self.assertFalse(db.in_transaction)

        def deny_commit(op, arg, *_):
            if op == sqlite3.SQLITE_TRANSACTION and arg == 'COMMIT':
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        db.set_authorizer(deny_commit)
        try:
            with self.assertRaises(sqlite3.DatabaseError) as caught, transaction(db):
                db.execute("INSERT INTO pending_work VALUES ('denied')")
        finally:
            db.set_authorizer(None)
        self.assertEqual(caught.exception.sqlite_errorcode, sqlite3.SQLITE_AUTH)
        self.assertFalse(db.in_transaction)
        with transaction(db):
            self.assertIsNone(db.execute('SELECT 1 FROM pending_work').fetchone())

    def test_keepalive_clock_cannot_renew_unknown_balance(self):
        from .pilot_session_keeper import _parse_balance_minor
        for checked in (None, 0, 200):
            self.assertIsNone(_parse_balance_minor(dict(currency='EUR', checked_at=checked, balance_minor=1), 100))

    def test_explicit_currency_required(self):
        from .pilot_exec_bridge import _deserialize_session_health
        from ..inspector.pilot_routes import normalize_check_session_payload
        raw = dict(status='logged_in', logged_in=True, balance_minor=1324, checked_at=self.session.checked_at)
        raw['bookmaker'] = 'NikeSK'
        for currency in (None, 'USD', 'EUR'):
            if currency:
                raw['currency'] = currency
            for value in (_deserialize_session_health('NikeSK', raw, now_ts=self.session.checked_at).balance_minor,
                          normalize_check_session_payload('NikeSK', raw, now_ts=self.session.checked_at)['balance_minor']):
                self.assertEqual(value is not None, currency == 'EUR')
                if currency == 'EUR':
                    self.assertIs(type(value), int)
                    self.assertTrue(value == self.session.balance_minor)

    def test_check_balance_rejects_missing_or_wrong_owner(self):
        from .pilot_exec_bridge import _deserialize_session_health
        from ..inspector.pilot_routes import normalize_check_session_payload
        checked = self.session.checked_at
        ownerless = dict(status='logged_in', logged_in=True,
                         balance_minor=self.session.balance_minor, checked_at=checked)
        wrong = dict(ownerless, bookmaker='FortunaSK', currency='EUR')
        for reply in (ownerless, dict(ownerless, currency='USD'), wrong):
            with self.subTest(owner=reply.get('bookmaker'), currency=reply.get('currency')):
                result = normalize_check_session_payload('NikeSK', reply, now_ts=checked)
                self.assertTrue(result['balance_minor'] is None)
                health = _deserialize_session_health('NikeSK', reply, now_ts=checked)
                self.assertTrue(health.balance_minor is None)

        # A manual check can establish login independently of the cash owner.
        result = normalize_check_session_payload('NikeSK', dict(ownerless, currency='EUR'), now_ts=checked)
        self.assertTrue(result['logged_in'])
        self.assertEqual(result['last_checked_at'], checked)
        self.assertTrue(result['balance_minor'] is None)

    def test_fail_closed(self):
        self._setup_observation()
        for patch in [dict(balance_minor=None), dict(currency='USD'), dict(logged_in=False),
                      dict(needs_attention=True), dict(login_active=True), dict(checked_at=None),
                      dict(checked_at=self.now / 1e6 - 601), dict(checked_at=self.now / 1e6 + 1)]:
            with self.store.session_action() as owner:
                proof = self.store.sync_proof(self.session, owner, 0)
                with self.assertRaises(ValueError):
                    self.bridge.sync_live_account(replace(self.session, **patch), proof=proof)
        self.assertEqual(self.bridge.live_blockers(['NikeSK']), ['ledger_account_NikeSK_missing'])
