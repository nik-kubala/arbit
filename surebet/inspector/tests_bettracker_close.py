"""Uzavretie ručnej knihy po oprave prijatia alebo vyrovnania."""
import tempfile
import unittest
from pathlib import Path

from .redesign.bettracker_accounts import _book_at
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

    def open_book(self, now=NOW):
        self.book = self.enterContext(Ledger(self.path, now=lambda: now))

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

    def test_booked_turnover_blocks_review_and_close_over_http_and_in_ledger(self):
        from .bettracker import Coordinator
        from .tests_bettracker_history import _external_refunded, _snapshot
        from .tests_bettracker_pro_api import POST_HDRS, _call, _make_static, _running, _write_auth

        auth = self.root / 'auth.hash'
        _write_auth(auth)
        for action in ('resolve_review', 'close'):
            for sub in ('rejected', 'not_submitted'):
                with self.subTest(action=action, submission=sub):
                    self.path = self.root / f'{action}-{sub}.db'
                    migrate(None, self.path, now=START)
                    self.open_book()
                    ids, *_ = _external_refunded(self.book, NOW)
                    self.op = ids['op']
                    reviews = self.detail()['reviews']
                    self.assertTrue(reviews)
                    if action == 'close':
                        for review in reviews:
                            self.apply('resolve_review', review=review['id'], reason='overené', evidence=proof('ok'))
                        cmd = self.command('close')
                    else:
                        cmd = self.command(action, review=reviews[0]['id'], reason='overené', evidence=proof('ok'))
                    self.assertIn(action, self.detail()['allowed_actions'])
                    # Historická projekcia po celej vratke: nulová otvorená istina aj držba.
                    with self.book.locked(write=True) as db:
                        db.execute('UPDATE tickets SET submission=? WHERE id=?', (sub, ids['ticket']))
                    before = _snapshot(self.book, self.op)
                    self.assertEqual(self.detail()['allowed_actions'], [])
                    coord = Coordinator(self.book, None, None, None, self.book.now)
                    with _running(coord, auth, _make_static(self.root)) as port:
                        status, _, _ = _call(port, 'POST', '/api/bettracker/v2/command', cmd, POST_HDRS)
                    self.assertEqual(status, 409)
                    with self.assertRaises(BetError) as err:
                        self.book.apply('owner', cmd)
                    self.assertEqual((err.exception.code, err.exception.status), ('invalid_transition', 409))
                    self.assertIsNone(self.book.lookup('owner', cmd)[1])
                    self.assertTrue(_snapshot(self.book, self.op) == before)
                    self.assertEqual(self.book.read('attribution', {'op': self.op})['items'][0]['status'], 'unsettled')
                    for rows in (self.book.read('actions')['items'], self.book.read('overview')['alerts']):
                        alerts = [r for r in rows if r['ticket_id'] == ids['ticket']]
                        self.assertTrue(alerts)
                        for alert in alerts:
                            self.assertEqual(alert['severity'], 'critical')
                            self.assertIn('účtovn', alert['exact_next_manual_check'])
                            self.assertFalse(alert['auto_retry_allowed'])
                    self.assertTrue(self.detail()['tickets'][0]['submission_conflict'])
                    # Ten istý príkaz so zhodnými verziami je bez rozporu prípustný.
                    with self.book.locked(write=True) as db:
                        db.execute("UPDATE tickets SET submission='accepted' WHERE id=?", (ids['ticket'],))
                    self.assertFalse(self.book.apply('owner', cmd)['duplicate'])

    def test_confirmed_legacy_conflict_cannot_be_closed(self):
        self.legacy(exclude_second=True)
        with self.book.locked(write=True) as db:
            db.execute("UPDATE tickets SET submission='not_submitted' WHERE ordinal=0")
        self.blocked()

    def test_excluded_legacy_conflict_cannot_be_closed_even_without_turnover(self):
        self.legacy(exclude_second=True)
        with self.book.locked(write=True) as db:
            db.execute("UPDATE tickets SET submission='rejected' WHERE ordinal=1")
        self.blocked()
        with self.book.locked(write=True) as db:
            db.execute("UPDATE tickets SET submission='not_submitted' WHERE ordinal=1")
        self.close_operation()

    def test_legacy_exclusion_cannot_hide_booked_turnover(self):
        self.legacy()
        tid = self.detail()['tickets'][0]['id']
        with self.book.locked(write=True) as db:
            db.execute("UPDATE legacy_map SET status='unreviewed' WHERE ticket=?", (tid,))
            db.execute("UPDATE tickets SET submission='legacy_unverified' WHERE id=?", (tid,))
        self.assertNotIn('legacy_exclude', self.detail()['allowed_actions'])
        before = self.book.read('audit')
        with self.assertRaises(BetError) as err:
            self.apply('legacy_exclude', reason='vylúčená noha', evidence=proof('excluded'))
        self.assertEqual(err.exception.status, 409)
        self.assertTrue(self.book.read('audit') == before)

    def test_conflicting_legacy_status_blocks_direct_correction_and_review(self):
        from .tests_bettracker_history import _snapshot

        self.legacy('pending')
        self.correct(0, self.accepts[0], acceptance(0, 2001))
        tid = self.detail()['tickets'][0]['id']
        for status in ('excluded', 'unreviewed'):
            with self.subTest(status=status):
                with self.book.locked(write=True) as db:
                    db.execute('UPDATE legacy_map SET status=? WHERE ticket=?', (status, tid))
                before = _snapshot(self.book, self.op)
                op = self.detail()
                self.assertTrue(op['reviews'][0]['resolution_blocked'])
                self.assertEqual(op['allowed_actions'], [])
                commands = (
                    self.command('resolve_review', review=op['reviews'][0]['id'], reason='overené', evidence=proof('ok')),
                    self.command('correct', target_seq=self.losses[0], replacement=decision(2001),
                                 reason='oprava podľa dokladu', evidence=proof('verified')),
                    self.command('decision', **decision(1)),
                )
                for cmd in commands:
                    with self.subTest(action=cmd['action']):
                        with self.assertRaises(BetError) as err:
                            self.book.apply('owner', cmd)
                        self.assertEqual((err.exception.code, err.exception.status), ('invalid_transition', 409))
                        self.assertTrue(_snapshot(self.book, self.op) == before)
        with self.book.locked(write=True) as db:
            db.execute("UPDATE legacy_map SET status='confirmed' WHERE ticket=?", (tid,))
        self.correct(0, self.losses[0], decision(2001))
        self.resolve('terms_changed')
        self.close_operation()

    def test_conflict_blocks_operation_review_and_its_instructions(self):
        self.legacy(exclude_second=True)
        self.close_operation()
        self.correct(0, self.losses[0], decision(2000))
        review, = self.detail()['reviews']
        self.assertIsNone(review['ticket'])
        self.assertIn('resolve_review', self.detail()['allowed_actions'])
        with self.book.locked(write=True) as db:
            db.execute("UPDATE tickets SET submission='rejected' WHERE ordinal=0")
        before = self.book.read('audit')
        self.assertNotIn('resolve_review', self.detail()['allowed_actions'])
        with self.assertRaises(BetError) as err:
            self.resolve('reopened')
        self.assertEqual(err.exception.status, 409)
        self.assertTrue(self.book.read('audit') == before)
        alert, = [a for a in self.book.read('overview')['alerts'] if a.get('id') == review['id']]
        self.assertEqual(alert['severity'], 'critical')
        self.assertNotIn('resolve_review', alert['exact_next_manual_check'])

    def test_old_close_does_not_hide_legacy_conflict_or_change_earlier_pin(self):
        self.legacy()
        pin = self.book.read('audit')['as_of_seq']
        self.close_operation()
        tid = self.detail()['tickets'][0]['id']
        with self.book.locked(write=True) as db:
            db.execute("UPDATE legacy_map SET status='excluded' WHERE ticket=?", (tid,))
        self.assertTrue(self.detail()['tickets'][0]['submission_conflict'])
        alert, = [a for a in self.book.read('overview')['alerts'] if a['ticket_id'] == tid]
        self.assertTrue(alert['submission_conflict'])
        self.assertEqual(alert['severity'], 'critical')
        self.assertEqual(self.book.read('attribution', {'op': self.op})['items'][0]['status'], 'unsettled')
        earlier = self.book.read('attribution', {'op': self.op, 'as_of_seq': pin})
        self.assertEqual(earlier['items'][0]['status'], 'settled')

    def test_unresolved_submission_needs_a_verdict_before_review(self):
        self.external(unknown=True)
        with self.assertRaises(BetError) as err:
            self.resolve('unknown')
        self.assertEqual(err.exception.status, 409)
        self.assertNotIn('resolve_review', self.detail()['allowed_actions'])
        self.assertIn('accept', self.detail()['allowed_actions'])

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

    def external(self, now=NOW, *, unknown=False):
        migrate(None, self.path, now=START)
        self.open_book(now)
        account = configure(self.book, 'fortuna', START)
        data = dict(account=account, submission='accepted', details=acceptance(0, 2000),
                    snapshot=dict(sport='tennis', home='A', away='B', canonical_market='h2h'),
                    native=dict(bookmaker='fortuna', outcome='home', description='test', source='manual',
                                fixture='fixture', market_id='market', selection_id='selection'))
        if unknown:
            data.update(submission='unknown', details=dict(reason='neisté', effective_us=START,
                                                          upper_minor=2000, evidence=proof('unknown')))
        version = self.book.read('overview')['accounts'][0]['version']
        cmd = request('record_external', data, accounts={account: version})
        self.op = self.book.apply('owner', cmd)['detail']['op']
        return data

    def external_split(self, now=NOW):
        self.external(now)
        self.apply('decision', **dict(decision(800), evidence=proof('first-loss')))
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

    def test_partial_debit_cannot_be_resolved_administratively(self):
        credit = self.external_split()
        debit = decision(1200, reopens_seq=credit, debit_minor=500, debited_us=START + 4, decided_us=START + 3)
        pending = self.apply('decision', **debit)['detail']
        self.assertNotIn('resolve_review', self.detail()['allowed_actions'])
        with self.assertRaises(BetError) as err:
            self.resolve('reopen_partial')
        self.assertEqual(err.exception.code, 'invalid_transition')
        self.blocked()
        self.correct(0, pending['seq'], dict(debit, debit_minor=1200))
        self.resolve('reopen_partial')
        self.close_operation()

    def test_previously_resolved_review_cannot_hide_active_debit(self):
        credit = self.external_split()
        debit = decision(1200, reopens_seq=credit, debit_minor=500, debited_us=START + 4, decided_us=START + 3)
        pending = self.apply('decision', **debit)['detail']
        # Projekcia starej knihy, v ktorej operátor smel predčasne vyriešiť kontrolu.
        with self.book.locked(write=True) as db:
            db.execute("UPDATE reviews SET resolved_seq=opened_seq WHERE reason='reopen_partial'")
        self.blocked()
        self.correct(0, pending['seq'], dict(debit, debit_minor=1200))
        self.close_operation()

    def test_partial_debit_uses_debit_time_across_local_midnight_and_correction(self):
        midnight = 1_700_002_800_000_000  # 15. 11. 2023, Europe/Bratislava
        credit = self.external_split(midnight + 10)
        account = self.detail()['tickets'][0]['account']
        with self.book.locked() as db:
            before = _book_at(db, account, midnight - 1)
        debit = decision(1200, reopens_seq=credit, debit_minor=500, debited_us=midnight, decided_us=midnight - 1)
        pending = self.apply('decision', **debit)['detail']
        with self.book.locked() as db:
            self.assertTrue(_book_at(db, account, midnight - 1) == before)
            self.assertTrue(_book_at(db, account, midnight) == before - debit['debit_minor'])
        pin = self.book.read('audit')['as_of_seq']
        self.correct(0, pending['seq'], dict(debit, debit_minor=1200, debited_us=midnight + 1))
        with self.book.locked() as db:
            self.assertTrue(_book_at(db, account, midnight) == before)
            self.assertTrue(_book_at(db, account, midnight + 1) == before - debit['cost_minor'])
        old, = self.book.read('tickets', {'op': self.op, 'as_of_seq': pin})['items']
        self.assertEqual(old['reopen_debits'][0]['at_us'], midnight)
        self.assertEqual(self.detail()['tickets'][0]['decided_us'], midnight - 1)

    def test_correction_replays_attached_external_acceptance(self):
        data = self.external(unknown=True)
        tid = self.detail()['tickets'][0]['id']
        identity = dict(op=self.op, ticket=tid)
        seq = self.apply('unknown', **identity, **data['details'])['detail']['seq']
        self.apply('record_external', **identity, **dict(data, submission='accepted', details=acceptance(0, 2000)))
        self.correct(0, seq, dict(data['details'], reason='opravené'))
        ticket, = self.detail()['tickets']
        self.assertEqual((ticket['submission'], ticket['hold_minor'], ticket['open_minor']), ('accepted', 0, 2000))
        with self.book.locked() as db:
            self.assertEqual(db.execute('SELECT provider_state FROM attempts WHERE ticket=?', (tid,)).fetchone()[0],
                             'accepted')
            self.assertEqual(tuple(db.execute('SELECT SUM(held), SUM(turnover), SUM(open_cost), SUM(cash) '
                                              'FROM entries WHERE ticket=?', (tid,)).fetchone()), (0, 2000, 2000, -2000))
        listed, = self.book.read('tickets', {'op': self.op})['items']
        self.assertEqual((listed['submission'], listed['hold_minor']), ('accepted', 0))

    def test_correction_replays_external_uncertainty_then_rejection(self):
        data = self.external(unknown=True)
        identity = dict(op=self.op, ticket=self.detail()['tickets'][0]['id'])
        seq = self.apply('unknown', **identity, **data['details'])['detail']['seq']
        self.apply('record_external', **identity, **dict(data, details=dict(data['details'], upper_minor=2100)))
        rejection = dict(reason='zamietnuté', effective_us=START + 1, evidence=proof('rejected'))
        self.apply('record_external', **identity, **dict(data, submission='rejected', details=rejection))
        fixed = self.correct(0, seq, dict(data['details'], reason='opravené'))
        self.assertEqual(fixed['detail']['replayed'], 2)
        ticket, = self.detail()['tickets']
        self.assertEqual((ticket['submission'], ticket['hold_minor'], ticket['upper_minor']), ('rejected', 0, 2100))

    def test_loss_part_requires_distinct_receipt_on_same_ticket(self):
        self.external()
        loss = decision(1000)
        self.apply('decision', **loss)
        with self.assertRaises(BetError) as err:
            self.apply('decision', **loss)
        self.assertEqual(err.exception.code, 'external_conflict')
        self.blocked()
        self.apply('decision', **dict(loss, evidence=proof('second-part')))
        self.close_operation()

    def test_reopened_loss_cannot_reuse_another_parts_receipt(self):
        credit = self.external_split()
        void = next(d for d in self.detail()['tickets'][0]['decisions'] if d['result'] == 'void')
        loss = decision(1200, reopens_seq=credit, debit_minor=1200, debited_us=START + 3, decided_us=START + 3)
        before = self.book.read('audit')
        with self.assertRaises(BetError) as err:
            self.apply('decision', **dict(loss, evidence=proof('first-loss')))
        self.assertEqual(err.exception.code, 'external_conflict')
        self.assertTrue(self.book.read('audit') == before)
        cmd = self.command('decision', **loss)
        reopened = self.book.apply('owner', cmd)['detail']
        self.assertTrue(reopened['credited'])
        self.assertTrue(self.book.apply('owner', cmd)['duplicate'])
        self.correct(0, reopened['seq'], dict(loss, decided_us=START + 4))
        # Replaying the same loss after a credit correction remaps reopens_seq.
        self.correct(0, credit, dict(decision_seq=void['seq'], cost_minor=1200, gross_minor=1200, fee_minor=0,
                                     credited_us=START + 2, evidence=proof('refund')))
        current = self.detail()['tickets'][0]['decisions']
        self.assertEqual(len(current), 2)
        self.assertTrue(all(d['result'] == 'lost' and d['credited'] for d in current))
        self.assertNotEqual(current[-1]['reopens_seq'], credit)
        self.close_operation()

    def test_partial_reopen_cannot_claim_another_loss_reference_on_correction(self):
        credit = self.external_split()
        debit = decision(1200, reopens_seq=credit, debit_minor=500, debited_us=START + 3, decided_us=START + 3)
        with self.assertRaises(BetError) as err:
            self.apply('decision', **dict(debit, evidence=proof('first-loss')))
        self.assertEqual(err.exception.code, 'external_conflict')
        pending = self.apply('decision', **debit)['detail']
        before = self.book.read('audit')
        with self.assertRaises(BetError) as err:
            self.correct(0, pending['seq'], dict(debit, debit_minor=1200, evidence=proof('first-loss')))
        self.assertEqual(err.exception.code, 'external_conflict')
        self.assertTrue(self.book.read('audit') == before)
        self.blocked()
        self.correct(0, pending['seq'], dict(debit, debit_minor=1200))
        self.resolve('reopen_partial')
        self.close_operation()

    def test_correction_cannot_move_a_loss_receipt_to_a_different_credit(self):
        self.external()
        credits = []
        for ref in ('first', 'second'):
            seq = self.apply('decision', **decision(1000, 'void'))['detail']['seq']
            credits.append(self.apply('credit', decision_seq=seq, cost_minor=1000, gross_minor=1000,
                                      fee_minor=0, credited_us=START + 2, evidence=proof(ref))['detail']['seq'])
        loss = decision(1000, reopens_seq=credits[0], debit_minor=1000, debited_us=START + 3, decided_us=START + 3)
        seq = self.apply('decision', **loss)['detail']['seq']
        before = self.book.read('audit')
        with self.assertRaises(BetError) as err:
            self.correct(0, seq, dict(loss, reopens_seq=credits[1]))
        self.assertEqual(err.exception.code, 'external_conflict')
        self.assertTrue(self.book.read('audit') == before)
        self.correct(0, seq, dict(loss, decided_us=START + 4))
        self.close_operation()

    def test_credit_reference_stays_reserved_after_explicit_replacement(self):
        credit = self.external_split()
        ticket, = self.detail()['tickets']
        seq = next(d['seq'] for d in ticket['decisions'] if d['result'] == 'void')
        replacement = dict(decision_seq=seq, cost_minor=1200, gross_minor=1200, fee_minor=0,
                           credited_us=START + 2, evidence=proof('corrected-refund'))
        self.correct(0, credit, replacement)
        with self.assertRaises(BetError) as err:
            self.apply('cash', account=ticket['account'], kind='deposit', amount_minor=1200,
                       effective_us=START + 2, evidence=proof('refund'))
        self.assertEqual(err.exception.code, 'external_conflict')
        self.close_operation()

    def test_correction_cannot_assign_another_loss_to_the_same_receipt_part(self):
        self.external()
        self.apply('decision', **decision(1000))
        pending = self.apply('decision', **dict(decision(1000, 'void'), evidence=proof('second-part')))['detail']
        with self.assertRaises(BetError) as err:
            self.correct(0, pending['seq'], decision(1000))
        self.assertEqual(err.exception.code, 'external_conflict')
        self.blocked()
        self.correct(0, pending['seq'], dict(decision(1000), evidence=proof('second-part')))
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


class ImplicitCloseTests(unittest.TestCase):
    """Zápis na druhej nohe nesmie uvoľniť identitu spornej operácie."""

    def scanner(self, *, intent_b=False):
        from .tests_bettracker_flow import Flow

        f = Flow(Path(self.enterContext(tempfile.TemporaryDirectory())), t0=1_750_000_000)
        self.addCleanup(f.co.close)
        f.ready()
        a, b = f.detail()['tickets']
        f.accept(0, a['planned_minor'], a['planned_odds'])
        if intent_b:
            f.refresh(12)  # Snímka potvrdzuje B až po prijatí A.
            proposal = f.act('continuation')
            f.act('intent', 1, consent_hash=f.consent, declared_minor=b['planned_minor'],
                  declared_odds=b['planned_odds'], continuation_hash=proposal['continuation_hash'])
        return f

    def settle(self, f, i, result='refunded'):
        cost = f.detail()['tickets'][i]['planned_minor']
        d = f.act('decision', i, result=result, cost_minor=cost, decided_us=f.clock.us(),
                  evidence=f.evidence(f'decision-{i}'))
        if result == 'refunded':
            f.act('credit', i, decision_seq=d['seq'], cost_minor=cost, gross_minor=cost, fee_minor=0,
                  credited_us=f.clock.us(), evidence=f.evidence(f'credit-{i}'))

    def stale(self, f, sub='not_submitted'):
        from .redesign.bettracker_journal import verify

        # Iba projekcia A; pôvodné udalosti, obrat a vyrovnanie ostávajú.
        with f.co.store.locked(write=True) as db:
            db.execute('UPDATE tickets SET submission=? WHERE op=? AND ordinal=0', (sub, f.op))
            verify(db)
        a, b = f.detail()['tickets']
        self.assertTrue(a['submission_conflict'])
        self.assertFalse(a['reviews'] or a['hold_minor'] or b['submission_conflict'])

    def no_b(self, f):
        f.act('not_submitted', 1, reason='nepodané', effective_us=f.clock.us(), evidence=f.evidence('B'))

    def protected(self, f):
        op = f.detail()
        self.assertNotIn('close', op['allowed_actions'])
        tid = op['tickets'][0]['id']
        alert, = [a for a in f.co.read('overview', {})['alerts'] if a['ticket_id'] == tid]
        self.assertTrue(alert['submission_conflict'] and alert['severity'] == 'critical')
        self.assertEqual(f.co.read('attribution', {'op': f.op})['items'][0]['status'], 'unsettled')
        f.refresh()
        f.op = None
        try:
            with self.assertRaises(BetError) as err:
                f.act('select', **f.selection)
            self.assertEqual((err.exception.status, err.exception.code), (409, 'external_conflict'))
        finally:
            f.op = op['id']
        self.assertEqual(op['state'], 'recovery_required')
        self.assertIsNone(op['closed_us'])

    def test_last_sibling_review_preserves_identity_and_pinned_conflict(self):
        for sub in ('not_submitted', 'rejected'):
            with self.subTest(sub=sub):
                f = self.scanner()
                f.act('unknown', 1, reason='kontrola', effective_us=f.clock.us(), evidence=f.evidence('check'),
                      upper_minor=f.detail()['tickets'][1]['planned_minor'])
                self.no_b(f)
                self.settle(f, 0)
                before = f.co.read('overview', {})['last_seq']
                self.stale(f, sub)
                review, = f.detail()['reviews']
                self.assertFalse(review['resolution_blocked'])
                f.act('resolve_review', 1, review=review['id'], reason='overené', evidence=f.evidence('ok'))
                self.assertFalse(f.detail()['reviews'])
                self.protected(f)
                pin = f.co.read('overview', {})['last_seq']
                f.act('stop', reason='kontrola')
                for seq, disputed in ((before, False), (pin, True)):
                    op, = f.co.read('operations', {'id': f.op, 'as_of_seq': seq})['items']
                    self.assertEqual((op['state'], op['closed_us']), ('recovery_required', None))
                    self.assertFalse(op['allowed_actions'])
                    self.assertEqual(bool(op['reviews']), not disputed)
                    self.assertEqual(op['tickets'][0]['submission'], 'accepted')
                    self.assertEqual(bool(op['tickets'][0].get('submission_conflict')), disputed)
                item, = f.co.read('attribution', {'op': f.op, 'as_of_seq': pin})['items']
                self.assertEqual(item['status'], 'unsettled')
                self.assertIsNone(item['final_pnl_minor'])

    def test_not_submitted_releases_only_sibling(self):
        f = self.scanner()
        self.settle(f, 0)
        self.stale(f)
        self.no_b(f)
        self.assertFalse(f.detail()['tickets'][1]['hold_minor'])
        self.protected(f)

    def test_resume_requires_consistency_even_without_open_review(self):
        f = self.scanner()
        self.no_b(f)
        self.settle(f, 0)
        self.stale(f)
        self.assertFalse(f.detail()['reviews'])
        f.act('stop', reason='kontrola')
        cmd = f.cmd('resume', reason='overené')
        with self.assertRaises(BetError) as err:
            f.co.command(cmd)
        self.assertEqual((err.exception.status, err.exception.code), (409, 'invalid_transition'))
        self.assertTrue(f.co.read('overview', {})['stopped'])
        with f.co.store.locked(write=True) as db:
            db.execute("UPDATE tickets SET submission='accepted' WHERE op=? AND ordinal=0", (f.op,))
        self.assertFalse(f.co.command(cmd)['detail']['stopped'])

    def test_sibling_uncertainty_remains_visible_through_recovery(self):
        f = self.scanner(intent_b=True)
        self.settle(f, 0)
        self.stale(f)
        f.act('submitted', 1, submitted_us=f.clock.us())
        self.assertEqual(f.detail()['state'], 'submitting')
        f.co.recover(f.clock.us(), startup=True)
        self.assertEqual(f.detail()['state'], 'submission_unknown')
        self.assertTrue(f.detail()['tickets'][1]['hold_minor'])
        self.assertIn('accept', f.detail()['allowed_actions'])

    def test_sibling_settlement_does_not_finalize_disputed_operation(self):
        for first, second in (('lost', 'lost'), ('refunded', 'refunded'), ('refunded', 'lost')):
            with self.subTest(first=first, second=second):
                f = self.scanner(intent_b=True)
                b = f.detail()['tickets'][1]
                f.accept(1, b['planned_minor'], b['planned_odds'])
                self.settle(f, 0, first)
                self.stale(f)
                self.settle(f, 1, second)
                self.assertEqual(f.detail()['tickets'][1]['result'], second)
                self.protected(f)

    def test_matched_statement_cannot_abandon_operation(self):
        import base64
        import uuid
        from datetime import datetime
        from zoneinfo import ZoneInfo

        for action, count in (('acknowledge_match', 'acknowledged'), ('ignore', 'ignored')):
            with self.subTest(action=action):
                f = self.scanner()
                self.no_b(f)
                self.settle(f, 0)
                before = f.co.read('overview', {})['last_seq']
                self.stale(f)
                a = f.detail()['tickets'][0]
                when = datetime.fromtimestamp(f.clock(), ZoneInfo('Europe/Bratislava'))
                stake = a['planned_minor']
                csv = (f"ticket_id;datum;vklad;kurz;stav\n{a['external_id']};{when:%d.%m.%Y %H:%M:%S};"
                       f"{stake//100},{stake%100:02d};{a['planned_odds']};void\n")
                data = dict(bookmaker='tipos', account=a['account'], filename='fixture.csv',
                            content_base64=base64.b64encode(csv.encode()).decode())
                preview = f.co.statement_preview(data)
                row, = preview['rows']
                self.assertEqual(row['ledger_match']['ticket_id'], a['id'])
                selection = dict(row_id=row['row_id'], action=action)
                reply = f.co.statement_confirm(dict(data, selections=[selection], preview_id=preview['preview_id'],
                                                    confirmed=True, request_id=str(uuid.uuid4())))
                self.assertEqual(reply['applied'][count], 1)
                self.protected(f)
                f.act('stop', reason='kontrola')
                for seq, status in ((before, 'settled'), (reply['last_seq'], 'unsettled')):
                    item, = f.co.read('attribution', {'op': f.op, 'as_of_seq': seq})['items']
                    self.assertEqual(item['status'], status)

    def test_sibling_legacy_exclusion_checks_even_zero_turnover(self):
        from .tests_bettracker_history import _cmd, _legacy_resolution, _pending_legacy, _ticket_detail

        for conflict in (False, True):
            with self.subTest(conflict=conflict):
                root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
                book = self.enterContext(Ledger(_pending_legacy(root, NOW), now=lambda: NOW))
                op = book.read('operations')['items'][0]['id']
                a, b = _ticket_detail(book, op)['tickets']
                data = _legacy_resolution('legacy_exclude', NOW)
                _cmd(book, 'legacy_exclude', data, op=op, ticket=a['id'])
                if conflict:
                    with book.locked(write=True) as db:
                        db.execute("UPDATE legacy_map SET status='confirmed' WHERE ticket=?", (a['id'],))
                        self.assertFalse(db.execute('SELECT SUM(turnover) FROM entries WHERE ticket=?',
                                                    (a['id'],)).fetchone()[0])
                _cmd(book, 'legacy_exclude', data, op=op, ticket=b['id'])
                detail = _ticket_detail(book, op)
                self.assertEqual(detail['tickets'][1]['legacy_status'], 'excluded')
                self.assertEqual(detail['state'], 'recovery_required' if conflict else 'abandoned')
                self.assertEqual(detail['closed_us'] is None, conflict)


if __name__ == '__main__':
    unittest.main()
