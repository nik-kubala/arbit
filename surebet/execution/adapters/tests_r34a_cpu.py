"""Offline DRY_RUN: real CDP on synthetic HTML, no remote pages or nonzero input."""
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from .. import tests_pilot_warm_parallel as warm
from . import tests_r33_fn as dom
from .fortuna import FortunaSKAdapter
from .nike import NikeSKAdapter
from .synottip import SynottipDryRunAdapter


class FinishTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.drivers = {}
        self.adapters = {bk: warm._FakeWarmAdapter(bk) for bk in ('FortunaSK', 'NikeSK')}
        self.pool, self.handler = warm.TestPilotWarmParallelAndWaterfall()._make_clear_pool_and_handler(
            Path(tmp.name), self.adapters, drivers_by_bk=self.drivers)
        self.addCleanup(self.handler.cleanup_all, reason='test_done')
        self.pool.warm_sync(True, reason='mode_dry_run', blocking=True)
        self.aid = '20261221T191100Z_cpu'
        self.assertTrue(self.handler.handle({'op': 'start_attempt', 'attempt_id': self.aid, 'dry_run': True})['ok'])

    def acquire(self, bk):
        self.pool.acquire_slot_adapter(bk)
        self.pool.mark_slot_dirty(bk)
        self.handler._touched_slots.add(bk)
        self.handler._prepared_cache[bk] = object()  # proof of the picked leg, the fake adapter only needs it present

    def finish(self):
        self.assertTrue(self.handler.handle({'op': 'finish_attempt', 'attempt_id': self.aid})['ok'])

    def test_explicit_park_and_idle_slot_are_not_navigated_again(self):
        self.acquire('FortunaSK')
        result = self.handler.handle({'op': 'clear_betslips_and_park', 'attempt_id': self.aid})
        self.assertEqual(result['failed'], [])
        before = {bk: drv.park_calls for bk, drv in self.drivers.items()}
        self.finish()
        self.assertEqual({bk: drv.park_calls for bk, drv in self.drivers.items()}, before)
        self.assertEqual(self.adapters['FortunaSK'].clear_betslip_calls, 1)

    def test_finish_enforces_one_tab_and_detects_stale_park(self):
        slot = self.pool._slots['FortunaSK']
        pages = ['keep', 'extra']

        class Tabs:
            def send(self, method, params=None):
                if method == 'Target.closeTarget':
                    pages.remove(params['targetId'])
                    return {}
                return {'targetInfos': [{'type': 'page', 'targetId': t} for t in pages]}

        slot.client, slot.target_id = Tabs(), 'keep'
        slot.driver.evaluate = lambda js: True
        other = self.drivers['NikeSK']
        other.url = 'about:blank#stale'
        before = other.park_calls
        self.finish()
        self.assertEqual(pages, ['keep'])
        self.assertEqual(other.park_calls, before + 1)
        self.assertEqual(other.url, 'about:blank')

    def test_finish_rechecks_nonblank_shell(self):
        slot = self.pool._slots['FortunaSK']
        slot.parked_url = warm.EXEC_BROKER.WARM_SHELL_URLS['FortunaSK']
        slot.driver.url = slot.parked_url
        slot.driver.park_shell = lambda bk: slot.driver.park_blank()
        self.finish()
        self.assertEqual(slot.parked_url, 'about:blank')

    def test_reacquisition_invalidates_park_and_failed_clear_retires(self):
        self.acquire('FortunaSK')
        self.assertTrue(self.pool.clear_prepared_slot('FortunaSK', object(), audit=None))
        self.pool.park_slot('FortunaSK')
        self.acquire('FortunaSK')
        self.acquire('NikeSK')
        before = self.drivers['FortunaSK'].park_calls
        with patch.object(self.adapters['NikeSK'], 'clear_betslip', return_value=False):
            self.finish()
        self.assertEqual(self.drivers['FortunaSK'].park_calls, before + 1)
        self.assertEqual(self.adapters['FortunaSK'].clear_betslip_calls, 2)
        self.assertFalse(self.pool.has_active_slot('NikeSK'))

    def test_warm_relaunch_rechecks_pressure_after_cooldown(self):
        self.finish()
        self.pool.warm_teardown(bookmaker='NikeSK', reason='maintenance')
        self.pool._warm_stagger_sec = 4
        psi = Path(self.pool._cpu_psi_path)
        psi.write_text('some avg10=26.00\n')

        def burst(*, timeout):
            self.assertEqual(timeout, 4)
            self.assertFalse(self.pool.has_active_slot('NikeSK'))
            psi.write_text('some avg10=38.00\n')
            return False

        with patch.object(self.pool._warm_cancel_event, 'wait', side_effect=burst) as wait:
            self.pool.warm_sync(True, blocking=True)
            wait.assert_called_once()
        self.assertFalse(self.pool.has_active_slot('NikeSK'))
        psi.write_text('some avg10=12.00\n')
        self.pool.warm_sync(True, blocking=True)
        self.assertTrue(self.pool.is_slot_warm_ready('NikeSK'))

    def test_liveness_is_not_a_process_tree_sample(self):
        with patch.object(self.pool, '_measure_slot_rss_locked', return_value=10) as measure:
            self.assertTrue(self.pool.is_slot_warm_ready('NikeSK'))
            self.assertEqual(measure.call_count, 0)
            self.assertEqual(self.pool.total_rss_mib(), 10 * len(self.drivers))
            self.assertEqual(measure.call_count, len(self.drivers))


class CdpTests(unittest.TestCase):
    setUpClass = classmethod(dom.R33Tests.setUpClass.__func__)
    dry_run = dom.R33Tests.dry_run

    def setUp(self):
        dom.R33Tests.setUp(self)
        self.driver = dom.guards.FortunaChromiumTests._cdp_adapter(self).driver
        self.calls = Counter()
        send = self.driver._send

        def counted(method, *args, **kwargs):
            self.calls[method] += 1
            return send(method, *args, **kwargs)

        self.driver._send = counted

    def test_gates_are_fresh_and_include_hidden_captcha_and_visible_modal(self):
        header = '<header data-atid="header-container" data-logged-in="true">Menu</header>'
        self.page.set_content(header)
        adapter = NikeSKAdapter(self.driver)
        self.assertTrue(adapter.check_session_health(record_audit=False).healthy)
        self.assertLess(self.calls['DOM.querySelectorAll'] + self.calls['DOM.querySelector'], 45)
        for gate in ('<div hidden class="captcha-container"></div>',
                     '<div class="drawer"><input type="password"></div>',
                     '<div class="country-blocked">X</div>', '<div id="maintenance-page">X</div>',
                     '<div class="auth-wall">X</div>', '<div data-cf-challenge></div>',
                     '<input autocomplete="one-time-code">'):
            with self.subTest(gate=gate):
                self.page.set_content(header + gate)
                self.assertFalse(adapter.check_session_health(record_audit=False).healthy)

    def test_incomplete_group_read_cannot_mask_challenge(self):
        self.page.set_content('<header data-atid="header-container" data-logged-in="true">Menu</header>'
                              '<div id="captcha"></div>')
        read = self.driver._read_document

        def partial(method, **params):
            if ',' in params.get('selector', ''):
                return {}
            return read(method, **params)

        self.driver._read_document = partial
        self.assertFalse(NikeSKAdapter(self.driver).check_session_health(record_audit=False).healthy)

    def test_nike_exact_box_and_zero_readback(self):
        others = dom.ROW.split('<a ', 1)[1].split('</section>', 1)[0].replace('"53"', '"52"')
        self.page.set_content(dom.ROW.replace('<a ', ('<a ' + others) * 12 + '<a ') + '''
          <div hidden id="slip" data-atid="te-slip"><div data-atid="ts-pick-view" id="te-pick-simple-555-53">
          <div>Alfa vs Beta</div><div>ZápasX2</div><span data-atid="ts-pick-odd">1.95</span></div>''' + dom.INPUT)
        self.dry_run(NikeSKAdapter(self.driver), dom.NIKE)
        self.assertLess(self.calls['CSS.getComputedStyleForNode'], 18)

    def test_fortuna_guard_and_mutating_native_id(self):
        self.page.set_content(dom.CARD + '''<div hidden id="slip" data-test="betslip">
          <div data-test="betslip-leg" data-selection-id="ufo:opt:1"><div>13 - Beta</div>
          <div>13: počet gólov v zápase : Menej ako 2.5</div><span data-test="betslip-leg-odds">1.95</span></div>'''
                              + dom.INPUT)
        adapter = FortunaSKAdapter(self.driver)
        self.dry_run(adapter, dom.FORTUNA)
        el, = self.driver.query_all('.odds-button')
        self.calls.clear()
        self.assertTrue(adapter._native_pick_matches(el, 'ufo:opt:1', 'ufo:m:1'))
        self.assertEqual(self.calls['DOM.getAttributes'], 1)
        self.page.locator('button').evaluate("el => el.dataset.outcome = '{\"marketId\":\"other\"}'")
        self.assertFalse(adapter._native_pick_matches(el, 'ufo:opt:1', 'ufo:m:1'))

    def test_fresh_stake_guards_and_scoped_audit(self):
        adapter = NikeSKAdapter(self.driver)
        self.page.set_content('<div data-atid="te-slip">' + dom.INPUT + '<div data-atid="te-slip">other</div>')
        self.assertNotIn('other', adapter._capture_dom_html(adapter._selectors.betslip_wrapper))
        for attr, reason in [('disabled', 'stake_input_disabled'), ('aria-disabled="true"', 'stake_input_disabled'),
                             ('data-unsafe-action', 'stake_input_unsafe_control'), ('readonly', 'unsafe_stake_input'),
                             ('style="opacity:0"', 'stake_input_not_found')]:
            with self.subTest(attr=attr):
                self.page.set_content('<div data-atid="te-slip">' + dom.INPUT.replace('<input ', f'<input {attr} '))
                self.assertEqual(adapter._locate_stake_input()[2], reason)

    def test_payout_is_fresh_unique_visible_and_scoped(self):
        adapter = SynottipDryRunAdapter(self.driver)
        row = '<div class="ticket-summary-item"><span class="label-text">Možná výhra</span><span class="value">0 €</span></div>'
        self.page.set_content('<div class="ticket-main-wrapper">' + row + '</div>' + row)
        self.calls.clear()
        self.assertEqual(adapter._read_betslip_payout_once(), 0)
        self.assertEqual(self.calls, {'Runtime.evaluate': 1})
        self.page.locator('.ticket-main-wrapper').evaluate('(e, s) => e.innerHTML += s', row)
        self.assertIsNone(adapter._read_betslip_payout_once())
        self.page.locator('.ticket-main-wrapper .ticket-summary-item').last.evaluate('e => e.hidden = true')
        self.assertEqual(adapter._read_betslip_payout_once(), 0)
        self.page.locator('.ticket-main-wrapper .value').first.evaluate('e => e.hidden = true')
        self.assertIsNone(adapter._read_betslip_payout_once())
