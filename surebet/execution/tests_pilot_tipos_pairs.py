"""Real dispatcher → store → broker, isolated browser slots. No live credentials."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from . import tests_pilot_warm_parallel as warm
from .tests_pilot_prepare_veto import _LocalClient, NOW, A
from .pilot_exec_bridge import PilotArbDispatcher


class TiposDryPairs(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.ads = {b: warm._FakeWarmAdapter(b, clock=lambda: NOW) for b in ('FortunaSK', 'NikeSK', 'Tipos')}
        fixture = warm.TestPilotWarmParallelAndWaterfall()
        self.pool, self.handler = fixture._make_clear_pool_and_handler(root, self.ads)
        self.addCleanup(self.handler.cleanup_all)
        self.pool.warm_sync(True, reason='mode_dry_run', blocking=True)
        self.client = _LocalClient(self.handler)
        env = {'PHASE_B_LIVE_EXECUTION': '0'}
        self.store = warm.PilotStore(root / 'pilot.db', env=env, clock=lambda: NOW)
        self.addCleanup(self.store.close)
        journal = warm.ExecutionJournal(root / 'journal.db')
        self.addCleanup(journal.close)
        warm._seed_logged_in_sessions(self.store, NOW)
        self.store.update_config({'mode': 'dry_run'}, now_ts=NOW)
        self.engine = warm.PilotEngine(self.store, journal, warm.UnixSocketExecAuditStore(self.client),
            fortuna_adapter=warm.UnixSocketBookmakerAdapter('FortunaSK', self.client),
            nike_adapter=warm.UnixSocketBookmakerAdapter('NikeSK', self.client),
            exec_client=self.client, env=env, clock=lambda: NOW)

    def run_pair(self, partner, *, login=True):
        if login:
            self.store.update_session_state('Tipos', dict(bookmaker='Tipos', status='logged_in',
                logged_in=True, healthy=True, checked_at=NOW), now_ts=NOW)
        raw = warm._make_arb_opp(NOW, nike_odds=2.10)
        raw['legs'][0]['bookmaker'] = partner
        raw['legs'][1].update(bookmaker='Tipos', fixture='555', market_id='778', selection_id='1',
                              hud_event_url=None)
        raw['legs'].reverse()
        dispatch = PilotArbDispatcher(self.engine, clock=lambda: NOW)
        from .tests_r38_receipts import synthetic_pair
        return dispatch.process_batch([synthetic_pair(raw, NOW - 1)], now_ts=NOW)

    def check_pair(self, partner):
        result = self.run_pair(partner)
        self.assertIsNotNone(result, self.client.ops)
        self.assertEqual(result.status, warm.PilotAttemptStatus.DRY_RUN_COMPLETE, result.reason)
        row = self.store.get_attempt(result.attempt_id)
        self.assertEqual((row['leg1_bookmaker'], row['leg2_bookmaker']), (partner, 'Tipos'))
        self.assertEqual(self.store.get_today_live_count(now_ts=NOW), 0)
        self.assertEqual(self.client.ops.count('prepare_parallel'), 1)
        self.assertNotIn('submit_leg', self.client.ops)
        for bk, ad in self.ads.items():
            self.assertEqual(len(ad.prepare_calls), int(bk in (partner, 'Tipos')))
            self.assertEqual(ad.clear_betslip_calls, int(bk in (partner, 'Tipos')))
            self.assertFalse(ad.submit_calls or ad.cancel_calls)
        self.assertEqual(self.pool.warm_status()['browsers']['Tipos']['state'], 'ready')
        self.assertIs(self.pool._slots['Tipos'].betslip_clean, True)
        self.assertEqual(self.ads['Tipos'].prepare_calls[0]['match_url'], 'https://tipkurz.etipos.sk/zapas/555')
        self.assertEqual(self.pool.warm_status()['state'], 'ready')

    def test_stale_session_never_touches_slip(self):
        self.store.update_session_state('Tipos', dict(bookmaker='Tipos', status='logged_in',
            logged_in=True, checked_at=NOW - 901), now_ts=NOW - 901)
        self.run_pair('FortunaSK', login=False)
        self.assertNotIn('prepare_parallel', self.client.ops)
        self.assertFalse(self.store.list_attempts())

    def test_nike(self):
        self.check_pair('NikeSK')

    def test_fortuna(self):
        self.check_pair('FortunaSK')

    def test_unknown_session_never_touches_slip(self):
        self.run_pair('NikeSK', login=False)
        self.assertNotIn('prepare_parallel', self.client.ops)
        self.assertFalse(self.store.list_attempts())

    def test_unverified_clear_is_not_success(self):
        self.ads['Tipos'].clear_result = False
        self.assertEqual(self.run_pair('FortunaSK').status, warm.PilotAttemptStatus.ABORTED)

    def test_broker_cannot_upgrade_or_swap_partner(self):
        def call(op, **fields):
            return self.handler.handle(dict(op=op, attempt_id=A, **fields))
        pair = ['NikeSK', 'Tipos']
        for dry in (False, 1, 'true', None):
            self.assertFalse(call('start_attempt', dry_run=dry, pair=pair)['ok'])
        self.assertTrue(call('start_attempt', dry_run=True, pair=pair)['ok'])
        for bk in pair:
            for op in ('submit_leg', 'cancel_leg', 'prepare_leg'):
                self.assertFalse(call(op, bookmaker=bk, dry_run=True)['ok'])
        self.assertFalse(call('clear_betslips_and_park', bookmakers=['FortunaSK','Tipos'])['ok'])
        self.assertEqual(self.pool.warm_status()['browsers']['Tipos']['state'], 'ready')
        # Untouched warm slot: betslip_clean stays False until a verified clear executes.
        self.assertIs(self.pool._slots['Tipos'].betslip_clean, False)
        self.assertFalse(self.ads['Tipos'].prepare_calls or self.ads['Tipos'].clear_betslip_calls)
        self.assertFalse(self.ads['Tipos'].submit_calls or self.ads['Tipos'].cancel_calls)
