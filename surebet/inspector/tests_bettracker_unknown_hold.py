"""V2: účtovné pohyby neistého pokusu, opravy a ďalšia rezervácia."""
import os
import tempfile
import unittest
from contextlib import contextmanager
from copy import copy
from unittest.mock import patch

from .allocation import exposure
from .redesign import bettracker_journal as journal
from .redesign.bettracker_bankroll import op_worst_case_exposure
from .redesign.bettracker_policy import _active_other_holds
from .redesign.bettracker_store import Ledger, _json
from .redesign.tests_bettracker import _expect
from .redesign.tests_bettracker_accounts import NOW
from .redesign.tests_bettracker_daily_policy import owner_policy
from .tests_bettracker_flow import Flow
from .tests_bettracker_v2 import configure


@contextmanager
def external(*, limit=4, **amounts):
    with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ, owner_policy(tmp, daily_cap=21, daily_limit=limit)):
        f = Flow(tmp, t0=NOW // 1_000_000)
        try:
            account = configure(f.co.store, 'fortuna', NOW)
            fact = f.act('record_external', account=account, submission='unknown',
                         snapshot=dict(sport='tennis', home='X', away='Y', event_id='other',
                                       canonical_market='winner'),
                         native=dict(bookmaker='fortuna', source='prematch', fixture='other',
                                     market_id='m', selection_id='s', outcome='home', description='test'),
                         details=dict(reason='pending', effective_us=NOW, evidence=f.evidence('pending'),
                                      **amounts))
            f.op = fact['op']
            yield f
        finally:
            f.co.close()


def select(f):
    other = copy(f)
    other.op = None
    other.op = other.act('select', **other.selection)['op']
    return other


def quote(other):
    other.act('quote', accounts=other.accounts, stakes_minor=[500, 550], budget_minor=1050, order=[0, 1])
    return other


def reserve(f):
    plan = f.detail()['plans'][0]
    return f.act('reserve', rev=plan['rev'], consent_hash=plan['consent_hash'])


def submit(f, amount):
    return f.cmd('submitted', 0, submitted_us=NOW - 1, attempted_minor=amount)


def correct(f, seq, **replacement):
    return f.cmd('correct', 0, target_seq=seq, reason='verified', replacement=replacement,
                 evidence=f.evidence('amend'))


def attach(f, state, *, native=None, **details):
    op = f.detail()
    t = op['tickets'][0]
    return f.act('record_external', 0, account=t['account'], snapshot=op['snapshot'],
                 native=native or t['native'], submission=state,
                 details=dict(details, evidence=f.evidence('attached')))


def at(f, seq):
    return f.co.read('audit', dict(as_of_seq=seq, limit=1))['items'][0]


def check_entry(event, held, *, cash=0, opened=0, turnover=0, settled=0):
    expected = (cash, held, opened, turnover, settled, 0)
    assert len(event['entries']) == int(any(expected))
    for row in event['entries']:
        assert row['seq'] == event['seq'] and row['ticket'] == event['ticket'] and row['line'] == 1
        assert tuple(row[k] for k in ('cash', 'held', 'open_cost', 'turnover', 'settled_cost', 'pnl')) == expected


def check_pin(f, seq, held, attempted, state='unknown'):
    tid = f.detail()['tickets'][0]['id']
    op = f.co.read('operations', dict(id=f.op, as_of_seq=seq))['items'][0]
    ticket = f.co.read('tickets', dict(id=tid, as_of_seq=seq))['items'][0]
    assert ticket['submission'] == op['tickets'][0]['submission'] == state
    assert ticket['attempted_minor'] == op['tickets'][0]['attempted_minor'] == attempted
    assert ticket['hold_minor'] == op['tickets'][0]['hold_minor'] == held
    assert op['exposure']['hold_minor'] == sum(t['hold_minor'] for t in op['tickets'])
    assert ticket['op_version'] == op['version']
    bankroll = f.co.read('bankroll', dict(as_of_seq=seq))['by_currency'][0]
    with f.co.store.locked() as db:
        assert db.execute('SELECT COALESCE(SUM(held),0) FROM entries WHERE ticket=? AND seq<=?',
                          (tid, seq)).fetchone()[0] == held
        cash, total = db.execute('SELECT SUM(cash), SUM(held) FROM entries WHERE seq<=?', (seq,)).fetchone()
        assert bankroll['held_minor'] == total and bankroll['available_minor'] == cash - total
        journal.verify(db)
    return op


def check_attempt(f, pin, stamp, amount, held, upper, state='unknown'):
    op = check_pin(f, pin, held, amount, state)
    ticket = op['tickets'][0]
    listed = f.co.read('tickets', dict(id=ticket['id'], as_of_seq=pin))['items'][0]
    for row in (ticket, listed, listed['attempts'][0]):
        assert (row['submitted_us'], row['attempted_minor'], row['upper_minor']) == (stamp, amount, upper)
    if pin == f.co.read('overview', {})['last_seq']:
        with f.co.store.locked() as db:
            row = db.execute('SELECT t.submitted_us,a.submitted_us,a.attempted_minor,a.upper_minor '
                             'FROM tickets t JOIN attempts a ON a.ticket=t.id WHERE t.id=?',
                             (ticket['id'],)).fetchone()
            assert tuple(row) == (stamp, stamp, amount, upper)
    return op['exposure']


def old_submission(f, cmd):
    """Reproduce the v2 writer before the fix: a real fact and reply, no held entry."""
    store = f.co.store
    digest, prior = store.lookup('owner', cmd)
    assert prior is None
    with store.locked(write=True) as db:
        tx = journal.Transaction(db, 'owner', cmd, NOW)
        data = cmd['data']
        tx.preflight(data)
        seq = tx.event('submitted', data, op=tx.op, ticket=tx.ticket, account=tx.account,
                       effective_us=data['submitted_us'])
        db.execute('UPDATE attempts SET submitted_us=?,attempted_minor=COALESCE(attempted_minor,?) WHERE ticket=?',
                   (data['submitted_us'], data['attempted_minor'], tx.ticket))
        db.execute('UPDATE tickets SET submitted_us=? WHERE id=?', (data['submitted_us'], tx.ticket))
        held = db.execute('SELECT COALESCE(SUM(held),0) FROM entries WHERE ticket=?', (tx.ticket,)).fetchone()[0]
        tx.finish()
        reply = store._reply(tx, dict(seq=seq, submitted_us=data['submitted_us'], hold_minor=held))
        db.execute('INSERT INTO commands VALUES(?,?,?,?,?)', (tx.request_id, 'owner', digest, NOW, _json(reply)))
    return reply


class UnknownHoldTests(unittest.TestCase):
    def test_conflict_never_becomes_a_hold_in_repeated_replay(self):
        with external(upper_minor=1040) as f:
            u = f.act('unknown', 0, effective_us=NOW, upper_minor=1041,
                      reason='pending', evidence=f.evidence('pending'))
            first = f.act('submitted', 0, submitted_us=NOW - 10, attempted_minor=1045)['seq']
            conflict = f.act('submitted', 0, submitted_us=NOW - 5, attempted_minor=1100)['seq']
            old = at(f, conflict)
            for target, replacement, amount, bound in (
                    (first, dict(submitted_us=NOW - 10, attempted_minor=1046), 1046, 1041),
                    (u['seq'], dict(effective_us=NOW, upper_minor=1042, reason='pending'), 1046, 1042),
                    (first, dict(submitted_us=NOW - 10, attempted_minor=1039), 1039, 1042)):
                cmd = correct(f, target, **replacement)
                reply = f.co.command(cmd)
                seq = reply['detail']['seq']
                assert reply['detail']['replayed'] == (1 if target == first else 2)
                replay = at(f, seq + reply['detail']['replayed'])
                assert replay['data'] == dict(old['data'], replays_seq=old['seq'])
                assert replay['evidence'] == old['evidence']
                check_entry(replay, 0)
                old = replay
                check_attempt(f, replay['seq'] - 1, NOW - 10, amount, max(amount, bound), bound)
                check_attempt(f, reply['summary']['last_seq'], NOW - 10, amount, max(amount, bound), bound)
                reviews = [r for r in f.detail()['reviews'] if r['reason'] == 'submitted_conflict']
                assert [r['opened_seq'] for r in reviews] == [conflict]
                with f.co.store.locked() as db:
                    assert _active_other_holds(db) == (1, max(amount, bound))
                assert f.co.command(cmd)['duplicate']
            check_attempt(f, conflict, NOW - 10, 1045, 1045, 1041)
            reserve(quote(select(f)))

    def test_conflict_and_equal_time_use_last_effective_amount_at_same_pin(self):
        for conflict in (True, False):
            with self.subTest(conflict=conflict), tempfile.TemporaryDirectory() as tmp:
                f = Flow(tmp)
                try:
                    f.ready()
                    stamp = f.clock.us()
                    h = f.detail()['tickets'][0]['planned_minor']
                    f.act('submitted', 0, submitted_us=stamp - 10, attempted_minor=h + 3)
                    f.act('submitted', 0, submitted_us=stamp - (5 if conflict else 10),
                          attempted_minor=h + (6 if conflict else 1))
                    amount = h + (3 if conflict else 1)
                    before = f.co.read('overview', {})['last_seq']
                    check_attempt(f, before, stamp - 10, amount, h, None, 'attempted')
                    f.act('unknown', 0, effective_us=stamp, upper_minor=h, reason='pending',
                          evidence=f.evidence('pending'))
                    pin = f.co.read('overview', {})['last_seq']
                    live = check_attempt(f, pin, stamp - 10, amount, h + 3, h)
                    f.act('reject', 0, reason='proof', effective_us=stamp, evidence=f.evidence('no'))
                    assert check_attempt(f, pin, stamp - 10, amount, h + 3, h) == live
                    check_attempt(f, before, stamp - 10, amount, h, None, 'attempted')
                    assert f.co.read('report', {})['totals_by_currency'][0]['rejected_volume_minor'] == amount
                finally:
                    f.co.close()

    def test_valid_submission_after_conflict_is_still_effective(self):
        with external(upper_minor=1040) as f:
            first = f.act('submitted', 0, submitted_us=NOW - 10, attempted_minor=1042)['seq']
            f.act('submitted', 0, submitted_us=NOW - 5, attempted_minor=1100)
            f.act('submitted', 0, submitted_us=NOW - 10, attempted_minor=1045)
            result = f.co.command(correct(f, first, submitted_us=NOW - 10, attempted_minor=1043))
            seq = result['detail']['seq']
            check_entry(at(f, seq + 1), 0)
            check_entry(at(f, seq + 2), 2)
            check_attempt(f, result['summary']['last_seq'], NOW - 10, 1045, 1045, 1040)

    def test_attached_accept_checks_corrected_time_and_copies(self):
        for external_accept in (True, False):
            with self.subTest(external=external_accept), external(upper_minor=1040) as f:
                seq = f.act('submitted', 0, submitted_us=NOW - 10, attempted_minor=1042)['seq']
                fields = dict(accepted_us=NOW - 5, accepted_minor=999, accepted_odds='2',
                              external_id='proof', submitted_us=NOW - 10, attempted_minor=1042)
                if external_accept:
                    fact = attach(f, 'accepted', **fields)
                else:
                    fact = f.act('accept', 0, **fields, evidence=f.evidence('manual'))
                old = at(f, fact['seq'])
                pin = f.co.read('overview', {})['last_seq']
                bad = correct(f, seq, submitted_us=NOW - 1, attempted_minor=1043)
                _expect(lambda: f.co.command(bad), 'invalid_request')
                assert f.co.read('overview', {})['last_seq'] == pin
                new = f.co.command(correct(f, seq, submitted_us=NOW - 7, attempted_minor=1043))
                replay = at(f, new['detail']['seq'] + 1)
                assert replay['data'] == dict(old['data'], replays_seq=fact['seq'],
                                              attempted_minor=1043, submitted_us=NOW - 7)
                assert replay['evidence'] == old['evidence']
                check_entry(replay, -1043, cash=-999, opened=999, turnover=999)
                check_attempt(f, pin, NOW - 10, 1042, 0, 1040, 'accepted')
                check_attempt(f, new['summary']['last_seq'], NOW - 7, 1043, 0, 1040, 'accepted')

    def test_attached_unknown_copies_and_conflicting_identity(self):
        for attempted in (1042, 1044):
            with self.subTest(attempted=attempted), external(upper_minor=1040) as f:
                seq = f.act('submitted', 0, submitted_us=NOW - 10, attempted_minor=1042)['seq']
                details = dict(reason='pending', effective_us=NOW, attempted_minor=attempted)
                wrong = dict(f.detail()['tickets'][0]['native'], selection_id='other')
                _expect(lambda: attach(f, 'unknown', native=wrong, **details), 'external_conflict')
                fact = attach(f, 'unknown', **details)
                before = at(f, fact['seq'])
                cmd = correct(f, seq, submitted_us=NOW - 10, attempted_minor=1039)
                if attempted != 1042:
                    _expect(lambda: f.co.command(cmd), 'external_conflict')
                    check_pin(f, fact['seq'], 1044, 1042)
                    continue
                reply = f.co.command(cmd)
                replay = at(f, reply['detail']['seq'] + 1)
                assert replay['data'] == dict(before['data'], attempted_minor=1039, replays_seq=fact['seq'])
                assert replay['evidence'] == before['evidence']
                check_entry(replay, 0)
                check_attempt(f, reply['summary']['last_seq'], NOW - 10, 1039, 1040, 1040)

    def test_correct_unknown_with_attempt_without_later_amount(self):
        with external(upper_minor=1040) as f:
            seq = f.act('unknown', 0, reason='pending', effective_us=NOW,
                        attempted_minor=1045, evidence=f.evidence('pending'))['seq']
            f.act('submitted', 0, submitted_us=NOW - 10)
            reply = f.co.command(correct(f, seq, reason='pending', effective_us=NOW, attempted_minor=1041))
            check_attempt(f, reply['summary']['last_seq'], NOW - 10, 1041, 1041, 1040)

    def test_attached_rejection_and_resolved_dispute_preserve_effective_attempt(self):
        with external(upper_minor=1040) as f:
            seq = f.act('submitted', 0, submitted_us=NOW - 10, attempted_minor=1042)['seq']
            f.act('submitted', 0, submitted_us=NOW - 5, attempted_minor=1100)
            dispute = next(r for r in f.detail()['reviews'] if r['reason'] == 'submitted_conflict')
            attach(f, 'rejected', effective_us=NOW, reason='no', attempted_minor=1042)
            f.act('resolve_review', 0, review=dispute['id'], reason='proof', evidence=f.evidence('no'))
            new = f.co.command(correct(f, seq, submitted_us=NOW - 10, attempted_minor=1043))
            replay = at(f, new['detail']['seq'] + 2)
            assert replay['data']['attempted_minor'] == 1043
            check_entry(replay, -1043)
            check_attempt(f, new['summary']['last_seq'], NOW - 10, 1043, 0, 1040, 'rejected')
            assert f.co.read('report', {})['totals_by_currency'][0]['rejected_volume_minor'] == 1043
            assert not any(r['reason'] == 'submitted_conflict' for r in f.detail()['reviews'])

    def test_unpriced_risk_includes_larger_attempt_and_single_void(self):
        with external(upper_minor=1040) as f:
            f.co.command(submit(f, 1042))
            op = f.detail()
            self.assertEqual(op['exposure']['worst_minor'], -1042)
            assert op['exposure']['bounded'] and op['exposure']['best_unbounded']
            assert op['tickets'][0]['upper_minor'] == 1040
            assert f.co.read('report', {})['totals_by_currency'][0]['unknown_volume_minor'] == 1040
            assert f.co.read('bankroll', {})['by_currency'][0]['worst_case_open_exposure_minor'] == 1042
            pair = [dict(op['tickets'][0], observed_minor=1000),
                    dict(submission='unknown', upper_minor=50, outcome='away')]
            assert exposure(pair)['void_worst_minor'] == -1042
            assert op_worst_case_exposure(pair)['void_worst_loss_minor'] == 1042

    def test_unreviewed_legacy_replay_keeps_imported_hold(self):
        from .redesign.bettracker_schema import migrate
        from .redesign.bettracker_store import BetStore
        from .redesign.tests_bettracker import _payload, _resolve, _ROWS

        with tempfile.TemporaryDirectory() as tmp:
            f = Flow(tmp, t0=NOW // 1_000_000)
            f.co.close()
            source = f.base / 'source.db'
            store = BetStore(str(source), now=lambda: 1_700_000_000., resolve=_resolve)
            stakes = (30., 31.5)
            for book in ('fortuna', 'tipsport'):
                store.set_available(book, sum(stakes))
            try:
                store.add_bet(_payload(key='pending-hold', stakes=stakes))
            finally:
                _ROWS.pop(('pending-hold', 123.), None)
            f.db = f.base / 'migrated.db'
            migrate(source, f.db, now=NOW)
            f.open()
            try:
                f.op = f.co.read('operations', {})['items'][0]['id']
                t = f.detail()['tickets'][0]
                hold = t['hold_minor']
                f.act('unknown', 0, reason='pending', effective_us=NOW, evidence=f.evidence('pending'))
                seq = f.act('submitted', 0, submitted_us=NOW - 1, attempted_minor=hold + 1)['seq']
                check_entry(at(f, seq), 0)
                fix = f.co.command(correct(f, seq, submitted_us=NOW - 1, attempted_minor=hold + 2))
                check_entry(at(f, fix['detail']['seq']), 0)
                ticket = f.detail()['tickets'][0]
                assert ticket['hold_minor'] == hold and ticket['hold_kind'] == 'legacy_unknown'
                with f.co.store.locked() as db:
                    assert _active_other_holds(db) == (0, 0)
            finally:
                f.co.close()

    def test_old_v2_live_projection_uses_facts_without_changing_reply(self):
        with external(upper_minor=1040, attempted_minor=1010) as f:
            cmd = submit(f, 1045)
            reply = old_submission(f, cmd)
            pin = reply['summary']['last_seq']
            live = check_pin(f, pin, 1040, 1045)
            assert live['exposure']['worst_minor'] == -1045
            with f.co.store.locked() as db:
                assert db.execute('SELECT attempted_minor FROM attempts WHERE ticket=?',
                                  (live['tickets'][0]['id'],)).fetchone()[0] == 1010
                assert _active_other_holds(db) == (1, 1045)
            f.act('reject', 0, reason='proof', effective_us=NOW, evidence=f.evidence('no'))
            assert check_pin(f, pin, 1040, 1045)['exposure'] == live['exposure']
            assert f.co.command(cmd) == dict(reply, duplicate=True, allowed_actions=[])

    def test_conflict_correction_does_not_replace_a_verified_attempt(self):
        with external(upper_minor=1040) as f:
            f.act('submitted', 0, submitted_us=NOW - 10, attempted_minor=1042)
            seq = f.act('submitted', 0, submitted_us=NOW - 5, attempted_minor=1100)['seq']
            fixed = f.co.command(correct(f, seq, submitted_us=NOW - 10, attempted_minor=1101))
            check_entry(at(f, fixed['detail']['seq']), 0)
            check_attempt(f, fixed['summary']['last_seq'], NOW - 10, 1042, 1042, 1040)
            assert [r['opened_seq'] for r in f.detail()['reviews'] if r['reason'] == 'submitted_conflict'] == [seq]

    def test_limit_at_quote_and_again_at_reserve(self):
        for when in ('quote', 'reserve'):
            for mode in ('direct', 'late', 'missing', 'corrected', 'equal', 'lower', 'unbounded'):
                with self.subTest(when=when, mode=mode):
                    count = mode == 'missing'
                    amounts = {} if mode in ('missing', 'unbounded') else dict(upper_minor=1050)
                    if mode == 'direct':
                        amounts['attempted_minor'] = 1051
                    with external(limit=2 if count else 4, **amounts) as f:
                        other = quote(select(f)) if when == 'reserve' and mode != 'direct' else None
                        n = dict(lower=1049, equal=1050, missing=1049, unbounded=1049).get(mode, 1051)
                        cmd = submit(f, 1049 if mode == 'corrected' else n)
                        r = f.co.command(cmd)
                        if mode == 'corrected':
                            f.co.command(correct(f, r['detail']['seq'], submitted_us=NOW - 1, attempted_minor=n))
                        if not other:
                            f.co.close()
                            f.open()
                        assert f.co.command(cmd) == dict(r, duplicate=True, allowed_actions=[])
                        if mode in ('equal', 'lower', 'unbounded'):
                            reserve(other or quote(select(f)))
                        else:
                            err = _expect(lambda: reserve(other) if other else quote(select(f)), 'infeasible')
                            assert {r['field'] for r in err.extra['reasons']} == {
                                'policy_daily_limit' if count else 'policy_daily_cap'}
                            if other:
                                assert not other.detail()['tickets']

    def test_old_v2_deficit_survives_restart_without_rewriting(self):
        for held in (0, 1050):
            with self.subTest(held=bool(held)), external(
                    limit=4 if held else 2, **(dict(upper_minor=held, attempted_minor=1) if held else {})) as f:
                cmd = submit(f, 1051 if held else 1049)
                reply = old_submission(f, cmd)
                pin = reply['summary']['last_seq']
                before = f.co.read('audit', dict(as_of_seq=pin))
                f.co.close()
                f.open()
                other = select(f)
                check_pin(f, pin, held, cmd['data']['attempted_minor'])
                err = _expect(lambda: quote(other), 'infeasible')
                assert {r['field'] for r in err.extra['reasons']} == {
                    'policy_daily_cap' if held else 'policy_daily_limit'}
                reject = f.act('reject', 0, reason='proof', effective_us=NOW, evidence=f.evidence('no'))
                check_entry(at(f, reject['seq']), -held)
                reserve(quote(other))
                assert f.co.command(cmd) == dict(reply, duplicate=True, allowed_actions=[])
                assert f.co.read('audit', dict(as_of_seq=pin)) == before

    def test_corrected_old_attempt_no_longer_counts(self):
        with external(upper_minor=1050) as f:
            old = old_submission(f, submit(f, 1051))
            replaced = f.co.command(correct(f, old['detail']['seq'], submitted_us=NOW - 1, attempted_minor=1049))
            check_entry(at(f, replaced['detail']['seq']), 0)
            reserve(quote(select(f)))

    def test_correct_before_attached_external_verdict(self):
        for state in ('accepted', 'rejected', 'unknown'):
            with self.subTest(state=state), external(upper_minor=1050) as f:
                seq = f.co.command(submit(f, 1051))['detail']['seq']
                op = f.detail()
                ticket = op['tickets'][0]
                fields = dict(reason='proof', effective_us=NOW)
                if state == 'accepted':
                    fields = dict(external_id='proof', accepted_minor=999, accepted_odds='2', accepted_us=NOW)
                elif state == 'unknown':
                    fields['upper_minor'] = 1052
                attach = f.act('record_external', 0, account=ticket['account'], snapshot=op['snapshot'],
                               native=ticket['native'], submission=state,
                               details=dict(fields, evidence=f.evidence('attached')))
                old = at(f, attach['seq'])
                result = f.co.command(correct(f, seq, submitted_us=NOW - 1, attempted_minor=1054))
                new = result['detail']['seq']
                check_pin(f, new - 2, 1051, 1051)
                check_pin(f, new - 1, 1050, None)
                check_pin(f, new, 1054, 1054)
                replay = at(f, new + 1)
                assert replay['kind'] == 'record_external' and replay['evidence'] == old['evidence']
                assert replay['data'] == dict(old['data'], replays_seq=old['seq'])
                assert replay['effective_us'] == old['effective_us']
                check_pin(f, new + 1, 1054 if state == 'unknown' else 0, 1054, state)
                if state == 'accepted':
                    check_entry(replay, -1054, cash=-999, opened=999, turnover=999)
                else:
                    check_entry(replay, -1054 if state == 'rejected' else 0)

    def test_attempt_above_available_remains_an_unknown_fact(self):
        with external(upper_minor=1050, attempted_minor=1) as f:
            aid = f.detail()['tickets'][0]['account']
            account = next(a for a in f.co.read('overview', {})['accounts'] if a['id'] == aid)
            n = account['cash'] + 1
            r = f.co.command(submit(f, n))
            check_entry(at(f, r['detail']['seq']), n - 1050)
            assert r['state'] == 'submission_unknown'
            assert any(e['kind'] == 'overdrawn' for e in f.co.read('audit', dict(account=aid))['items'])
            weak = f.act('reject', 0, reason='unverified', effective_us=NOW,
                         evidence=dict(f.evidence('weak'), type='operator_attestation'))
            check_entry(at(f, weak['seq']), 0)
            assert weak['hold_minor'] == n and f.detail()['state'] == 'submission_unknown'

    def test_latest_amount_without_promoting_a_bound_or_reducing_hold(self):
        with external() as f:
            before = f.co.read('overview', {})['last_seq']
            for n, delta, expected in ((None, 0, 0), (101, 101, 101), (103, 2, 103),
                                       (103, 0, 103), (102, 0, 103)):
                cmd = submit(f, n) if n else f.cmd('submitted', 0, submitted_us=NOW - 1)
                reply = f.co.command(cmd)
                assert reply['state'] == 'submission_unknown' and 'continuation' not in reply['allowed_actions']
                assert reply['detail']['hold_minor'] == expected
                assert not reply['summary']['exposure']['bounded']
                fact = reply['detail']['seq']
                assert fact == before + 1
                check_entry(at(f, fact), delta)
                for pin in (fact, reply['summary']['last_seq']):
                    assert not check_pin(f, pin, expected, n)['exposure']['bounded']
                assert f.co.read('report', {})['totals_by_currency'][0]['unknown_volume_minor'] == 0
                assert f.co.command(cmd) == dict(reply, duplicate=True, allowed_actions=[])
                before = reply['summary']['last_seq']

    def test_guided_order_and_replay_at_each_seq(self):
        for early in (True, False):
            with self.subTest(early=early), tempfile.TemporaryDirectory() as tmp:
                f = Flow(tmp)
                self.addCleanup(f.co.close)
                f.ready()
                t = f.detail()['tickets'][0]
                h, stamp = t['planned_minor'], f.clock.us()
                attempt = dict(submitted_us=stamp, attempted_minor=h + 3)
                if early:
                    check_entry(at(f, f.act('submitted', 0, **attempt)['seq']), 0)
                f.clock.advance(1)
                u = dict(reason='pending', effective_us=f.clock.us(), upper_minor=h)
                unknown = f.act('unknown', 0, **u, evidence=f.evidence('pending'))
                if not early:
                    f.act('submitted', 0, **attempt)
                assert f.detail()['revoked'] and f.detail()['tickets'][0]['hold_minor'] == h + 3
                assert f.detail()['tickets'][0]['upper_minor'] == h
                cmd = correct(f, unknown['seq'], **dict(u, upper_minor=h + 1))
                reply = f.co.command(cmd)
                seq = reply['detail']['seq']
                check_entry(at(f, seq), 3 if early else 1)
                check_pin(f, seq, h + 3 if early else h + 1, h + 3 if early else None)
                if not early:
                    check_pin(f, seq - 2, h, None)
                    check_pin(f, seq - 1, h, None, 'intent_recorded')
                    check_entry(at(f, seq + 1), 2)
                    check_pin(f, seq + 1, h + 3, h + 3)
                assert f.co.command(cmd) == dict(reply, duplicate=True, allowed_actions=[])
                f.co.close()

    def test_reversal_replacement_and_proven_release(self):
        for end in ('reject', 'refund', 'lower'):
            with self.subTest(end=end), external(upper_minor=1050) as f:
                cmd = submit(f, 1051)
                original = f.co.command(cmd)
                seq = original['detail']['seq']
                if end == 'reject':
                    r = f.act('reject', 0, reason='no', effective_us=NOW, evidence=f.evidence('no'))
                    check_entry(at(f, r['seq']), -1051)
                elif end == 'refund':
                    r = f.act('accept', 0, accepted_minor=999, accepted_odds='2', accepted_us=NOW,
                              external_id='verified', evidence=f.evidence('yes'))
                    check_entry(at(f, r['seq']), -1051, cash=-999, opened=999, turnover=999)
                    d = f.act('decision', 0, result='refunded', cost_minor=999, decided_us=NOW,
                              evidence=f.evidence('refund'))
                    check_entry(at(f, d['seq']), 0)
                    assert f.detail()['tickets'][0]['pending_cost_minor'] == 999
                    credit = f.cmd('credit', 0, decision_seq=d['seq'], cost_minor=999, gross_minor=999,
                                   fee_minor=0, credited_us=NOW, evidence=f.evidence('paid'))
                    check_entry(at(f, f.co.command(credit)['detail']['seq']), 0, cash=999, opened=-999, settled=999)
                    assert f.co.command(credit)['duplicate']
                n = 1049 if end == 'lower' else 1053
                fix = correct(f, seq, submitted_us=NOW - 1, attempted_minor=n)
                result = f.co.command(fix)
                new = result['detail']['seq']
                f.co.close()
                f.open()
                check_pin(f, seq - 1, 1050, None)
                check_pin(f, seq, 1051, 1051)
                check_pin(f, original['summary']['last_seq'], 1051, 1051)
                state = dict(reject='rejected', refund='accepted', lower='unknown')[end]
                for p in range(result['detail']['correct_seq'] - result['detail']['replayed'],
                               result['summary']['last_seq'] + 1):
                    ev = at(f, p)
                    if ev['kind'] == 'correct':
                        old = at(f, ev['reverses'])
                        assert len(ev['entries']) == len(old['entries'])
                        for rev, line in zip(ev['entries'], old['entries']):
                            assert all(rev[k] == -line[k] for k in
                                       ('held', 'cash', 'open_cost', 'turnover', 'pnl', 'settled_cost'))
                        if old['kind'] == 'submitted':
                            check_pin(f, p, 1050, None)
                        elif old['kind'] in ('accept', 'reject'):
                            check_pin(f, p, 1051, 1051)
                        else:
                            check_pin(f, p, 0, 1051, 'accepted')
                    elif p == new:
                        check_entry(ev, 0 if end == 'lower' else 3)
                        check_pin(f, p, 1050 if end == 'lower' else 1053, n)
                    else:
                        check_pin(f, p, 1050 if end == 'lower' else 0, n, state)
                assert f.co.command(fix) == dict(result, duplicate=True, allowed_actions=[])
                assert f.co.command(cmd) == dict(original, duplicate=True, allowed_actions=[])
                totals = f.co.read('report', {})['totals_by_currency'][0]
                assert totals['net_turnover'] == 0 and totals['refunds_count'] == int(end == 'refund')

    def test_stop_no_backup_and_atomic_failure(self):
        with external(upper_minor=1050) as f:
            f.act('stop', reason='test')
            cmd = submit(f, 1051)
            f.co.close()
            with Ledger(f.db, now=f.clock.us) as store:
                view = store.read('overview')
                assert view['stopped'] and not view['backup_verified']
                with store.locked() as db:
                    db.execute("""CREATE TEMP TRIGGER fail_hold BEFORE UPDATE ON holds
                                  BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
                _expect(lambda: store.apply('owner', cmd), 'unavailable')
                assert store.read('overview') == view
            with Ledger(f.db, now=f.clock.us) as store:
                assert store.lookup('owner', cmd)[1] is None
                reply = store.apply('owner', cmd)
                assert reply['state'] == 'submission_unknown' and reply['detail']['hold_minor'] == 1051
                assert store.read('overview')['stopped']
                assert store.apply('owner', cmd)['duplicate']


if __name__ == '__main__':
    unittest.main()
