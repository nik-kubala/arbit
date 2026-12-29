"""Uzavretie ručnej knihy po oprave prijatia alebo vyrovnania."""
import tempfile
import unittest
from pathlib import Path

from .redesign.bettracker_schema import migrate
from .redesign.bettracker_store import BetError, BetStore, Ledger
from .redesign.tests_bettracker import _ROWS, _payload, _resolve
from .tests_bettracker_v2 import configure, request


START = 1_700_000_000_000_000
NOW = START + 10_000_000


def proof(ref):
    return dict(type='account_history', reference=ref, at_us=NOW)


def acceptance(i, cost):
    return dict(accepted_minor=cost, accepted_us=START, accepted_odds=('2.1', '2')[i],
                external_id=f'ticket-{i}', evidence=proof('accept'))


def decision(cost, result='lost', *, decided_us=START + 1, **extra):
    return dict(cost_minor=cost, result=result, decided_us=decided_us, evidence=proof('decision'), **extra)


class CloseTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = self.root / 'v2.db'

    def open_book(self):
        self.book = self.enterContext(Ledger(self.path, now=lambda: NOW))

    def detail(self):
        return self.book.read('operations', {'id': self.op})['items'][0]

    def command(self, action, i=0, **data):
        op = self.detail()
        if action == 'close':
            return request('close', {'op': self.op}, op=op['version'])
        ticket = op['tickets'][i]
        if action in ('decision', 'credit'):
            data.update(op=self.op, ticket=ticket['id'])
        elif action in ('legacy_confirm', 'legacy_exclude'):
            data.update(ticket=ticket['id'])
        accounts = {a['id']: a['version'] for a in self.book.read('overview')['accounts']}
        return request(action, data, op=op['version'], ticket=ticket['version'], accounts=accounts)

    def apply(self, action, i=0, **data):
        return self.book.apply('owner', self.command(action, i, **data))

    def legacy(self, basis='settled', *, exclude_second=False):
        source = self.root / 'v1.db'
        old = BetStore(source, now=lambda: START // 1_000_000, resolve=_resolve)
        payload = _payload(key='close-legacy')
        self.addCleanup(_ROWS.pop, ('close-legacy', payload['opportunity']['episode']))
        for book in ('fortuna', 'tipsport'):
            old.set_available(book, sum(payload['stakes_eur']))
        bet, _ = old.add_bet(payload)
        if basis == 'settled':
            old.settle(bet['id'], ['lost', 'lost'], True)
        migrate(source, self.path, now=NOW)
        self.open_book()
        self.op = self.book.read('operations')['items'][0]['id']
        self.accepts, self.losses = [], []
        for i, cost in enumerate((2000, 2100)):
            if i == 1 and exclude_second:
                self.apply('legacy_exclude', i, reason='vylúčená noha', evidence=proof('excluded'))
                continue
            reply = self.apply('legacy_confirm', i, accept=acceptance(i, cost),
                               decisions=[decision(cost)], credits=[])['detail']
            self.assertEqual(reply['basis'], basis)
            self.accepts.append(reply['seq'])
            self.losses.append(reply['decisions'][0])

    def correct(self, i, seq, replacement):
        return self.apply('correct', i, target_seq=seq, replacement=replacement,
                          reason='oprava podľa dokladu', evidence=proof('verified'))

    def resolve(self, reason):
        review, = self.detail()['reviews']
        self.assertEqual(review['reason'], reason)
        self.apply('resolve_review', review=review['id'], reason='overené', evidence=proof('checked'))

    def blocked(self):
        cmd = self.command('close')
        before = self.book.read('audit', {'op': self.op})
        op = self.detail()
        for _ in range(2):
            with self.assertRaises(BetError) as err:
                self.book.apply('owner', cmd)
            self.assertEqual((err.exception.code, err.exception.status), ('invalid_transition', 409))
            self.assertIsNone(self.book.lookup('owner', cmd)[1])
        self.assertTrue(self.book.read('audit', {'op': self.op}) == before)
        self.assertTrue(self.detail() == op)
        self.assertNotIn('close', op['allowed_actions'])

    def close_operation(self):
        self.assertIn('close', self.detail()['allowed_actions'])
        cmd = self.command('close')
        closed = self.book.apply('owner', cmd)
        self.assertEqual(closed['state'], 'closed')
        self.assertFalse(closed['duplicate'])
        self.assertEqual(self.book.apply('owner', cmd), dict(closed, duplicate=True))
        return cmd, closed

    def test_increase_second_acceptance_blocks_new_close_until_loss_is_corrected(self):
        self.legacy()
        self.assertIn('close', self.detail()['allowed_actions'])
        stale = self.command('close')
        changed = self.correct(1, self.accepts[1], acceptance(1, 2101))
        with self.assertRaises(BetError) as err:
            self.book.apply('owner', stale)
        self.assertEqual(err.exception.code, 'stale_version')
        op = self.detail()
        self.assertFalse(op['reviews'])
        self.assertTrue(all(t['open_minor'] == t['pending_cost_minor'] == t['hold_minor'] == 0
                            for t in op['tickets']))
        pin = changed['summary']['last_seq']
        filters = dict(id=op['tickets'][1]['id'], as_of_seq=pin)
        ticket = self.book.read('tickets', filters)['items'][0]
        self.assertEqual((ticket['accepted_minor'], ticket['settled_cost_minor'], ticket['open_minor']),
                         (2101, 2100, 1))
        report = self.book.read('report', dict(period='month', as_of_seq=pin))
        total, = report['totals_by_currency']
        self.assertEqual((total['turnover'], total['settled_cost']), (4101, 4100))
        self.assertEqual(self.book.read('attribution', {'op': self.op})['items'][0]['status'], 'unsettled')
        with self.subTest('ponuka'):
            self.assertNotIn('close', changed['allowed_actions'])
            self.assertNotIn('close', op['allowed_actions'])
        self.blocked()
        self.book.close()
        self.open_book()
        self.blocked()
        fixed = self.correct(1, self.losses[1], decision(2101))
        self.assertIn('close', fixed['allowed_actions'])
        self.close_operation()
        self.assertEqual(self.book.read('attribution', {'op': self.op})['items'][0]['status'], 'settled')
        self.assertTrue(self.book.read('tickets', filters)['items'][0] == ticket)
        self.assertTrue(self.book.read('report', dict(period='month', as_of_seq=pin)) == report)

    def test_smaller_loss_reopens_without_invalidating_previous_close(self):
        self.legacy(exclude_second=True)
        old, closed = self.close_operation()
        self.correct(0, self.losses[0], decision(1999))
        self.blocked()
        self.resolve('reopened')
        self.book.close()
        self.open_book()
        self.assertEqual(self.book.apply('owner', old), dict(closed, duplicate=True))
        self.assertIsNone(self.detail()['closed_us'])
        with self.assertRaises(BetError) as err:
            self.book.apply('owner', dict(self.command('close'), request_id=old['request_id']))
        self.assertEqual(err.exception.code, 'idempotency_conflict')
        self.blocked()
        self.correct(0, self.accepts[0], acceptance(0, 1999))
        self.close_operation()

    def test_pending_import_still_needs_terms_review_after_settlement(self):
        self.legacy('pending')
        self.correct(0, self.accepts[0], acceptance(0, 2001))
        self.assertEqual(self.detail()['tickets'][0]['open_minor'], 1)
        self.blocked()
        self.correct(0, self.losses[0], decision(2001))
        self.blocked()
        self.resolve('terms_changed')
        self.close_operation()

    def test_missing_or_excess_principal_and_offsetting_tickets_are_not_proof(self):
        self.legacy()
        # Chybné projekcie v2, ktoré platný príkaz nevytvorí. Denník nemeníme.
        for first, second in ((None, 2100), (1999, 2100), (1999, 2101)):
            with self.subTest(first=first, second=second):
                with self.book.locked(write=True) as db:
                    db.execute('UPDATE tickets SET accepted_minor=CASE ordinal WHEN 0 THEN ? ELSE ? END',
                               (first, second))
                self.assertNotIn('close', self.detail()['allowed_actions'])
                self.blocked()

    def test_accepted_ticket_without_entries_cannot_close(self):
        self.legacy(exclude_second=True)
        # Simulácia osirelého prijatia bez jedinej účtovnej položky.
        with self.book.locked(write=True) as db:
            ticket = db.execute('SELECT id FROM tickets WHERE ordinal=1').fetchone()[0]
            self.assertIsNone(db.execute('SELECT 1 FROM entries WHERE ticket=?', (ticket,)).fetchone())
            db.execute("""UPDATE tickets SET submission='accepted', accepted_minor=2100,
                          accepted_us=?, accepted_odds='2', external_id='orphan' WHERE id=?""", (START, ticket))
        self.blocked()

    def external_split(self):
        migrate(None, self.path, now=START)
        self.open_book()
        account = configure(self.book, 'fortuna', START)
        data = dict(account=account, submission='accepted', details=acceptance(0, 2000),
                    snapshot=dict(sport='tennis', home='A', away='B', canonical_market='h2h'),
                    native=dict(bookmaker='fortuna', outcome='home', description='test'))
        version = self.book.read('overview')['accounts'][0]['version']
        cmd = request('record_external', data, accounts={account: version})
        self.op = self.book.apply('owner', cmd)['detail']['op']
        self.apply('decision', **decision(800))
        self.blocked()
        seq = self.apply('decision', **decision(1200, 'void'))['detail']['seq']
        self.blocked()
        return self.apply('credit', decision_seq=seq, cost_minor=1200, gross_minor=1200, fee_minor=0,
                          credited_us=START + 2, evidence=proof('refund'))['detail']['seq']

    def test_partial_debit_still_requires_review_even_with_equal_principal(self):
        credit = self.external_split()
        debit = decision(1200, reopens_seq=credit, debit_minor=500, debited_us=START + 3, decided_us=START + 3)
        pending = self.apply('decision', **debit)['detail']
        self.assertTrue(pending['reopen_pending'])
        self.blocked()
        self.correct(0, pending['seq'], dict(debit, debit_minor=1200))
        self.blocked()
        self.resolve('reopen_partial')
        self.close_operation()

    def test_full_reversal_needs_new_credit_and_counts_its_sign(self):
        credit = self.external_split()
        self.assertIn('close', self.detail()['allowed_actions'])
        reopened = self.apply('decision', result='won', cost_minor=1200, reopens_seq=credit,
                              debit_minor=1200, debited_us=START + 3, decided_us=START + 3,
                              evidence=proof('debit'))['detail']
        self.assertTrue(reopened['reopen_reversed'])
        self.blocked()
        self.apply('credit', decision_seq=reopened['seq'], cost_minor=1200, gross_minor=2400,
                   fee_minor=1, credited_us=START + 4, evidence=proof('paid'))
        ticket, = self.book.read('tickets', {'op': self.op})['items']
        self.assertEqual(ticket['settled_cost_minor'], 2000)
        self.close_operation()


if __name__ == '__main__':
    unittest.main()
