"""Synthetic offline DOM. Exercise guarded pick and zero input, never prepare or submit."""
import unittest
from decimal import Decimal

from .base import _hit_proof_scope
from .fortuna import FortunaSKAdapter
from .nike import NikeSKAdapter
from . import tests_fortuna_guard as guards

NIKE = dict(market='Zápas – dvojtip', selection='X2', market_id='555/double',
            selection_id='53', event_name='Alfa – Beta')
FORTUNA = dict(market='13: počet gólov v zápase 2.5', selection='Menej ako 2.5',
               market_id='ufo:m:1', selection_id='ufo:opt:1', event_name='13 - Beta')
ROW = '''<section data-game-state="PREMATCH" title="Zápas | Bet ID: 555">
<a data-atid="n1-bet-box" data-selection-id="53" onclick="slip.hidden=false">
<span class="bet-left">X2</span> <span data-atid="n1-bet-odd">1.95</span></a></section>'''
HALVES = ''.join(ROW.replace('Zápas', f'{n}. polčas').replace('555', f'55{n}') for n in (1, 2))
CARD = '''<div class="match-detail-card" aria-label="13 počet gólov v zápase" aria-expanded="false">
<h2 onclick="this.nextElementSibling.hidden=false">13 počet gólov v zápase</h2>
<button hidden class="odds-button" data-id="ufo:opt:1" onclick="slip.hidden=false">
<span class="odds-button__name">Menej ako 2.5</span><span class="odds-button__value-current">1.95</span>
</button></div>'''
INPUT = '''<input data-atid="te-simple-stake-input" data-test="betslip-payin-input"
 oninput="this.nextElementSibling.textContent=(this.value * 1.95).toFixed(2)+' €'">
<output data-atid="te-submit-win" data-test="betslip-potential-win"></output></div>'''


class R33Tests(unittest.TestCase):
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

    @_hit_proof_scope
    def dry_run(self, adapter, req):
        _, boxes = adapter._find_selection_candidates(**req)
        self.assertEqual(len(boxes), 1)
        box = boxes[0]
        odds = Decimal('1.95')
        self.assertEqual(adapter._read_candidate_odds(box), odds)
        self.assertIsNone(adapter._prepare_click_target(box)[1])
        self.assertTrue(adapter._pick_matches_request(box, **req))
        box.click()
        leg, = adapter._betslip_leg_elements()
        info = adapter._read_betslip_leg_info(leg)
        self.assertTrue(adapter._leg_labels_match(info, **{k: req[k] for k in ('market','selection','event_name')}))
        identity = adapter._leg_identity(leg, info, **{k: v for k, v in req.items() if k != 'event_name'})
        self.assertIsNotNone(identity)
        self.assertEqual(identity.request[2], req['market_id'])
        selector, field, error = adapter._locate_stake_input()
        self.assertIsNone(error)
        self.assertTrue(adapter._stake_field_matches(field, selector))
        self.assertIsNone(adapter._prepare_click_target(field)[1])
        self.assertTrue(adapter._still_valid(identity, odds))
        field.fill('0')
        self.assertEqual(field.input_value(), '0')
        self.assertEqual(adapter._read_betslip_payout_cents(), 0)

    def test_other_full_match_double_chances(self):
        for sid, label in (("52", "1X"), ("51", "12")):
            self.page.set_content(HALVES + ROW.replace('53', sid).replace('X2', label))
            adapter = NikeSKAdapter(self.page)
            req = dict(NIKE, selection_id=sid, selection=label)
            box, = adapter._find_selection_candidates(**req)[1]
            self.assertTrue(adapter._pick_matches_request(box, **req))
            self.assertFalse(adapter._find_selection_candidates(**dict(req, selection="X2"))[1])

    def test_match_not_halves(self):
        for driver in (self.page, guards.FortunaChromiumTests._cdp_adapter(self).driver):
            self.page.set_content(HALVES + '''<div class="market-accordion">
                <button type="button" class="market-accordion-btn" aria-expanded="false"
                onclick="this.nextElementSibling.hidden=false">Zápas</button><div hidden>''' + ROW + '''</div></div>
                <div hidden id="slip" data-atid="te-slip"><div data-atid="ts-pick-view" id="te-pick-simple-555-53">
                <div>Alfa vs Beta</div><div>ZápasX2</div><span data-atid="ts-pick-odd">1.95</span></div>''' + INPUT)
            self.dry_run(NikeSKAdapter(driver), NIKE)

    def test_wrong_bet_period_tip_and_recheck(self):
        adapter = NikeSKAdapter(self.page)
        for row in (HALVES, ROW.replace('Zápas', '1. polčas'), ROW.replace('53', '52'),
                    ROW.replace('X2', '1X'), ROW.replace('PREMATCH', 'LIVE')):
            self.page.set_content(row)
            self.assertFalse(adapter._find_selection_candidates(**NIKE)[1])
        self.page.set_content(ROW)
        self.assertFalse(adapter._find_selection_candidates(**dict(NIKE, selection_id='52'))[1])
        box, = adapter._find_selection_candidates(**NIKE)[1]
        self.page.locator('section').evaluate("el => el.title='2. polčas | Bet ID: 555'")
        self.assertFalse(adapter._pick_matches_request(box, **NIKE))
        self.assertFalse(adapter._leg_labels_match(dict(match_text='Alfa vs Beta', selection_text='1. polčasX2'),
                         market=NIKE['market'], selection='X2', event_name=NIKE['event_name']))

    def test_no_unsafe_expansion_or_ambiguous_pick(self):
        adapter = NikeSKAdapter(self.page)
        for attr in ('data-atid="te-submit"', 'type="submit"', 'data-harness-trap'):
            self.page.set_content(f'''<div class="market-accordion"><button {attr} class="market-accordion-btn"
                aria-expanded="false" onclick="window.clicked=true">Zápas</button></div>''')
            self.assertFalse(adapter._find_selection_candidates(**NIKE)[1])
            self.assertFalse(self.page.evaluate('!!window.clicked'))
        self.page.set_content(ROW * 2)
        self.assertEqual(len(adapter._find_selection_candidates(**NIKE)[1]), 2)
        self.page.set_content(CARD.replace('<h2 ', '<h2 data-test="betslip-submit" '))
        self.assertFalse(FortunaSKAdapter(self.page)._find_selection_candidates(**FORTUNA)[1])
        self.assertFalse(self.page.locator('.odds-button').is_visible())

    def test_ticket_parent_id_and_six_field_event(self):
        adapter = NikeSKAdapter(self.page)
        title = 'Číslo: 1 | ID: 2 | Hádzaná | Alfa vs Beta\nZápas | Dnes | Bet ID: 555'
        for event, expected in (('Alfa vs Beta', 1), ('Beta vs Alfa', 0)):
            self.page.set_content(ROW.replace('Zápas | Bet ID: 555', title.replace('Alfa vs Beta', event))
                                  .replace('data-selection-id="53"', ''))
            self.assertEqual(len(adapter._find_selection_candidates(**NIKE)[1]), expected)
        for native in ('551-53', '555-52'):
            self.page.set_content(f'<div data-atid="ts-pick-view" id="te-pick-simple-{native}">Alfa vs Beta<br>X2</div>')
            leg, = adapter._betslip_leg_elements()
            self.assertIsNone(adapter._leg_identity(leg, adapter._read_betslip_leg_info(leg),
                              **{k: v for k, v in NIKE.items() if k != 'event_name'}))

    def test_late_card_and_changed_team(self):
        adapter = FortunaSKAdapter(self.page)
        adapter._requested_match_url = 'https://ifortuna.invalid/game'
        self.page.set_content(f'<script>setTimeout(() => document.body.innerHTML=`{CARD}`, 75)</script><body></body>')
        box, = adapter._find_selection_candidates(**FORTUNA)[1]
        self.page.locator('h2').evaluate("el => el.textContent='Beta počet gólov v zápase'")
        self.assertFalse(adapter._pick_matches_request(box, **FORTUNA))
        self.assertFalse(adapter._find_selection_candidates(**dict(FORTUNA, event_name='Alfa - Beta'))[1])
        self.assertFalse(adapter._find_selection_candidates(**dict(FORTUNA, selection='Menej ako 3.5'))[1])

    def test_collapsed_team_not_total(self):
        for driver in (self.page, guards.FortunaChromiumTests._cdp_adapter(self).driver):
            self.page.set_content(CARD.replace('13 ', '').replace('opt:1', 'opt:2') + CARD + '''
                <div hidden id="slip" data-test="betslip"><div data-test="betslip-leg" data-selection-id="ufo:opt:1">
                <div>13 - Beta</div><div>13: počet gólov v zápase : Menej ako 2.5</div>
                <span data-test="betslip-leg-odds">1.95</span></div>''' + INPUT)
            self.dry_run(FortunaSKAdapter(driver), FORTUNA)
            self.assertFalse(self.page.locator('.odds-button').first.is_visible())

    def test_wrong_team_period_line_direction_and_slip(self):
        adapter = FortunaSKAdapter(self.page)
        for old, new in (('13 ', ''), ('13 ', 'Beta '), ('13 ', '13 B '), ('v zápase', 'v 1. tretine'),
                         ('2.5', '3.5'), ('Menej', 'Viac')):
            self.page.set_content(CARD.replace(' hidden', '').replace(old, new))
            self.assertFalse(adapter._find_selection_candidates(**FORTUNA)[1], new)
        for label in ('Beta počet gólov v zápase', 'počet gólov v zápase', '13 počet gólov v zápase 3.5'):
            self.assertFalse(adapter._leg_labels_match(dict(match_text='13 - Beta', market_text=label,
                selection_text='Menej ako 2.5'), market=FORTUNA['market'], selection=FORTUNA['selection'],
                event_name=FORTUNA['event_name']))
