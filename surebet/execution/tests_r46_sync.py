"""Offline account synchronization, with the real v2 journal."""
import tempfile
import unittest
from pathlib import Path
from dataclasses import replace
from ..inspector.redesign.bettracker_schema import migrate
from ..inspector.redesign.bettracker_store import Ledger
from ..inspector.redesign.bettracker_journal import verify
from .pilot_ledger import PilotLedgerBridge
from .pilot_contracts import SessionHealthResult, PilotSessionStatus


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

    def test_create_adjust_replay_and_zero(self):
        sync = self.bridge.sync_live_account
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

    def test_keepalive_clock_cannot_renew_unknown_balance(self):
        from .pilot_session_keeper import _parse_balance_minor
        for checked in (None, 0, 200):
            self.assertIsNone(_parse_balance_minor(dict(currency='EUR', checked_at=checked, balance_minor=1), 100))

    def test_explicit_currency_required(self):
        from .pilot_exec_bridge import _deserialize_session_health
        from ..inspector.pilot_routes import normalize_check_session_payload
        raw = dict(status='logged_in', logged_in=True, balance_minor=1324, checked_at=self.session.checked_at)
        for currency in (None, 'USD', 'EUR'):
            if currency:
                raw['currency'] = currency
            for value in (_deserialize_session_health('NikeSK', raw, now_ts=self.session.checked_at).balance_minor,
                          normalize_check_session_payload('NikeSK', raw, now_ts=self.session.checked_at)['balance_minor']):
                self.assertEqual(value is not None, currency == 'EUR')

    def test_fail_closed(self):
        for patch in [dict(balance_minor=None), dict(currency='USD'), dict(logged_in=False),
                      dict(needs_attention=True), dict(login_active=True), dict(checked_at=None),
                      dict(checked_at=self.now / 1e6 - 601), dict(checked_at=self.now / 1e6 + 1)]:
            with self.assertRaises(ValueError):
                self.bridge.sync_live_account(replace(self.session, **patch))
        self.assertEqual(self.bridge.live_blockers(['NikeSK']), ['ledger_account_NikeSK_missing'])
