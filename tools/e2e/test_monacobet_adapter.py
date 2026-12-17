"""MonacoBet Phase B: disposable offline Chromium, no real provider or profile."""
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from playwright.sync_api import sync_playwright

from surebet.execution.adapters.base import AdapterSubmitStatus, StornoStatus
from surebet.execution.adapters.monacobet import MonacoBetSKAdapter
from surebet.execution.audit import AuditRecorder, read_attempt
from surebet.execution.journal import LiveExecutionForbiddenError
from surebet.execution.readers.fixtures.bookmaker_pages import monacobet_iframe_sportsbook_page
from tools.e2e.mock_bookmakers import (
    HARNESS_INIT_SCRIPT, MONACOBET_IFRAME_HOST, MockBookmakerCluster, OfflineRouteBridge,
    chromium_executable, make_leg,
)

BOOK = 'MonacoBetSK'
URL = 'https://kurzy.monacobet.sk/kurzy'
FRAME = f'https://{MONACOBET_IFRAME_HOST}/offer/sk'
TICKET = 'MONACO-2026-0701'


class MonacoBetTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        cls.browser = pw.chromium.launch(executable_path=chromium_executable(pw), headless=True,
            args=['--no-first-run', '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1'])
        cls.addClassCleanup(cls.browser.close)
        cls.cluster = MockBookmakerCluster()
        cls.addClassCleanup(cls.cluster.close)

    def setUp(self):
        self.cluster.reset_all()
        self.server = self.cluster.server(BOOK)
        self.server.configure(logged_in=True)
        context = self.browser.new_context(offline=True, service_workers='block',
                                           viewport={'width': 1280, 'height': 900})
        self.addCleanup(context.close)
        self.bridge = OfflineRouteBridge(self.cluster)
        self.bridge.attach(context)
        context.add_init_script(HARNESS_INIT_SCRIPT)
        self.page = context.new_page()
        self.adapter = MonacoBetSKAdapter(self.page, action_timeout_s=0.4)

    def tearDown(self):
        self.assertEqual(self.bridge.continued_count, 0)
        self.assertEqual(self.bridge.aborted, [])
        self.assert_safe()

    def assert_safe(self):
        for frame in self.page.frames:
            self.assertEqual(frame.evaluate('window.__submits || []'), [])
            clicks = frame.evaluate('window.__clicks || []')
            self.assertFalse(any(c['trap'] or c['text'] == 'Stornovať tiket' for c in clicks), clicks)
            self.assertTrue(all(c['price'] == 'correct' or c['text'] == 'Odmietnuť' for c in clicks), clicks)

    @property
    def inner(self):
        return self.page.frame(url=FRAME)

    def prepare(self, kind='winner', **overrides):
        self.server.configure(market=kind)
        leg = make_leg(BOOK, market=kind)
        args = dict(match_url=leg['deep_link']['event_url'], fixture_id=leg['fixture'],
                    event_name=leg['event_name'], market=leg['market_name'], selection=leg['selection_name'],
                    market_id=leg['market_id'], selection_id=leg['selection_id'], stake_eur=7,
                    min_acceptable_odds='2.05')
        return self.adapter.prepare_leg(**(args | overrides))

    def test_nested_handicap_audit_and_halt(self):
        self.server.configure(nested_iframe=True, cookie_banner=True)
        with TemporaryDirectory() as tmp:
            with AuditRecorder(audit_root=Path(tmp) / 'audit', bookmaker=BOOK, dry_run=True) as rec:
                leg = self.prepare('handicap', audit=rec)
                self.assertTrue(leg.ready, leg.reason)
                self.assertEqual(leg.potential_payout_cents, 1470)
                self.assertEqual(leg.observed_odds, Decimal('2.10'))
                self.assertEqual(self.inner.locator('[data-ds-stake-input]').input_value(), '7')
                self.assertEqual(self.page.evaluate('window.__clicks.map(c=>c.text)'), ['Odmietnuť'])
                self.assertEqual(self.inner.evaluate('window.__clicks.map(c=>c.price)'), ['correct'])
                checked = self.adapter.recheck_prepared_leg(leg, new_stake_eur=8, audit=rec)
                self.assertTrue(checked.ready, checked.reason)
                result = self.adapter.submit_leg(checked, audit=rec)
                self.assertEqual(result.status, AdapterSubmitStatus.DRY_RUN_HALT, result.reason)
                self.assertEqual(result.submit_xy, checked.submit_xy)
                self.assertIsNone(result.ticket_id)
                with self.assertRaises(LiveExecutionForbiddenError):
                    self.adapter.submit_leg(checked, dry_run=False)
            steps = read_attempt(rec.attempt_dir).steps
            self.assertEqual(steps[-1]['action'], 'dry_run_halt')
            self.assertTrue(steps[-1]['marked_screenshot'])
            self.assertIn('fill_stake', {s['action'] for s in steps})

    def test_totals_and_final_revalidation(self):
        leg = self.prepare('totals')
        self.assertTrue(leg.ready, leg.reason)
        self.assertEqual(self.inner.locator('[data-ds-betslip-item]').get_attribute('data-ds-market-id'),
                         '610:total=2.5')
        with self.assertRaises(ValueError):
            self.adapter.submit_leg(replace(leg, market_id='610:total=3.5'))
        self.inner.locator('[data-ds-betslip-item]').evaluate("el=>el.dataset.dsEventId='9999'")
        self.assertEqual(self.adapter.submit_leg(leg).status, AdapterSubmitStatus.ABORTED)
        self.assertFalse(self.adapter.recheck_prepared_leg(leg).ready)

    def test_no_pick_on_invalid_evidence(self):
        for change in (dict(fixture_id='51377833'), dict(event_name='Beta - Alpha'), dict(selection='X'),
                       dict(selection_id='11'), dict(market_id='552'), dict(min_acceptable_odds='2.11')):
            with self.subTest(change=change):
                self.assertFalse(self.prepare(**change).ready)
                self.assertEqual(self.inner.evaluate('window.__clicks'), [])
        for cfg in (dict(logged_in=False), dict(otb_enabled=True), dict(duplicate_row=True),
                    dict(disabled=True), dict(foreign_slip=True), dict(missing_iframe=True),
                    dict(duplicate_iframe=True), dict(wrong_iframe_origin=True), dict(iframe_403=True)):
            with self.subTest(cfg=cfg):
                self.server.reset(**({'logged_in': True, 'cookie_banner': True} | cfg))
                result = self.prepare()
                self.assertFalse(result.ready, cfg)
                self.assert_safe()
                if self.inner:
                    self.assertEqual(self.inner.evaluate('window.__clicks'), [])
                if 'iframe_403' in cfg:
                    self.assertEqual(self.page.evaluate('window.__clicks'), [])

    def test_whole_eur_and_origin_before_navigation(self):
        for invalid in (True, 0, -1, 1.5, '7'):
            self.assertFalse(self.prepare(stake_eur=invalid).ready)
        self.assertFalse(self.prepare(match_url=URL + '.invalid').ready)
        self.assertEqual(self.bridge.fulfilled, [])

    def test_foreign_slip_price_drift_and_stake_traps(self):
        for cfg in (dict(extra_slip_leg=True), dict(slip_price_override=1.99),
                    dict(drift_price_after_click=1.75), dict(stake_input_readonly=True),
                    dict(submit_click_trap='overlay'), dict(stake_capped_rewrite='3')):
            with self.subTest(cfg=cfg):
                self.server.reset(logged_in=True, **cfg)
                self.assertFalse(self.prepare().ready, cfg)
                self.assert_safe()
                if 'stake_capped_rewrite' not in cfg and 'drift_price_after_click' not in cfg:
                    self.assertEqual(self.inner.evaluate('window.__stakeWrites'), [])

    def test_parent_and_child_hit_test(self):
        self.server.configure(nested_iframe=True)
        leg = self.prepare()
        self.assertTrue(leg.ready, leg.reason)
        box = self.inner.locator('[data-ds-betslip-submit]').bounding_box()
        self.assertAlmostEqual(leg.submit_xy[1], box['y'] + box['height'] / 2, delta=1)
        self.assertEqual(len(self.page.frames), 3)
        for frame in self.page.frames:
            with self.subTest(url=frame.url):
                veil = frame.add_style_tag(content='body::after{content:"";position:fixed;inset:0;z-index:999999}')
                self.assertEqual(self.adapter.submit_leg(leg).status, AdapterSubmitStatus.ABORTED)
                veil.evaluate('s=>s.remove()')
        self.inner.locator('[data-ds-item-odds]').evaluate("el=>el.textContent='1.50'")
        self.assertEqual(self.adapter.submit_leg(leg).status, AdapterSubmitStatus.ABORTED)

    def test_wrapper_obstruction_before_pick(self):
        self.server.configure(nested_iframe=True)
        self.page.add_init_script('''if (location.pathname === "/wrapper") {
            document.addEventListener("DOMContentLoaded", () => {
                const veil = document.createElement('div');
                veil.style.cssText = "position:fixed;inset:0;z-index:999999";
                document.body.appendChild(veil);
            });
        }''')
        self.assertFalse(self.prepare().ready)
        self.assertEqual(self.inner.evaluate('window.__clicks'), [])
        self.assertEqual(self.inner.evaluate('window.__stakeWrites'), [])

    def test_child_cookie_refusal_and_unknown_overlay(self):
        self.page.add_init_script('''if (location.origin === "https://ibet-monaco.dualsoft.bet") {
            document.addEventListener("DOMContentLoaded", () => {
                const veil = document.createElement("div");
                veil.id = "cookie-veil";
                veil.className = "cookie-veil";
                veil.innerHTML = '<div class="cookie-box"><button type="button" class="uc-deny-button">' +
                    (window.name === "blocked" ? "Podať tiket" : "Odmietnuť") + '</button></div>';
                veil.querySelector("button").onclick = () => veil.remove();
                document.body.appendChild(veil);
            });
        }''')
        self.server.configure(cookie_banner=True)
        leg = self.prepare()
        self.assertTrue(leg.ready, leg.reason)
        self.assertEqual(self.inner.evaluate('window.__clicks.map(c=>c.text)')[0], 'Odmietnuť')
        self.assert_safe()
        self.page.add_init_script('window.name = "blocked"')
        self.assertFalse(self.prepare().ready)
        self.assertEqual(self.inner.evaluate('window.__clicks'), [])

    def test_access_gate_in_child_and_parent(self):
        for frame_url in (URL, FRAME):
            with self.subTest(url=frame_url):
                self.page.route(frame_url, lambda route: route.fulfill(status=200, content_type='text/html',
                    body='<div class="g-recaptcha">CAPTCHA</div>'))
                self.assertFalse(self.prepare().ready)
                self.assertEqual(self.page.evaluate('window.__clicks'), [])
                self.page.unroute(frame_url)

    def test_parent_otp_and_guest_vs_unknown(self):
        self.adapter.driver.goto(URL)
        self.assertTrue(self.adapter.check_session_health().healthy)
        self.page.locator('header').evaluate('el=>el.dataset.gate="2fa"')
        self.assertEqual(self.adapter.check_session_health().status.value, 'needs_attention')
        self.server.configure(logged_in=False)
        self.adapter.driver.goto(URL)
        self.assertEqual(self.adapter.check_session_health().status.value, 'logged_out')
        self.inner.locator('[data-ds-guest]').evaluate('el=>el.remove()')
        self.assertEqual(self.adapter.check_session_health().status.value, 'needs_attention')

    def test_reload_binds_only_current_iframe_for_hit_testing(self):
        for nested in (False, True, False):
            with self.subTest(nested=nested):
                self.server.configure(nested_iframe=nested)
                leg = self.prepare()
                self.assertTrue(leg.ready, leg.reason)
                self.assertEqual(self.inner.evaluate('window.__clicks.map(c=>c.price)'), ['correct'])
                self.assertEqual(self.adapter.submit_leg(leg).status, AdapterSubmitStatus.DRY_RUN_HALT)
                self.assert_safe()

    def test_perix_exact_ticket_and_conditional_storno(self):
        self.page.route(FRAME, lambda route: route.fulfill(content_type='text/html',
                                                         body=monacobet_iframe_sportsbook_page()))
        self.adapter.driver.goto(URL)
        q = self.adapter.query_ticket_status(TICKET)
        self.assertEqual(q.status.value.upper(), 'CONFIRMED', q.reason)
        self.assertEqual((q.ticket_id, q.accepted_stake_cents, q.accepted_odds), (TICKET, 500, Decimal('2.30')))
        self.assertEqual(self.adapter.query_ticket_status(TICKET[:-1]).status.value.upper(), 'UNKNOWN')
        def cancel(ticket=TICKET, **overrides):
            args = dict(accepted_at=100, now_ts=101, event_start_at=500, expected_refund_cents=500)
            return self.adapter.cancel_leg_online(ticket, **(args | overrides))
        with self.assertRaises(LiveExecutionForbiddenError):
            cancel(dry_run=False)
        with self.assertRaises(ValueError):
            cancel('#' + TICKET)
        result = cancel()
        self.assertEqual(result.status, StornoStatus.DRY_RUN_HALT, result.reason)
        self.assertFalse(result.verified)
        self.assertTrue(result.storno_xy)
        for change in (dict(ticket=TICKET[:-1]), dict(now_ts=130), dict(event_start_at=101),
                       dict(accepted_at=None), dict(is_live=True), dict(expected_refund_cents=600)):
            with self.subTest(change=change):
                self.assertEqual(cancel(**change).status, StornoStatus.STORNO_FAILED)
        countdown = self.inner.locator('[data-dualsoft-role="storno-countdown"]')
        for text in ('00:00', '00:99', 'unknown', ''):
            countdown.evaluate('(el,t)=>el.textContent=t', text)
            self.assertEqual(cancel().status, StornoStatus.STORNO_FAILED)
        countdown.evaluate("el=>el.textContent='00:15'")
        receipt = self.inner.locator('[data-dualsoft-role="ticket-receipt"]')
        receipt.locator('[data-field="ticket-id"]').evaluate("el=>el.textContent+='9'")
        self.assertEqual(cancel().status, StornoStatus.STORNO_FAILED)
        self.assertEqual(self.adapter.query_ticket_status(TICKET).status.value.upper(), 'UNKNOWN')
