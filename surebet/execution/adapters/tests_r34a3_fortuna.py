"""Offline renderer readiness, fresh ticket proofs and audit evidence."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ..audit import AuditRecorder, read_attempt
from . import tests_r34a2_fortuna as dom


class FortunaReadinessTests(unittest.TestCase):
    setUpClass = classmethod(dom.FortunaCdpTests.setUpClass.__func__)
    setUp = dom.FortunaCdpTests.setUp
    prepare = dom.FortunaCdpTests.prepare

    def test_storno_requires_explicit_same_slip_evidence_through_broker(self):
        from .tests_r29_hybrid2a import _load_broker_module
        from .base import PrepareLegResult

        broker = _load_broker_module('_fortuna_protection')
        text = '<p>Online storno tiketu je dostupné</p>'
        for marker, evidence in (('', None), (text, True), (text * 2, None),
                                 ('<p hidden>Online storno tiketu je dostupné</p>', None),
                                 ('<button>Online storno tiketu je dostupné</button>', None),
                                 (text + '<p>Storno nie je možné</p>', None)):
            result = self.prepare(slip=dom.SLIP.replace('</template>', marker + '</template>'))
            self.assertIs(type(result), PrepareLegResult)
            self.assertTrue(result.ready)
            self.assertIs(broker._serialize_prepare_result(result)['storno_available'], evidence)

    def test_spa_waits_for_new_odds_and_stops_on_logout(self):
        from .tests_r29_hybrid2a import _load_broker_module

        broker = _load_broker_module('_fortuna_spa')
        root = 'https://www.ifortuna.sk/stavkovanie/'
        self.page.route('**/*', lambda route: route.fulfill(content_type='text/html', body=dom.HEADER + dom.CARD))
        for change, expected in (('', None), ("document.querySelector('button').dataset.id='fresh'", root + 'new'),
                                 ("history.replaceState(null,'','/logout-rg')", 'logout-rg')):
            self.page.goto(root + 'vysledky')
            self.page.evaluate("() => {window.onpopstate=()=>{setTimeout(()=>{" + change + "},30)}}")
            with patch.object(broker.time, 'sleep', side_effect=AssertionError('unexpected SPA sleep')):
                result = broker._try_spa_goto(self.adapter.driver, 'FortunaSK', root + 'new',
                                              timeout_s=0.35, env={'PHASEB_WARM_SPA_SHELL': '1'})
            if expected is None:
                self.assertIsNone(result)
            else:
                self.assertIn(expected, result.url)

    def test_async_ticket_and_payout_without_driver_sleep(self):
        card = dom.CARD.replace('document.querySelector', 'setTimeout(()=>document.querySelector').replace(
            'cloneNode(true))', 'cloneNode(true)),180)')
        slip = dom.SLIP.replace('oninput="', 'onblur="setTimeout(()=>').replace("+' €'", "+' €',90)")
        with patch.object(self.adapter.driver, 'wait_ms', side_effect=AssertionError('unexpected polling sleep')):
            result = self.prepare(card, slip)
        self.assertTrue(result.ready, result.reason)
        self.assertEqual(self.page.evaluate('picked'), 1)

    def test_after_blur_fresh_gate_overrides_delayed_payout(self):
        slip = dom.SLIP.replace('oninput="', 'onblur="setTimeout(()=>{').replace(
            "+' €'", "+' €';document.querySelector('[type=password]').hidden=false},65)")
        result = self.prepare(dom.CARD + '<input hidden type=password>', slip)
        self.assertFalse(result.ready)
        self.assertEqual(self.page.evaluate('picked'), 1)
        self.assertTrue(self.page.locator('[type=password]').is_visible())

    def test_conflicting_second_leg_outside_ticket_is_not_ignored(self):
        card = dom.CARD.replace('cloneNode(true))', "cloneNode(true));document.body.append("
                                "document.querySelector('[data-test=betslip-leg]').cloneNode(true))")
        self.assertFalse(self.prepare(card).ready)
        self.assertEqual(self.page.locator('[data-test=betslip-leg]').count(), 2)
        self.assertEqual(self.page.locator('input').input_value(), '')

    def test_post_click_gate_is_not_cached(self):
        for gate in ('<div hidden id=captcha></div>', '<input type=password>', '<input name=otp>',
                     '<div data-cf-challenge></div>', '<div id=maintenance-page>Offline</div>',
                     '<div class=auth-wall>Login</div>', '<button id=login-btn>Guest</button>'):
            card = dom.CARD.replace('window.picked++;', f"window.picked++;document.body.insertAdjacentHTML('beforeend',`{gate}`);")
            result = self.prepare(card)
            self.assertFalse(result.ready, gate)
            self.assertFalse(result.session_health.healthy, gate)
            self.assertEqual(self.page.locator('input[data-test=betslip-payin-input]').input_value(), '')

    def test_nested_native_sources_and_suspension_at_blur(self):
        for nested in ('<i data-event-id=e1></i>', '<i data-market-id=wrong></i>',
                       '<i data-selection-id=other></i>', '<i class=suspended style=display:block>!</i>',
                       '<i data-event-id=e1></i><i data-event-id=e1></i>'):
            slip = dom.SLIP.replace('oninput="', 'onblur="this.previousElementSibling.insertAdjacentHTML(\'beforeend\',`'
                                    + nested + '`);')
            self.assertFalse(self.prepare(slip=slip).ready, nested)

    def test_mutation_after_odds_audit_is_not_accepted(self):
        record = self.adapter._record_audit

        def changed(**kw):
            seq = record(**kw)
            if kw['action'] == 'read_odds':
                self.page.locator('[data-test=betslip-leg]').evaluate("el=>el.dataset.marketId='other'")
            return seq

        with patch.object(self.adapter, '_record_audit', changed):
            self.assertFalse(self.prepare().ready)
        self.assertEqual(self.page.locator('input').input_value(), '')

    def test_audit_has_ticket_and_exact_market_both_times(self):
        other = dom.CARD.replace('opt:1', 'opt:2').replace('2.5', '3.5')
        with tempfile.TemporaryDirectory() as tmp:
            with AuditRecorder(audit_root=Path(tmp) / 'audit', bookmaker='FortunaSK', dry_run=True) as rec:
                with patch.object(self.adapter, '_audit', rec):
                    self.assertTrue(self.prepare(other + dom.CARD).ready)
            steps = read_attempt(rec.attempt_dir).steps
            evidence = {step['action']: (rec.attempt_dir / step['dom_snapshot']).read_text()
                        for step in steps if step['dom_snapshot']}
            self.assertIn('user-box-view', evidence['check_login'])
            self.assertNotIn('odds-button', evidence['check_login'])
            for action in ('click_selection', 'read_odds', 'fill_stake'):
                html = evidence[action]
                self.assertIn('betslip-leg', html)
                self.assertIn('odds-button', html)
                self.assertNotIn('ufo:opt:2', html)
