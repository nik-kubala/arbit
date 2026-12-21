"""R34a: isolated Chromium, synthetic ticket only, no navigation or money."""
from decimal import Decimal
from time import perf_counter
import unittest

from . import tests_r33_ms as fixture
from .monacobet import _PORTAL, _MONACOBET_USER_ICON


_TOTAL = dict(event_name='Alpha - Beta', market='Total (incl. overtime)', market_id='150:total=145.5',
              selection='Viac Celkový počet bodov s predĺžením nad', selection_id='50445')
_HALF = dict(event_name='Alpha - Beta', market='1st half - total', market_id='263:total=78.5',
             selection='Viac Viac bodov v 1. polčase ako ponúknutý limit', selection_id='50979')


class TestBasketTotals(unittest.TestCase):
    setUpClass = classmethod(fixture.TestOfflineSelection.setUpClass.__func__)
    setUp = fixture.TestOfflineSelection.setUp

    def offer(self, extra=''):
        groups = ''.join(fixture._group(label, fixture._row('145,5') + fixture._row('78.5')) for label in (
            'Total (incl. overtime)', 'Počet bodov v 1. polčase', 'Total', 'Home total (incl. overtime)'))
        ad, frame = fixture.TestOfflineSelection.monaco(self, groups + extra)
        top = self.page.context.new_page()
        top.set_content('''<iframe id="dynamicIframe"></iframe>
            <a class="shf-button" data-test-role="menu__toggle menu__toggle--player">
              <span class="monacobet-icon--user">[redacted]</span></a>''')
        self.top = top
        portal = fixture._LocalPage(top, _PORTAL)
        portal._client = ad._composite.top_driver._client
        ad._composite._top = portal
        return ad, frame, portal

    def test_select_click_slip_and_post_blur_change(self):
        ad, frame, portal = self.offer()
        self.page.evaluate('''() => {
          for (const b of document.querySelectorAll('button')) b.onclick = () => {
            const group = b.closest('ds-bet-group').querySelector('.match-special-bet-pick-group--label').innerText;
            const line = b.closest('.odds-row').querySelector('.special-odd-btn').innerText;
            document.querySelector('.ticket-header--matches-nmb').innerText='1';
            document.querySelector('.empty-ticket--wrapper').hidden=true;
            document.querySelector('.ticket-wrapper').innerHTML=`<ds-ticket-match><div class="ticket-match--wrapper">
              <span class="ticket-match-teams--team">Alpha</span><span class="ticket-match-teams--team away">Beta</span>
              <div class="ticket-match-tip">${group} • ${b.firstChild.textContent.trim()} ${line} ${b.lastElementChild.innerText}</div>
              </div></ds-ticket-match><input class="ticket-payin-input-field" type="number" id="change">
              <div class="ticket-details-max-win">0.00 €</div>`;
          };
        }''')
        start = perf_counter()
        self.assertTrue(ad.check_session_health(record_audit=False).healthy)
        _, (button,) = ad._find_selection_candidates(**_TOTAL)
        self.assertTrue(ad._pick_matches_request(button, **_TOTAL))
        button.assert_hit_target()
        self.assertTrue(ad._pick_matches_request(button, **_TOTAL))
        self.assertEqual(ad._read_candidate_odds(button), Decimal('1.90'))
        button.click()
        self.assertTrue(ad.check_session_health(record_audit=False).healthy)
        leg, = ad._betslip_leg_elements()
        info = ad._read_betslip_leg_info(leg)
        self.assertFalse(info['suspended'])
        self.assertEqual((info['selection_id'], info['line'], info['live_odds']), ('50445', Decimal('145.5'), Decimal('1.90')))
        print(f'R34a local login + pick + slip: {1000*(perf_counter()-start):.0f} ms, {frame.calls+portal.calls} CDP')
        identity = ad._leg_identity(leg, info, **{k:v for k,v in _TOTAL.items() if k != 'event_name'})
        self.assertTrue(ad._still_valid(identity, Decimal('1.90')))
        self.page.locator('#change').evaluate('''e => {
          e.onblur=()=>document.querySelector('.ticket-match-tip').innerText='Total • Viac 145.5 1.90';
          e.focus();
        }''')
        self.assertEqual(ad._read_betslip_payout_cents(), 0)
        self.assertFalse(ad._still_valid(identity, Decimal('1.90')))
        self.assertFalse(ad.clear_betslip())

    def test_periods_and_lines_are_disjoint(self):
        ad, _, _ = self.offer()
        half = 'Počet bodov v 1. polčase'
        for request, label in ((_HALF, half), (_HALF | dict(selection_id='50980',
                                selection='Menej Menej bodov v 1. polčase ako ponúknutý limit'), half),
                               (_HALF | dict(market='1h_pts_totals_78.5'), half),
                               (_TOTAL, 'Total (incl. overtime)'),
                               (_TOTAL | dict(market='pts_totals_145.5'), 'Total (incl. overtime)')):
            with self.subTest(label=label):
                _, (button,) = ad._find_selection_candidates(**request)
                self.assertTrue(ad._pick_matches_request(button, **request))
                self.assertEqual(self.page.locator('ds-bet-group:has(section:not([hidden]))').locator(
                    '.match-special-bet-pick-group--label').inner_text(), label)
                self.page.locator('section').evaluate_all('els => els.forEach(e => e.hidden=true)')
        for change in (dict(market_id=None), dict(market='Total'), dict(market_id='150:hcp=145.5'),
                       dict(market_id='263:total=78.5', selection_id='50979', selection=_HALF['selection']),
                       dict(market_id='999:total=145.5'), dict(market='pts_totals_146.5'),
                       dict(market_id='150:total=145.5,period=1'), dict(market='pts_totals_145.5', market_id='150:total=146.5'),
                       dict(market='1h_pts_totals_145.5'), dict(market='home_pts_totals_145.5'),
                       dict(selection_id='50444'), dict(selection_id='50979'), dict(selection='Viac bez predĺženia'),
                       dict(selection='Viac 146.5'), dict(selection='Viac 1. polčas'), dict(selection='Viac Hostia')):
            with self.subTest(change=change):
                self.assertFalse(ad._find_selection_candidates(**(_TOTAL | change))[1])
        self.assertEqual(self.page.locator('section:not([hidden])').count(), 0)

    def test_late_volleyball_winner_requires_unique_group(self):
        rows = '''<div class="odds-row">
          <ds-odd><button class="odd-btn">1 <span class="odd-btn--odd">1.90</span></button></ds-odd>
          <ds-odd><button class="odd-btn">2 <span class="odd-btn--odd">1.90</span></button></ds-odd></div>'''
        ad, _, portal = self.offer(fixture._group('', rows))
        request = dict(event_name='Alpha - Beta', market='Winner', market_id='1213:NULL',
                       selection='Beta', selection_id='3')
        label = self.page.locator('.match-special-bet-pick-group--label').last
        portal.wait_ms = lambda ms: label.evaluate("e => e.innerText='Víťaz zápasu'")
        _, (button,) = ad._find_selection_candidates(**request)
        self.assertTrue(ad._pick_matches_request(button, **request))
        self.page.locator('ds-bet-group').last.evaluate('g => g.after(g.cloneNode(true))')
        self.assertFalse(ad._pick_matches_request(button, **request))
        self.assertFalse(ad._find_selection_candidates(**request)[1])

    def test_late_ot_heading_then_open_group_then_line(self):
        ad, _, portal = self.offer()
        group = self.page.locator('ds-bet-group').first
        group.evaluate('''g => {
          g.querySelector('.match-special-bet-pick-group--label').innerText = '';
          g.querySelector('.match-special-bet-pick-group').classList.add('selected');
          g.onclick = () => g.dataset.clicked = 'yes';
        }''')
        # Hydrate exactly at poll boundaries, not on a wall-clock timer.
        steps = iter([
            "g => g.querySelector('.match-special-bet-pick-group--label').innerText='Počet bodov v zápase (vrátane predĺženia)'",
            "g => {g.querySelector('.odds-row').hidden=true;g.querySelector('section').hidden=false}",
            "g => g.querySelector('.odds-row').hidden=false",
        ])
        portal.wait_ms = lambda ms: group.evaluate(next(steps))
        _, (button,) = ad._find_selection_candidates(**_TOTAL)
        self.assertIsNone(group.get_attribute('data-clicked'))
        self.assertTrue(ad._pick_matches_request(button, **_TOTAL))
        group.locator('.match-special-bet-pick-group--label').evaluate("e => e.innerText='Total'")
        self.assertFalse(ad._pick_matches_request(button, **_TOTAL))

    def test_only_explicit_ot_headings(self):
        ad, _, portal = self.offer()
        heading = self.page.locator('.match-special-bet-pick-group--label').first
        portal.wait_ms = lambda ms: None
        for label in ('Celkový počet bodov s predĺžením', 'Počet bodov v zápase (vr. predĺženia)',
                      'Počet bodov v zápase vrátane predĺženia', 'Total incl. overtime'):
            with self.subTest(label=label):
                heading.evaluate('(e,s) => e.innerText=s', label)
                _, (button,) = ad._find_selection_candidates(**_TOTAL)
                self.assertTrue(ad._pick_matches_request(button, **_TOTAL))
        for label in ('Počet bodov v zápase', 'Total', 'Počet bodov bez predĺženia', '1st half - total'):
            heading.evaluate('(e,s) => e.innerText=s', label)
            self.assertFalse(ad._find_selection_candidates(**_TOTAL)[1])

    def test_ambiguity_login_and_gate_changes(self):
        ad, _, _ = self.offer(fixture._group('Počet bodov v zápase (vr. predĺženia)', fixture._row('145.5')))
        self.assertFalse(ad._find_selection_candidates(**_TOTAL)[1])
        self.assertTrue(ad.check_session_health(record_audit=False).healthy)
        snapshot = ad._capture_dom_html((_MONACOBET_USER_ICON,))
        self.assertNotRegex(snapshot, r'€|EUR')
        self.assertLessEqual(len(snapshot.encode()), 93)
        for page, html in ((self.top, '<div id="challenge-running"></div>'),
                           (self.page, '<div id="captcha"></div>'),
                           (self.page, '<input type="password">'),
                           (self.page, '<input autocomplete="one-time-code">'),
                           (self.top, '<iframe id="dynamicIframe"></iframe>')):
            with self.subTest(html=html):
                self.assertTrue(ad.check_session_health(record_audit=False).healthy)
                page.evaluate("html => document.body.insertAdjacentHTML('beforeend',html)", html)
                self.assertFalse(ad.check_session_health(record_audit=False).healthy)
                page.evaluate('document.body.lastElementChild.remove()')
