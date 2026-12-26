"""Synthetic Stake only: Chromium is offline; no bookmaker or localhost server."""
import tempfile
import unittest
from decimal import Decimal, localcontext
from pathlib import Path

from ..adapter import CancelTicketRequest
from ..audit import AuditRecorder, read_attempt
from .base import AdapterPrepareStatus, AdapterSubmitStatus, PilotLockError, StornoStatus
from .stake import StakeAdapter, _native_amount

URL = 'http://localhost/sports/fixture-7'
CONFIG = dict(locale='x-stake-test', jurisdiction='TEST', currency='BTC', eur_per_unit='50000')
IDENTITY = '''data-fixture-id="fixture-7" data-market-id="m1" data-selection-id="s1"
              data-market="Winner" data-status="open" data-phase="prematch"'''
HTML = f'''<!doctype html><meta charset="utf-8"><title>Offline fixture</title>
<body data-locale="x-stake-test" data-jurisdiction="TEST" data-session="active" data-currency="BTC">
<dialog data-testid="fixture-help">How to read odds
<button type="button" data-testid="dismiss-help" onclick="dismissed++;this.parentElement.close()">Close</button></dialog>
<button type="button" data-testid="fixture-outcome" {IDENTITY} onclick="picks++;empty.hidden=true;single.hidden=false">
<span class="event-name">A - B</span><span class="selection-name">A</span><span class="odds-value">2.12</span></button>
<aside data-testid="betslip-container">
<div id="empty" data-testid="betslip-empty">Your Bet Slip is Empty</div>
<section id="single" hidden>
<div data-testid="betslip-bet" {IDENTITY}>
<span data-testid="betslip-bet-event">A - B</span><span data-testid="betslip-bet-selection">A</span>
<span data-testid="betslip-odds-payout">2.10</span></div>
<input data-testid="betslip-stake-input" data-currency="EUR" oninput="quote.hidden=this.value!=='5'">
<div id="quote" hidden>
<output data-testid="native-stake" data-currency="BTC">0.00010000</output>
<output data-testid="native-payout" data-currency="BTC">0.00021000</output>
<output data-testid="betslip-potential-payout" data-currency="EUR">10.50</output></div>
<button data-testid="fixture-submit" onclick="submits++">Place Bet</button></section></aside>
<script>let picks=0,dismissed=0,submits=0;document.querySelector('dialog').showModal()</script>'''


class TestStakeLimits(unittest.TestCase):
    def test_exact_native_units(self):
        with localcontext() as ctx:
            ctx.prec = 3
            for currency, digits in [('BTC', 8), ('ETH', 18), ('USDT', 6)]:
                unit = '0.' + '0' * (digits - 1) + '1'
                self.assertEqual(_native_amount(unit, currency), Decimal(unit))
                for invalid in [unit + '1', '1e-4', '-1', 'NaN', 'Infinity', '0', 0.0001, True, None]:
                    self.assertIsNone(_native_amount(invalid, currency))

    def test_no_real_locale_jurisdiction_or_unknown_currency(self):
        with self.assertRaises(PilotLockError):
            StakeAdapter(None)
        for field, values in [('jurisdiction', ('SK', 'SR', 'sk', 'Slovakia', 'US', '', None)),
                              ('locale', ('sk-SK', 'sk', 'en-US', 'x-stake-test-SK', None)),
                              ('currency', ('USD', 'EUR', 'btc', 'DOGE', None)),
                              ('eur_per_unit', (True, 50000.0, '0', '-1', '5e4', 'NaN', 'Infinity', None))]:
            for value in values:
                with self.subTest(field=field, value=value), self.assertRaises((ValueError, PilotLockError)):
                    StakeAdapter(None, **dict(CONFIG, **{field: value}))


class TestStakeChromium(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        cls.browser = pw.chromium.launch(channel='chrome', args=['--disable-background-networking'])
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        ctx = self.browser.new_context(offline=True, service_workers='block')
        self.addCleanup(ctx.close)
        self.html = HTML
        self.requests = []
        self.status = 200

        def route(r):
            self.requests.append(r.request.url)
            if r.request.url == URL:
                r.fulfill(status=self.status, content_type='text/html; charset=utf-8', body=self.html)
            else:
                r.abort()

        ctx.route('**/*', route)
        self.page = ctx.new_page()
        self.adapter = StakeAdapter(self.page, **CONFIG)

    def tearDown(self):
        self.assertFalse(set(self.requests) - {URL})
        if self.page.url == URL:
            self.assertEqual(self.page.evaluate('submits'), 0)

    def prepare(self, **kw):
        return self.adapter.prepare_leg(**dict(dict(match_url=URL, event_name='A - B', market='Winner',
            market_id='m1', selection='A', selection_id='s1', stake_eur=5, min_acceptable_odds='2.00'), **kw))

    def test_forensic_dry_run_and_explicit_receipt(self):
        with tempfile.TemporaryDirectory() as tmp, AuditRecorder(
                audit_root=Path(tmp), bookmaker='Stake', dry_run=True) as rec:
            p = self.prepare(audit=rec)
            self.assertTrue(p.ready, p.reason)
            self.assertEqual(self.requests, [URL])
            self.assertEqual(self.page.evaluate('[dismissed,picks,submits]'), [1, 1, 0])
            self.assertEqual(self.page.locator('input').input_value(), '5')
            self.assertEqual(p.observed_odds, Decimal('2.10'))
            self.assertEqual(p.potential_payout_cents, 1050)
            self.assertFalse(p.to_core_result().storno_available)
            p = self.adapter.recheck_prepared_leg(p, audit=rec)
            self.assertTrue(p.ready, p.reason)
            halt = self.adapter.submit_leg(p, audit=rec)
            self.assertEqual(halt.status, AdapterSubmitStatus.DRY_RUN_HALT, halt.reason)
            self.assertIsNotNone(halt.submit_xy)
            steps = {s['action']: s for s in read_attempt(rec.attempt_dir).steps}
            self.assertLessEqual({'open_match', 'click_selection', 'read_odds', 'fill_stake', 'dry_run_halt'}, steps.keys())
            self.assertNotIn('submit_click', steps)
            for key in ('before_screenshot', 'after_screenshot', 'dom_snapshot', 'click_xy'):
                self.assertTrue(steps['click_selection'][key], key)
            self.assertTrue(steps['dry_run_halt']['meta']['zero_submit_click'])
        self.page.evaluate('''() => document.body.insertAdjacentHTML('beforeend',
            '<div data-testid="bet-receipt" data-ticket-id="ST-12345">Ticket ST-11111</div>')''')
        self.assertEqual(self.adapter._inspect_receipt_modal()['ticket_id'], 'ST-12345')
        self.page.locator('[data-testid="bet-receipt"]').evaluate("e=>e.removeAttribute('data-ticket-id')")
        self.assertIsNone(self.adapter._inspect_receipt_modal())

    def test_offline_session_requires_exact_requested_fixture_without_redirects(self):
        self.page.goto(URL)
        self.assertFalse(self.adapter.check_session_health(record_audit=False).healthy)
        self.assertTrue(self.prepare().ready)
        for meta in (dict(url=URL + '0'), dict(url='https://elsewhere.invalid/'),
                     dict(url=URL, redirect_chain=[dict(url=URL, status=302, location=URL)])):
            with self.subTest(meta=meta):
                health = self.adapter.check_session_health(response_meta=dict(status=200, **meta), record_audit=False)
                self.assertFalse(health.healthy)
                self.assertFalse(health.logged_in)
        self.page.evaluate("history.replaceState(null, '', '/sports/fixture-70')")
        self.assertFalse(self.adapter.check_session_health(record_audit=False).healthy)

    def test_no_navigation_for_unsafe_url_or_fractional_stake(self):
        for url in ('https://elsewhere.invalid/sports/fixture-7', URL + '?x', URL + '/..',
                    URL.replace('localhost', 'localhost.invalid'), URL.replace('localhost', 'a@localhost')):
            self.assertEqual(self.prepare(match_url=url).status, AdapterPrepareStatus.NAVIGATION_ERROR)
        for amount in (True, 0, 1.5):
            self.assertEqual(self.prepare(stake_eur=amount).status, AdapterPrepareStatus.INVALID_STAKE)
        self.assertFalse(self.requests)

    def test_access_stop_before_dismiss_or_pick(self):
        for self.status, self.html in [(403, HTML), (200, HTML.replace('"TEST"', '"SK"')),
                                      (200, HTML.replace('x-stake-test', 'sk-SK')),
                                      (200, HTML.replace('BTC', 'EUR'))]:
            self.assertFalse(self.prepare().ready)
            self.assertEqual(self.page.evaluate('[dismissed,picks]'), [0, 0])

    def test_unknown_popup_or_wrong_target_never_clicked(self):
        for self.html in (HTML.replace('>Close<', '>Accept<'), HTML.replace('fixture-help', 'unknown'),
                          HTML.replace('m1', 'm2', 1), HTML.replace('prematch', 'live', 1),
                          HTML.replace('>2.12<', '>1.90<'), HTML.replace('>2.12<', '>N/A<'),
                          HTML + '<div style="position:fixed;inset:0;z-index:99">overlay</div>'):
            self.assertFalse(self.prepare().ready)
            self.assertEqual(self.page.evaluate('picks'), 0)

    def test_post_click_identity_and_exact_money(self):
        for old, new in [('data-testid="betslip-bet" data-fixture-id="fixture-7"',
                          'data-testid="betslip-bet" data-fixture-id="fixture-9"'),
                         ('>2.10<', '>1.90<'), ('0.00010000', '0.000100001'),
                         ('0.00021000', '0.00021001'), ('10.50', '10.51'),
                         ('betslip-potential-payout', 'missing'), ('data-currency="EUR"', 'data-currency="BTC"')]:
            with self.subTest(new=new):
                self.html = HTML.replace(old, new)
                self.assertFalse(self.prepare().ready)

    def test_pre_halt_rereads_currency_price_and_hit_target(self):
        for script in ["document.body.dataset.jurisdiction='SK'", "quote.firstElementChild.textContent='0.00010001'",
                       "document.querySelector('[data-testid=betslip-odds-payout]').textContent='2.05'",
                       "document.body.insertAdjacentHTML('beforeend','<div style=position:fixed;inset:0>overlay</div>')"]:
            with self.subTest(script=script):
                p = self.prepare()
                self.assertTrue(p.ready, p.reason)
                self.page.evaluate(script)
                self.assertEqual(self.adapter.submit_leg(p).status, AdapterSubmitStatus.ABORTED)

    def test_no_online_storno_or_live(self):
        request = CancelTicketRequest('e', 'i', 'c', 'Stake', 'T-1', 500, 101, 105)
        for ticket in ('T-1', request):
            result = self.adapter.cancel_leg_online(ticket)
            self.assertEqual(result.status, StornoStatus.STORNO_FAILED)
            self.assertEqual(result.reason, 'no_online_storno')
            self.assertFalse(result.verified)
            self.assertIsNone(result.storno_window_seconds)
        for flag in (False, 1, None):
            for func, arg in [(self.adapter.submit_leg, None), (self.adapter.cancel_leg_online, request)]:
                with self.assertRaises(PilotLockError):
                    func(arg, dry_run=flag)
        with self.assertRaises(PilotLockError):
            self.adapter.query_ticket_status('T-1', tickets_url=URL)
        self.assertFalse(self.adapter.clear_betslip())
        self.assertFalse(self.requests)


if __name__ == '__main__':
    unittest.main()
