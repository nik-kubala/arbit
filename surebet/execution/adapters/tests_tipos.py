"""Tipos: offline Chromium, local Betsys server and synthetic e-ticket details."""
import unittest

from ..journal import LiveExecutionForbiddenError
from ..readers.fixtures.bookmaker_pages import tipos_active_cap_page
from .base import AdapterSubmitStatus, SessionHealthStatus, StornoStatus, TicketStatus
from .tipos import TiposAdapter

TID = 'TIPOS-2026-0301'
LEDGER = '''<div data-test-role="ledger__credit-row" data-ticket-id="TIPOS-2026-0301"
 data-ledger-entry-id="L12" data-direction="credit" data-currency="EUR"
 data-refunded-cents="400" data-confirmed-at="1030">Storno e-tiketu</div>'''


class TiposTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        from tools.e2e.mock_bookmakers import MockBookmakerCluster, chromium_executable

        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        cls.browser = pw.chromium.launch(executable_path=chromium_executable(pw), headless=True,
            args=['--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1'])
        cls.addClassCleanup(cls.browser.close)
        cls.cluster = MockBookmakerCluster()
        cls.addClassCleanup(cls.cluster.close)

    def setUp(self):
        from tools.e2e.mock_bookmakers import HARNESS_INIT_SCRIPT, OfflineRouteBridge, make_leg

        self.cluster.reset_all()
        self.server = self.cluster.server('Tipos')
        self.server.configure(logged_in=True)
        context = self.browser.new_context(offline=True, service_workers='block')
        self.addCleanup(context.close)
        self.bridge = OfflineRouteBridge(self.cluster)
        self.bridge.attach(context)
        context.add_init_script(HARNESS_INIT_SCRIPT)
        self.page = context.new_page()
        self.adapter = TiposAdapter(self.page, action_timeout_s=1)
        leg = make_leg('Tipos')
        self.args = dict(match_url=leg['deep_link']['event_url'], market=leg['market_name'],
                         selection=leg['selection_name'], market_id=leg['market_id'], selection_id=leg['selection_id'],
                         event_name=leg['event_name'], stake_eur=7, min_acceptable_odds='2.05')

    def tearDown(self):
        self.assertEqual(self.bridge.continued_count, 0)
        self.assertEqual(self.bridge.aborted, [])
        self.assertFalse(self.page.evaluate('window.__submits?.length'))
        self.assertFalse(self.page.evaluate('window.__clicks?.some(c=>c.trap)'))

    def test_cookie_exact_pick_stake_and_halt(self):
        self.server.configure(cookie_banner=True)
        leg = self.adapter.prepare_leg(**self.args)
        self.assertTrue(leg.ready, leg.reason)
        self.assertEqual(leg.potential_payout_cents, 1470)
        self.assertEqual(self.page.evaluate('window.__clicks.map(c=>c.price || c.text)'), ['Odmietnuť', 'correct'])
        self.assertEqual(self.adapter.submit_leg(leg).status, AdapterSubmitStatus.DRY_RUN_HALT)
        with self.assertRaises(LiveExecutionForbiddenError):
            self.adapter.submit_leg(leg, dry_run=False)
        self.page.evaluate('ticketWrapper.tickets[0].selections[0].key="555-0-19d778-778_1"')
        self.assertFalse(self.adapter.recheck_prepared_leg(leg).ready)

    def test_reject_foreign_slip_otb_ambiguity_and_guest(self):
        for flag, value in [('foreign_slip', True), ('otb_enabled', True), ('duplicate_row', True),
                            ('disabled', True), ('logged_in', False)]:
            with self.subTest(flag=flag):
                self.server.configure(**{flag: value})
                self.assertFalse(self.adapter.prepare_leg(**self.args, clear_betslip_if_non_empty=True).ready)
                self.assertEqual(self.page.evaluate('window.__clicks'), [])
                self.server.configure(**{flag: not value})
        for key in ('market_id', 'selection_id', 'event_name', 'selection', 'market'):
            with self.subTest(key=key):
                self.assertFalse(self.adapter.prepare_leg(**(self.args | {key: '99'})).ready)
                self.assertEqual(self.page.evaluate('window.__clicks'), [])

    def test_promo_covers_cookie_and_rate(self):
        self.page.add_init_script('''document.addEventListener('DOMContentLoaded',()=>{
            const p=document.createElement('button');p.textContent='Aktivovať bonus';
            p.style='position:fixed;inset:0;z-index:2147483647;width:100%;height:100%';document.body.append(p)})''')
        for cookie in (True, False):
            self.server.configure(cookie_banner=cookie)
            self.assertFalse(self.adapter.prepare_leg(**self.args).ready)
            self.assertEqual(self.page.evaluate('window.__clicks'), [])

    def test_session_logout_unknown_and_otp(self):
        self.page.goto(self.args['match_url'])
        self.page.set_content('<button data-test-role="logout">Odhlásiť</button>')
        self.assertFalse(self.adapter.check_session_health().healthy)
        for tag, status in [('<button data-test-role="login">Prihlásiť</button>', SessionHealthStatus.LOGGED_OUT),
                            ('<input autocomplete="one-time-code">', SessionHealthStatus.NEEDS_ATTENTION),
                            ('<span data-test-role="user-balance">10 €</span>', SessionHealthStatus.NEEDS_ATTENTION)]:
            self.page.set_content('<div data-test-role="user-balance">50 €</div>' + tag)
            self.assertEqual(self.adapter.check_session_health().status, status)

    def detail(self, *, status='accepted', ledger='', extra='', clock='00:48', tid=TID):
        if self.page.url == 'about:blank':
            self.page.goto(self.args['match_url'])
        doc = tipos_active_cap_page()
        doc = doc[0:doc.index('<main>')] + doc[doc.index('<section class="panel receipt-card'):doc.index('</main>')]
        if status != 'accepted':
            doc = doc.replace('data-status="accepted"', f'data-status="{status}" data-cancellation-ref="C11" '
                              'data-cancelled-at="1020"').replace('Prijatý', 'Stornovaný')
        self.page.set_content(doc.replace(TID, tid).replace('00:48', clock) + ledger + extra)
        self.page.evaluate('() => {window.actions=0; document.onclick=()=>window.actions++}')

    def test_storno_deadlines_scope_and_zero_clicks(self):
        for dom, args, allowed in [({}, {}, True), ({'clock': '00:00'}, {}, False), ({'clock': '?'}, {}, False),
                                   ({'clock': '01:01'}, {}, False), ({'tid': TID+'0'}, {}, False),
                                   ({'status': 'unknown'}, {}, False), ({}, {'expected_stake_eur': 5}, False),
                                   ({}, {'now_ts': 1060}, False), ({}, {'event_start_at': 1010}, False),
                                   ({}, {'event_start_at': None}, False), ({}, {'is_live': True}, False),
                                   ({}, {'is_mixed': True}, False), ({}, {'is_virtual': True}, False)]:
            with self.subTest(dom=dom, args=args):
                self.detail(**dom)
                opts = dict(accepted_at=1000, now_ts=1010, event_start_at=1100, expected_stake_eur=4)
                result = self.adapter.cancel_leg_online(TID, **(opts | args))
                self.assertEqual(result.status == StornoStatus.DRY_RUN_HALT, allowed, result.reason)
                self.assertFalse(result.verified)
                self.assertEqual(self.page.evaluate('window.actions'), 0)
        with self.assertRaises(LiveExecutionForbiddenError):
            self.adapter.cancel_leg_online(TID, dry_run=False)

    def test_refund_needs_two_independent_proofs(self):
        def query(**kw):
            return self.adapter.query_ticket_status(TID, **(dict(accepted_at=1000, now_ts=1040,
                                                                expected_stake_cents=400) | kw))
        self.detail(status='cancelled', ledger=LEDGER)
        result = query()
        self.assertEqual(result.status, TicketStatus.CANCELLED)
        self.assertTrue(result.dual_proof_confirmed, result.reason)
        self.assertFalse(query(accepted_at=1021).dual_proof_confirmed)
        self.assertFalse(query(expected_stake_cents=401).dual_proof_confirmed)
        self.assertFalse(query(accepted_at=None).dual_proof_confirmed)
        for ledger in ('', LEDGER + LEDGER, LEDGER.replace(TID, TID+'0'), LEDGER.replace('400', '401'),
                       LEDGER.replace('EUR', 'USD'), LEDGER.replace('1030', '1010'), LEDGER.replace('1030', '1041'),
                       LEDGER.replace('L12', 'C11'), LEDGER.replace('direction="credit"', 'direction="debit"')):
            with self.subTest(ledger=ledger):
                self.detail(status='cancelled', ledger=ledger)
                self.assertFalse(query().dual_proof_confirmed)
                self.assertEqual(self.page.evaluate('window.actions'), 0)
        self.detail(status='not cancelled', ledger=LEDGER)
        self.assertEqual(query().status, TicketStatus.UNKNOWN)
        self.detail(ledger=LEDGER)
        self.assertFalse(query().dual_proof_confirmed)
        self.detail(status='cancelled', ledger=LEDGER)
        self.page.evaluate("document.querySelector('[data-cancellation-ref]').removeAttribute('data-cancellation-ref')")
        self.assertFalse(query().dual_proof_confirmed)
