"""Offline DOM only. The browser cases exercise the shared hit-target guard with Fortuna."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from ..audit import AuditRecorder, VALID_AUDIT_ACTIONS, read_attempt
from ..pilot_audit import PilotAuditStore
from .base import _LegMark, _slip_lines
from .driver import ActiveCdpElement, ActiveCdpPageDriver, BrowserDriverError, NavigationResponse, PlaywrightElement
from .fortuna import FortunaSKAdapter, _leg_labels
from .tests_adapters import FakeDriver, FakeElement, _build_fortuna_match_driver

REMOVE = '[data-test="betslip-leg-remove-button"]'
LEG = '[data-test="betslip-leg"]'
_OWNED_LEG_TEXT = 'Alfa - Beta\nVýsledok : Alfa\n2.15'
_OWNED_LEG_ID = 'ufo:opt:m1-k1-1'
_OWNED_MARK = _LegMark(
    _slip_lines(_OWNED_LEG_TEXT),
    json.dumps([[[None, None], [None, None], [_OWNED_LEG_ID, None]], ['Alfa - Beta', 'Výsledok', 'Alfa']]),
)


class FortunaPolicyTests(unittest.TestCase):
    def test_unreadable_choice_is_unknown_and_cannot_bypass_the_base_gate(self):
        from .tests_r36_submit import POLICY, leg

        for labels in ([], [FakeElement(text=" ")], [FakeElement(text="choice", visible=False)],
                       [FakeElement(text="choice")] * 2, BrowserDriverError("offline"), TimeoutError()):
            with self.subTest(case=type(labels).__name__):
                driver, state, adapter, prep = leg("FortunaSK")
                query = driver.query_all

                def read(selector):
                    if selector != POLICY:
                        return query(selector)
                    if isinstance(labels, Exception):
                        raise labels
                    return labels

                driver.query_all = read
                self.assertIsNone(adapter._read_odds_policy())
                # Exercise the independent veto on the offline slip.
                adapter.receipt_binding_verified = True
                self.assertEqual(adapter.submit_leg(prep, dry_run=False).reason, "pre_submit_odds_policy_unproven")
                self.assertEqual(state["submit_btn"].click_count, 0)

    def test_label_is_neither_authority_nor_audit_text(self):
        from .tests_r36_submit import POLICY, leg

        driver, state, adapter, prep = leg("FortunaSK")
        driver.elements[POLICY] = [FakeElement(text="Prijať iba vyšší kurz")]
        self.assertNotIn("vyšší", adapter._odds_policy())
        adapter.receipt_binding_verified = True
        self.assertEqual(adapter.submit_leg(prep, dry_run=False).reason, "pre_submit_odds_policy_unproven")
        self.assertEqual(state["submit_btn"].click_count, 0)


class FortunaKickoffTests(unittest.TestCase):
    body = 'Alfa - Beta\nVýsledok : Alfa\n2.15\nŠport / Liga'

    def test_slovak_calendar_header_is_not_part_of_event(self):
        for header in ('Št 29. 02. 2024 23:59', 'po 01. 01. 2024 00:00', 'dnes 09:00', 'zajtra 9:00'):
            with self.subTest(header=header):
                self.assertEqual(_leg_labels(header + '\n' + self.body), ('Alfa - Beta', 'Výsledok', 'Alfa'))

    def test_invalid_calendar_and_ambiguous_layout_are_not_evidence(self):
        header = 'Št 29. 02. 2024 23:59\n'
        for invalid in ('xx 29. 02. 2024 23:59', 'pi 29. 02. 2024 23:59',
                        'st 29. 02. 2023 23:59', 'Št 29. 02. 2024 24:00',
                        'Št 29. 02. 2024 09:60', 'Št 29. 2. 2024 09:00', 'dnes 25:99'):
            with self.subTest(invalid=invalid):
                self.assertIsNone(_leg_labels(invalid + '\n' + self.body))
        for raw in (header * 2 + self.body, header.rstrip() + ' ' + self.body,
                    header + self.body.replace(' - ', ' '), header + self.body.replace(' / ', ' '),
                    header + self.body.replace(': Alfa', ': Alfa : Beta'),
                    'dnes 12:00\n' + self.body + '\nNeznámyText', header + self.body + '\nNeznámyText'):
            with self.subTest(raw=raw):
                self.assertIsNone(_leg_labels(raw))


class FortunaIdentityTests(unittest.TestCase):
    def prepare(self, driver, adapter):
        return adapter.prepare_leg(
            driver.url, 'Zápas', 'Slovan', 5, '2.10', selection_id='ufo:opt:m1-k1-1',
            market_id='ufo:mkt:m1-k1', event_name='Slovan - Trnava',
        )

    def test_owned_cleanup_requires_mounted_empty_marker_and_audits_refusals(self):
        class Audit:
            def __init__(self):
                self.steps = []

            def record_step(self, **kw):
                self.steps.append(kw)

        for case in ('unmounted', 'already_empty', 'delayed', 'no_marker', 'blocked', 'timeout'):
            with self.subTest(case=case):
                driver, state = _build_fortuna_match_driver()
                adapter = FortunaSKAdapter(driver)
                prepared = self.prepare(driver, adapter)
                self.assertTrue(prepared.ready, prepared.reason)
                audit = Audit()
                legs = state['betslip_wrapper'].children[LEG]
                marker = driver.elements['[data-test="betslip-empty"]']
                remove = FakeElement(on_click=lambda _: legs.clear())
                legs[0].children[REMOVE] = [remove]
                if case in ('unmounted', 'already_empty'):
                    legs.clear()
                if case == 'already_empty':
                    marker.append(FakeElement(text='Tiket je prázdny'))
                if case == 'blocked':
                    remove.assert_hit_target = Mock(side_effect=BrowserDriverError('blocked'))
                if case == 'timeout':
                    remove.on_click = Mock(side_effect=TimeoutError())
                elapsed = 0

                def hydrate(ms):
                    nonlocal elapsed
                    elapsed += ms
                    if case == 'delayed' and not legs and elapsed >= 250 and not marker:
                        marker.append(FakeElement(text='Tiket je prázdny'))

                driver.wait_ms = hydrate
                ok = case in ('already_empty', 'delayed')
                self.assertEqual(adapter.clear_prepared_leg(prepared, audit=audit), ok)
                self.assertEqual(remove.click_count, int(case in ('timeout', 'delayed', 'no_marker')))
                self.assertEqual(state['submit_clicks'], 0)
                step, = audit.steps
                self.assertEqual(step['outcome'], 'ok' if ok else 'clear_incomplete')
                if case in ('blocked', 'timeout'):
                    self.assertEqual(step['meta']['hit_target'], 'unverified')
                if case == 'delayed':
                    self.assertTrue(marker)

    def test_conflicting_native_evidence_blocks_fast_and_generic_lookup(self):
        for fast in (True, False):
            for attrs in (
                {'data-id': 'ufo:opt:m2-k1-1'},
                {'data-id': '1'},
                {'data-id': None},
                {'data-outcome': '{"id":"ufo:opt:m2-k1-1","marketId":"ufo:mkt:m1-k1"}'},
                {'data-outcome': '{"id":"ufo:opt:m1-k1-1","marketId":"ufo:mkt:m2-k1"}'},
                {'data-outcome': '{"id":"wrong","id":"ufo:opt:m1-k1-1"}'},
                {'data-outcome': '[]'},
                {'data-outcome': '{"id":null}'},
                {'data-market-id': 'ufo:mkt:m2-k1'},
            ):
                with self.subTest(fast=fast, attrs=attrs):
                    driver, state = _build_fortuna_match_driver()
                    if not fast:
                        del driver.elements['button.odds-button[data-id="ufo:opt:m1-k1-1"]']
                    state['pick_btn'].attrs.update(attrs)
                    self.assertFalse(self.prepare(driver, FortunaSKAdapter(driver)).ready)
                    self.assertEqual(state['selection_clicks'], 0)
                    self.assertEqual(state['stake_el'].fill_history, [])
                    self.assertEqual(state['submit_clicks'], 0)

    def test_no_selection_id_never_uses_name_or_price(self):
        driver, state = _build_fortuna_match_driver()
        result = FortunaSKAdapter(driver).prepare_leg(driver.url, 'Zápas', 'Slovan', 5, '2.15')
        self.assertFalse(result.ready)
        self.assertEqual(state['selection_clicks'], 0)

    def test_data_id_alone_does_not_imply_a_market_id(self):
        driver, state = _build_fortuna_match_driver()
        del state['pick_btn'].attrs['data-outcome']
        result = self.prepare(driver, FortunaSKAdapter(driver))
        self.assertTrue(result.ready, result.reason)
        self.assertEqual(state['selection_clicks'], 1)
        self.assertEqual(state['submit_clicks'], 0)

    def test_after_hit_before_click_rechecks_same_native_outcome(self):
        driver, state = _build_fortuna_match_driver()
        button = state['pick_btn']

        def change():
            button.attrs['data-outcome'] = '{"id":"ufo:opt:m1-k1-1","marketId":"other"}'

        button.assert_hit_target = change
        self.assertFalse(self.prepare(driver, FortunaSKAdapter(driver)).ready)
        self.assertEqual(state['selection_clicks'], 0)

    def test_unambiguous_multiline_leg_never_derives_native_ids(self):
        leg = FakeElement(
            text='dnes 20:30\nSlovan - Trnava\nZápas : Slovan\n2.15\nFutbal / Liga',
            attrs={'id': 'decorative'},
            children={'[data-selection-id]': [FakeElement(attrs={'data-selection-id': 'ufo:opt:m1-k1-1'})]},
        )
        adapter = FortunaSKAdapter(FakeDriver())
        info = adapter._read_betslip_leg_info(leg)
        self.assertFalse(info['suspended'])
        self.assertEqual((info['match_text'], info['market_text'], info['selection_text']),
                         ('Slovan - Trnava', 'Zápas', 'Slovan'))
        self.assertEqual(info['selection_id'], 'ufo:opt:m1-k1-1')
        self.assertFalse(info.get('market_id') or info.get('event_id'))
        leg.children.clear()
        self.assertFalse(adapter._read_betslip_leg_info(leg)['selection_id'])

    def test_ambiguous_or_contradictory_leg_cannot_fill(self):
        for text in ('Zápas : Slovan', 'Slovan - Trnava\nSlovan',
                     'Slovan - Trnava\nZápas : Slovan : 1', 'A - B\nSlovan - Trnava\nZápas : Slovan',
                     'Slovan - Trnava\nZápas : Trnava', 'Slovan - Trnava\nZápas : Slovan\nIný : Slovan'):
            with self.subTest(text=text):
                driver, state = _build_fortuna_match_driver()
                pick = state['pick_btn'].on_click

                def clicked(el):
                    pick(el)
                    state['betslip_wrapper'].children[LEG][0].text = text + '\n2.15'

                state['pick_btn'].on_click = clicked
                self.assertFalse(self.prepare(driver, FortunaSKAdapter(driver)).ready)
                self.assertEqual(state['selection_clicks'], 1)
                self.assertEqual(state['stake_el'].fill_history, [])

    def test_payout_must_still_be_unique_and_exact_after_scroll(self):
        for stage in ('prepare', 'recheck', 'refill'):
            for change in ('hidden', 'duplicate', 'conflict', 'unreadable', 'cent', 'extra_amount'):
                with self.subTest(stage=stage, change=change):
                    driver, state = _build_fortuna_match_driver()
                    adapter = FortunaSKAdapter(driver)
                    if stage != 'prepare':
                        original = self.prepare(driver, adapter)
                        self.assertTrue(original.ready, original.reason)

                    def on_scroll():
                        payout = state['payout_el']
                        if change == 'cent':
                            # Within the normal rounding tolerance, but not the observed amount.
                            payout.text = '12,91 €' if stage == 'refill' else '10,76 €'
                        elif change == 'extra_amount':
                            payout.text += ' / 77,00 €'
                        else:
                            value = {'conflict': '77,00 €', 'unreadable': '—'}.get(change, payout.text)
                            state['betslip_wrapper'].children['.betslip-financial'] = [
                                FakeElement(text='Možná výhra: ' + value, visible=change != 'hidden')
                            ]

                    with patch.object(state['submit_btn'], 'scroll_into_view', side_effect=on_scroll) as scroll:
                        if stage == 'prepare':
                            result = self.prepare(driver, adapter)
                        else:
                            result = adapter.recheck_prepared_leg(original, new_stake_eur=6 if stage == 'refill' else None)
                    scroll.assert_called_once()
                    self.assertEqual(result.ready, change == 'hidden', result.reason)
                    if not result.ready:
                        self.assertIsNone(result.prepare_token)
                    self.assertEqual(state['submit_clicks'], 0)

    def test_native_id_and_market_cannot_change_after_either_fill(self):
        for n in (1, 2):
            for field in ('sid', 'market', 'event', 'missing', 'control'):
                with self.subTest(fill=n, field=field):
                    driver, state = _build_fortuna_match_driver()
                    adapter = FortunaSKAdapter(driver)
                    stake = state['stake_el']
                    fill = stake.on_fill

                    def filled(el, value):
                        fill(el, value)
                        if len(el.fill_history) != n:
                            return
                        leg = state['betslip_wrapper'].children[LEG][0]
                        if field in ('sid', 'missing'):
                            for node in [leg, *leg.children['[data-selection-id]']]:
                                if field == 'missing':
                                    node.attrs.pop('data-selection-id')
                                else:
                                    node.attrs['data-selection-id'] = 'other-ufo:opt:m1-k1-1'
                        elif field == 'market':
                            leg.text = leg.text.replace('Zápas', 'Zápas 1')
                        elif field == 'event':
                            leg.text = leg.text.replace('Trnava', 'Trnava B')

                    stake.on_fill = filled
                    result = self.prepare(driver, adapter)
                    if n == 2:
                        self.assertTrue(result.ready, result.reason)
                        result = adapter.recheck_prepared_leg(result, new_stake_eur=6)
                    self.assertEqual(len(stake.fill_history), n)
                    self.assertEqual(result.ready, field == 'control', result.reason)
                    self.assertEqual(state['submit_clicks'], 0)


class FortunaGuardTests(unittest.TestCase):
    def test_period_in_slip_is_not_a_second_selection(self):
        adapter = FortunaSKAdapter(FakeDriver())
        row = FakeElement(text='Alfa - Beta\n1. polčas: oba tímy dajú gól : Áno\n2.15')
        info = adapter._read_betslip_leg_info(row)
        self.assertFalse(info.get('identity_conflict'))
        for label, valid in (('1.polčas: oba tímy dajú gól', True), ('2.polčas: oba tímy dajú gól', False),
                             ('1.polčas: oba tímy dajú gól 2.5', False)):
            self.assertEqual(adapter._leg_labels_match(info, market=label, selection='Áno',
                                                       event_name='Alfa - Beta'), valid)

    def test_absent_slip_is_not_empty_evidence(self):
        audit = Mock(spec=['record_step'])
        self.assertFalse(FortunaSKAdapter(FakeDriver()).clear_betslip(audit=audit))
        self.assertEqual(audit.record_step.call_args.kwargs['outcome'], 'clear_incomplete')

    def test_slow_remove_waits_without_second_click(self):
        remove = FakeElement()
        leg = FakeElement(text=_OWNED_LEG_TEXT, attrs={'data-selection-id': _OWNED_LEG_ID}, children={REMOVE: [remove]})
        driver = FakeDriver(elements={'#user-box-view': [FakeElement(text='VKLAD 25,00 €')], LEG: [leg]})
        # The real div matches both selectors. Its deposit caption is not cash evidence.
        driver.elements['div#user-box-view'] = driver.elements['#user-box-view']
        session = FortunaSKAdapter(driver).check_session_health(record_audit=False)
        self.assertTrue(session.logged_in and session.balance_minor is None)
        waits = []

        def tick(ms):
            waits.append(ms)
            if sum(waits) >= 240:
                driver.elements.clear()
                driver.elements['.betslip-empty'] = [FakeElement(text='Tiket je prázdny')]

        driver.wait_ms = tick
        # Negative: unowned clear_betslip() must fail closed with 0 clicks and keep the leg intact.
        self.assertFalse(FortunaSKAdapter(driver).clear_betslip())
        self.assertEqual(remove.click_count, 0)
        self.assertEqual(len(driver.elements[LEG]), 1)
        self.assertTrue(FortunaSKAdapter(driver).clear_betslip(mark=_OWNED_MARK))
        self.assertEqual(remove.click_count, 1)

    def test_stuck_and_ambiguous_never_reclick(self):
        for n in (1, 2):
            with self.subTest(n=n):
                controls = [FakeElement() for _ in range(n)]
                leg = FakeElement(text=_OWNED_LEG_TEXT, attrs={'data-selection-id': _OWNED_LEG_ID}, children={REMOVE: controls})
                driver = FakeDriver(elements={'#user-box-view': [FakeElement(text='VKLAD 25,00 €')], LEG: [leg]})
                driver.elements['div#user-box-view'] = driver.elements['#user-box-view']
                audit = Mock(spec=['record_step'])
                self.assertFalse(FortunaSKAdapter(driver).clear_betslip(mark=_OWNED_MARK, audit=audit))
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
<div id="user-box-view">VKLAD <a class="user-box-balance">25,00 €</a></div>
<div data-test="betslip"><div data-test="betslip-leg" data-selection-id="ufo:opt:m1-k1-1">Alfa - Beta<br>Výsledok : Alfa<br>2.15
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

    def test_first_half_card_and_scoped_empty_ticket(self):
        for adapter in (self.adapter, self._cdp_adapter()):
            self.page.set_content('''<div class="betslip-container-root"><div class="betslip text-small relative">
                <div class="text-center"><p class="text-content-primary text-medium-copy font-bold">Tiket je prázdny</p></div>
                <p>Ďalšia ponuka</p></div></div>
                <div class="match-detail-card" aria-expanded="false" aria-label="2. polčas: oba tímy dajú gól">
                <h2 onclick="window.wrong=true">2. polčas: oba tímy dajú gól</h2></div>
                <div class="match-detail-card" aria-expanded="false" aria-label="1. polčas: oba tímy dajú gól">
                <h2 onclick="this.nextElementSibling.hidden=false">1. polčas: oba tímy dajú gól</h2>
                <button hidden class="odds-button" data-id="ufo:opt:1yn-04m-01q-00"
                data-outcome='{"id":"ufo:opt:1yn-04m-01q-00","marketId":"ufo:mkt:1yn-04m-01q","displayType":"OPEN"}'>Áno</button></div>''')
            _, found = adapter._find_selection_candidates(
                market='1.polčas: oba tímy dajú gól', selection='Áno',
                selection_id='ufo:opt:1yn-04m-01q-00', market_id='ufo:mkt:1yn-04m-01q')
            self.assertEqual([el.inner_text() for el in found], ['Áno'])
            self.assertFalse(self.page.evaluate('!!window.wrong'))
            self.assertTrue(adapter._confirmed_empty()[0])
            self.page.locator('.text-center').evaluate('el => el.hidden=true')
            self.assertFalse(adapter._confirmed_empty()[0])

    def test_live_ticket_after_guarded_svg_removal(self):
        self.page.set_content(SLIP.replace('data-test="betslip"', 'class="betslip-container-root"><div class="betslip"')
                              .replace("createElement('span')", "createElement('p')")
                              .replace("className:'betslip-empty'", "className:'text-content-primary'"))
        # Unowned clear_betslip() leaves slip intact with 0 clicks.
        self.assertFalse(self.adapter.clear_betslip())
        self.assertEqual(self.page.locator(LEG).count(), 1)
        self.assertEqual(self.page.evaluate('events.length'), 0)
        self.assertTrue(self.adapter.clear_betslip(mark=_OWNED_MARK))
        self.assertEqual(self.page.locator(LEG).count(), 0)
        self.assertEqual(self.page.evaluate('events.length'), 1)
        self.page.locator('.betslip p').evaluate('el => el.textContent="Nie je pravda, že Tiket je prázdny"')
        self.assertFalse(self.adapter._confirmed_empty()[0])

    def test_payout_counts_dom_targets_not_selectors_or_equal_amounts(self):
        direct = '<span data-test="betslip-potential-win" class="betslip-payout">10,75 €</span>'
        financial = '<div class="betslip-financial">Celkový kurz:<br>2.15<br>Možná výhra:<br>10,75 €</div>'
        unreadable = '<span class="potential-payout">—</span>'
        for adapter in (self.adapter, self._cdp_adapter()):
            for markup, expected in (
                (direct, 1075),
                (direct.replace('10,75 €', '1\u00a0234,56 EUR'), 123456),
                (direct.replace('10,75 €', '1234 567,89 €'), None),
                (direct + '</div><div>' + financial, None),
                (financial, 1075),
                (financial.replace('class=', 'data-test="betslip-win" class='), 1075),
                (financial + '<div hidden>' + direct + '</div>', 1075),
                (direct + '<div hidden>' + financial + '</div>', 1075),
                (direct * 2, None),
                (financial * 2, None),
                (direct + financial, None),
                (financial + direct.replace('10,75', '77,00'), None),
                (unreadable + financial, None),
                (direct * 2 + financial, None),
                (financial.replace('10,75 €', direct), None),
                (direct.replace('10,75 €', '10,75 € 10,75 €'), None),
                (financial.replace('10,75 €', '10,75 €<br>Možná výhra: 77,00 €'), None),
                (financial.replace('10,75 €', '—<br>Vklad: <b class="font-bold">10,75 €</b>'), None),
                (financial.replace('10,75 €', '10,7509 €'), None),
                (direct.replace('10,75 €', '—'), None),
            ):
                with self.subTest(driver=type(adapter.driver).__name__, markup=markup):
                    self.page.set_content('<div data-test="betslip">' + markup + '</div>')
                    self.assertEqual(adapter._read_betslip_payout_cents(), expected)

    def test_unknown_and_ambiguous_never_press(self):
        for attrs, button in [('class="other"', CLOSE), (PROMO, CLOSE * 2),
                              (PROMO, CLOSE.replace('×', 'IDEM NA TO')), (PROMO, CLOSE.replace('button"', 'submit"')),
                              (PROMO, CLOSE.replace('type=', 'hidden type=')), (PROMO, '<button>Súhlasím</button>')]:
            with self.subTest(attrs=attrs, button=button):
                self.page.set_content(SLIP + '<div class="bonus-manager-popup-root">' + OVERLAY.format(attrs, button) + '</div>')
                audit = Mock(spec=['record_step'])
                self.assertFalse(self.adapter.clear_betslip(mark=_OWNED_MARK, audit=audit))
                self.assertEqual(self.page.evaluate('events'), [])
                step = audit.record_step.call_args.kwargs
                self.assertEqual(step['outcome'], 'clear_incomplete')
                if hasattr(PlaywrightElement, 'assert_hit_target'):
                    self.assertEqual(step['meta']['hit_target'], 'blocked')
                    self.assertEqual(step['meta']['hit_reason'], 'occluded')
                    self.assertIn('tag', step['meta']['occluder'])

    def promo(self, content):
        self.page.set_content(SLIP + '<div class="bonus-manager-popup-root">' + OVERLAY.format(PROMO, content) + '</div>')

    def test_dismiss_evidence_in_original_pilot_step(self):
        other = OVERLAY.format('class="private-canary"', 'private-canary')
        for adapter in (self.adapter, self._cdp_adapter()):
            for html, count, veto, same in (
                (CLOSE.replace(' aria-label="Zavrieť"', ''), '0', 'close_count_0', None),
                (CLOSE.replace(' type="button"', ''), '0', 'close_count_0', None),
                (CLOSE * 2, '2+', 'close_count_multi', None),
                (CLOSE + '</div>' + other + '<div>', '1', 'same_blocker_false', False),
                (CLOSE + '<p>Relácia vypršala</p>', '1', 'embedded_form_or_auth', True),
                (CLOSE + '<input name="private-canary">', '1', 'embedded_form_or_auth', True),
                (CLOSE.replace('×', 'private-canary'), '1', 'button_text_or_title', True),
                (CLOSE, '1', None, True),
            ):
                with self.subTest(driver=type(adapter.driver).__name__, case=html), tempfile.TemporaryDirectory() as tmp:
                    self.promo(html)
                    store = PilotAuditStore(tmp)
                    with store.start_attempt() as audit, patch.object(adapter, '_safe_screenshot', return_value=None), \
                            patch.object(adapter, '_capture_dom_html', return_value=None):
                        self.assertEqual(adapter.clear_betslip(mark=_OWNED_MARK, audit=audit), veto is None)
                        audit.write_summary({})
                    rows = store.read_attempt(audit.attempt_id)['timeline']
                    self.assertNotIn('private-canary', str(rows))
                    self.assertEqual(self.page.evaluate('events'), [] if veto else ['button', 'use'])
                    self.assertEqual([r['action'] for r in rows], ['clear_betslip'] if veto else
                                     ['dismiss_overlay', 'check_login', 'clear_betslip'])
                    meta = rows[0]['meta']
                    self.assertEqual(meta['close_count'], count)
                    self.assertEqual(meta['dismiss_target'], 'remove')
                    self.assertEqual(meta['dismiss_phase'], 'lookup' if same is None else 'guard' if veto else 'close')
                    self.assertIs(meta.get('same_blocker'), same)
                    self.assertEqual(meta.get('dismiss_veto'), veto)
                    self.assertNotIn('empty_verified', meta)
                    self.assertEqual(rows[-1]['outcome'], 'clear_incomplete' if veto else 'ok')
                    if not veto:
                        self.assertNotIn('dismiss_veto', rows[-1]['meta'])

    def test_uncertain_close_is_not_a_certified_intercept_or_empty_slip(self):
        for cls, adapter in ((PlaywrightElement, self.adapter), (ActiveCdpElement, self._cdp_adapter())):
            self.promo(CLOSE)
            audit = Mock(spec=['record_step'])
            with patch.object(cls, 'click', side_effect=BrowserDriverError('Click delivery uncertain')) as click:
                self.assertFalse(adapter.clear_betslip(mark=_OWNED_MARK, audit=audit))
            click.assert_called_once()
            audit.record_step.assert_called_once()
            step = audit.record_step.call_args.kwargs
            self.assertEqual(step['outcome'], 'clear_incomplete')
            self.assertEqual(step['meta']['hit_target'], 'unverified')
            self.assertEqual(step['meta']['dismiss_phase'], 'close')
            self.assertEqual(step['meta']['dismiss_veto'], 'delivery_uncertain')

    def test_auth_shadow_and_unknown_offscreen_blocker_never_press(self):
        for extra in ('<p>Zadajte SMS kód (2FA)</p><input type="tel" name="sms_code">',
                      '<p>Relácia vypršala</p>', '<div id="host"></div><script>host.attachShadow({mode:"open"})</script>',
                      '<mfe-wc></mfe-wc>', '<input type="password">'):
            with self.subTest(extra=extra):
                self.promo(extra + CLOSE)
                self.assertFalse(self.adapter.clear_betslip(mark=_OWNED_MARK))
                self.assertEqual(self.page.evaluate('events'), [])
        self.page.set_content(SLIP + OVERLAY.format('id="login-modal"', CLOSE))
        self.assertFalse(self.adapter.clear_betslip(mark=_OWNED_MARK))
        self.assertEqual(self.page.evaluate('events'), [])
        self.page.set_content(SLIP + '<div style="position:absolute;inset:0;background:red;z-index:10"></div>'
                              '<div class="bonus-manager-popup-root" style="height:3000px">'
                              '<div class="bonus-popup-toast" style="position:absolute;top:1200px;width:100%;height:900px">'
                              + CLOSE.replace('type=', 'style="margin-top:350px" type=') + '</div></div>')
        self.assertFalse(self.adapter.clear_betslip(mark=_OWNED_MARK))
        self.assertEqual(self.page.evaluate('[events,scrollY]'), [[], 0])

    def test_close_replaced_or_repurposed_on_hover_never_press(self):
        for change in ("this.outerHTML=this.outerHTML", "this.innerText='IDEM NA TO'",
                       "this.parentElement.id='login-modal'", "this.parentElement.className='other'"):
            with self.subTest(change=change):
                self.promo(CLOSE.replace('onclick=', f'onmouseenter="{change}" onclick='))
                self.assertFalse(self.adapter.clear_betslip(mark=_OWNED_MARK))
                self.assertEqual(self.page.evaluate('events'), [])

    @unittest.skipUnless(hasattr(PlaywrightElement, 'assert_hit_target'), 'requires guarded driver')
    def test_dismiss_exposing_guest_or_2fa_stops_before_removal(self):
        for guest in ("<button id=login-btn>Prihlásiť</button>", "<input autocomplete=one-time-code>",
                      "<div id=login-modal>Log in</div>", "<input type=tel name=sms_code>"):
            self.promo(CLOSE.replace('this.parentElement.remove()', f"this.parentElement.outerHTML='{guest}'"))
            audit = Mock(spec=['record_step'])
            self.assertFalse(self.adapter.clear_betslip(mark=_OWNED_MARK, audit=audit, leg="LEG1"))
            self.assertEqual(self.page.evaluate('events'), ['button'])
            steps = [c.kwargs for c in audit.record_step.call_args_list]
            self.assertEqual([(s['action'], s['leg'], s['state']) for s in steps], [
                ('dismiss_overlay', 'LEG1', 'CLEANUP'), ('check_login', 'LEG1', 'CLEANUP'),
                ('clear_betslip', 'LEG1', 'CLEANUP')])
            self.assertNotEqual(steps[1]['outcome'], 'ok')

    @unittest.skipUnless(hasattr(PlaywrightElement, 'assert_hit_target'), 'requires guarded driver')
    def test_hidden_close_and_per_call_audit(self):
        self.promo(CLOSE.replace('type=', 'hidden type=') + CLOSE)
        with tempfile.TemporaryDirectory() as tmp:
            with AuditRecorder(audit_root=Path(tmp) / 'audit', bookmaker='FortunaSK', dry_run=True) as rec:
                if 'dismiss_overlay' not in VALID_AUDIT_ACTIONS:
                    self.assertFalse(self.adapter.clear_betslip(mark=_OWNED_MARK, audit=rec, leg='LEG1'))
                    self.assertEqual(self.page.evaluate('events'), [])
                    return
                self.assertTrue(self.adapter.clear_betslip(mark=_OWNED_MARK, audit=rec, leg='LEG1'))
                steps = read_attempt(rec.attempt_dir).steps
                self.assertEqual([(s['action'], s['state'], s['leg']) for s in steps], [
                    ('dismiss_overlay', 'CLEANUP', 'LEG1'), ('check_login', 'CLEANUP', 'LEG1'),
                    ('clear_betslip', 'CLEANUP', 'LEG1')])

    @unittest.skipUnless(hasattr(PlaywrightElement, 'assert_hit_target'), 'requires guarded driver')
    def test_collapsed_delayed_visibility(self):
        self.page.set_content('''<div class="match-detail-card" aria-expanded="false" aria-label="Počet gólov">
            <h2 onclick="setTimeout(()=>this.nextElementSibling.hidden=false,120)">Počet gólov</h2>
            <button hidden class="odds-button" data-id="999">Viac ako 2.5 1.95</button></div>''')
        _, matches = self.adapter._find_selection_candidates(market='Počet gólov', selection='Viac ako 2.5', selection_id='999')
        self.assertEqual([el.get_attribute('data-id') for el in matches], ['999'])

    @unittest.skipUnless(hasattr(PlaywrightElement, 'assert_hit_target'), 'requires guarded driver')
    def test_prepare_returns_post_dismiss_gate_not_stale_healthy_session(self):
        url = 'http://localhost:8765/stavkovanie/futbal/alpha-beta'
        self.page.route(url, lambda route: route.fulfill(content_type='text/html', body=''))
        self.page.goto(url)
        for html, code in (('<button id=login-btn>Prihlásiť</button>', 'LOGGED_OUT'),
                           ('<input autocomplete=one-time-code>', 'CHALLENGE_2FA_CAPTCHA'),
                           ('<p>Cloudflare Ray ID: offline</p>', 'ACCESS_DENIED_WAF')):
            with self.subTest(code=code):
                logout = "document.getElementById('user-box-view').remove();" if code == 'LOGGED_OUT' else ""
                close = CLOSE.replace('this.parentElement.remove()', logout + f"this.parentElement.outerHTML='{html}'")
                self.page.set_content(SLIP.split('<div data-test="betslip">')[0] + '''
                    <button class="odds-button" data-id="999" aria-label="Alpha: 2.16">Alpha
                    <span class="odds-button__value-current">2.16</span></button>
                    <div class="betslip-empty">Tiket je prázdny</div>
                    <div class="bonus-manager-popup-root">''' + OVERLAY.format(PROMO, close) + '</div>')
                audit = Mock(spec=['record_step'])
                audit.record_step.side_effect = lambda **kw: audit.record_step.call_count
                with patch.object(self.adapter.driver, 'goto', return_value=NavigationResponse(url=url, status=200)):
                    result = self.adapter.prepare_leg(url, 'Výsledok', 'Alpha', 5, '2.10',
                                                      selection_id='999', audit=audit, leg='LEG1')
                self.assertEqual(self.page.evaluate('events'), ['button'], result.reason)
                self.assertFalse(result.ready)
                self.assertEqual(result.status.value, 'SESSION_UNHEALTHY')
                self.assertEqual(result.anomaly_code.value, code)
                self.assertFalse(result.session_health.healthy)
                self.assertIn(result.session_health.detail, result.reason)
                self.assertEqual(result.audit_step_seq, result.session_health.audit_step_seq)
                self.assertEqual(audit.record_step.call_args_list[result.audit_step_seq - 1].kwargs['action'], 'check_login')

    def test_post_dismiss_login_button_with_account_is_conflicting(self):
        url = 'http://localhost:8765/stavkovanie/futbal/alpha-beta'
        close = CLOSE.replace('this.parentElement.remove()',
                              "this.parentElement.outerHTML='<button id=login-btn>Prihlásiť</button>'")
        html = (SLIP.split('<div data-test="betslip">')[0] +
                '<button class="odds-button" data-id="999" aria-label="Alpha: 2.16">Alpha'
                '<span class="odds-button__value-current">2.16</span></button>'
                '<div class="betslip-empty">Tiket je prázdny</div>'
                '<div class="bonus-manager-popup-root">' + OVERLAY.format(PROMO, close) + '</div>')
        self.page.route(url, lambda route: route.fulfill(content_type='text/html; charset=utf-8', body=html))
        result = self.adapter.prepare_leg(url, 'Výsledok', 'Alpha', 5, '2.10', selection_id='999')
        self.assertEqual(self.page.evaluate('events'), ['button'])
        self.assertFalse(result.ready)
        self.assertEqual(result.session_health.attention_reason, 'conflicting_session')

    @unittest.skipUnless(hasattr(PlaywrightElement, 'assert_hit_target'), 'requires guarded driver')
    def test_blocked_close_preserves_original_obstruction(self):
        self.promo(CLOSE + '<div style="position:fixed;top:0;left:0;width:40px;height:24px"></div>')
        audit = Mock(spec=['record_step'])
        self.assertFalse(self.adapter.clear_betslip(mark=_OWNED_MARK, audit=audit))
        self.assertEqual(self.page.evaluate('events'), [])
        box = self.page.locator(REMOVE).bounding_box()
        meta = audit.record_step.call_args.kwargs['meta']
        self.assertEqual((meta['cx'], meta['cy']), (box['x'] + 16, box['y'] + 16))

    def test_svg_and_known_blocker(self):
        for attrs in ('', PROMO, 'id="notification-hub-app" role="dialog"', 'id="CybotCookiebotDialog"'):
            with self.subTest(attrs=attrs):
                overlay = OVERLAY.format(attrs, CLOSE + '<button>IDEM NA TO</button>') if attrs else ''
                self.page.set_content(SLIP + '<div class="bonus-manager-popup-root">' + overlay + '</div>')
                if not hasattr(PlaywrightElement, 'assert_hit_target'):
                    # Standalone R24 has no guard; never enable a real browser click on that base.
                    self.assertFalse(self.adapter.clear_betslip(mark=_OWNED_MARK))
                    self.assertEqual(self.page.evaluate('events'), [])
                    continue
                self.assertTrue(self.adapter.clear_betslip(mark=_OWNED_MARK))
                self.assertEqual(self.page.evaluate('events'), ['button', 'use'] if attrs else ['use'])

    def test_rerender_does_not_remove_replacement(self):
        close = CLOSE.replace('this.parentElement.remove()', '''
            const old=document.querySelector('.betslip-leg__close');
            old.replaceWith(old.cloneNode(true));this.parentElement.remove()''')
        self.promo(close)
        audit = Mock(spec=['record_step'])
        self.assertFalse(self.adapter.clear_betslip(mark=_OWNED_MARK, audit=audit))
        if hasattr(PlaywrightElement, 'assert_hit_target'):
            self.assertEqual(audit.record_step.call_args.kwargs['meta']['hit_reason'], 'detached')
        self.assertEqual(self.page.evaluate('events'), ['button'] if hasattr(PlaywrightElement, 'assert_hit_target') else [])

    def _cdp_adapter(self, before_press=None):
        session = self.page.context.new_cdp_session(self.page)

        class Client:
            def send(self, method, params, **kwargs):
                from playwright.sync_api import Error
                if before_press and method == 'Input.dispatchMouseEvent' and params['type'] == 'mousePressed':
                    before_press(params)
                try:
                    return session.send(method, params)
                except Error as exc:
                    raise BrowserDriverError(str(exc)) from exc

        return FortunaSKAdapter(ActiveCdpPageDriver(Client(), session_id='offline'))

    def test_stake_moves_during_initial_hit_or_before_sticky_scroll(self):
        from .fortuna import _dismiss_context

        self.page.set_viewport_size({"width": 1279, "height": 776})
        for case in ("precheck", "after_hit", "returned", "replaced", "still_moving", "dialog"):
            with self.subTest(case=case):
                self.page.set_content("""
                    <style>body{margin:0} input,button{box-sizing:border-box;display:block;
                    width:220px;height:40px} button{height:100px}</style>
                    <div class="betslip-container-root"><div class="betslip">
                    <div style="height:705px"></div><div data-test="betslip-payin-input">
                    <input data-test="betslip-payin-input"></div><div style="height:900px"></div>
                    <div class="betslip__placement-btn" style="position:sticky;bottom:0;z-index:9">
                    <button data-test="betslip-placement-button">Cover</button></div></div></div>
                    <script>window.scrollTo(0,0);window.presses=[];window.scrolls=0;
                    document.onmousedown=e=>presses.push(e.target.tagName);</script>""")
                adapter = self._cdp_adapter()
                _, field, error = adapter._locate_stake_input()
                self.assertIsNone(error)
                self.page.evaluate("""mode => {
                    const el = document.querySelector('input'), rect = el.getBoundingClientRect.bind(el);
                    const hit = document.elementFromPoint.bind(document);
                    const scroll = el.scrollIntoView.bind(el);
                    el.scrollIntoView = opts => { window.scrolls++; scroll(opts); };
                    if (mode === 'dialog') document.querySelector('button').parentElement.role = 'dialog';
                    if (mode === 'after_hit') {
                        document.elementFromPoint = (x,y) => {
                            const result = hit(x,y);
                            document.elementFromPoint = hit;
                            el.style.transform = 'translateY(8px)';
                            return result;
                        };
                    } else {
                        el.getBoundingClientRect = () => {
                            if (mode === 'replaced') el.replaceWith(el.cloneNode());
                            el.style.transform = 'translateY(' + (rect().top === 705 ? 8 : 0) + 'px)';
                            if (mode !== 'still_moving') el.getBoundingClientRect = rect;
                            return rect();
                        };
                    }
                }""", case)
                waits = []

                def move_between_measurements(ms):
                    waits.append(ms)
                    if case == "returned" or case == "still_moving":
                        offset = 0 if case == "returned" else len(waits) + 8
                        self.page.locator("input").evaluate(
                            "(el, offset) => el.style.transform = 'translateY(' + offset + 'px)'", offset)

                token = _dismiss_context.set((adapter, None, "LEG1", "PREPARE", []))
                try:
                    with patch.object(adapter.driver, "wait_ms", side_effect=move_between_measurements):
                        xy, error = adapter._prepare_click_target(field)
                    if case == "still_moving":
                        self.assertEqual(waits, [40] * 6)
                        self.assertIn("Unstable pay-in", error)
                    if case in ("precheck", "after_hit", "returned"):
                        self.assertIsNone(error)
                        self.assertEqual(self.page.evaluate("p=>document.elementFromPoint(...p).tagName", xy), "INPUT")
                        self.assertEqual(self.page.evaluate("scrolls"), 1)
                        field.fill("0")
                        self.assertEqual(field.input_value(), "0")
                    else:
                        self.assertTrue(error)
                        self.assertIsNone(xy)
                        self.assertEqual(self.page.locator("input").input_value(), "")
                    self.assertNotIn("BUTTON", self.page.evaluate("presses"))
                finally:
                    _dismiss_context.reset(token)
                    field.dispose_hit_proof()

    def test_sticky_footer_over_stake_may_scroll_once_but_never_receive_an_input(self):
        from .fortuna import _dismiss_context

        self.page.set_viewport_size({"width": 1280, "height": 800})
        for driver in ("cdp", "playwright"):
            for case in ("scrollable", "label", "other_span", "still_covered", "dialog", "fixed", "outside_slip",
                         "submit", "replaced"):
                with self.subTest(driver=driver, case=case):
                    target = "betslip-submit" if case == "submit" else "betslip-payin-input"
                    section = 'role="dialog"' if case == "dialog" else ""
                    pos = "fixed" if case == "fixed" else "sticky"
                    layout = 'style="position:fixed;inset:0;overflow:clip"' if case == "still_covered" else ""
                    cover = "<button>Cover</button>"
                    if case in ("label", "other_span"):
                        marker = 'data-test="betslip-placement-button"' if case == "label" else ""
                        cover = f'<button {marker}><div><span style="display:block;line-height:80px">STAVIŤ</span></div></button>'
                    self.page.set_content(f"""
                        <style>body{{margin:0}} input,button{{box-sizing:border-box;display:block;width:220px;
                          height:40px}} button{{height:100px}} </style>
                        <div class="betslip-container-root" {layout}><div class="betslip">
                        <div style="height:702px"></div><input data-test="{target}">
                        <div style="height:900px"></div>
                        {'</div></div>' if case == 'outside_slip' else ''}
                        <div {section} style="position:{pos};bottom:0">{cover}</div>
                        {'' if case == 'outside_slip' else '</div></div>'}
                        <script>window.scrollTo(0,0);window.presses=0;
                        document.onmousedown=()=>window.presses++;</script>""")
                    adapter = self._cdp_adapter() if driver == "cdp" else self.adapter
                    field, = adapter._driver.query_all(f'input[data-test="{target}"]')
                    if case == "replaced":
                        self.page.evaluate("""() => {
                            const input = document.querySelector('input');
                            input.scrollIntoView = function(opts) {
                              Element.prototype.scrollIntoView.call(this, opts);
                              this.replaceWith(this.cloneNode());
                            };
                        }""")
                    expected = "SPAN" if case in ("label", "other_span") else "BUTTON"
                    self.assertEqual(self.page.evaluate("document.elementFromPoint(110,722).tagName"), expected)
                    token = _dismiss_context.set((adapter, None, "LEG1", "PREPARE", []))
                    try:
                        xy, err = adapter._prepare_click_target(field)
                        if case in ("scrollable", "label"):
                            self.assertIsNone(err)
                            self.assertEqual(self.page.evaluate("p=>document.elementFromPoint(...p).tagName", xy), "INPUT")
                        else:
                            self.assertIsNone(xy)
                            self.assertTrue(err)
                            if case not in ("still_covered", "replaced"):
                                self.assertEqual(self.page.evaluate("scrollY"), 0)
                        self.assertEqual(self.page.evaluate("window.presses"), 0)
                        self.assertEqual(self.page.locator("input").input_value(), "")
                    finally:
                        _dismiss_context.reset(token)
                        field.dispose_hit_proof()

    def test_clear_releases_hit_proofs_even_when_box_disappears_after_assert(self):
        from playwright.sync_api import Error, Locator

        resolve = Locator.element_handle
        for cls, adapter in ((PlaywrightElement, self.adapter), (ActiveCdpElement, self._cdp_adapter())):
            check = cls.assert_hit_target
            for promo, veto_at, clicks in (
                (False, 1, []), (True, 1, []), (True, 2, ['button']), (True, None, ['button', 'use']),
            ):
                with self.subTest(driver=cls.__name__, promo=promo, veto_at=veto_at):
                    if promo:
                        self.promo(CLOSE)
                    else:
                        self.page.set_content(SLIP)
                    proofs = {}
                    pins = []

                    def track_handle(locator, **kwargs):
                        handle = resolve(locator, **kwargs)
                        pins.append(handle)
                        return handle

                    def checked(el):
                        check(el)
                        if el not in proofs:
                            proofs[el] = tuple(el._proof) if cls is PlaywrightElement else el._proof
                            if len(proofs) == veto_at:
                                # The post-scroll box is gone: no click finally will release this proof.
                                el.bounding_box = lambda: None

                    with patch.object(Locator, 'element_handle', track_handle), patch.object(cls, 'assert_hit_target', checked):
                        self.assertEqual(adapter.clear_betslip(mark=_OWNED_MARK), veto_at is None)
                    self.assertEqual(self.page.evaluate('events'), clicks)
                    self.assertEqual(len(proofs), veto_at or 2)
                    for target, proof in proofs.items():
                        self.assertTrue(proof)
                        self.assertFalse(target._proof)
                        if cls is PlaywrightElement:
                            pins.extend(proof)
                        else:
                            with self.assertRaisesRegex(BrowserDriverError, 'Could not find object'):
                                adapter.driver._send('Runtime.callFunctionOn', {
                                    'objectId': proof, 'functionDeclaration': 'function(){return true}',
                                })
                    for handle in pins:
                        with self.assertRaisesRegex(Error, 'disposed|has been closed'):
                            handle.evaluate('() => true')

    def _fence_slip(self, mode):
        self.page.mouse.move(700, 500)
        self.page.set_content(SLIP + '<button hidden type="button" id="cta">IDEM NA TO</button>')
        self.page.evaluate('''([sel, mode]) => {
            const remove = document.querySelector(sel), cta = document.querySelector('#cta');
            for (const el of [remove, cta])
                Object.assign(el.style, {position:'fixed', left:'104px', top:'104px',
                    width:'32px', height:'32px', padding:'0', zIndex:el === cta ? '10' : '1'});
            window.delivered = [];
            // Target listeners only: not evidence about earlier window capture or navigation.
            for (const [el, action] of [[remove,'remove'], [cta,'cta']])
                for (const type of ['pointerdown','mousedown','pointerup','mouseup','click'])
                    el.addEventListener(type, e => delivered.push(
                        [action, type, e.target.localName, e.isTrusted, e.clientX, e.clientY]), true);
            window.entered = false;
            remove.addEventListener('mouseenter', () => {
                if (mode === 'move') remove.style.left = '404px';
                if (mode === 'meaning' || mode === 'ancestor') {
                    const el = mode === 'meaning' ? remove : remove.parentElement;
                    el.setAttribute('role','button');
                    el.setAttribute('aria-label','IDEM NA TO');
                    el.dataset.unsafeAction = 'cta';
                }
                window.entered = true;
            }, {once:true});
        }''', [REMOVE, mode])

    def test_fence_clean_svg_use(self):
        for driver, adapter in [('cdp', self._cdp_adapter()), ('pw', self.adapter)]:
            with self.subTest(driver=driver):
                self._fence_slip('clean')
                self.assertTrue(adapter.clear_betslip(mark=_OWNED_MARK))
                self.assertEqual(self.page.evaluate('delivered'), [
                    ['remove', event, 'use', True, 120, 120]
                    for event in ('pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click')
                ])

    def test_fence_hover_change_aborts_before_press(self):
        for driver in ('cdp', 'pw'):
            for mode in ('move', 'meaning', 'ancestor'):
                with self.subTest(driver=driver, mode=mode):
                    self._fence_slip(mode)
                    presses = []
                    adapter = self._cdp_adapter(presses.append) if driver == 'cdp' else self.adapter
                    ok = adapter.clear_betslip(mark=_OWNED_MARK)
                    self.assertTrue(self.page.evaluate('entered'))
                    self.assertEqual(self.page.evaluate('delivered'), [])
                    self.assertEqual(presses, [])
                    self.assertFalse(ok)

    def test_fence_promo_move_during_before_screenshot_aborts(self):
        for driver, adapter in [('cdp', self._cdp_adapter()), ('pw', self.adapter)]:
            with self.subTest(driver=driver):
                self.page.mouse.move(700, 500)
                self.promo(CLOSE.replace('type=', 'style="position:fixed;left:104px;top:104px;'
                                         'width:32px;height:32px" type='))
                self.page.evaluate('''() => {
                    window.delivered = [];
                    for (const type of ['pointerdown','click'])
                        document.querySelector('button').addEventListener(type, e =>
                            delivered.push([type, e.clientX, e.clientY, e.isTrusted]));
                }''')
                screenshot = adapter._safe_screenshot
                moved = False

                def screenshot_then_move():
                    nonlocal moved
                    png = screenshot()
                    if not moved:
                        self.assertTrue(png)
                        self.page.evaluate("document.querySelector('button').style.left = '404px'")
                        moved = True
                    return png

                audit = Mock(spec=['record_step'])
                with patch.object(adapter, '_safe_screenshot', screenshot_then_move):
                    ok = adapter.clear_betslip(mark=_OWNED_MARK, audit=audit)
                self.assertTrue(moved)
                dismiss_xy = [c.kwargs['click_xy'] for c in audit.record_step.call_args_list
                              if c.kwargs['action'] == 'dismiss_overlay']
                self.assertEqual(self.page.evaluate('delivered'), [], f'dismiss audit: {dismiss_xy}')
                self.assertEqual(dismiss_xy, [])
                self.assertFalse(ok)

    def test_fence_cdp_cta_after_last_hit_no_delivery_or_retry(self):
        self._fence_slip('clean')
        hits = []

        def reveal_before_forward(params):
            hits.append(self.page.evaluate('''({x,y}) => {
                document.querySelector('#cta').hidden = false;
                return document.elementFromPoint(x,y).id;
            }''', params))

        audit = Mock(spec=['record_step'])
        ok = self._cdp_adapter(reveal_before_forward).clear_betslip(mark=_OWNED_MARK, audit=audit)
        self.assertEqual(hits, ['cta'])
        self.assertEqual(self.page.evaluate('delivered'), [])
        self.assertFalse(ok)
        step = audit.record_step.call_args.kwargs
        self.assertEqual(step['outcome'], 'clear_incomplete')
        self.assertTrue(step['error'].startswith('input_driver_error:'), step['error'])

    def test_late_promo_pilot_evidence_without_artifacts(self):
        for driver, adapter in [('cdp', self._cdp_adapter()), ('pw', self.adapter)]:
            cases = [('absent', ''), ('disabled', CLOSE.replace('type=', 'disabled type='))]
            if driver == 'pw':
                cases.append(('replaced', ''))
            for case, close in cases:
                with self.subTest(driver=driver, case=case), tempfile.TemporaryDirectory() as tmp:
                    self.page.mouse.move(600, 400)
                    self.page.set_content(SLIP)
                    promo = OVERLAY.format(
                        'class="bonus-popup-toast private-canary"',
                        f'<div style="float:right">{close}<button>IDEM NA TO</button></div>')
                    self.page.evaluate('''([sel, promo, replace]) => {
                        for (const type of ['pointerdown', 'mousedown'])
                            document.addEventListener(type, () => events.push(type), true);
                        const original = document.querySelector(sel);
                        original.addEventListener('mouseenter', () => {
                            if (replace) original.replaceWith(original.cloneNode(true));
                            document.body.insertAdjacentHTML('beforeend', promo);
                        }, {once:true});
                    }''', [REMOVE, f'<div class="bonus-manager-popup-root">{promo}</div>', case == 'replaced'])

                    store = PilotAuditStore(tmp)
                    with store.start_attempt() as audit, patch.object(adapter, '_safe_screenshot', return_value=None), \
                            patch.object(adapter, '_capture_dom_html', return_value=None):
                        self.assertFalse(adapter.clear_betslip(mark=_OWNED_MARK, audit=audit, leg='LEG1'))
                        audit.write_summary({})
                    self.assertTrue(self.page.locator('.bonus-popup-toast').is_visible())
                    self.assertTrue(self.page.locator(REMOVE).is_visible())
                    self.assertEqual(self.page.evaluate('events'), [])
                    attempt = store.read_attempt(audit.attempt_id)
                    self.assertEqual(attempt['screenshots'], [])
                    step = attempt['timeline'][-1]
                    self.assertIsNone(step['dom_snapshot'])
                    self.assertEqual((step['action'], step['outcome']), ('clear_betslip', 'clear_incomplete'))
                    self.assertNotIn('private-canary', str(attempt))
                    meta = step['meta']
                    if driver == 'pw':
                        self.assertTrue(step['error'].startswith('input_driver_error:'), step['error'])
                        self.assertIn('input_error', meta)
                        if case == 'replaced':
                            # A covered clone says nothing about the original hover target.
                            self.assertNotEqual(meta.get('hit_target'), 'blocked')
                            self.assertFalse({'hit_reason', 'occluder', 'portal', 'close'} & meta.keys())
                            continue
                        self.assertEqual(meta.get('hit_target'), 'unverified')
                    else:
                        self.assertTrue(step['error'].startswith('hit_target_blocked:'), step['error'])
                        self.assertEqual(meta.get('hit_target'), 'blocked')
                    self.assertEqual(meta.get('hit_target_selector'), REMOVE)
                    self.assertEqual(meta.get('hit_reason'), 'occluded')
                    self.assertEqual(meta.get('occluder'), {'tag': 'div', 'classes': ['bonus-popup-toast']})
                    self.assertEqual(meta.get('portal'), {
                        'present': True, 'host_tag': 'div', 'host_classes': ['bonus-popup-toast']})
                    self.assertIs(meta['portal']['present'], True)
                    self.assertEqual(meta.get('close'), {'present': False})
                    self.assertIs(meta['close']['present'], False)
                    self.assertEqual(meta['dismiss_phase'], 'remove')
                    self.assertEqual(meta['close_count'], 'unknown')
                    self.assertEqual(meta['dismiss_veto'], 'not_attempted')
                    self.assertNotIn('same_blocker', meta)

    def test_cdp_detached_node_cannot_target_new_leg(self):
        self.page.set_content(SLIP)
        adapter = self._cdp_adapter()
        old = adapter.driver.query_all(REMOVE)[0]
        self.page.locator(REMOVE).evaluate('old => old.replaceWith(old.cloneNode(true))')
        xy, err = adapter._prepare_click_target(old)
        self.assertIsNone(xy)
        self.assertTrue(err)
        self.assertEqual(self.page.evaluate('events'), [])
        if hasattr(ActiveCdpElement, 'assert_hit_target'):
            self.promo(CLOSE)
            self.assertTrue(adapter.driver.query_all(REMOVE))
            self.assertIsNone(adapter._prepare_click_target(old)[0])
            self.assertEqual(self.page.evaluate('events'), [])
            self.assertTrue(adapter.clear_betslip(mark=_OWNED_MARK))
            self.assertEqual(self.page.evaluate('events'), ['button', 'use'])
            self.promo(CLOSE.replace('onclick=', 'onmouseenter="this.innerText=\'IDEM NA TO\'" onclick='))
            self.page.mouse.move(700, 500)
            self.assertFalse(adapter.clear_betslip(mark=_OWNED_MARK))
            self.assertEqual(self.page.evaluate('events'), [])

    def test_late_overlay_and_unrelated_close(self):
        for late in (True, False):
            self.page.set_content(SLIP + '<div id="login-modal">' + CLOSE + '</div>')
            self.page.evaluate('''([sel,late,cover])=>{
                const block=()=>document.body.insertAdjacentHTML('beforeend',cover);
                if(late)document.querySelector(sel).addEventListener('mouseenter',block,{once:true});else block();
            }''', [REMOVE, late, OVERLAY.format('', 'blocked')])
            self.assertFalse(self.adapter.clear_betslip(mark=_OWNED_MARK))
            self.assertEqual(self.page.evaluate('events'), [])
