"""NikeSK: isolated Chromium, synthetic DOM only. Never submit or confirm."""
import unittest
from decimal import Decimal

from .base import AdapterSubmitStatus, SessionHealthStatus, StornoStatus
from .driver import PlaywrightPageDriver
from .nike import NikeSKAdapter

URL = 'https://nike.invalid/game'
HEADER = '''<header data-atid="header-container"><span data-atid="infobox-username">player</span>
<span data-atid="infobox-deposit-value">60,00 €</span></header>'''
ROW = '''<section data-game-state="PREMATCH" title="Zápas | Bet ID: 555">
<a data-atid="n1-bet-box" data-selection-id="777" onclick="pick()">
<span class="bet-left">Trnava</span> <span data-atid="n1-bet-odd">1.95</span></a></section>'''
SLIP = '''<div data-atid="te-slip"><div class="te-empty">Váš tiket je prázdny</div>
<div hidden id="selected"><div data-atid="ts-pick-view" id="te-pick-simple-555-777">
<div>Slovan vs Trnava</div><div>Trnava</div><span data-atid="ts-pick-odd">1.95</span></div>
<input type="text" data-atid="te-simple-stake-input"
 oninput="document.querySelector('output').textContent=(this.value * 1.95).toFixed(2)+' €'">
<output data-atid="te-submit-win"></output><button type="button" data-atid="te-submit">Staviť</button>
</div></div>'''
COVER = '<div class="cover"><button>Pokračovať</button></div>'
COOKIE = '''<div class="cover cookie-veil" id="cookie-veil"><div class="cookie-box">
<button type="button" class="uc-deny-button" onclick="this.closest('#cookie-veil').remove()">Len nevyhnutné</button>
</div></div>'''
TICKET = '''<div data-atid="open-ticket-row" data-ticket-id="NK-2002" data-ticket-status="otvorený"
 data-stake-cents="500"><span data-atid="ticket-storno-countdown">04:30</span>
<button type="button" data-atid="ticket-storno-btn">Storno tiketu</button></div>'''


class NikeGuardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        from tools.e2e.mock_bookmakers import chromium_executable

        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        cls.browser = pw.chromium.launch(executable_path=chromium_executable(pw), headless=True,
                                        args=['--host-resolver-rules=MAP * ~NOTFOUND'])
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        context = self.browser.new_context(offline=True, service_workers='block')
        self.addCleanup(context.close)
        self.page = context.new_page()
        self.page.route('**/*', lambda route: route.fulfill(content_type='text/html; charset=utf-8', body=self.html)
                        if route.request.url == URL else route.abort())
        self.adapter = NikeSKAdapter(PlaywrightPageDriver(self.page), action_timeout_s=0.4)

    def document(self, body, after_pick=''):
        self.html = '''<!doctype html><meta charset="utf-8"><style>
        .cover {position:fixed;inset:0;background:white;z-index:10} a {display:inline-block}
        </style><script>window.clicks=[];
        document.addEventListener('click', e=>clicks.push(e.target.closest('button,a')?.innerText || 'other'),true);
        function pick(){document.querySelector('.te-empty').hidden=true;
        document.getElementById('selected').hidden=false;''' + after_pick + '}</script>' + body

    def prepare(self, extra='', *, rows=ROW, after_pick=''):
        self.document(HEADER + rows + SLIP + extra, after_pick)
        return self.adapter.prepare_leg(URL, 'Zápas', 'Trnava', 5, '1.90', market_id='555', selection_id='777')

    def test_warm_exact_row_and_refusal_only(self):
        rows = ROW + ROW.replace('555', '5550').replace('pick()', 'throw Error()') * 200
        for banner in (COOKIE, ''):
            result = self.prepare(banner, rows=rows)
            self.assertTrue(result.ready, result.reason)
            self.assertEqual((result.observed_odds, result.potential_payout_cents), (Decimal('1.95'), 975))
            self.assertEqual(self.adapter.submit_leg(result).status, AdapterSubmitStatus.DRY_RUN_HALT)
            self.assertEqual(self.page.evaluate('clicks'), (['Len nevyhnutné'] if banner else []) + ['Trnava 1.95'])
            if not banner:
                timings = result.metadata['timings']
                print('Nike warm (ms):', timings['select_and_odds_ms'], timings['fill_stake_ms'])

    def test_unknown_consent_covered_refusal_and_duplicate(self):
        for extra in (COVER, COOKIE.replace('Len nevyhnutné', 'Súhlasím'), COOKIE + COVER,
                      COOKIE.replace('type="button"', 'type="submit"'), COOKIE + COOKIE):
            with self.subTest(extra=extra):
                self.assertFalse(self.prepare(extra).ready)
                self.assertEqual(self.page.evaluate('clicks'), [])

    def test_cover_after_pick_prevents_stake(self):
        result = self.prepare(after_pick=f"document.body.insertAdjacentHTML('beforeend','{COVER}')")
        self.assertFalse(result.ready)
        self.assertEqual(self.page.locator('input').input_value(), '')
        self.assertEqual(self.page.evaluate('clicks'), ['Trnava 1.95'])

    def test_readonly_stake_and_duplicate_headers(self):
        result = self.prepare(after_pick="document.querySelector('input').readOnly=true;")
        self.assertFalse(result.ready)
        self.assertEqual(self.page.locator('input').input_value(), '')
        self.assertFalse(self.prepare(HEADER).ready)
        self.assertEqual(self.page.evaluate('clicks'), [])

    def test_no_unscoped_fallback_or_duplicate(self):
        for rows in (ROW.replace('555', '5550'), ROW.replace('PREMATCH', 'LIVE'), ROW + ROW,
                     ROW.replace('777', '7770'), ROW.replace('Trnava', 'Slovan')):
            with self.subTest(rows=rows):
                self.assertFalse(self.prepare(rows=rows).ready)
                self.assertEqual(self.page.evaluate('clicks'), [])

    def test_human_otp_and_guest_override_balance(self):
        for gate, status in (('<input autocomplete="one-time-code">', SessionHealthStatus.NEEDS_ATTENTION),
                             ('<input name="otp">', SessionHealthStatus.NEEDS_ATTENTION),
                             ('<button data-atid="header-login-button">Login</button>', SessionHealthStatus.LOGGED_OUT)):
            self.assertFalse(self.prepare(gate + COOKIE).ready)
            self.assertEqual(self.adapter.check_session_health().status, status)
            self.assertEqual(self.page.evaluate('clicks'), [])

    def test_storno_scoped_clock_and_hit(self):
        for row, halt in ((TICKET, True), (TICKET + COVER, False), (TICKET.replace('04:30', '00:00'), False),
                          (TICKET.replace('04:30', '05:01'), False), (TICKET.replace('04:30', '?'), False),
                          (TICKET.replace('Storno tiketu', 'Storno všetkých tiketov'), False),
                          (TICKET.replace('Storno tiketu', 'Stornovať'), True),
                          (TICKET.replace('type="button"', 'type="submit"'), False),
                          (TICKET.replace('</div>', '<span class="storno-countdown">00:01</span></div>'), False),
                          (TICKET + TICKET, False), (TICKET.replace('NK-2002', 'NK-20020'), False)):
            with self.subTest(row=row):
                self.document(HEADER + row)
                self.page.goto(URL)
                result = self.adapter.cancel_leg_online('NK-2002', accepted_at=1000, now_ts=1030,
                                                        expected_stake_eur=5, tickets_url=URL)
                self.assertEqual(result.status == StornoStatus.DRY_RUN_HALT, halt, result.reason)
                self.assertFalse(result.verified)
                self.assertEqual(self.page.evaluate('clicks'), [])
