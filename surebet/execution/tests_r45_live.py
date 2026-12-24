"""R45: offline, no browser or account data."""
import tempfile
import unittest
from pathlib import Path
from dataclasses import replace
from itertools import combinations
from .pilot_contracts import LIVE_CAPABILITIES, PilotOpportunity, PilotLegInput, pilot_pair
from .pilot_store import PilotStore
from .live_policy import default_policy, validate_policy, match_record, risk_reason, eligible, allocation


class LivePolicyTests(unittest.TestCase):
    def setUp(self):
        self.policy = default_policy()
        for book in self.policy['books'].values():
            book['enabled'] = True
        self.legs = tuple(PilotLegInput(b, '2.02', side, b, 'm', 's') for b, side in
                          [('FortunaSK', 'home'), ('NikeSK', 'away')])
        self.opp = PilotOpportunity('key', 'soccer', 'h2h', self.legs, home='A', away='B', event_start_at=500)

    def test_rounding(self):
        self.assertTrue(eligible(2, 200, 100))
        self.assertFalse(eligible(1, 200, 100))
        self.assertIsNone(allocation('2.019', '2.019', 25, 100))
        self.assertEqual(allocation('2.02', '2.02', 25, 100)[:3], (1200, 1200, 24))

    def test_fresh_hedge_after_publication_expiry(self):
        from .live_policy import fresh_hedge
        self.assertTrue(fresh_hedge(100, 120, 121, 500))
        for observation in (None, float('nan'), 99, 106, 122):
            self.assertFalse(fresh_hedge(100, observation, 121, 500))
        self.assertFalse(fresh_hedge(100, 120, 121, 121))

    def test_pairs(self):
        for a,b in combinations(LIVE_CAPABILITIES, 2):
            pair = pilot_pair([a,b], dry_run=False)
            self.assertEqual(set(pair), {a,b})
            self.assertNotEqual(pair[0], 'Synottip')
            self.assertIsNone(pilot_pair([a,'Stake'], dry_run=False))

    def test_six_book_ledger_hedges(self):
        from . import tests_pilot_engine as sim
        from .pilot_ledger import _CANON_TO_BT_BOOK
        for a,b in combinations(LIVE_CAPABILITIES,2):
            with self.subTest(pair=(a,b)), sim._tmp_root() as tmp:
                engine,store,_,_,_,ledger = sim._setup_live_engine(tmp, arm_live=False,with_real_ledger_and_telegram=True)
                self.addCleanup(store.close)
                store.set_live_policy(self.policy)
                for book, slug in _CANON_TO_BT_BOOK.items():
                    if slug not in ('fortuna','nike'):
                        sim.bt_configure(ledger,slug,int(sim.T0*1_000_000))
                    adapter = sim.MockPilotAdapter(book)
                    engine.adapters[book] = adapter
                    engine.update_session_state(book,sim.SessionHealthResult(bookmaker=book,
                        status=sim.PilotSessionStatus.LOGGED_IN,logged_in=True,checked_at=sim.T0),now_ts=sim.T0)
                engine.update_config({'mode':'live'},now_ts=sim.T0)
                result = engine.execute_opportunity(sim._make_opp(book1=a,book2=b),now_ts=sim.T0)
                self.assertEqual(result.status,sim.PilotAttemptStatus.HEDGED,result.reason)
                from .live_policy import open_first_leg
                tickets = engine.ledger_bridge.open_positions([a,b])
                self.assertEqual({row['book'] for row in tickets},{a,b})
                first = next(t for t in tickets if t['book'] == pilot_pair([a,b], dry_run=False)[0])
                args = [first[k] for k in ('attempt_id','op_id','ticket_id','book','external_id',
                                           'accepted_minor','accepted_odds')]
                self.assertTrue(args[0])
                self.assertTrue(open_first_leg(tickets, *args))
                for patch in (dict(result='refunded'), dict(hold_kind='pending'), dict(open_cost_cents=0),
                              dict(submission='unknown'),dict(external_id='different')):
                    self.assertFalse(open_first_leg([dict(first, **patch)], *args))
                self.assertFalse(open_first_leg([], *args))
                row = store.history(status='HEDGED')['rows'][0]
                self.assertTrue(row['ledger_op_id'])
                self.assertEqual({l['bookmaker'] for l in row['legs']},{a,b})

    def test_policy_bounds(self):
        validate_policy(self.policy)
        for field, value in [('daily', True), ('max_eur', 0), ('enabled', 1), ('exposure_eur', -1)]:
            p = default_policy()
            p['books']['Tipos'][field] = value
            with self.assertRaises(ValueError):
                validate_policy(p)

    def test_positions(self):
        orig = match_record(self.opp)
        self.assertEqual(risk_reason(dict(orig,home=None), [orig]), 'missing_match_identity')
        self.assertEqual(risk_reason(dict(orig,home='Z'), [orig]), 'ambiguous_match_orientation')
        inv = replace(self.opp, home='B', away='A', market='ah_1.5')
        self.assertEqual(risk_reason(match_record(inv), [orig]), 'same_direction_opposite')
        inv = replace(inv, legs=(replace(self.legs[0], outcome='away'),replace(self.legs[1], outcome='home')))
        self.assertFalse(risk_reason(match_record(inv), [orig]))
        for market in ('corners_ah_1.5', 'totals_2.5'):
            self.assertFalse(risk_reason(match_record(replace(inv, market=market)), [orig]))
        self.assertEqual(risk_reason(match_record(inv), [orig, orig]), 'match_limit')

    def test_decisions_restart_and_limits(self):
        from .pilot_contracts import PilotPreconditionError
        with tempfile.TemporaryDirectory() as d:
            path = Path(d)/'state.db'
            db = PilotStore(path)
            db.set_live_policy(self.policy)
            self.addCleanup(lambda: db.close())
            record = match_record(self.opp)
            def reserve(i):
                db.reserve_attempt(attempt_id=str(i), execution_id='journal'+str(i), mode='LIVE',
                    started_at=1734782400, match_name='A vs B', sport='soccer',market='h2h',
                    unverified_pilot_override=False, position=record,
                    decision=('x'*170+str(i), None, record['legs']))
            for i in range(2):
                reserve(i)
                db._conn.execute("INSERT INTO pilot_submit_intents VALUES(?, 'LEG1', ?, ?, 'FortunaSK', 100, 1734782400,100,'ACCEPTED')",
                                 (str(i),str(i)*64,'id'+str(i)))
                db._conn.execute("UPDATE pilot_config SET active_attempt_id=NULL")
                db._conn.execute("UPDATE pilot_attempts SET status='HEDGED' WHERE attempt_id=?",(str(i),))
            db.close()
            db = PilotStore(path, clock=lambda: 1734868800)
            with self.assertRaisesRegex(PilotPreconditionError,'match_limit'):
                reserve(2)
            rows = db.history(match='A vs',bookmaker='FortunaSK',status='HEDGED')['rows']
            self.assertEqual(len({r['episode_id'] for r in rows}),2)
            self.assertEqual({r['journal_id'] for r in rows},{'journal0','journal1'})
            for _ in range(2):
                db.decision('k',None,'LIVE','SKIP','missing',1734782400,'A vs B','h2h',record['legs'])
            self.assertEqual(db.history(reason='missing')['rows'][0]['repeats'],2)
            self.assertEqual(db.history()['errors'],0)
            self.assertEqual(db.live_policy()['books']['FortunaSK']['daily'],5)
            self.policy['books']['FortunaSK']['daily']=2
            self.assertTrue(db._daily_block(('FortunaSK',),1734782400,self.policy))
            self.assertFalse(db._daily_block(('NikeSK',),1734782400,self.policy))
            db._conn.execute('UPDATE pilot_submit_intents SET outcome=NULL')
            for i in range(2):
                db.observe_submit(str(i), 'LEG1', 100, [{'kind':'submit_press', 'at':1734782400}])
                db.resolve_submit(str(i), 'LEG1', 'ACCEPTED')
            self.assertFalse(db._daily_block(('FortunaSK',),1734782400,self.policy))
            self.assertTrue(db._daily_block(('FortunaSK',),1734868800,self.policy))
            db._conn.execute('DROP TABLE pilot_positions')  # R44 schema
            db.close()
            db = PilotStore(path)
            self.assertTrue(db.has_unmapped_submits())
            from .pilot_contracts import PilotConflictError
            with self.assertRaisesRegex(PilotConflictError, 'unmapped_exposure'):
                db.positions()

    def test_network_values_never_persist(self):
        from .adapters.submit_trace import shape, SubmitTrace
        self.assertNotIn('private', str(shape({'private':[{'price':'private'}]})))
        expired = SubmitTrace(lambda: True, 1)
        self.assertTrue(expired.authorize())
        self.assertFalse(expired.before_press())
        trace = SubmitTrace(lambda: False, 1)
        self.assertFalse(trace.authorize())
        self.assertFalse(trace.before_press())
        self.assertIsNone(trace.press)
