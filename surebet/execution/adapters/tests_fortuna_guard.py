"""Offline DOM only. The browser cases exercise the shared hit-target guard with Fortuna."""
import unittest
from unittest.mock import Mock

from .driver import ActiveCdpElement, ActiveCdpPageDriver, BrowserDriverError, PlaywrightElement
from .fortuna import FortunaSKAdapter
from .tests_adapters import FakeDriver, FakeElement

REMOVE = '[data-test="betslip-leg-remove-button"]'
LEG = '[data-test="betslip-leg"]'


class FortunaGuardTests(unittest.TestCase):
    def test_absent_slip_is_not_empty_evidence(self):
        audit = Mock(spec=['record_step'])
        self.assertFalse(FortunaSKAdapter(FakeDriver()).clear_betslip(audit=audit))
        self.assertEqual(audit.record_step.call_args.kwargs['outcome'], 'clear_incomplete')

    def test_slow_remove_waits_without_second_click(self):
        remove = FakeElement()
        driver = FakeDriver(elements={REMOVE: [remove], LEG: [FakeElement()]})
        waits = []

        def tick(ms):
            waits.append(ms)
            if sum(waits) >= 240:
                driver.elements.clear()
                driver.elements['.betslip-empty'] = [FakeElement(text='Tiket je prázdny')]

        driver.wait_ms = tick
        self.assertTrue(FortunaSKAdapter(driver).clear_betslip())
        self.assertEqual(remove.click_count, 1)

    def test_stuck_and_ambiguous_never_reclick(self):
        for n in (1, 2):
            with self.subTest(n=n):
                controls = [FakeElement() for _ in range(n)]
                driver = FakeDriver(elements={REMOVE: controls, LEG: [FakeElement()]})
                audit = Mock(spec=['record_step'])
                self.assertFalse(FortunaSKAdapter(driver).clear_betslip(audit=audit))
                self.assertEqual(sum(c.click_count for c in controls), 1 if n == 1 else 0)
                self.assertEqual(audit.record_step.call_args.kwargs['outcome'], 'clear_incomplete')

    def test_collapsed_exact_id_avoids_unrelated_prices(self):
        driver = FakeDriver()
        wrong = FakeElement(attrs={'data-id': 'wrong'})
        target = FakeElement(attrs={'data-id': '123'})
        title = FakeElement(text='Výsledok')
        title.on_click = lambda _: driver.elements.update({'button.odds-button[data-id="123"]': [target]})
        driver.elements = {'div.match-detail-card[aria-expanded="false"]': [FakeElement(
            attrs={'aria-label': 'Výsledok'}, children={'h2': [title]})], 'button.odds-button': [wrong]}
        wrong.is_visible = Mock(side_effect=AssertionError('scanned unrelated button'))
        _, matches = FortunaSKAdapter(driver)._find_selection_candidates(
            market='Výsledok', selection='Alpha', selection_id='123')
        self.assertEqual(matches, [target])
        self.assertEqual(title.click_count, 1)


SLIP = '''<!doctype html><meta charset=utf-8>
<script>window.events=[];document.addEventListener('click',e=>events.push(e.target.localName))</script>
<div data-test="betslip"><div data-test="betslip-leg">Alpha
<div data-test="betslip-leg-remove-button" class="betslip-leg__close" style="width:32px;height:32px"
 onclick="setTimeout(()=>this.parentElement.replaceWith(Object.assign(document.createElement('span'),{className:'betslip-empty',textContent:'Tiket je prázdny'})),250)">
<svg width="32" height="32"><defs><rect id="cross" width="32" height="32"/></defs><use href="#cross"/></svg></div></div></div>'''
CLOSE = '<button type="button" aria-label="Zavrieť" onclick="this.parentElement.remove()">×</button>'
OVERLAY = '<div style="position:fixed;inset:0;background:white;z-index:10" {}>{}</div>'
PROMO = 'class="bonus-popup-toast"'


class FortunaChromiumTests(unittest.TestCase):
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
        self.page = ctx.new_page()
        self.page.set_default_timeout(600)
        self.adapter = FortunaSKAdapter(self.page)

    def test_unknown_and_ambiguous_never_press(self):
        for attrs, button in [('class="other"', CLOSE), (PROMO, CLOSE * 2),
                              (PROMO, CLOSE.replace('×', 'IDEM NA TO')), (PROMO, CLOSE.replace('button"', 'submit"')),
                              (PROMO, CLOSE.replace('type=', 'hidden type=')), (PROMO, '<button>Súhlasím</button>')]:
            with self.subTest(attrs=attrs, button=button):
                self.page.set_content(SLIP + '<div class="bonus-manager-popup-root">' + OVERLAY.format(attrs, button) + '</div>')
                audit = Mock(spec=['record_step'])
                self.assertFalse(self.adapter.clear_betslip(audit=audit))
                self.assertEqual(self.page.evaluate('events'), [])
                step = audit.record_step.call_args.kwargs
                self.assertEqual(step['outcome'], 'clear_incomplete')
                if hasattr(PlaywrightElement, 'assert_hit_target'):
                    self.assertEqual(step['meta']['hit_target'], 'blocked')
                    self.assertEqual(step['meta']['hit_reason'], 'occluded')
                    self.assertIn('tag', step['meta']['occluder'])

    def test_svg_and_known_blocker(self):
        for attrs in ('', PROMO, 'id="notification-hub-app" role="dialog"', 'id="CybotCookiebotDialog"', 'id="login-modal"'):
            with self.subTest(attrs=attrs):
                overlay = OVERLAY.format(attrs, CLOSE + '<button>IDEM NA TO</button>') if attrs else ''
                self.page.set_content(SLIP + '<div class="bonus-manager-popup-root">' + overlay + '</div>')
                if not hasattr(PlaywrightElement, 'assert_hit_target'):
                    # Standalone R24 has no guard; never enable a real browser click on that base.
                    self.assertFalse(self.adapter.clear_betslip())
                    self.assertEqual(self.page.evaluate('events'), [])
                    continue
                self.assertTrue(self.adapter.clear_betslip())
                self.assertEqual(self.page.evaluate('events'), ['button', 'use'] if attrs else ['use'])

    def test_rerender_does_not_remove_replacement(self):
        close = CLOSE.replace('this.parentElement.remove()', '''
            const old=document.querySelector('.betslip-leg__close');
            old.replaceWith(old.cloneNode(true));this.parentElement.remove()''')
        self.page.set_content(SLIP + OVERLAY.format('id="login-modal"', close))
        self.assertFalse(self.adapter.clear_betslip())
        self.assertEqual(self.page.evaluate('events'), ['button'] if hasattr(PlaywrightElement, 'assert_hit_target') else [])

    def test_cdp_detached_node_cannot_target_new_leg(self):
        session = self.page.context.new_cdp_session(self.page)

        class Client:
            def send(self, method, params, **kwargs):
                from playwright.sync_api import Error
                try:
                    return session.send(method, params)
                except Error as exc:
                    raise BrowserDriverError(str(exc)) from exc

        self.page.set_content(SLIP)
        adapter = FortunaSKAdapter(ActiveCdpPageDriver(Client(), session_id='offline'))
        old = adapter.driver.query_all(REMOVE)[0]
        self.page.locator(REMOVE).evaluate('old => old.replaceWith(old.cloneNode(true))')
        xy, err = adapter._prepare_click_target(old)
        self.assertIsNone(xy)
        self.assertTrue(err)
        self.assertEqual(self.page.evaluate('events'), [])
        if hasattr(ActiveCdpElement, 'assert_hit_target'):
            self.page.set_content(SLIP + OVERLAY.format('id="login-modal"', CLOSE))
            self.assertTrue(adapter.driver.query_all(REMOVE))
            self.assertIsNone(adapter._prepare_click_target(old)[0])
            self.assertEqual(self.page.evaluate('events'), [])
            self.assertTrue(adapter.clear_betslip())
            self.assertEqual(self.page.evaluate('events'), ['button', 'use'])

    def test_late_overlay_and_unrelated_close(self):
        for late in (True, False):
            self.page.set_content(SLIP + '<div id="login-modal">' + CLOSE + '</div>')
            self.page.evaluate('''([sel,late,cover])=>{
                const block=()=>document.body.insertAdjacentHTML('beforeend',cover);
                if(late)document.querySelector(sel).addEventListener('mouseenter',block,{once:true});else block();
            }''', [REMOVE, late, OVERLAY.format('', 'blocked')])
            self.assertFalse(self.adapter.clear_betslip())
            self.assertEqual(self.page.evaluate('events'), [])
