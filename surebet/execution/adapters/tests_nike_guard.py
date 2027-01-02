"""NikeSK: isolated Chromium, synthetic DOM only. Never submit or confirm."""
import unittest
from decimal import Decimal
from dataclasses import replace
from unittest.mock import Mock, patch

from .base import AdapterPrepareStatus, AdapterSubmitStatus, AnomalyCode, SessionHealthStatus, StornoStatus
from .driver import ActiveCdpPageDriver, BrowserDriverError, NavigationResponse, PlaywrightPageDriver
from .nike import NikeSKAdapter

URL = 'http://localhost:8765/game'  # fulfilled by the offline context
HEADER = '''<header data-atid="header-container"><span data-atid="infobox-username">player</span>
<span data-atid="infobox-deposit-value">60,00 €</span></header>'''
ROW = '''<section data-game-state="PREMATCH" title="Zápas | Bet ID: 555">
<a data-atid="n1-bet-box" data-selection-id="777" onclick="pick()">
<span class="bet-left">Trnava</span> <span data-atid="n1-bet-odd">1.95</span></a></section>'''
SLIP = '''<div data-atid="te-slip"><div class="te-empty">Váš tiket je prázdny</div>
<div hidden id="selected"><div data-atid="ts-pick-view" id="te-pick-simple-555-777">
<div>Slovan vs Trnava</div><div>Trnava</div><span data-atid="ts-pick-odd">1.95</span></div>
<input type="text" data-atid="te-simple-stake-input"
 oninput="document.querySelector('output').textContent=(this.value * 1.95).toFixed(2)+' €';document.querySelector('[data-atid=te-submit]').textContent='Staviť '+Number(this.value).toFixed(2)+' €'">
<output data-atid="te-submit-win"></output><button type="button" data-atid="te-submit">Staviť</button>
</div></div>'''
COVER = '<div class="cover"><button>Pokračovať</button></div>'
COOKIE = '''<div class="cover cookie-veil" id="cookie-veil"><div class="cookie-box">
<button type="button" class="uc-deny-button" onclick="this.closest('#cookie-veil').remove()">Len nevyhnutné</button>
</div></div>'''
TICKET = '''<div data-atid="open-ticket-row" data-ticket-id="NK-2002" data-ticket-status="otvorený"
 data-stake-cents="500"><span data-atid="ticket-storno-countdown">04:30</span>
<button type="button" data-atid="ticket-storno-btn">Storno tiketu</button></div>'''


class NikePolicyTests(unittest.TestCase):
    def test_supervised_policy_needs_positive_proof_even_without_prompt(self):
        from .tests_r36_submit import leg
        from .submit_trace import SubmitTrace

        for label in ("", "Prijať všetky zmeny kurzov", "Prijať iba vyšší kurz"):
            with self.subTest(label=label):
                driver, state, adapter, _ = leg("NikeSK")
                driver.elements['[data-atid="te-slip"]'][0].text += "\n" + label
                adapter._submit_trace = SubmitTrace(lambda: False, 1)
                self.assertIsNotNone(adapter._odds_policy())
                self.assertNotIn(adapter._odds_policy(), adapter._safe_odds_policies)
                self.assertEqual(state["submit_btn"].click_count, 0)

    def test_worse_odds_choice_vetoes_even_untraced_submit(self):
        from .tests_r36_submit import leg

        for label in ("Prijať všetky zmeny kurzov", "Prijať aj nižší kurz", "Accept any odds change"):
            with self.subTest(label=label):
                driver, state, adapter, prep = leg("NikeSK")
                driver.elements['[data-atid="te-slip"]'][0].text += "\n" + label
                adapter.receipt_binding_verified = True
                result = adapter.submit_leg(prep, dry_run=False)
                self.assertEqual(result.status, AdapterSubmitStatus.ABORTED)
                self.assertEqual(result.reason, "pre_submit_odds_policy_unproven")
                self.assertEqual(state["submit_btn"].click_count, 0)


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

    def prepare(self, extra='', *, rows=ROW, after_pick='', audit=None, header=HEADER):
        self.document(header + rows + SLIP + extra, after_pick)
        return self.adapter.prepare_leg(URL, 'Zápas', 'Trnava', 5, '1.90', market_id='555', selection_id='777',
                                        audit=audit)

    def test_foreign_fixture_cannot_authorize_a_pick(self):
        foreign = 'https://nike.invalid/game'
        self.document(HEADER + ROW + SLIP)
        self.page.route(foreign, lambda route: route.fulfill(content_type='text/html', body=self.html))
        result = self.adapter.prepare_leg(foreign, 'Zápas', 'Trnava', 5, '1.90', market_id='555', selection_id='777')
        self.assertFalse(result.ready)
        self.assertEqual(result.session_health.attention_reason, 'unexpected_origin')
        self.assertEqual(self.page.evaluate('clicks'), [])

    def test_tennis_surface_after_bet_id_binds_the_detail_row(self):
        from .tests_fortuna_guard import FortunaChromiumTests

        url = 'https://www.nike.sk/tipovanie/zapas/87'
        title = ('Číslo zápasu: 21 | ID: 87 | Tenis - štvorhra | Alfa A./Beta B. vs Gama G./Delta D.\n'
                 'Víťaz zápasu | 18.12.2026 20:00 | Bet ID: 555\ntvrdý povrch')
        req = dict(market='Víťaz zápasu', selection='Alfa A./Beta B.', market_id='555',
                   selection_id='777', event_name='Alfa A./Beta B. - Gama G./Delta D.')
        row = ROW.replace('Zápas | Bet ID: 555', title).replace(' data-selection-id="777"', '').replace(
            '>Trnava<', '>Alfa A./Beta B.<')
        # The compact top copy contains another titled node. Only the detail has .bet-left.
        compact = row.replace('class="bet-left"', f'title="{title}"')
        slip = SLIP.replace('Slovan vs Trnava', 'Alfa A./Beta B. vs Gama G./Delta D.').replace(
            '>Trnava<', '>Víťaz zápasuAlfa A./Beta B.<')
        self.page.route(url, lambda route: route.fulfill(content_type='text/html; charset=utf-8', body=self.html))
        self.document(HEADER + compact + row + slip)
        self.page.goto(url)
        for driver in (self.adapter.driver, FortunaChromiumTests._cdp_adapter(self).driver):
            with self.subTest(driver=type(driver).__name__):
                adapter = NikeSKAdapter(driver)
                adapter._requested_match_url = url
                _, boxes = adapter._find_selection_candidates(**req)
                self.assertEqual(len(boxes), 1, adapter._selection_miss_reason())
                self.assertTrue(adapter._pick_matches_request(boxes[0], **req))
                self.page.locator('section').last.evaluate("e => e.title=e.title.replace('ID: 87','ID: 88')")
                self.assertFalse(adapter._pick_matches_request(boxes[0], **req))
                self.page.locator('section').last.evaluate('(e,t)=>e.title=t', title)
        for bad in (row.replace('555', '5550'), row.replace('ID: 87', 'ID: 88'),
                    row.replace('tvrdý povrch', 'Bet ID: 556'), row.replace('tvrdý povrch', 'iný tip'),
                    row.replace('Tenis', 'Futbal'), row.replace('PREMATCH', 'LIVE'),
                    row.replace('Víťaz zápasu', 'Víťaz setu'), row.replace('Gama G.', 'Delta D.'),
                    row.replace('>Alfa A.', '>Gama G.'), row + row):
            with self.subTest(invalid=True):
                self.document(HEADER + bad + slip)
                result = self.adapter.prepare_leg(url, stake_eur=5, min_acceptable_odds='1.90', **req)
                self.assertFalse(result.ready)
                self.assertEqual(self.page.evaluate('clicks'), [])
        self.document(HEADER + compact + row + slip)
        audit = Mock(spec=['record_step'])
        audit.record_step.return_value = None
        result = self.adapter.prepare_leg(url, stake_eur=5, min_acceptable_odds='1.90', audit=audit, **req)
        self.assertTrue(result.ready, result.reason)
        self.assertEqual(self.page.evaluate('clicks'), ['Alfa A./Beta B. 1.95'])
        dom = next(c.kwargs['dom_html'] for c in audit.record_step.call_args_list if c.kwargs['action'] == 'open_match')
        self.assertIn('tvrdý povrch', dom)
        self.assertIn('bet-left', dom)
        self.assertEqual(self.adapter.submit_leg(result).status, AdapterSubmitStatus.DRY_RUN_HALT)

    def test_compact_copy_does_not_end_the_wait_for_a_visible_detail(self):
        from .tests_fortuna_guard import FortunaChromiumTests

        compact = ROW.replace('class="bet-left"', 'title="Zápas | Bet ID: 555"')
        self.document(HEADER + compact + SLIP)
        self.page.goto(URL)
        adapter = NikeSKAdapter(FortunaChromiumTests._cdp_adapter(self).driver)
        adapter._audit_market = adapter._audit_market_selectors('Zápas', '555', '777')
        snapshot = adapter._capture_dom_html(adapter.selectors.market_container_selectors)
        with self.subTest(stage='audit'):
            self.assertIn('Bet ID: 555', snapshot)
            self.assertNotIn('bet-left', snapshot)

        def hydrate(ms):
            self.assertEqual(ms, 50)
            if wait.call_count == 1:
                self.page.evaluate("row => document.body.insertAdjacentHTML('beforeend', row)",
                                   ROW.replace('<section ', '<section hidden '))
            elif wait.call_count == 2:
                self.page.locator('section').last.evaluate('row => row.hidden=false')

        with patch.object(adapter.driver, 'wait_ms', side_effect=hydrate) as wait:
            _, boxes = adapter._find_selection_candidates(
                market='Zápas', selection='Trnava', market_id='555', selection_id='777')
            self.assertEqual(wait.call_count, 2)
            self.assertEqual(len(boxes), 1)
        self.assertEqual(self.page.evaluate('clicks'), [])

    def test_double_chance_waits_for_exact_detail_in_open_section(self):
        from .tests_fortuna_guard import FortunaChromiumTests

        row = ROW.replace("777", "52").replace("Trnava", "1X")
        for final_id in ("555", "5550"):
            with self.subTest(final_id=final_id):
                self.document(HEADER + '''<div class="market-accordion">
                    <button class="market-accordion-btn" aria-expanded="true">Zápas</button></div>''' + SLIP)
                self.page.goto(URL)
                adapter = NikeSKAdapter(FortunaChromiumTests._cdp_adapter(self).driver)

                def hydrate(ms):
                    if wait.call_count == 1:
                        self.page.evaluate("row => document.body.insertAdjacentHTML('beforeend', row)",
                                           row.replace("555", final_id))

                with patch.object(adapter.driver, "wait_ms", side_effect=hydrate) as wait:
                    _, boxes = adapter._find_selection_candidates(
                        market="Zápas – dvojtip", selection="1X", market_id="555/double", selection_id="52")
                    self.assertEqual(len(boxes), int(final_id == "555"))
                    self.assertEqual(wait.call_count, 1 if final_id == "555" else 15)
                self.assertEqual(self.page.evaluate("clicks"), [])

    def test_six_field_title_binds_event_market_and_tip(self):
        event = 'Slovan – Trnava'
        market = 'Slovan - Trnava: Obaja dajú gól 1.pol.'
        title = f'Číslo zápasu: 21 | ID: 87 | Futbal - Liga | Slovan vs Trnava\n{market} | 18.12.2026 20:00 | Bet ID: 555'
        row = ROW.replace('Zápas | Bet ID: 555', title).replace(' data-selection-id="777"', '').replace('>Trnava<', '>nie<')
        slip = SLIP.replace('data-atid="te-slip"', 'class="infocentre-ticket"').replace('>Trnava<', '>nie<')
        for variant in (row.replace('1.pol.', '2.pol.'), row.replace('1.pol.', '1.pol. 2.5'),
                        row.replace('Slovan vs Trnava', 'Trnava vs Slovan'),
                        row.replace('Bet ID: 555', 'Bet ID: 5550'), row.replace('>nie<', '>áno<'),
                        row.replace(title, 'Bet ID: 555'),
                        row.replace(title, 'Bet ID: 555').replace('<a ', 'Iný trh | <a '),
                        row.replace('\n', ' '), row.replace('Futbal - Liga', market).replace('\n'+market, '\nIný'),
                        row.replace('<a ', '<i title="bet id: 8"></i><a '), row):
            with self.subTest(valid=variant == row):
                self.document(HEADER + variant + slip)
                result = self.adapter.prepare_leg(URL, market, 'nie', 5, '1.90', market_id='555',
                                                  selection_id='777', event_name=event)
                self.assertEqual(result.ready, variant == row, result.reason)
                self.assertEqual(self.page.evaluate('clicks'), ['nie 1.95'] if variant == row else [])

    def test_scoped_ticket_and_requested_row_precede_page_chrome(self):
        self.document('<aside>' + 'x' * 530000 + '</aside>' + HEADER + ROW.replace('555', '5550')
                      + ROW + SLIP.replace('data-atid="te-slip"', 'class="infocentre-ticket"'))
        audit = Mock(spec=['record_step'])
        audit.record_step.return_value = None
        result = self.adapter.prepare_leg(URL, 'Zápas', 'Trnava', 5, '1.90', market_id='555', selection_id='777',
                                          audit=audit)
        self.assertTrue(result.ready, result.reason)
        dom = next(c.kwargs['dom_html'] for c in audit.record_step.call_args_list if c.kwargs['action'] == 'open_match')
        self.assertIn('infocentre-ticket', dom)
        self.assertIn('Bet ID: 555"', dom)
        self.assertNotIn('5550', dom)
        self.assertNotIn('<aside>', dom)
        self.assertNotIn('infobox-deposit', dom)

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

    def test_cookie_hover_replacement_overlay_and_pointer_events(self):
        for js in ("this.replaceWith(this.cloneNode(true))",
                   "document.body.insertAdjacentHTML('beforeend','<div class=cover>Block</div>')"):
            self.assertFalse(self.prepare(COOKIE.replace('onclick=', f'onmouseenter="{js}" onclick=')).ready)
            self.assertEqual(self.page.evaluate('clicks'), [])
        self.assertTrue(self.prepare(COOKIE.replace('<div class="cover', '<div hidden class="cover') + COOKIE).ready)
        self.assertFalse(self.prepare(COOKIE.replace('<button ', '<button style="pointer-events:none" ')
                                     .replace('Len nevyhnutné', '<span style="pointer-events:auto">Len nevyhnutné</span>')).ready)
        self.assertEqual(self.page.evaluate('clicks'), [])

    def test_refusal_cannot_be_replaced_during_audit(self):
        driver = self.adapter._driver
        screenshot = driver.screenshot
        check = self.adapter._prepare_click_target
        armed = changed = False

        def checked(button):
            nonlocal armed
            result = check(button)
            armed = True
            return result

        def shot(**kwargs):
            nonlocal changed
            if armed and not changed:
                self.page.evaluate("""() => {
                    const b = document.querySelector('.uc-deny-button');
                    b.replaceWith(b.cloneNode(true));
                }""")
                changed = True
            return screenshot(**kwargs)

        with (patch.object(self.adapter, '_prepare_click_target', checked),
              patch.object(driver, 'screenshot', shot)):
            result = self.prepare(COOKIE, audit=Mock(spec=['record_step']))
        self.assertTrue(changed)
        self.assertFalse(result.ready)
        self.assertEqual(self.page.evaluate('clicks'), [])

    def test_refusal_requires_requested_audit_image(self):
        with patch.object(self.adapter._driver, 'screenshot', return_value=None):
            result = self.prepare(COOKIE, audit=Mock(spec=['record_step']))
        self.assertFalse(result.ready)
        self.assertEqual(self.page.evaluate('clicks'), [])

    def test_refusal_rejects_forms_and_nested_controls(self):
        for banner in ('<form>' + COOKIE + '</form>',
                       COOKIE.replace('<button ', '<button form="other" '),
                       COOKIE.replace('Len nevyhnutné', '<span role="button">Len nevyhnutné</span>')):
            with self.subTest(banner=banner):
                self.assertFalse(self.prepare(banner).ready)
                self.assertEqual(self.page.evaluate('clicks'), [])

    def test_post_cookie_session_gate_and_call_audit(self):
        for gate, anomaly in (('<input name="otp">', AnomalyCode.CHALLENGE_2FA_CAPTCHA),
                              ('<button data-atid="header-login-button">Login</button>', AnomalyCode.LOGGED_OUT),
                              ('Checking if the site connection is secure', AnomalyCode.ACCESS_DENIED_WAF)):
            with self.subTest(gate=gate):
                self.document(HEADER + ROW + SLIP + COOKIE + f'<div id="gate" hidden>{gate}</div>'
                              '<script>document.addEventListener("click",()=>{gate.hidden=false;'
                              'if(gate.querySelector("[data-atid=header-login-button]"))document.querySelector("header").remove();'
                              'if(gate.innerText.startsWith("Checking"))document.title="Just a moment..."})</script>')
                audit = Mock(spec=['record_step'])
                audit.record_step.return_value = None
                r = self.adapter.prepare_leg(URL, 'Zápas', 'Trnava', 5, '1.90', market_id='555',
                                             selection_id='777', audit=audit, leg='A')
                self.assertEqual((r.status, r.anomaly_code), (AdapterPrepareStatus.SESSION_UNHEALTHY, anomaly))
                self.assertFalse(r.session_health.healthy)
                self.assertEqual(self.page.evaluate('clicks'), ['Len nevyhnutné'])
                steps = [c.kwargs for c in audit.record_step.call_args_list if c.kwargs['state'] == 'COOKIE_OVERLAY']
                self.assertEqual([(s['leg'], s['outcome']) for s in steps], [('A', 'cookie_refused')])
                self.assertIsNotNone(steps[0]['click_xy'])
                self.assertTrue(steps[0]['before_png'] and steps[0]['after_png'] and steps[0]['mark_click'])

    def test_post_cookie_conflicting_header_cannot_authorize_a_pick(self):
        self.document(HEADER + ROW + SLIP + COOKIE + '<button data-atid="header-login-button" hidden>Login</button>'
                      '<script>document.addEventListener("click",()=>{'
                      'document.querySelector("[data-atid=header-login-button]").hidden=false})</script>')
        result = self.adapter.prepare_leg(URL, 'Zápas', 'Trnava', 5, '1.90', market_id='555', selection_id='777')
        self.assertFalse(result.ready)
        self.assertEqual(result.session_health.attention_reason, 'conflicting_session')
        self.assertEqual(self.page.evaluate('clicks'), ['Len nevyhnutné'])

    def test_cookie_is_not_dismissed_on_submit_or_storno(self):
        prepared = self.prepare()
        self.page.evaluate("html => document.body.insertAdjacentHTML('beforeend',html)", COOKIE)
        self.assertNotEqual(self.adapter.submit_leg(prepared).status, AdapterSubmitStatus.DRY_RUN_HALT)
        self.assertEqual(self.page.evaluate('clicks'), ['Trnava 1.95'])
        self.document(HEADER + TICKET + COOKIE)
        self.page.goto(URL)
        self.assertNotEqual(self.adapter.cancel_leg_online('NK-2002', accepted_at=1000, now_ts=1030,
                            expected_stake_eur=5, tickets_url=URL).status, StornoStatus.DRY_RUN_HALT)
        self.assertEqual(self.page.evaluate('clicks'), [])

    def test_pick_evidence_changes_before_assert_or_during_screenshot(self):
        driver = self.adapter._driver
        for stage in ('before_assert', 'screenshot'):
            for change in ("box.dataset.selectionId='778'", "box.removeAttribute('data-selection-id')",
                           "box.parentElement.title='Zápas | Bet ID: 999'",
                           "box.querySelector('.bet-left').textContent='Slovan'"):
                with self.subTest(stage=stage, change=change):
                    read_odds = self.adapter._read_candidate_odds
                    screenshot = driver.screenshot
                    armed = False

                    def mutate():
                        self.page.evaluate("""() => {
                            const box=document.querySelector('[data-atid="n1-bet-box"]');
                            window.changed=true;
                        """ + change + '}')

                    def read(box):
                        nonlocal armed
                        price = read_odds(box)
                        if stage == 'before_assert':
                            mutate()
                        else:
                            armed = True
                        return price

                    def shot(*args, **kwargs):
                        nonlocal armed
                        if armed:
                            armed = False
                            mutate()
                        return screenshot(*args, **kwargs)

                    with (patch.object(self.adapter, '_read_candidate_odds', read),
                          patch.object(driver, 'screenshot', shot),
                          patch.object(self.adapter, '_prepare_click_target',
                                       wraps=self.adapter._prepare_click_target) as check):
                        result = self.prepare()
                    self.assertEqual(check.call_count, int(stage == 'screenshot'))
                    self.assertTrue(self.page.evaluate('window.changed'))
                    self.assertFalse(result.ready)
                    self.assertEqual(self.page.evaluate('clicks'), [])

    def test_pick_ownership_until_click(self):
        from playwright.sync_api import Error

        session = self.page.context.new_cdp_session(self.page)
        self.addCleanup(session.detach)

        class Pipe:
            def send(self, method, params=None, **kwargs):
                try:
                    return session.send(method, params or {})
                except Error as exc:
                    raise BrowserDriverError(method) from exc

        for backend in ('pw', 'cdp'):
            for stage in ('before_assert', 'screenshot'):
                for change in ('nested', 'sibling', 'phase', 'bet', 'tip', 'clean'):
                    with self.subTest(backend=backend, stage=stage, change=change):
                        self.document(HEADER + ROW + SLIP)
                        self.page.goto(URL)
                        self.page.evaluate("""() => {
                            window.events = [];
                            window.clickTargets = [];
                            document.addEventListener('click', e => clickTargets.push(
                                e.target.closest('a,input,button')?.dataset.atid), true);
                            for (const k of ['pointerdown','click','input'])
                                document.addEventListener(k, () => events.push(k), true);
                        }""")
                        driver = (PlaywrightPageDriver(self.page) if backend == 'pw'
                                  else ActiveCdpPageDriver(Pipe(), session_id='local'))
                        adapter = NikeSKAdapter(driver, action_timeout_s=0.4)
                        read, shot = adapter._read_candidate_odds, driver.screenshot
                        armed = changed = False

                        def mutate():
                            nonlocal changed
                            self.page.evaluate("""change => {
                                const box = document.querySelector('a'), row = box.parentElement;
                                if (change === 'nested' || change === 'sibling') {
                                    const other = document.createElement('span');
                                    other.title = 'Iný | Bet ID: 999';
                                    other.dataset.gameState = 'LIVE';
                                    if (change === 'nested') box.before(other); else row.after(other);
                                    other.append(box);
                                } else if (change === 'phase') row.dataset.gameState = 'LIVE';
                                else if (change === 'bet') row.title = 'Zápas | Bet ID: 999';
                                else if (change === 'tip') box.dataset.selectionId = '778';
                            }""", change)
                            changed = True

                        def odds(box):
                            nonlocal armed
                            price = read(box)
                            armed = True
                            if not changed and stage == 'before_assert':
                                mutate()
                            return price

                        def screenshot(**kwargs):
                            if armed and not changed and stage == 'screenshot':
                                mutate()
                            return shot(**kwargs)

                        with (patch.object(driver, 'goto', return_value=NavigationResponse(
                                url=URL, status=200, content_type='text/html')),
                              patch.object(adapter, '_read_candidate_odds', odds),
                              patch.object(driver, 'screenshot', screenshot)):
                            result = adapter.prepare_leg(URL, 'Zápas', 'Trnava', 5, '1.90',
                                                         market_id='555', selection_id='777')
                        self.assertTrue(changed)
                        if change == 'clean':
                            self.assertTrue(result.ready, result.reason)
                            expected = ['n1-bet-box']
                            if backend == 'cdp':
                                expected.append('te-simple-stake-input')
                            self.assertEqual(self.page.evaluate('clickTargets'), expected)
                        else:
                            self.assertFalse(result.ready)
                            self.assertEqual(self.page.evaluate('events'), [])

    def test_pick_requires_both_request_ids_and_unambiguous_market(self):
        for market_id, selection_id in ((None, '777'), ('555', None), ('555', '7-777'), ('', '777')):
            with self.subTest(market_id=market_id, selection_id=selection_id):
                self.document(HEADER + ROW + SLIP)
                result = self.adapter.prepare_leg(URL, 'Zápas', 'Trnava', 5, '1.90',
                                                  market_id=market_id, selection_id=selection_id)
                self.assertFalse(result.ready)
                self.assertEqual(self.page.evaluate('clicks'), [])
        for rows in (ROW.replace('Zápas |', 'Bet ID: 999 |'),
                     ROW.replace('data-selection-id=', 'data-id="778" data-selection-id=')):
            self.assertFalse(self.prepare(rows=rows).ready)
            self.assertEqual(self.page.evaluate('clicks'), [])

    def test_compact_leg_labels_require_both_full_participants_and_tip(self):
        for event, label, valid in (('SlovanvsTrnava', 'ZápasTrnava', True),
                                    ('SlovanvsTrnava', 'InýTrnava', False),
                                    ('SlovanvsTrnava B', 'ZápasTrnava', False),
                                    ('TrnavavsSlovan', 'ZápasTrnava', False)):
            with self.subTest(event=event, label=label):
                slip = SLIP.replace('Slovan vs Trnava', event).replace('>Trnava<', f'>{label}<')
                self.document(HEADER + ROW + slip)
                result = self.adapter.prepare_leg(URL, 'Zápas', 'Trnava', 5, '1.90', market_id='555',
                                                  selection_id='777', event_name='Slovan – Trnava')
                self.assertEqual(result.ready, valid, result.reason)
                if not valid:
                    self.assertEqual(self.page.locator('input').input_value(), '')

    def test_total_without_tip_attribute_requires_full_market_and_line(self):
        market = 'Slovan - Trnava Počet gólov'
        tip = 'menej ako 2.5'
        row = ROW.replace(' data-selection-id="777"', '').replace('Trnava', tip).replace('Zápas', market)
        for label, valid in (('Počet gólov v zápase' + tip, True),
                             ('Počet gólov 1.polčas' + tip, False),
                             ('Počet gólov v zápase' + 'menej ako 3.5', False)):
            with self.subTest(label=label):
                self.document(HEADER + row + SLIP.replace('>Trnava<', f'>{label}<'))
                result = self.adapter.prepare_leg(URL, market, tip, 5, '1.90', market_id='555',
                                                  selection_id='777', event_name='Slovan – Trnava')
                self.assertEqual(result.ready, valid, result.reason)
                if not valid:
                    self.assertEqual(self.page.locator('input').input_value(), '')

    def test_conflicting_event_ids_before_stake(self):
        result = self.prepare(rows=ROW.replace('<a ', '<a data-event-id="101" '),
                              after_pick="document.querySelector('[data-atid=ts-pick-view]').dataset.eventId='102';")
        self.assertFalse(result.ready)
        self.assertEqual(self.page.locator('input').input_value(), '')

    def test_wrong_or_missing_native_leg_before_stake(self):
        for change in ("leg.id='te-pick-simple-999-777'", "leg.id='te-pick-simple-555-1777'",
                       "leg.id='te-pick-simple-555-777-extra'", "leg.id='wrong-555-777'",
                       "leg.removeAttribute('id');leg.dataset.selectionId='777'",
                       "leg.dataset.marketId='999'", "leg.dataset.selectionId='778'",
                       "leg.lastElementChild.dataset.selectionId='778'",
                       "leg.lastElementChild.dataset.marketId='999'"):
            with self.subTest(change=change):
                result = self.prepare(after_pick='const leg=document.querySelector("[data-atid=ts-pick-view]");' + change)
                self.assertFalse(result.ready)
                self.assertEqual(self.page.locator('input').input_value(), '')

    def test_same_price_single_leg_identity_after_each_fill(self):
        for recheck in (False, True):
            for change in ("leg.id='te-pick-simple-555-778'", "leg.id='te-pick-simple-999-777'",
                           "leg.removeAttribute('id')", "leg.dataset.selectionId='778'",
                           "leg.dataset.marketId='999'", "leg.children[1].textContent='Slovan'",
                           "leg.children[0].textContent='Iný vs Trnava'", ""):
                with self.subTest(recheck=recheck, change=change):
                    install = """document.querySelector('input').addEventListener('input', () => {
                        const leg=document.querySelector('[data-atid="ts-pick-view"]');
                        window.changed=true;
                    """ + change + '}, {once:true});'
                    if recheck:
                        prepared = self.prepare()
                        self.assertTrue(prepared.ready, prepared.reason)
                        self.page.evaluate(install)
                        result = self.adapter.recheck_prepared_leg(prepared, new_stake_eur=6)
                    else:
                        result = self.prepare(after_pick=install)
                    self.assertTrue(self.page.evaluate('window.changed'))
                    self.assertEqual(self.page.locator('[data-atid="ts-pick-view"]').count(), 1)
                    self.assertEqual(self.page.locator('[data-atid="ts-pick-odd"]').inner_text(), '1.95')
                    self.assertEqual(self.page.locator('output').inner_text(), '11.70 €' if recheck else '9.75 €')
                    self.assertEqual(result.ready, not change, result.reason)
                    if not change:
                        self.assertEqual((result.market_id, result.selection_id), ('555', '777'))
                    self.assertEqual(self.page.evaluate('clicks'), ['Trnava 1.95'])

    def test_non_owned_boxes_and_blank_id(self):
        for attrs in ('data-game-state="LIVE" title="Iný | Bet ID: 999"', 'data-game-state="PREMATCH"',
                      'title="Iný | Bet ID: 999"'):
            rows = ROW.replace('<a ', f'<section {attrs}><a ').replace('</a>', '</a></section>')
            self.assertFalse(self.prepare(rows=rows).ready)
            self.assertEqual(self.page.evaluate('clicks'), [])
        self.document(HEADER + ROW.replace('777', ' ') + SLIP)
        self.assertFalse(self.adapter.prepare_leg(URL, 'Zápas', 'Trnava', 5, '1.90',
                                                  market_id='555', selection_id=' ').ready)
        self.assertEqual(self.page.evaluate('clicks'), [])

    def test_custom_storno_selector(self):
        self.adapter._selectors = replace(self.adapter.selectors, storno_button=('footer > button.cancel',))
        self.document(HEADER + TICKET.replace('<button ', '<footer><button class="cancel" ')
                      .replace('</button>', '</button></footer>'))
        self.page.goto(URL)
        self.assertEqual(self.adapter.cancel_leg_online('NK-2002', accepted_at=1000, now_ts=1030,
                         expected_stake_eur=5, tickets_url=URL).status, StornoStatus.DRY_RUN_HALT)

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
            header = "" if status == SessionHealthStatus.LOGGED_OUT else HEADER
            self.assertFalse(self.prepare(gate + COOKIE, header=header).ready)
            self.assertEqual(self.adapter.check_session_health().status, status)
            self.assertEqual(self.page.evaluate('clicks'), [])

        # A visible login button alongside the account is contradictory.
        self.assertFalse(self.prepare('<button data-atid="header-login-button">Login</button>' + COOKIE).ready)
        self.assertEqual(self.adapter.check_session_health().attention_reason, "conflicting_session")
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
