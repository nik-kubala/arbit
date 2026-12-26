"""Tipos: offline Chromium, local Betsys server and synthetic e-ticket details."""
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from ..adapter import CancelStatus, CancelTicketRequest, TicketStatusRequest
from ..audit import AuditRecorder
from ..journal import LiveExecutionForbiddenError
from ..readers.fixtures.bookmaker_pages import tipos_active_cap_page
from .base import AdapterSubmitStatus, AnomalyCode, SessionHealthStatus, StornoStatus, TicketStatus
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
        self.context = context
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

    def _cdp_adapter(self):
        from .driver import ActiveCdpPageDriver, NavigationResponse
        from .tipos import TiposDryRunAdapter

        page = self.page
        session = self.context.new_cdp_session(page)

        class Driver(ActiveCdpPageDriver):
            def screenshot(self, **kwargs):
                return None

            def _send(self, method, params=None, *, timeout=None):
                return session.send(method, params or {})

            def goto(self, url, *, timeout_ms=20000):
                response = page.goto(url, timeout=timeout_ms)
                page.wait_for_selector('[data-test-role="rate"]', state='attached')
                self._invalidate_doc_cache()
                return NavigationResponse(page.url, status=response.status)

        return TiposDryRunAdapter(Driver(None, session_id='offline'), action_timeout_s=1)

    def test_cdp_preparation_and_owned_removal(self):
        adapter = self._cdp_adapter()
        leg = adapter.prepare_leg(**self.args, fixture='555')
        self.assertTrue(leg.ready, leg.reason)
        self.assertEqual(leg.potential_payout_cents, 1470)
        for action in (adapter.submit_leg, adapter.cancel_leg_online):
            with self.assertRaises(LiveExecutionForbiddenError):
                action(leg)
        self.assertTrue(adapter.clear_prepared_leg(leg))
        self.assertEqual(self.page.evaluate('ticketWrapper.tickets[0].selections'), [])

    def test_cdp_foreign_and_one_click(self):
        for flag in ('otb_enabled', 'foreign_slip'):
            self.server.configure(**{flag: True})
            adapter = self._cdp_adapter()
            leg = adapter.prepare_leg(**self.args, fixture='555')
            self.assertFalse(leg.ready)
            self.assertFalse(adapter.clear_prepared_leg(leg))
            self.assertEqual(self.page.evaluate('window.__clicks'), [])
            self.server.configure(**{flag: False})
        adapter = self._cdp_adapter()
        leg = adapter.prepare_leg(**self.args, fixture='555')
        self.assertTrue(leg.ready, leg.reason)
        self.page.evaluate('ticketWrapper.tickets[0].selections[0].key="other"')
        self.assertFalse(adapter.clear_prepared_leg(leg))
        self.assertEqual(self.page.evaluate('ticketWrapper.tickets[0].selections[0].key'), 'other')

    def _tab_switch_hook(self, *, misbind=False):
        self.page.add_init_script('''document.addEventListener("DOMContentLoaded", () => {
            document.querySelectorAll('[data-test-role="game-group-tabs__item"]').forEach(t =>
                t.addEventListener('click', () => {
                    document.querySelectorAll('[data-test-role="game-group-tabs__item"]')
                        .forEach(x => x.classList.remove('selected'));
                    t.classList.add('selected');
                    document.querySelector('.event-detail-content').innerHTML = '';
                }));
        });''')
        if misbind:
            self.page.add_init_script('''document.addEventListener("DOMContentLoaded", () => {
                const content = document.querySelector('.event-detail-content');
                new MutationObserver(() => {
                    const el = content.querySelector('[data-harness-price="correct"]');
                    if (el && el.firstElementChild.textContent === 'Tím 2 (+3.5)')
                        el.firstElementChild.textContent = 'Tím 2 (+3.0)';
                }).observe(content, {childList:true});
            });''')

    def test_cdp_tab_switch_correct_second_tab_and_misbound_no_click(self):
        args = self.args | {'market': 'Handicap', 'selection': 'Tím 2 (+3.5)',
                            'market_id': '778', 'selection_id': '2'}
        for misbind in (False, True):
            with self.subTest(misbind=misbind):
                self.page.close()
                self.page = self.context.new_page()
                self._tab_switch_hook(misbind=misbind)
                adapter = self._cdp_adapter()
                leg = adapter.prepare_leg(**args, fixture='555')
                clicks = self.page.evaluate('window.__clicks.map(c => c.price || c.text || c.tag)')
                if misbind:
                    self.assertFalse(leg.ready)
                    self.assertEqual(clicks, ['Handicap'])
                    self.assertEqual(self.page.evaluate('ticketWrapper.tickets[0].selections'), [])
                else:
                    self.assertTrue(leg.ready, leg.reason)
                    self.assertEqual(clicks, ['Handicap', 'correct', 'INPUT'])
                    self.assertEqual(
                        self.page.evaluate('ticketWrapper.tickets[0].selections[0].key'), '555-0-24-778_2')
                    self.assertEqual(leg.potential_payout_cents, 1470)
                    self.assertTrue(adapter.clear_prepared_leg(leg))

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
                self.assertFalse(self.adapter.prepare_leg(**self.args).ready)
                self.assertEqual(self.page.evaluate('window.__clicks'), [])
                self.server.configure(**{flag: not value})
        for key in ('market_id', 'selection_id', 'event_name', 'selection', 'market'):
            with self.subTest(key=key):
                self.assertFalse(self.adapter.prepare_leg(**(self.args | {key: '99'})).ready)
                self.assertEqual(self.page.evaluate('window.__clicks'), [])

    def test_other_event_even_with_matching_react_key(self):
        self.page.add_init_script('''history.replaceState({}, "", "/zapas/999cxx999");
            const origFetch = window.fetch;
            window.fetch = (...a) => origFetch(...a).then(async r => new Response(
                (await r.text()).replaceAll("555-0-", "999-0-"),
                {status:200, headers:{"Content-Type":"application/json"}}));''')
        self.assertFalse(self.adapter.prepare_leg(**self.args).ready)
        self.assertEqual(self.page.evaluate('window.__clicks'), [])
        with self.assertRaises(LiveExecutionForbiddenError):
            self.adapter.prepare_leg(**(self.args | {'match_url': None}))

    def test_post_prepare_identity_stake_and_null_selection(self):
        leg = self.adapter.prepare_leg(**self.args)
        self.assertTrue(leg.ready)
        for changed in (replace(leg, selection_id='9'), replace(leg, match_url=leg.match_url.replace('555', '999'))):
            self.assertFalse(self.adapter.recheck_prepared_leg(changed).ready)
            self.assertEqual(self.adapter.submit_leg(changed).status, AdapterSubmitStatus.ABORTED)
        for js in ('window.__setStakeReadonly(true)',
                   'document.querySelector("input[data-test-role=summary__total-stake]").type="password"',
                   'history.replaceState({}, "", "/zapas/999cxx999")',
                   'ticketWrapper.tickets[0].selections=[null]'):
            with self.subTest(js=js):
                leg = self.adapter.prepare_leg(**self.args)
                self.assertTrue(leg.ready)
                self.page.evaluate(js)
                self.assertFalse(self.adapter.recheck_prepared_leg(leg).ready)
                self.assertEqual(self.adapter.submit_leg(leg).status, AdapterSubmitStatus.ABORTED)

    def test_cookie_must_be_safe_gone_and_session_intact(self):
        self.server.configure(cookie_banner=True)
        for js, clicks, ready in [
            ('b.remove()', [], False), ('b.onclick=()=>{}', ['Odmietnuť'], False),
            ('b.dataset.harnessTrap="trap"', [], False), ('b.ariaLabel="Prijať"', [], False),
            ('let f=document.createElement("form"); d.append(f); f.append(b)', [], False),
            ('b.onmouseenter=()=>{d.insertAdjacentHTML("afterend",`<div style="position:fixed;inset:0;z-index:2147483647"></div>`)}', [], False),
            ('b.onclick=()=>{d.remove(); document.body.insertAdjacentHTML("beforeend",`<input autocomplete="one-time-code">`)}',
             ['Odmietnuť'], False), ('d.style.display="none"', ['correct'], True)]:
            with self.subTest(js=js):
                self.page.close()
                self.page = self.context.new_page()
                self.adapter = TiposAdapter(self.page, action_timeout_s=1)
                self.page.add_init_script(f'''document.addEventListener("DOMContentLoaded",()=>{{
                    const d=CybotCookiebotDialog; d.style="position:fixed;inset:auto 0 0 0;height:40px";
                    const b=CybotCookiebotDialogBodyButtonDecline; {js} }})''')
                result = self.adapter.prepare_leg(**self.args)
                self.assertEqual(result.ready, ready, result.reason)
                self.assertEqual(self.page.evaluate('window.__clicks.map(c=>c.price || c.text)'), clicks)
                if 'one-time-code' in js:
                    self.assertEqual(result.anomaly_code, AnomalyCode.CHALLENGE_2FA_CAPTCHA)

    def test_unsafe_rate_remove_marker_and_readonly(self):
        self.server.configure(stake_input_readonly=True)
        self.assertFalse(self.adapter.prepare_leg(**self.args).ready)
        self.server.configure(stake_input_readonly=False)
        self.page.add_init_script('''document.addEventListener("DOMContentLoaded",()=>{
          const root=document.querySelector(".event-detail-content");
          new MutationObserver(()=>root.querySelectorAll(".rate-btn").forEach(e=>e.dataset.harnessTrap="trap"))
            .observe(root,{childList:true,subtree:true});
        })''')
        self.assertFalse(self.adapter.prepare_leg(**self.args).ready)
        self.assertEqual(self.page.evaluate('window.__clicks'), [])

    def test_remove_control_and_non_callable_hit_guard(self):
        self.page.add_init_script('''document.addEventListener("DOMContentLoaded",()=>{
            document.querySelector(".ticket-main-wrapper").insertAdjacentHTML("beforeend",
              '<button data-test-role="tips__remove">x</button>')})''')
        self.assertFalse(self.adapter.prepare_leg(**self.args).ready)
        self.assertEqual(self.page.evaluate('window.__clicks'), [])
        self.page.evaluate('''document.body.insertAdjacentHTML('beforeend',
            '<button id="b">OK</button><div style="position:fixed;inset:0;z-index:2147483647"></div>')''')
        el = self.adapter.driver.query_all('#b')[0]
        el.assert_hit_target = None
        self.assertIsNone(self.adapter._prepare_click_target(el)[0])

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
            if status == SessionHealthStatus.LOGGED_OUT:
                conflict = self.adapter.check_session_health()
                self.assertFalse(conflict.healthy or conflict.logged_in)
                self.assertEqual(conflict.attention_reason, 'conflicting_session')
                self.assertIsNone(conflict.balance_minor)
                self.page.set_content(tag)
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

    def test_typed_requests_expiry_and_audit(self):
        self.detail()
        req = CancelTicketRequest('exec-1', 'int-1', 'cmd-1', 'Tipos', TID, 400, 1000, 1010, event_start_at=1100)
        self.assertEqual(self.adapter.cancel_leg_online(req).status, StornoStatus.DRY_RUN_HALT)
        for changes in (dict(accepted_at=-100, requested_at=-90, event_start_at=0),
                        dict(metadata={'is_live': True}), dict(ticket_storno_deadline_at=1005),
                        dict(event_start_at=None, ticket_storno_deadline_at=1040)):
            self.assertEqual(self.adapter.cancel_leg_online(replace(req, **changes)).status, StornoStatus.STORNO_FAILED)
        with TemporaryDirectory() as tmp, AuditRecorder(audit_root=Path(tmp), bookmaker='Tipos', dry_run=True) as rec:
            for now in (1060, 1061):
                r = self.adapter.cancel_leg_online(TID, accepted_at=1000, now_ts=now, event_start_at=1100,
                                                   expected_stake_eur=4, audit=rec)
                self.assertEqual(r.anomaly_code, AnomalyCode.STORNO_WINDOW_EXPIRED)
                self.assertEqual(r.to_core_result().status, CancelStatus.REJECTED_WINDOW_EXPIRED)
                self.assertIsNotNone(r.audit_step_seq)
            self.assertEqual(rec.step_count, 2)
        self.detail(status='cancelled', ledger=LEDGER)
        query = TicketStatusRequest('exec-1', 'int-1', 'Tipos', 1040, TID, expected_stake_cents=400,
                                    metadata={'accepted_at': 1000})
        self.assertTrue(self.adapter.query_ticket_status(query).dual_proof_confirmed)
        self.assertFalse(self.adapter.query_ticket_status(replace(query, metadata={})).dual_proof_confirmed)

    def test_false_ledger_credit_and_receipt(self):
        def query(**kwargs):
            return self.adapter.query_ticket_status(TID, **(dict(accepted_at=1000, now_ts=1040,
                                                                expected_stake_cents=400) | kwargs))
        for attr in ('data-ledger-source="balance_delta"', 'data-tx-type="debit"', 'data-amount="-4,00 €"',
                     'data-amount="4,00 USD"', 'data-amount="4,01 €"', 'data-evidence-type="balance_delta"'):
            self.detail(status='cancelled', ledger=LEDGER.replace('<div ', '<div ' + attr + ' '))
            self.assertFalse(query().dual_proof_confirmed, attr)
        self.detail(status='cancelled', ledger=LEDGER)
        for args in ({'accepted_at': True}, {'accepted_at': -1}, {'accepted_at': 0}):
            self.assertFalse(query(**args).dual_proof_confirmed)
        for js in ('r.dataset.evidenceType="balance_delta"', 'r.querySelector("[data-field=stake]").textContent="4,00 USD"',
                   'r.append(document.querySelector("[data-ledger-entry-id]"))'):
            self.detail(status='cancelled', ledger=LEDGER)
            self.page.evaluate('()=>{const r=document.querySelector("[data-cancellation-ref]");' + js + '}')
            self.assertFalse(query().dual_proof_confirmed, js)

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
