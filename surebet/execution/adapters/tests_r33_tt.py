"""R33: real DOM/CDP, synthetic documents only, no outbound requests or screenshots."""
from collections import Counter
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from playwright.sync_api import sync_playwright

from tools.e2e.mock_bookmakers import chromium_executable
from ..audit import AuditRecorder, read_attempt
from ..journal import LiveExecutionForbiddenError
from .base import AdapterPrepareStatus, _native_ids
from .driver import ActiveCdpPageDriver, NavigationResponse
from .fortuna import FortunaSKAdapter
from .synottip import SynottipDryRunAdapter
from .tests_r33_fn import CARD, FORTUNA
from .tipos import TiposDryRunAdapter
from .tipsport import TipsportDryRunAdapter

URL = 'https://www.tipsport.sk/kurzy/zapas/futbal-a-b/123/co-sa-tipuje'
TIPOS = 'https://tipkurz.etipos.sk/zapas/123'
MARKET = 'Počet bodov 1. štvrtina 9.5'
ARGS = dict(fixture='123', selection_id='789', market_id='456', event_name='Alpha - Beta',
            selection='Alpha', market=MARKET, min_acceptable_odds='2.00', stake_eur=5)
SPORT_HTML = '''<!doctype html><meta charset=utf-8>
<header data-logged-in="true">Profil</header>
<button type=button data-id="789" data-event-id="456" data-atid="content||ODD||789||456||2.10||123"
 onclick="document.querySelector('aside').innerHTML=document.querySelector('template').innerHTML">Alpha<br>2.10</button>
<aside id="js-ticketBuilder">Tiket je prázdny.</aside>
<template><div data-atid="oppRow||789||456||2.10||123"><button type=button data-atid="btnRemoveOpp"
 onclick="this.closest('aside').textContent='Tiket je prázdny.'"></button>Alpha - Beta<br>MARKET: Alpha<br>2.10</div>
<input data-atid="txtAmountPaid"><span data-atid="txtPossibleWin">10.50 EUR</span>
<button data-atid="btnSubmit">Podať</button></template>'''.replace('MARKET', MARKET)
TIPOS_HTML = '''<!doctype html><meta charset=utf-8>
<div class="event-detail-page"><div class="event-detail-title">Alpha - Beta</div>
<div class="event-detail-content"><div class="game-label-wrapper">MARKET</div>
<div class="rate-btn selectable" data-test-role="rate">Alpha<br>2,10</div></div></div>
<aside class="ticket-main-wrapper">Váš tiket neobsahuje žiadne tipy.</aside>
<template><div data-test-role="tips__item"><div class="event-name">Alpha - Beta</div>
<div class="game-name"><span>MARKET</span><br><span>Tip: Alpha</span></div>
<div class="tip-rate">2,10</div><button type=button data-test-role="tips__remove">X</button></div>
<input data-test-role="summary__total-stake"><div class="ticket-summary-item">
<span class="label-text">Eventuálna výhra</span><span class="fake-input"><span class="value"></span></span></div></template>
<button type=button data-test-role="summary__submit">Podať</button>
<script>
const root = document.querySelector('aside'), rate = document.querySelector('.rate-btn');
const key = '123-0-19d456-456_789';
const ticket = {isLoggedUser:true,isOTBSettingSet:false,selections:[]};
root.__reactFiber$r33 = {memoizedProps:{ticketWrapper:{activeTicketIndex:0,tickets:[ticket]}}};
rate.__reactFiber$r33 = {memoizedProps:{oddKey:key}};
rate.onclick = () => {
  ticket.selections = [{key}];
  root.innerHTML = document.querySelector('template').innerHTML;
  root.querySelector('input').onblur = () => {root.querySelector('.value').textContent='10,50 €'};
  root.querySelector('button').onclick = () => {
    ticket.selections = []; root.textContent = 'Váš tiket neobsahuje žiadne tipy.';
  };
};
</script>'''.replace('MARKET', MARKET)


class OfflineDriver(ActiveCdpPageDriver):
    def __init__(self, page, broker):
        self.page = page
        self.broker = broker
        self.session = page.context.new_cdp_session(page)
        self.calls = Counter()
        super().__init__(self, session_id='offline')
        self.events = []
        for method in ('Network.responseReceived', 'Page.javascriptDialogOpening', 'Page.navigatedWithinDocument'):
            self.session.on(method, lambda params, name=method: self.events.append({'method': name, 'params': params}))

    def drain_events(self):
        batch, self.events = self.events, []
        return batch

    def _send(self, method, params=None, *, timeout=None):
        self.calls[method] += 1
        return self.session.send(method, params or {})

    def goto(self, url, *, timeout_ms=20000):
        response = self.page.goto(url, timeout=timeout_ms)
        self._invalidate_doc_cache()
        if url not in (URL, TIPOS):
            return NavigationResponse(self.page.url, status=response.status)
        book = 'TipsportSK' if url == URL else 'Tipos'
        with patch.object(self.broker.time, 'sleep', side_effect=AssertionError('ready page still polling')):
            if not self.broker._settle_page_after_goto(self, book, target_url=url):
                raise AssertionError('missing readiness marker')
        return NavigationResponse(self.page.url, status=response.status)

    def screenshot(self, **kwargs):
        return None


class OfflineCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = Path(__file__).resolve().parents[3] / 'deploy/phase-b/pilot-broker/phaseb-exec-broker'
        loader = SourceFileLoader('_broker_r33_tt', str(path))
        cls.broker = module_from_spec(spec_from_loader(loader.name, loader))
        loader.exec_module(cls.broker)
        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        cls.browser = pw.chromium.launch(executable_path=chromium_executable(pw), headless=True,
            args=['--disable-background-networking', '--host-resolver-rules=MAP * ~NOTFOUND'])
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        ctx = self.browser.new_context(offline=True, service_workers='block')
        self.addCleanup(ctx.close)
        self.docs = {URL: SPORT_HTML, TIPOS: TIPOS_HTML}
        ctx.route('**/*', lambda r: r.fulfill(content_type='text/html; charset=utf-8', body=self.docs[r.request.url])
                  if r.request.url in self.docs and r.request.is_navigation_request() else r.abort())
        ctx.add_init_script('''window.picks = window.submits = 0;
          addEventListener('click', e => {
            if (e.target.closest('[data-id],.rate-btn')) picks++;
            if (e.target.closest('[data-atid=btnSubmit],[data-test-role=summary__submit]')) submits++;
          }, true)''')
        self.page = ctx.new_page()
        self.driver = OfflineDriver(self.page, self.broker)

    def adapter(self, url):
        cls = TipsportDryRunAdapter if url == URL else TiposDryRunAdapter
        return cls(self.driver, action_timeout_s=.5)


class R33Tests(OfflineCase):
    def test_ready_audit_dry_only_and_owned_clear(self):
        for url in self.docs:
            adapter = self.adapter(url)
            with self.subTest(book=adapter.bookmaker), TemporaryDirectory() as tmp, AuditRecorder(
                    audit_root=Path(tmp), bookmaker=adapter.bookmaker, dry_run=True) as audit:
                leg = adapter.prepare_leg(url, **ARGS, audit=audit)
                self.assertTrue(leg.ready, leg.reason)
                self.assertEqual(leg.potential_payout_cents, 1050)
                self.assertEqual(self.page.locator('input').input_value(), '5')
                for action in (adapter.submit_leg, adapter.cancel_leg_online):
                    with self.assertRaises(LiveExecutionForbiddenError):
                        action(leg)
                with patch.object(self.driver, 'wait_ms', side_effect=AssertionError('already empty')):
                    self.assertTrue(adapter.clear_prepared_leg(leg, audit=audit))
                self.assertEqual(self.page.evaluate('[picks, submits, document.querySelectorAll("input").length]'), [1, 0, 0])
                actions = [step['action'] for step in read_attempt(audit.attempt_dir).steps]
                self.assertEqual(actions, ['open_match', 'check_login', 'click_selection', 'read_odds', 'fill_stake', 'clear_betslip'])

    def test_tipsport_ready_requires_requested_fixture_not_other_odds(self):
        js = self.broker._settling_ready_js('TipsportSK', target_url=URL)
        self.page.goto(URL)
        self.assertTrue(self.page.evaluate(js))
        self.page.locator('[data-id]').evaluate("e => e.dataset.atid = e.dataset.atid.replace('||123','||9123')")
        self.assertFalse(self.page.evaluate(js))

    def test_pinned_pick_changes_after_hit_proof(self):
        for url, js in ((TIPOS, "document.querySelector('.game-label-wrapper').innerText='Počet bodov 2. štvrtina 9.5'"),
                        (TIPOS, "document.querySelector('.event-detail-title').innerText='Beta - Alpha'"),
                        (TIPOS, "rate.firstChild.data='Beta'"), (TIPOS, "rate.lastChild.data='1,89'"),
                        (URL, "document.querySelector('[data-id]').firstChild.data='Beta'"),
                        (URL, "document.querySelector('[data-id]').lastChild.data='1.89'")):
            with self.subTest(url=url, change=js):
                adapter = self.adapter(url)
                original = adapter._prepare_click_target

                def change(el):
                    result = original(el)
                    self.page.evaluate(js)
                    return result

                with patch.object(adapter, '_prepare_click_target', change):
                    leg = adapter.prepare_leg(url, **ARGS)
                self.assertFalse(leg.ready)
                self.assertEqual(self.page.evaluate('[picks, submits]'), [0, 0])

    def test_unsafe_control_and_disabled_are_not_clicked(self):
        for url in self.docs:
            for attr, value in (('data-harness-trap', ''), ('data-unsafe-action', '1'), ('type', 'submit'),
                                ('aria-label', 'Podať tiket'), ('aria-disabled', 'true'), ('data-suspended', 'true')):
                with self.subTest(url=url, attr=attr):
                    adapter = self.adapter(url)
                    original = adapter._prepare_click_target

                    def change(el):
                        result = original(el)
                        self.page.locator('[data-id],.rate-btn').evaluate('(e,a) => e.setAttribute(...a)', [attr, value])
                        return result

                    with patch.object(adapter, '_prepare_click_target', change):
                        leg = adapter.prepare_leg(url, **ARGS)
                    self.assertFalse(leg.ready)
                    self.assertEqual(self.page.evaluate('[picks, submits]'), [0, 0])

    def test_tipsport_slip_substitutions_even_with_same_native_key(self):
        for before, after in (('Alpha - Beta', 'Beta - Alpha'), ('1. štvrtina', '2. štvrtina'),
                              ('Počet bodov', 'Handicap'), ('9.5', '19.5'), (': Alpha', ': Beta'),
                              ('oppRow||789', 'oppRow||788'), ('<br>2.10</div>', '<br>1.89</div>')):
            with self.subTest(after=after):
                self.docs[URL] = SPORT_HTML.replace(before, after)
                leg = self.adapter(URL).prepare_leg(URL, **ARGS)
                self.assertFalse(leg.ready)
                self.assertEqual(self.page.locator('input').input_value(), '')
                self.assertEqual(self.page.evaluate('[picks, submits]'), [1, 0])

    def test_fortuna_revalidates_after_recalculation_blur(self):
        url = 'https://www.ifortuna.sk/zapas/123'
        doc = '<header data-logged-in="true">Profil</header>' + CARD.replace(
            'slip.hidden=false', 'slip.innerHTML=document.querySelector(`template`).innerHTML'
        ) + '''<aside id="slip" data-test="betslip">Tiket je prázdny</aside>
          <template><div data-test="betslip-leg" data-selection-id="ufo:opt:1">
          <div>13 - Beta</div><div class="label">13: počet gólov v zápase : Menej ako 2.5</div>
          <span data-test="betslip-leg-odds">1.95</span></div>
          <input data-test="betslip-payin-input" oninput="slip.querySelector('button').textContent='Staviť '+this.value+' €'" onblur="window.blurred=true;win.textContent='9.75 €';CHANGE">
          <output id="win" data-test="betslip-potential-win">1.00 €</output>
          <button type="button" data-test="betslip-placement-button" onclick="submits++">Podať</button></template>'''
        for js in ('', "slip.firstElementChild.dataset.selectionId='other'",
                   "document.querySelector('header').remove()",
                   "document.body.insertAdjacentHTML('beforeend','<input type=password>')",
                   "slip.querySelector('.label').textContent='Beta: počet gólov v zápase : Menej ako 2.5'",
                   "slip.querySelector('span').textContent='2.20'", "this.value='4'", "win.textContent='9.99 €'"):
            with self.subTest(change=js):
                self.docs[url] = doc.replace('CHANGE', js)
                leg = FortunaSKAdapter(self.driver).prepare_leg(
                    url, **FORTUNA, min_acceptable_odds='1.95', stake_eur=5)
                self.assertEqual(self.page.evaluate('[window.blurred, submits]'), [True, 0], leg.reason)
                self.assertEqual(leg.ready, not js, leg.reason)

    def test_synottip_revalidates_after_mobx_blur(self):
        url = 'https://sport.synottip.sk/zapas/123'
        for js in ('', "ticket.selections[0].key='other'",
                   "ticket.isLoggedUser=false",
                   "root.querySelector('.game-name span').innerText='Počet bodov 2. štvrtina 9.5'",
                   "root.querySelector('.tip-rate').innerText='2,20'", "root.querySelector('input').value='4'",
                   "root.querySelector('.value').textContent='99,99 €'"):
            with self.subTest(change=js):
                self.docs[url] = TIPOS_HTML.replace("='10,50 €'", "='10,50 €';window.blurred=true;" + js)
                leg = SynottipDryRunAdapter(self.driver).prepare_leg(url, **ARGS)
                self.assertEqual(self.page.evaluate('[window.blurred, picks, submits]'), [True, 1, 0], leg.reason)
                self.assertEqual(leg.ready, not js, leg.reason)

    def test_tipos_blur_rechecks_wrapper_market_odds_stake_and_payout(self):
        for js in ("ticket.selections[0].key='other'", "ticket.isOTBSettingSet=true",
                   "root.querySelector('.game-name span').innerText='Počet bodov 1. štvrtina 19.5'",
                   "root.querySelector('.tip-rate').innerText='1,89'", "root.querySelector('input').value='4'",
                   "root.querySelector('.value').textContent='99,99 €'",
                   "root.querySelector('.ticket-summary-item').after(root.querySelector('.ticket-summary-item').cloneNode(true))"):
            with self.subTest(change=js):
                self.docs[TIPOS] = TIPOS_HTML.replace("='10,50 €'", "='10,50 €';" + js)
                leg = self.adapter(TIPOS).prepare_leg(TIPOS, **ARGS)
                self.assertFalse(leg.ready)
                self.assertEqual(self.page.evaluate('[picks, submits]'), [1, 0])

    def test_lower_odds_before_click_and_foreign_ticket(self):
        for url in self.docs:
            with self.subTest(url=url):
                adapter = self.adapter(url)
                leg = adapter.prepare_leg(url, **(ARGS | {'min_acceptable_odds': '2.11'}))
                self.assertEqual(leg.status, AdapterPrepareStatus.ODDS_DROPPED)
                self.assertEqual(self.page.evaluate('[picks, submits]'), [0, 0])
                adapter = self.adapter(url)
                leg = adapter.prepare_leg(url, **ARGS)
                self.assertTrue(leg.ready, leg.reason)
                self.page.locator('aside > div').first.evaluate("e => e.dataset.selectionId='999'")
                self.assertFalse(adapter.clear_prepared_leg(leg))
                self.assertEqual(self.page.locator('input').count(), 1)
                self.assertEqual(self.page.evaluate('[picks, submits]'), [1, 0])

    def test_native_parent_child_conflicts_and_empty_proof(self):
        self.driver.goto(URL)
        adapter = self.adapter(URL)
        el = self.driver.query_all('[data-id]')[0]
        self.page.locator('[data-id]').evaluate('''e => e.insertAdjacentHTML('beforeend', '<i data-event-id="456"></i>')''')
        self.driver.calls.clear()
        self.assertEqual(_native_ids(el), (('456', '456'), (None, None), (None, None)))
        self.assertLessEqual(sum(self.driver.calls.values()), 3)
        for value in ('999', ' '):
            self.page.locator('i').evaluate('(e,v) => e.dataset.eventId=v', value)
            self.assertIsNone(_native_ids(el))
        self.page.locator('i').evaluate("e => {e.dataset.eventId='456'; e.after(e.cloneNode(true))}")
        self.assertIsNone(_native_ids(el))
        self.assertTrue(adapter._is_betslip_clean_empty()[0])
        for html in ('<span data-atid="ticketCount">1</span>', '<button data-atid="btnRemoveOpp">X</button>',
                     '<div data-atid="oppRow||other">Other</div>'):
            self.page.locator('body').evaluate("(e,h) => e.insertAdjacentHTML('beforeend', h)", html)
            self.assertFalse(adapter._is_betslip_clean_empty()[0])
            self.page.locator('body > :last-child').evaluate('e => e.remove()')
