"""Účtovné hranice na izolovanej knihe v2, cez verejné príkazy."""
import base64
import unittest
import uuid

from .bettracker import Coordinator
from .redesign import bettracker_statements as statements
from .redesign.bettracker_readiness import readiness_report
from .redesign.bettracker_store import BetError
from .redesign.tests_bettracker_accounts import (
    NOW, TODAY, _MOVE, _OPENING, _adjustment, _cash_ledger, _check_cash, _command,
    _empty_ledger, _statement, ev,
)


def money(amount):
    units, cents = divmod(amount, 100)
    return f'{units}.{cents:02}'


class AccountingTests(unittest.TestCase):
    def setUp(self):
        self.ledger = self.enterContext(_cash_ledger())
        self.book = self.account()['book']

    def account(self):
        return self.ledger.read('overview')['accounts'][0]

    def apply(self, action, **data):
        return self.ledger.apply('owner', _command(self.ledger, action, **data))['detail']

    def match(self, amount=_OPENING):
        self.assertTrue(self.apply('reconcile', statement_minor=amount, observed_us=TODAY,
                                   evidence=ev('statement'), reason='výpis')['matched'])

    def deposit(self, when=TODAY, ref='deposit'):
        return dict(kind='deposit', amount_minor=_MOVE, effective_us=when, evidence=ev(ref))

    def balance_preview(self, *observations, now=NOW):
        lines = ['date;type;balance']
        for timestamp, amount in observations:
            lines.append(f'{timestamp};balance;{money(amount)}')
        raw = ('\n'.join(lines) + '\n').encode()
        parsed = statements.parse_statement_bytes(raw, 'statement.csv', bookmaker=self.book)
        self.assertTrue(all(row['parse_ok'] for row in parsed['rows']))
        preview = statements.preview_statement_reconciliation(
            self.ledger, bookmaker=self.book, rows=parsed, now_us=now)
        return raw, preview

    def test_conflicting_observations_cannot_mask_prior_mismatch(self):
        review = _statement(self.ledger)['review']
        before = self.ledger.read('audit')
        tomorrow = NOW + 86_400_000_000  # The date-only observation covers the whole local day.
        for stamp in ('2026-12-14', '2026-12-14 09:00'):
            raw, preview = self.balance_preview((stamp, _OPENING), (stamp, _OPENING + _MOVE), now=tomorrow)
            with self.subTest(stamp=stamp, step='preview'):
                self.assertEqual(len(preview['balance_snapshots']), 0)
                self.assertIn('conflicting_balance_snapshots', preview['warnings'])
            for idx, item in enumerate(preview['rows']):
                with self.subTest(stamp=stamp, row=idx):
                    with self.assertRaises(BetError) as err:
                        statements.confirm_statement_bytes(
                            self.ledger, raw_bytes=raw, filename='statement.csv', bookmaker=self.book,
                            preview_id=preview['preview_id'], selections=[], now_us=tomorrow,
                            confirm_balance_reconcile={'confirmed': True, 'row_id': item['row_id']})
                    self.assertEqual(err.exception.status, 422)
        self.assertIsNone(self.account()['reconciled_us'])
        with self.ledger.locked() as db:
            self.assertIsNone(db.execute('SELECT resolved_seq FROM reviews WHERE id=?', (review,)).fetchone()[0])
        self.assertTrue(self.ledger.read('audit') == before)

    def test_confirmation_rechecks_all_observations_even_if_snapshot_is_hidden(self):
        stamp = '2026-12-14 09:00'
        _, single = self.balance_preview((stamp, _OPENING))
        _, preview = self.balance_preview((stamp, _OPENING), ('2026-12-14T08:00:00Z', _OPENING + _MOVE))
        # A stale preview exposes just the matching snapshot. Both source rows are still present.
        preview['balance_snapshots'] = single['balance_snapshots']
        preview['preview_id'] = statements.compute_preview_id(preview)
        for choice in (dict(row_id=preview['rows'][0]['row_id']),
                       dict(observed_us=TODAY, statement_minor=_OPENING)):
            with self.subTest(row='row_id' in choice):
                with self.assertRaises(BetError) as err:
                    statements.apply_statement_confirmation(self.ledger, preview=preview, selections=[],
                        confirm_balance_reconcile=dict(confirmed=True, **choice))
                self.assertEqual(err.exception.status, 422)
        self.assertIsNone(self.account()['reconciled_us'])

    def test_consistent_observations_still_confirm_at_an_uncontested_time(self):
        _statement(self.ledger)
        stamp, later = '2026-12-14 09:00', '2026-12-14 09:01'
        raw, preview = self.balance_preview((stamp, _OPENING), (later, _OPENING),
                                            (stamp, _OPENING + _MOVE), (later, _OPENING))
        self.assertEqual([s['row_id'] for s in preview['balance_snapshots']],
                         [preview['rows'][i]['row_id'] for i in (1, 3)])
        choice = {'confirmed': True, 'row_id': preview['rows'][3]['row_id']}
        result = statements.confirm_statement_bytes(
            self.ledger, raw_bytes=raw, filename='statement.csv', bookmaker=self.book,
            preview_id=preview['preview_id'], selections=[], confirm_balance_reconcile=choice)
        self.assertTrue(result['balance_reconcile']['matched'])
        self.assertEqual(self.account()['reconciled_us'], TODAY + 60_000_000)

    def test_foreign_or_invalid_snapshot_cannot_resolve_mismatch(self):
        other = 'nike' if self.book != 'nike' else 'fortuna'
        amount = money(_OPENING)
        for book, currency, value, stake in (
                (other, 'EUR', amount, ''), ('unknown-book', 'EUR', amount, ''),
                (self.book, 'USD', amount, ''), (self.book, 'EUR', amount + ' USD', ''),
                (self.book, 'EUR', amount, 'invalid')):
            with self.subTest(book=book, currency=currency, embedded=value != amount, invalid=bool(stake)), \
                    _cash_ledger() as ledger:
                review = _statement(ledger)['review']
                raw = ('date;type;balance;bookmaker;currency;stake\n'
                       f'2026-12-14 09:00;balance;{value};{book};{currency};{stake}\n').encode()
                parsed = statements.parse_statement_bytes(raw, 'statement.csv', bookmaker=self.book)
                preview = statements.preview_statement_reconciliation(ledger, bookmaker=self.book, rows=parsed)
                with self.assertRaises(BetError) as err:
                    statements.confirm_statement_bytes(
                        ledger, raw_bytes=raw, filename='statement.csv', bookmaker=self.book,
                        preview_id=preview['preview_id'], selections=[], confirm_balance_reconcile={
                            'confirmed': True, 'row_id': parsed['rows'][0]['row_id']})
                self.assertEqual(err.exception.status, 422)
                self.assertEqual(len(preview['balance_snapshots']), 0)
                self.assertIsNone(ledger.read('overview')['accounts'][0]['reconciled_us'])
                with ledger.locked() as db:
                    self.assertIsNone(db.execute('SELECT resolved_seq FROM reviews WHERE id=?', (review,)).fetchone()[0])

    def test_snapshot_origin_rechecked_even_with_recomputed_preview_id(self):
        _, preview = self.balance_preview(('2026-12-14 09:00', _OPENING))
        row = preview['rows'][0]['statement']
        for key, wrong in [('currency', 'USD'), ('scale', 3), ('parse_ok', False), ('timestamp_us', TODAY - 1)]:
            with self.subTest(key=key):
                original = row[key]
                row[key] = wrong
                preview['preview_id'] = statements.compute_preview_id(preview)
                with self.assertRaises(BetError):
                    statements.apply_statement_confirmation(self.ledger, preview=preview, selections=[],
                        confirm_balance_reconcile={'confirmed': True, 'row_id': row['row_id']})
                row[key] = original

    def test_conflicting_columns_cannot_silently_select_first_receipt(self):
        for field, a, b in [('bookmaker', self.book, 'other'), ('currency', 'EUR', 'USD'),
                            ('date', '2026-12-14 08:00', '2026-12-14 09:00')]:
            with self.subTest(field=field):
                raw = (f'{field};{field};type;balance;date\n'
                       f'{a};{b};balance;{money(_OPENING)};2026-12-14 09:00\n').encode()
                parsed = statements.parse_statement_bytes(raw, 'statement.csv', bookmaker=self.book)
                preview = statements.preview_statement_reconciliation(self.ledger, bookmaker=self.book, rows=parsed)
                self.assertEqual(len(preview['balance_snapshots']), 0)

    def test_foreign_currency_cannot_match_same_cashflow_amount(self):
        self.apply('cash', **self.deposit())
        raw = ('ticket_id;date;type;amount;currency\n'
               f'deposit;2026-12-14 09:00;deposit;{money(_MOVE)};USD\n').encode()
        parsed = statements.parse_statement_bytes(raw, 'statement.csv', bookmaker=self.book)
        preview = statements.preview_statement_reconciliation(self.ledger, bookmaker=self.book, rows=parsed)
        self.assertEqual(preview['rows'][0]['classification'], 'unmatched_statement')

    def test_ambiguous_account_and_future_observation_have_no_snapshot(self):
        raw, _ = self.balance_preview(('2026-12-14 09:00', _OPENING), ('2026-12-14 13:00', _OPENING))
        parsed = statements.parse_statement_bytes(raw, 'statement.csv', bookmaker=self.book)
        self.apply('account', book=self.book, alias='other', currency='EUR', scale=2)
        preview = statements.preview_statement_reconciliation(self.ledger, bookmaker=self.book, rows=parsed)
        self.assertEqual(len(preview['balance_snapshots']), 0)
        preview = statements.preview_statement_reconciliation(self.ledger, bookmaker=self.book, rows=parsed,
                                                               account_id=self.account()['id'])
        self.assertEqual(len(preview['balance_snapshots']), 1)

    def test_manual_observation_is_not_attributed_to_a_file_row(self):
        _, preview = self.balance_preview(('2026-12-14 09:00', _OPENING))
        result = statements.apply_statement_confirmation(self.ledger, preview=preview, selections=[],
            confirm_balance_reconcile={'confirmed': True, 'observed_us': TODAY, 'statement_minor': _OPENING})
        self.assertTrue(result['balance_reconcile']['matched'])
        with self.ledger.locked() as db:
            row = db.execute("SELECT json_extract(data,'$.source'),json_extract(evidence,'$.sha256') "
                             "FROM events WHERE kind='reconcile'").fetchone()
            self.assertEqual(tuple(row), ('manual', None))

    def test_non_eur_scale_used_by_preview_and_confirmation(self):
        with _empty_ledger() as ledger:
            account = ledger.apply('owner', _command(ledger, 'account', book=self.book, currency='USD',
                                                      scale=3, alias='test'))['detail']['account']
            ledger.apply('owner', _command(ledger, 'cash', kind='opening', amount_minor=_OPENING,
                                           effective_us=TODAY, evidence=ev('opening')))
            units, fraction = divmod(_OPENING, 1000)
            raw = f'date;type;balance\n2026-12-14 09:00;balance;{units}.{fraction:03}\n'.encode()
            payload = dict(content_base64=base64.b64encode(raw).decode(), bookmaker=self.book,
                           filename='statement.csv', account=account, currency='USD')
            coordinator = Coordinator(ledger, None, None, None, lambda: NOW)
            preview = coordinator.statement_preview(payload)
            snap, = preview['balance_snapshots']
            self.assertTrue(snap['matched'])
            result = coordinator.statement_confirm(dict(
                payload, request_id=str(uuid.uuid4()), confirmed=True, selections=[], preview_id=preview['preview_id'],
                confirm_balance_reconcile={'confirmed': True, 'row_id': snap['row_id']}))
            self.assertTrue(result['balance_reconcile']['matched'])

    def test_backdated_cash_invalidates_at_inclusive_boundary(self):
        for offset in (-1, 0, 1):
            with self.subTest(offset=offset), _cash_ledger() as ledger:
                ledger.apply('owner', _command(ledger, 'reconcile', statement_minor=_OPENING, observed_us=TODAY,
                                               evidence=ev('statement'), reason='výpis'))
                ledger.apply('owner', _command(ledger, 'cash', **self.deposit(TODAY + offset)))
                self.assertEqual(ledger.read('overview')['accounts'][0]['reconciled_us'],
                                 TODAY if offset > 0 else None)
                self.assertEqual(len(ledger.read('audit', {'kind': 'reconcile'})['items']), 1)

    def test_correction_net_at_observation_and_crossing_boundary(self):
        self.apply('cash', **self.deposit(TODAY - 1))
        target = self.ledger.read('audit', {'kind': 'cash'})['items'][0]['seq']
        self.match(_OPENING + _MOVE)
        for offset in (0, 1):
            self.apply('correct', target_seq=target, reason='čas', evidence=ev('correction'),
                       replacement=self.deposit(TODAY + offset))
            self.assertEqual(self.account()['reconciled_us'], TODAY if offset == 0 else None)
        self.match()

    def test_future_reconciliation_is_not_fresh_after_clock_rollback(self):
        self.match()
        with self.ledger.locked() as db:
            row, = readiness_report(db, TODAY - 1, False)['accounts_readiness']
        self.assertFalse(row['statement_fresh'])

    def test_adjustment_cannot_be_rebound_to_another_review(self):
        review = _statement(self.ledger)['review']
        self.ledger.apply('owner', _adjustment(self.ledger, review, 'adjust'))
        seq = self.ledger.read('audit', {'kind': 'adjust'})['items'][0]['seq']
        before = self.ledger.read('audit')
        with self.assertRaises(BetError) as err:
            self.apply('correct', target_seq=seq, reason='storno', evidence=ev('void'),
                       replacement=dict(review=str(uuid.uuid4()), difference_minor=0, reason='storno'))
        self.assertEqual(err.exception.status, 409)
        self.assertTrue(before == self.ledger.read('audit'))

    def test_correction_proof_does_not_release_original_deposit_reference(self):
        original = _command(self.ledger, 'cash', **self.deposit())
        self.ledger.apply('owner', original)
        target = self.ledger.read('audit', {'kind': 'cash'})['items'][0]['seq']
        corrected = dict(kind='deposit', amount_minor=2 * _MOVE, effective_us=TODAY)
        self.apply('correct', target_seq=target, reason='suma', replacement=corrected, evidence=ev('correction'))
        self.assertTrue(self.ledger.apply('owner', original)['duplicate'])
        with self.assertRaises(BetError) as err:
            self.ledger.apply('owner', dict(original, data=dict(original['data'], amount_minor=2 * _MOVE)))
        self.assertEqual(err.exception.code, 'idempotency_conflict')
        with self.assertRaises(BetError) as err:
            self.apply('cash', **self.deposit())
        self.assertEqual(err.exception.code, 'external_conflict')
        self.assertTrue(self.apply('cash', **corrected, evidence=ev('deposit'))['duplicate'])
        self.apply('correct', target_seq=target, reason='referencia', evidence=ev('amendment'),
                   replacement=dict(corrected, evidence=ev('new-reference')))
        self.assertTrue(self.apply('cash', **corrected, evidence=ev('new-reference'))['duplicate'])
        with self.assertRaises(BetError):
            self.apply('cash', **self.deposit())
        self.apply('cash', **self.deposit(ref='other'))
        other = self.ledger.read('audit', {'kind': 'cash'})['items'][0]['seq']
        with self.assertRaises(BetError):
            self.apply('correct', target_seq=other, reason='referencia', replacement=self.deposit(),
                       evidence=ev('amendment'))
        _check_cash(self.ledger, _OPENING + 3 * _MOVE)


if __name__ == '__main__':
    unittest.main()
