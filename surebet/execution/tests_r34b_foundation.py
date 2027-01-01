"""Synthetic, offline LIVE foundation checks. No broker or browser."""
from dataclasses import replace
from itertools import permutations
from pathlib import Path
import sqlite3
from unittest.mock import Mock, patch
import unittest

from . import tests_pilot_engine as eng
from . import tests_pilot_ledger as bt
from .pilot_contracts import LIVE_CAPABILITIES, PilotAttemptStatus, MockPilotAdapter, PilotSubmitStatus
from .pilot_engine import plan_live_legs
from .pilot_exec_bridge import UnixSocketBookmakerAdapter
from .pilot_ledger import PilotLedgerBridge, PilotLedgerError
from .pilot_store import PilotStore


class Planning(unittest.TestCase):
    def test_verifier_detects_rejecting_only_protected_leg(self):
        from formal.verify.verify_execution_state_machine import VerifierStats, verify_pilot_order

        def reject_one(legs, *, now_ts):
            if (tuple(x.bookmaker for x in legs) == ('FortunaSK', 'NikeSK')
                    and legs[1].ticket_storno_deadline_at == now_ts):
                raise ValueError('mutant')
            return plan_live_legs(legs, now_ts=now_ts)

        stats = VerifierStats()
        with patch('surebet.execution.pilot_engine.plan_live_legs', reject_one):
            verify_pilot_order(stats)
        self.assertEqual([d['case'] for d in stats.divergences], ['FortunaSK:valid/NikeSK:expired'])

    def test_permutations(self):
        books = ('FortunaSK', 'NikeSK', 'Tipos', 'MonacoBetSK', 'TipsportSK', 'Synottip')
        self.assertEqual(set(LIVE_CAPABILITIES), set(books))
        self.assertEqual([LIVE_CAPABILITIES[b].cancel_window_sec for b in books], [600, 300, 60, None, None, None])
        self.assertEqual({b for b in books if LIVE_CAPABILITIES[b].live_adapter_unlocked}, set(books))
        with self.assertRaises(TypeError):
            LIVE_CAPABILITIES['Stake'] = LIVE_CAPABILITIES['Tipos']
        for a, b in permutations(books, 2):
            with self.subTest(a=a, b=b):
                legs = eng._make_opp(book1=a, book2=b).legs
                first, second = plan_live_legs(legs, now_ts=eng.T0)
                self.assertEqual(first.bookmaker, min((a, b), key=books.index))
                self.assertEqual(plan_live_legs(legs[::-1], now_ts=eng.T0), (first, second))
                for invalid in (dict(storno_verified=False), dict(storno_activated=None),
                                dict(ticket_storno_deadline_at=eng.T0), dict(ticket_storno_deadline_at=float('nan'))):
                    with self.assertRaises(ValueError):
                        plan_live_legs((replace(first, **invalid), replace(second, storno_verified=False)), now_ts=eng.T0)
        for started in (dict(leg1_start=eng.T0), dict(leg2_start=eng.T0 - 1)):
            with self.assertRaisesRegex(ValueError, 'event_already_started'):
                plan_live_legs(eng._make_opp(**started).legs, now_ts=eng.T0)
        for book in ('Stake', 'Synottip', 'unknown'):
            with self.assertRaises(ValueError):
                plan_live_legs(eng._make_opp(book1=book, book2='Synottip').legs, now_ts=eng.T0)


class Accounting(unittest.TestCase):
    def setUp(self):
        self.case = c = bt.PilotLedgerBridgeTests()
        c.setUp()
        self.addCleanup(c.tearDown)
        self.bridge = c.bridge

    def test_explicit_and_closed_accounts(self):
        c = self.case
        for key in ('tipos', 'synottip', 'tipsport', 'monacobet'):
            aid = bt.configure(c.ledger, key, c.clock())
            bridge = PilotLedgerBridge(c.ledger, account_ids={key: aid})
            self.assertEqual(bridge.resolve_account_id(key), aid)
            if key != 'synottip':
                fill = replace(c._leg1_fill(attempt_id='case-' + key), bookmaker=key)
                self.assertEqual(bridge.record_leg1_placed(fill).account_id, aid)
            else:
                with self.assertRaises(PilotLedgerError):
                    bridge.record_leg1_placed(replace(c._leg1_fill(), bookmaker=key))
        with c.ledger.locked(write=True) as db:
            db.execute("UPDATE accounts SET status='closed' WHERE id=?", (c.nike_acc,))
        for mapping in (None, {'NikeSK': c.nike_acc}):
            with self.assertRaises(PilotLedgerError):
                PilotLedgerBridge(c.ledger, account_ids=mapping).resolve_account_id('nike')

    def test_all_books_real_accounts_and_synottip_second_only(self):
        c = self.case
        for key in ('tipos', 'synottip', 'tipsport', 'monacobet'):
            bt.configure(c.ledger, key, c.clock())
        bridge = PilotLedgerBridge(c.ledger, account_ids={
            b: self.bridge.resolve_account_id(b) for b in LIVE_CAPABILITIES
        })
        for i, book in enumerate(LIVE_CAPABILITIES):
            if book == 'Synottip':
                continue
            attempt = f'pair-{i}'
            first = replace(c._leg1_fill(attempt_id=attempt), bookmaker=book)
            a = bridge.record_leg1_placed(first)
            second = replace(c._leg2_fill(attempt_id=attempt, ticket_id=f'B-{i}'), bookmaker='Synottip')
            arb = bt.PilotArbComplete(attempt, a.op_id, a.ticket_id, first.ticket_id, 700, first.odds, second, 40)
            with self.assertRaises(PilotLedgerError):
                bridge.record_arb_complete(replace(arb, leg2_fill=replace(second, bookmaker=book)))
            b = bridge.record_arb_complete(arb)
            self.assertTrue(bridge.record_arb_complete(arb).duplicate)
            self.assertEqual(bridge.exposure_cents()[book], 700)
            self.assertEqual(bridge.exposure_cents()['Synottip'], 800)
            bridge.reconcile_ticket('LOSS', ticket_id=a.ticket_id, at_us=c.clock.advance_sec(1),
                                    evidence_ref=f'loss-{i}')
            bridge.reconcile_ticket('WIN', ticket_id=b.ticket_id, at_us=c.clock.advance_sec(1),
                                    evidence_ref=f'win-{i}', credit_ref=f'credit-{i}', gross_cents=1584)
            self.assertEqual(sum(bridge.exposure_cents().values()), 0)
        with c.ledger.locked() as db:
            bt._bt_journal.verify(db)

    def test_unknown_nonpilot_blocks_pilot(self):
        c = self.case
        bt.configure(c.ledger, 'monacobet', c.clock())
        self.bridge.record_submit_uncertain(bt.PilotUncertainRecord(
            'case-other', 'MonacoBetSK', 'LEG1', 700, c.clock(), 'timeout', home='Alpha', away='Beta'))
        self.assertEqual(self.bridge.exposure_cents()['MonacoBetSK'], 700)
        with self.assertRaises(PilotLedgerError) as err:
            self.bridge.exposure_cents(require_active=('FortunaSK', 'NikeSK'))
        self.assertEqual(err.exception.code, 'unresolved_submit')

    def test_conflicting_parent_or_partial_cannot_complete(self):
        c = self.case
        first = c._leg1_fill(capped=True)
        a = self.bridge.record_leg1_placed(first)
        for key in (first.audit_attempt_id, 'wrong-attempt'):
            second = c._leg2_fill(attempt_id=key)
            arb = bt.PilotArbComplete(key, a.op_id, a.ticket_id, first.ticket_id, 700, first.odds, second, 40)
            with self.assertRaises(PilotLedgerError):
                self.bridge.record_arb_complete(arb)
        self.assertEqual(sum(self.bridge.exposure_cents().values()), 700)

    def test_ambiguous_to_real_receipt_or_rejection(self):
        c = self.case
        for action in ('accept', 'reject'):
            record = bt.PilotUncertainRecord('case-' + action, 'FortunaSK', 'LEG1', 700, c.clock(),
                                             'timeout', home='Alpha', away='Beta')
            hold = self.bridge.record_submit_uncertain(record)
            self.assertTrue(self.bridge.record_submit_uncertain(record).duplicate)
            self.assertEqual(self.bridge.exposure_cents()['FortunaSK'], 700)
            with self.assertRaises(PilotLedgerError) as err:
                self.bridge.exposure_cents(require_active=('NikeSK',))
            self.assertEqual(err.exception.code, 'unresolved_submit')
            now = c.clock.advance_sec(1)
            fields = (dict(external_id='proof-a', accepted_minor=413, accepted_odds='2.1', accepted_us=now)
                      if action == 'accept' else dict(reason='rejected', effective_us=now))
            command = dict(request_id=bt.deterministic_pilot_uuid4(record.audit_attempt_id, action),
                           action=action, confirmed=True,
                           expected=self.bridge._current_expected(account_id=hold.account_id, op_id=hold.op_id,
                                                                  ticket_id=hold.ticket_id),
                           data=dict(op=hold.op_id, ticket=hold.ticket_id,
                                     evidence=dict(type='operator_receipt', reference='proof-' + action, at_us=now),
                                     **fields))
            c.ledger.apply('owner', command)
            c.ledger.apply('owner', command)
            self.assertEqual(self.bridge.exposure_cents(require_active=('NikeSK',)), self.bridge.exposure_cents())
            if action == 'accept':
                self.assertEqual(self.bridge.exposure_cents()['FortunaSK'], 413)
                self.bridge.reconcile_ticket('LOSS', ticket_id=hold.ticket_id, at_us=c.clock.advance_sec(1),
                                             evidence_ref='lost')
            self.assertEqual(self.bridge.exposure_cents()['FortunaSK'], 0)
            bt._assert_conservation(c.ledger, c.acc_ids, action)

    def test_accounting_replays_and_conflicts(self):
        c = self.case
        for i, (state, gross) in enumerate((('WIN', 1500), ('LOSS', 0), ('VOID', 700), ('PUSH', 700), ('REFUND', 700))):
            aid = f'case-{i}'
            fill = c._leg1_fill(attempt_id=aid, ticket_id=f'T-{i}')
            placed = self.bridge.record_leg1_placed(fill)
            args = dict(ticket_id=placed.ticket_id, at_us=c.clock.advance_sec(1), evidence_ref=f'proof-{i}')
            self.bridge.reconcile_ticket('POSTPONED', **args)
            self.assertEqual(self.bridge.exposure_cents()['FortunaSK'], 700)
            args.update(at_us=c.clock.advance_sec(1), gross_cents=gross, evidence_ref=f'decision-{i}',
                        credit_ref=f'payment-{i}' if gross else None)
            self.bridge.reconcile_ticket(state, **args)
            self.bridge.reconcile_ticket(state, **args)
            self.assertEqual(self.bridge.exposure_cents()['FortunaSK'], 0)
            with c.ledger.locked() as db:
                bt._bt_journal.verify(db)
                pnl = db.execute('SELECT SUM(pnl) FROM entries WHERE ticket=?', (placed.ticket_id,)).fetchone()[0]
                self.assertEqual(pnl, gross - 700)
            with self.assertRaises((bt.BetError, PilotLedgerError)):
                self.bridge.reconcile_ticket('POSTPONED', **args)
            bt._assert_conservation(c.ledger, c.acc_ids, state)


class Dispatch(unittest.TestCase):
    def setup_pair(self, first=None, second=None):
        tmp = eng._tmp_root()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.fa = MockPilotAdapter('FortunaSK', emit_screenshots=False, **(first or {}))
        self.na = MockPilotAdapter('NikeSK', emit_screenshots=False, **(second or {}))
        self.engine, self.store, self.journal, _, self.msgs, self.ledger = eng._setup_live_engine(
            tmp.name, fortuna=self.fa, nike=self.na, with_real_ledger_and_telegram=True)
        for obj in (self.store, self.journal, self.ledger):
            self.addCleanup(obj.close)
        self.opp = eng._make_opp()

    def restart(self):
        for obj in (self.store, self.journal, self.ledger):
            obj.close()
        clock = lambda: eng.T0 + 1
        env = {eng.PHASE_B_LIVE_EXECUTION_ENV: '1'}
        self.store = PilotStore(self.root / 'pilot_state.sqlite3', env=env, clock=clock)
        self.journal = eng.ExecutionJournal(self.root / 'pilot_journal.sqlite3')
        self.ledger = bt.Ledger(self.root / 'bettracker.sqlite3', now=lambda: int(clock() * 1_000_000))
        for obj in (self.store, self.journal, self.ledger):
            self.addCleanup(obj.close)
        self.engine = eng.SimulatedEngine(self.store, self.journal, eng.PilotAuditStore(self.root / 'audit'),
            fortuna_adapter=self.fa, nike_adapter=self.na, ledger_bridge=PilotLedgerBridge(self.ledger),
            env=env, clock=clock)
        self.engine.recover_on_startup()

    def run_pair(self):
        return self.engine.execute_opportunity(self.opp, now_ts=eng.T0, dispatch_claim=lambda at: True)

    def risk(self):
        with self.ledger.locked() as db:
            bt._bt_journal.verify(db)
        return sum(self.engine.ledger_bridge.exposure_cents().values())

    def test_dry_and_five_per_book(self):
        self.setup_pair()
        self.engine.update_config({'mode': 'dry_run'}, now_ts=eng.T0)
        self.assertEqual(self.run_pair().status, PilotAttemptStatus.DRY_RUN_COMPLETE)
        self.assertEqual(self.risk(), 0)
        self.assertFalse(self.store.pending_submits())
        self.engine.update_config({'mode': 'live'}, now_ts=eng.T0)
        for i in range(5):
            team = f'Club {i}'
            self.opp = eng._make_opp(opp_id=f'pair-{i}',fixture_suffix=str(i),home=team,leg1_home=team,leg2_home=team)
            self.assertEqual(self.run_pair().status, PilotAttemptStatus.HEDGED)
        self.opp = eng._make_opp(opp_id='sixth')
        self.assertNotEqual(self.run_pair().status, PilotAttemptStatus.HEDGED)
        self.assertEqual(self.store.get_today_live_count(now_ts=eng.T0), 5)
        self.assertEqual(sum(not dry for _, dry in self.fa.submit_calls), 5)

    def test_additive_migration_and_six_caps(self):
        self.setup_pair()
        self.assertEqual(self.run_pair().status, PilotAttemptStatus.HEDGED)
        self.store.close()
        with sqlite3.connect(self.root / 'pilot_state.sqlite3') as db:
            db.executescript('DROP TABLE pilot_submit_intents; DROP TABLE pilot_policy; CREATE TABLE pilot_exposure_limits(scope TEXT,cents INTEGER)')
        db.close()
        self.restart()
        self.assertFalse(self.store.get_config().live_enabled)
        self.assertEqual(self.store.get_today_live_count(now_ts=eng.T0), 1)
        exposure = self.engine.ledger_bridge.exposure_cents()
        for book in LIVE_CAPABILITIES:
            self.store.set_exposure_limit(book, exposure[book] + 100)
            self.assertEqual(self.store.submit_block('other', exposure, {book: 100}), '')
            self.assertEqual(self.store.submit_block('other', exposure, {book: 101}), 'exposure_limit:' + book)
        self.restart()
        for book in LIVE_CAPABILITIES:
            self.assertEqual(self.store.submit_block('other', exposure, {book: 101}), 'exposure_limit:' + book)

    def test_receipt_protection_removed_or_expired(self):
        for change in (dict(storno_activated=False), dict(ticket_storno_deadline_at=eng.T0)):
            self.setup_pair()
            original = self.fa.submit_leg
            with patch.object(self.fa, 'submit_leg', lambda *a, **kw: replace(original(*a, **kw), **change)):
                result = self.run_pair()
            self.assertTrue(result.halt_triggered)
            self.assertEqual(len(self.na.submit_calls) + len(self.fa.cancel_calls), 0)
            self.assertEqual(self.risk(), result.leg1_accepted_cents)
            self.assertTrue(bool(self.msgs))

    def test_conflicting_broker_rejection_is_ambiguous(self):
        from .adapters.submit_trace import PressDeadline
        from .tests_live_settlement import lab_plan
        self.setup_pair()
        client = Mock()
        def malformed(payload, *, proof, **kwargs):
            self.assertTrue(proof(None))
            return {'ok': True, 'result': {'status': 'REJECTED', 'accepted_cents': 'invalid'}}
        client.call.side_effect = malformed
        adapter = UnixSocketBookmakerAdapter('NikeSK', client)
        def submit(request, **kwargs):
            # The historical simulator has a local guard marker. The socket
            # checks the ordered plan and deadline and must never receive it.
            adapter.browser_proof = lambda lease: True
            adapter.pilot_plan = lab_plan(self.opp.legs, (self.fa.submit_calls[0][0].stake_cents, request.stake_cents))
            t = request.submitted_at
            adapter.press_deadline = PressDeadline(2, t + 10, t + 5, t + 5, t)
            return adapter.submit_leg(replace(request, armed_token=None), **kwargs)
        with patch.object(self.na, 'submit_leg', submit):
            result = self.run_pair()
        self.assertTrue(result.halt_triggered)
        self.assertEqual(client.call.call_count, 1)
        self.assertEqual(len(self.fa.cancel_calls), 0)
        self.assertEqual(self.risk(), result.leg1_accepted_cents + client.call.call_args.args[0]['request']['stake_eur'] * 100)

    def test_swapped_success_restart_duplicate_and_caps(self):
        self.setup_pair()
        self.opp = replace(self.opp, legs=self.opp.legs[::-1])
        result = self.run_pair()
        self.assertEqual(result.status, PilotAttemptStatus.HEDGED, result.reason)
        initial = self.risk()
        self.assertEqual(initial, result.leg1_accepted_cents + result.leg2_accepted_cents)
        self.restart()
        self.store.set_exposure_limit('GLOBAL', initial)
        self.assertEqual(self.risk(), initial)
        self.assertFalse(self.store.get_config().live_enabled)
        self.engine.update_config({'mode': 'live'}, now_ts=eng.T0 + 1)
        self.assertIn('duplicate_submit', self.run_pair().reason)
        self.opp = eng._make_opp(opp_id='new')
        self.assertIn('exposure_limit:GLOBAL', self.run_pair().reason)
        self.assertEqual(len(self.fa.submit_calls), 1)
        self.engine.update_config({'mode':'dry_run'}, now_ts=eng.T0+1)
        self.store.set_exposure_limit('GLOBAL', initial * 2)
        self.store.set_exposure_limit('NikeSK', result.leg2_accepted_cents)
        self.engine.update_config({'mode':'live'}, now_ts=eng.T0+1)
        self.assertIn('exposure_limit:NikeSK', self.run_pair().reason)
        self.assertEqual(len(self.fa.submit_calls), 1)
        self.engine.update_config({'mode':'dry_run'}, now_ts=eng.T0+1)
        self.store.set_exposure_limit('NikeSK', result.leg2_accepted_cents * 2)
        self.engine.update_config({'mode':'live'}, now_ts=eng.T0+1)
        self.opp = eng._make_opp()
        self.run_pair()
        self.assertEqual(len(self.fa.submit_calls), 1)
        self.opp = eng._make_opp(opp_id='new')
        self.assertEqual(self.run_pair().status, PilotAttemptStatus.HEDGED)
        self.assertEqual(self.risk(), initial * 2)

    def test_unbounded_overfill_survives_restart_before_ledger(self):
        for phase in (1, 2):
            for crash in (True, False):
                self.setup_pair()
                adapter = self.fa if phase == 1 else self.na
                submit = adapter.submit_leg

                def uncertain(*args, **kwargs):
                    return replace(submit(*args, **kwargs), status=PilotSubmitStatus.UNCERTAIN, accepted_cents=1400)

                with patch.object(adapter, 'submit_leg', uncertain):
                    if crash:
                        with patch.object(self.engine.ledger_bridge, 'record_submit_uncertain',
                                          side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                            self.run_pair()
                        self.assertEqual(self.store.pending_submits()[0]['observed_cents'], 1400)
                    else:
                        self.assertTrue(self.run_pair().halt_triggered)
                self.restart()
                prior = self.fa.submit_calls[0][0].stake_cents if phase == 2 else 0
                self.assertEqual(self.risk(), prior + 1400)
                self.assertTrue(self.store.get_config().halted)
                with self.ledger.locked() as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM reviews WHERE reason='unknown_unbounded' "
                                                "AND resolved_seq IS NULL").fetchone()[0], 1)
                with self.assertRaises(PilotLedgerError):
                    self.engine.ledger_bridge.exposure_cents(require_active=('NikeSK',))

    def test_ambiguous_never_retries(self):
        for phase in (1, 2):
            for failure in (dict(submit_exception=TimeoutError()), dict(submit_status=PilotSubmitStatus.UNCERTAIN)):
                with self.subTest(phase=phase, failure=tuple(failure)):
                    self.setup_pair(failure if phase == 1 else None, failure if phase == 2 else None)
                    result = self.run_pair()
                    self.assertTrue(result.halt_triggered, result.reason)
                    self.assertEqual((len(self.fa.submit_calls), len(self.na.submit_calls)), (1, phase-1))
                    expected = sum(req.stake_cents for req, _ in self.fa.submit_calls + self.na.submit_calls)
                    self.assertEqual(self.risk(), expected)
                    self.assertFalse(self.store.pending_submits())
                    self.restart()
                    self.assertTrue(self.store.get_config().halted)
                    self.run_pair()
                    self.assertEqual((len(self.fa.submit_calls), len(self.na.submit_calls)), (1, phase-1))
                    self.assertFalse(self.fa.cancel_calls)
                    self.assertEqual(self.risk(), expected)

    def test_ack_after_timeout_blocks_new_opportunity_until_receipt(self):
        self.setup_pair(first=dict(submit_exception=TimeoutError()))
        self.assertTrue(self.run_pair().halt_triggered)
        held = self.fa.submit_calls[0][0].stake_cents
        self.restart()
        self.engine.update_config({'acknowledge_halt': True}, now_ts=eng.T0 + 1)
        self.engine.update_config({'mode': 'live'}, now_ts=eng.T0 + 1)
        self.fa.submit_exception = None
        self.opp = eng._make_opp(opp_id='fresh-opportunity')
        self.assertIn('unresolved_submit', self.run_pair().reason)
        self.assertEqual(len(self.fa.submit_calls), 1)
        self.assertEqual(self.risk(), held)
        with self.ledger.locked() as db:
            row = db.execute("SELECT id,op,account FROM tickets WHERE submission='unknown'").fetchone()
        now = int((eng.T0 + 1) * 1_000_000)
        self.ledger.apply('owner', dict(
            request_id=bt.deterministic_pilot_uuid4('manual', 'reject'), action='reject', confirmed=True,
            expected=self.engine.ledger_bridge._current_expected(
                ticket_id=row['id'], op_id=row['op'], account_id=row['account']),
            data=dict(op=row['op'], ticket=row['id'], reason='rejected', effective_us=now,
                      evidence=dict(type='operator_receipt', reference='refused', at_us=now))))
        self.assertEqual(self.risk(), 0)
        self.assertEqual(self.run_pair().status, PilotAttemptStatus.HEDGED)

    def test_crash_before_or_after_ledger_commit(self):
        for phase in (1, 2):
            for after in (False, True):
                with self.subTest(phase=phase, after=after):
                    self.setup_pair()
                    target = self.store if after else (self.fa if phase == 1 else self.na)
                    method = 'resolve_submit' if after else 'submit_leg'
                    original = getattr(target, method)

                    def crash(*args, **kwargs):
                        if not after or args[1] == f'LEG{phase}':
                            raise KeyboardInterrupt
                        return original(*args, **kwargs)

                    with patch.object(target, method, crash), self.assertRaises(KeyboardInterrupt):
                        self.run_pair()
                    claim, = self.store.pending_submits()
                    self.assertEqual(claim['phase'], f'LEG{phase}')
                    expected = claim['cents'] + (self.fa.submit_calls[0][0].stake_cents if phase == 2 else 0)
                    self.restart()
                    self.engine.recover_on_startup()
                    self.assertTrue(self.store.get_config().halted)
                    self.assertFalse(self.store.pending_submits())
                    self.assertEqual(self.risk(), expected)
                    with self.ledger.locked() as db:
                        self.assertEqual(db.execute('SELECT count(*) FROM holds').fetchone()[0], int(not after))

    def test_partial_and_rejection_routes(self):
        partial = dict(submit_status=PilotSubmitStatus.CAPPED, submit_accepted_cents=413)
        for first, second, cancels, manual in (
            (partial, {}, 1, False),
            (dict(partial, cancel_mode='cancel_only'), {}, 1, True),
            ({}, partial, 0, True),
            ({}, dict(submit_status=PilotSubmitStatus.REJECTED), 1, False),
        ):
            with self.subTest(first=tuple(first), second=tuple(second)):
                self.setup_pair(first, second)
                result = self.run_pair()
                self.assertEqual(len(self.na.submit_calls), int(not first), result.reason)
                self.assertEqual(len(self.fa.cancel_calls), cancels, result.reason)
                self.assertEqual(result.halt_triggered, manual, result.reason)
                if manual:
                    self.assertTrue(self.store.get_config().halted)
                    self.assertEqual(self.risk(), 413 + (result.leg1_accepted_cents if not first else 0))
                else:
                    self.assertEqual(result.status, PilotAttemptStatus.STORNO_CONFIRMED)
                    self.assertEqual(self.risk(), 0)
                self.assertFalse(self.store.pending_submits())

    def test_protection_and_limit_loss(self):
        self.setup_pair(first=dict(storno_activated=False))
        self.run_pair()
        self.assertEqual(len(self.fa.submit_calls), 0)
        self.setup_pair()
        original = self.fa.submit_leg

        def reduce_limit(*args, **kwargs):
            self.na.prepare_max_stake_cents = 100
            return original(*args, **kwargs)

        with patch.object(self.fa, 'submit_leg', reduce_limit):
            result = self.run_pair()
        self.assertEqual(len(self.na.submit_calls), 0)
        self.assertEqual(result.status, PilotAttemptStatus.STORNO_CONFIRMED, result.reason)
        self.assertEqual(self.risk(), 0)
