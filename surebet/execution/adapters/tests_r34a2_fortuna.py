"""Offline Fortuna totals: native CDP gestures against an inert, synthetic DOM only."""
import unittest
from unittest.mock import patch

from . import tests_fortuna_guard as guards
from .driver import NavigationResponse


REQUEST = dict(match_url='http://localhost:8765/match', market='Počet gólov 2.5', selection='Menej ako 2.5',
               selection_id='ufo:opt:1', market_id='ufo:m:1', event_name='Alfa - Beta',
               min_acceptable_odds='1.95', stake_eur=1)
HEADER = '<div id="user-box-view">Menu</div>'
SLIP = '''<div class="betslip-container-root" oninput='document.querySelector("[data-test=betslip-placement-button]").textContent="Staviť "+event.target.value+" €"'><div class="betslip"><p>Tiket je prázdny</p></div></div>
<template id="ticket"><div data-test="betslip-leg" data-market-id="ufo:m:1" data-selection-id="ufo:opt:1" data-event-id="e1">Alfa - Beta<br>Počet gólov 2.5 : Menej ako 2.5<br><span class="odds-value">1.95</span></div>
<input data-test="betslip-payin-input" oninput="this.nextElementSibling.textContent=(this.value*1.95).toFixed(2)+' €'"><output data-test="betslip-potential-win"></output>
<button type="button" data-test="betslip-placement-button" onclick="window.bad=true">Inert</button></template>'''
CARD = '''<div class="match-detail-card" aria-label="Počet gólov 2.5" aria-expanded="true">
<h2 onclick="window.expanded++;this.nextElementSibling.hidden=false">Počet gólov 2.5</h2>
<button class="odds-button" data-id="ufo:opt:1" data-outcome='{"id":"ufo:opt:1","marketId":"ufo:m:1"}' onclick="window.picked++;document.querySelector('.betslip').replaceChildren(ticket.content.cloneNode(true))"><span class="odds-button__name">Menej ako 2.5</span><span class="odds-button__value-current">1.95</span></button></div>'''
CLOSED = CARD.replace('expanded="true"', 'expanded="false"').replace('<button class', '<button hidden class')


class FortunaCdpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        cls.browser = pw.chromium.launch(channel='chrome', args=['--disable-background-networking'])
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        context = self.browser.new_context(offline=True, service_workers='block')
        self.addCleanup(context.close)
        self.page = context.new_page()
        self.page.route(REQUEST['match_url'], lambda route: route.fulfill(content_type='text/html', body=''))
        self.page.goto(REQUEST['match_url'])
        self.adapter = guards.FortunaChromiumTests._cdp_adapter(self)
        self.adapter.driver.goto = lambda url: NavigationResponse(url=url, status=200)
        self.adapter._safe_screenshot = lambda: None
        self.adapter._minimal_prep_screenshots = True

    def prepare(self, card=CARD, slip=SLIP):
        self.page.set_content('<script>window.picked=window.expanded=0;window.bad=false</script>' + HEADER + slip + card)
        result = self.adapter.prepare_leg(**REQUEST)
        self.assertFalse(self.page.evaluate('window.bad'))
        return result

    def test_synthetic_http_success_on_blank_document_never_authorizes_a_pick(self):
        self.page.goto('about:blank')
        for url in ('https://test.invalid/offline', 'https://www.ifortuna.sk/stavkovanie/futbal/alpha-beta'):
            with self.subTest(url=url):
                self.page.set_content('<script>window.picked=0</script>' + HEADER + SLIP + CARD)
                result = self.adapter.prepare_leg(**dict(REQUEST, match_url=url))
                self.assertFalse(result.ready)
                self.assertEqual(result.session_health.attention_reason, 'unexpected_origin')
                self.assertEqual(self.page.evaluate('picked'), 0)

    def test_guest_and_challenge_override_positive_header(self):
        for extra, healthy in [('', True), ('<button id="login-btn" hidden>Guest</button>', True),
                               ('<button id="login-btn-mobile">Guest</button>', False),
                               ('<input name="otp">', False), ('<div class="info-card__text">Nie ste prihlásený</div>', False)]:
            self.page.set_content(HEADER + extra)
            self.assertEqual(self.adapter.check_session_health(record_audit=False).healthy, healthy)
        self.page.set_content('<div hidden id="user-box-view">Menu</div><div id="my-account-app" class="w-0">Menu</div>')
        self.assertFalse(self.adapter.check_session_health(record_audit=False).healthy)

    def test_all_health_passes_recheck_gates(self):
        for gate in ('<div hidden class="captcha-container"></div>', '<input type="password">',
                     '<div data-cf-challenge></div>', '<input autocomplete="one-time-code">',
                     '<div class="auth-wall">Login</div>', '<div data-test="header-login">Guest</div>'):
            self.page.set_content(HEADER + '<input hidden type="password">')
            self.assertTrue(self.adapter.check_session_health(record_audit=False).healthy)
            self.page.evaluate('s=>document.body.insertAdjacentHTML("beforeend",s)', gate)
            self.assertFalse(self.adapter.check_session_health(record_audit=False).healthy, gate)
        for status in (401, 403, 407, 429):
            self.page.set_content(HEADER)
            health = self.adapter.check_session_health(response_meta={'status': status}, record_audit=False)
            self.assertFalse(health.healthy, status)

    def test_fence_rejects_replaced_leaf_changed_handler_and_hover_cover(self):
        for mutation in ('el.lastElementChild.replaceWith(el.lastElementChild.cloneNode(true))',
                         'el.onclick=()=>window.bad=true',
                         'el.onmouseenter=()=>document.body.insertAdjacentHTML("beforeend",`<div style="position:fixed;inset:0"></div>`)'):
            self.page.mouse.move(800, 600)
            check = self.adapter._prepare_click_target

            def changed(el):
                proof = check(el)
                self.page.locator('.odds-button').evaluate('el=>{' + mutation + '}')
                return proof

            with patch.object(self.adapter, '_prepare_click_target', changed):
                card = CARD.replace('class="odds-button"', 'class="odds-button" style="position:relative"').replace(
                    'class="odds-button__value-current"', 'class="odds-button__value-current" style="position:absolute;inset:0"')
                self.assertFalse(self.prepare(card).ready, mutation)
            self.assertEqual(self.page.evaluate('picked'), 0)

    def test_scroll_and_late_input_guard(self):
        self.assertTrue(self.prepare('<div style="height:1800px"></div>' + CARD).ready)
        driver = self.adapter.driver
        send = driver._send

        def late_denial(method, params=None, **kwargs):
            result = send(method, params, **kwargs)
            if method == 'Input.dispatchMouseEvent' and params['type'] == 'mouseMoved':
                driver._input_guard = lambda: False
            return result

        with patch.object(driver, '_send', late_denial):
            result = self.prepare()
        self.assertFalse(result.ready)
        self.assertIn('access denied before press', result.reason)
        self.assertEqual(self.page.evaluate('picked'), 0)

    def test_exact_card_among_other_lines_and_delayed_mount(self):
        other = CLOSED.replace('2.5', '3.5').replace('opt:1', 'opt:2')
        card = CLOSED.replace('this.nextElementSibling.hidden=false', 'setTimeout(()=>this.nextElementSibling.hidden=false,55)')
        result = self.prepare(other * 12 + card)
        self.assertTrue(result.ready, result.reason)
        self.assertEqual(self.page.evaluate('[expanded,picked]'), [1, 1])

    def test_delayed_collapsed_total_rebinds_after_mount(self):
        result = self.prepare('<script>setTimeout(()=>document.body.insertAdjacentHTML(\"beforeend\", `'
                              + CLOSED + '`), 100)</script>')
        self.assertTrue(result.ready, result.reason)
        self.assertEqual(self.page.evaluate('[expanded,picked]'), [1, 1])

    def test_conflicting_card_after_hit_never_expands(self):
        check = self.adapter._prepare_click_target

        def changed(el):
            proof = check(el)
            self.page.evaluate('document.querySelector(".match-detail-card").setAttribute("aria-label","Iný trh")')
            return proof

        with patch.object(self.adapter, '_prepare_click_target', changed):
            self.assertFalse(self.prepare(CLOSED).ready)
        self.assertEqual(self.page.evaluate('[expanded,picked]'), [0, 0])

    def test_ambiguous_or_occluded_not_clicked(self):
        for card in (CLOSED * 2, CARD * 2, CARD + '<div style="position:fixed;inset:0;z-index:5"></div>',
                     CARD.replace('class="odds-button"', 'data-unsafe-action class="odds-button"')):
            self.assertFalse(self.prepare(card).ready)
            self.assertEqual(self.page.evaluate('[expanded,picked]'), [0, 0])

    def test_mutation_after_hit_vetoes_selection(self):
        check = self.adapter._prepare_click_target
        for mutation in ("el.dataset.outcome='{}';el.dataset.marketId='wrong'", "el.after(el.cloneNode(true))",
                         "el.lastElementChild.textContent='1.80'", "el.append(el.lastElementChild.cloneNode(true))"):
            def changed(el):
                proof = check(el)
                self.page.locator('.odds-button').first.evaluate('el=>{' + mutation + '}')
                return proof

            with patch.object(self.adapter, '_prepare_click_target', changed):
                self.assertFalse(self.prepare().ready, mutation)
            self.assertEqual(self.page.evaluate('picked'), 0)

    def test_blur_must_prove_fresh_identity_stake_payout_and_session(self):
        for mutation in ('', "this.value=2", "this.previousElementSibling.dataset.eventId='other'",
                         "this.previousElementSibling.dataset.selectionId='wrong'",
                         "this.previousElementSibling.lastElementChild.textContent='1.75'",
                         "this.after(this.cloneNode())", "this.nextElementSibling.after(this.nextElementSibling.cloneNode(true))",
                         "document.querySelector('#user-box-view').hidden=true"):
            slip = SLIP.replace('oninput="', 'onblur="').replace("+' €'", "+' €';" + mutation)
            result = self.prepare(slip=slip)
            self.assertEqual(result.ready, not mutation, (mutation, result.reason))
            self.assertEqual(self.page.evaluate('picked'), 1)

    def test_competing_ticket_controls_never_ready(self):
        for slip in (SLIP.replace('<button ', '<button data-test="betslip-submit">Other</button><button '),
                     SLIP + '<div data-test="betslip">Other</div>'):
            with self.subTest(slip=slip):
                self.assertFalse(self.prepare(slip=slip).ready)

    def test_unsafe_stake_and_duplicate_ready_control_fail_closed(self):
        for slip in (SLIP.replace('<input ', '<input readonly '), SLIP.replace('<input ', '<input data-unsafe-action '),
                     SLIP.replace('<input ', '<input data-test="betslip-payin-input"><input '),
                     SLIP.replace('<button ', '<button data-test="betslip-placement-button">Duplicate</button><button ')):
            self.assertFalse(self.prepare(slip=slip).ready)
