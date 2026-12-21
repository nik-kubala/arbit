"""R33: isolated DOMs and intercepted navigation. No network, accounts, stake or submit."""
import unittest
from decimal import Decimal

from ..journal import LiveExecutionForbiddenError
from .driver import ActiveCdpPageDriver
from .monacobet import (
    MonacoBetDryRunAdapter, _MONACOBET_DETAIL_URL_TEMPLATE, _MONACOBET_PLAYER_TOGGLE,
    _MONACOBET_USER_ICON, _PORTAL,
)
from .synottip import SynottipDryRunAdapter
from .tests_r27_dryrun_adapters import _FakeCdpClient, _FakeCdpDriver, _FakeEl


class _LocalPage(ActiveCdpPageDriver):
    def __init__(self, page, url):
        self.session = page.context.new_cdp_session(page)
        self.calls = 0
        super().__init__(None, session_id='offline', url=url)

    @property
    def url(self):
        return self._url

    def _send(self, method, params=None, *, timeout=None):
        if method in ('Page.navigate', 'Page.captureScreenshot'):
            raise AssertionError(method)
        self.calls += 1
        return self.session.send(method, params or {})


_HOME = 'Počet bodov domácich v zápase (vrátane predĺženia)'
_MONACO = dict(event_name='Alpha - Beta', market='home_pts_totals_68.5', market_id='362:total=68.5',
               selection='Menej Domáci tím menej bodov ako ponúknutý limit vrátane predĺženia', selection_id='50466')
_SYNOT = dict(event_name='Alpha - Beta', market='Víťaz zápasu', market_id='42', selection='1', selection_id='7')


def _row(line):
    return f'''<div class="odds-row">
      <ds-special-value-column style="display:contents"><span class="special-odd-btn">{line}</span></ds-special-value-column>
      <ds-odd><button class="odd-btn">Viac <span class="odd-btn--odd">1.90</span></button></ds-odd>
      <ds-odd><button class="odd-btn">Menej <span class="odd-btn--odd">1.90</span></button></ds-odd></div>'''


def _group(title, rows):
    return f'''<ds-bet-group><div class="match-special-bet-pick-group" onclick="this.nextElementSibling.hidden=false">
      <span class="match-special-bet-pick-group--label">{title}</span></div><section hidden>{rows}</section></ds-bet-group>'''


class TestOfflineSelection(unittest.TestCase):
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

    def monaco(self, groups):
        self.page.set_content('''<style>ds-match-special-header,ds-bet-group {display:block}</style>
          <span class="ticket-header--matches-nmb">0</span><div class="empty-ticket--wrapper">Empty</div>
          <ds-ticket><div class="ticket-wrapper">Ticket</div></ds-ticket>
          <ds-match-special><ds-match-special-header><span class="match-special--header-teams-home">Alpha</span>
          vs <span class="match-special--header-teams-away">Beta</span></ds-match-special-header>'''
          + groups + '</ds-match-special>')
        frame = _LocalPage(self.page, _MONACOBET_DETAIL_URL_TEMPLATE.format(fixture='123'))
        client = _FakeCdpClient([{'targetId': 'detail', 'type': 'iframe', 'url': frame.url}])
        top = _FakeCdpDriver(_PORTAL, {'iframe#dynamicIframe': [_FakeEl('')],
                             _MONACOBET_PLAYER_TOGGLE: [_FakeEl('')], _MONACOBET_USER_ICON: [_FakeEl('')]}, client=client)
        ad = MonacoBetDryRunAdapter(top)
        ad._event_id = '123'
        ad._composite._oopif_target_id = 'detail'
        ad._composite._oopif_driver = frame
        return ad, frame

    def test_exact_basketball_pick_and_ticket(self):
        distractors = ('Počet bodov domácich v zápase', 'Away total (incl. overtime)',
                       '1. polčas - počet bodov domácich', 'Total (incl. overtime)')
        groups = ''.join(_group(label, _row('68.5')) for label in distractors)
        ad, frame = self.monaco(groups + _group(_HOME, _row('67.5') + _row('68,5') + _row('69.5')))
        self.page.evaluate('''() => {
          document.querySelectorAll('button.odd-btn').forEach(button => button.onclick = () => {
            const market = button.closest('ds-bet-group').querySelector('.match-special-bet-pick-group--label').innerText;
            const line = button.closest('.odds-row').querySelector('.special-odd-btn').innerText;
            const tip = button.firstChild.textContent.trim();
            const price = button.querySelector('.odd-btn--odd').innerText;
            document.querySelector('.ticket-header--matches-nmb').innerText = '1';
            document.querySelector('.empty-ticket--wrapper').hidden = true;
            document.querySelector('.ticket-wrapper').innerHTML = `<ds-ticket-match><div class="ticket-match--wrapper">
              <span class="ticket-match-teams--team">Alpha</span><span class="ticket-match-teams--team away">Beta</span>
              <div class="ticket-match-tip">${market} • ${tip} ${line} ${price}</div>
              <div class="ticket-match-close-btn">Remove</div></div></ds-ticket-match>`;
          });
        }''')
        _, (button,) = ad._find_selection_candidates(**_MONACO)
        self.assertTrue(ad._pick_matches_request(button, **_MONACO))
        button.assert_hit_target()
        self.assertTrue(ad._pick_matches_request(button, **_MONACO))
        self.assertEqual(ad._read_candidate_odds(button), Decimal('1.90'))
        button.click()
        leg, = ad._betslip_leg_elements()
        picked = ad._read_betslip_leg_info(leg)
        self.assertFalse(picked['suspended'])
        self.assertEqual((picked['selection_id'], picked['line'], picked['live_odds']),
                         ('50466', Decimal('68.5'), Decimal('1.90')))
        self.assertEqual(self.page.locator('section:not([hidden])').count(), 1)
        for label, tip, line, valid in ((_HOME, 'Menej', '68.5', True), ('Home total (incl. overtime)', 'Menej', '68,5', True),
                                        (_HOME, 'Viac', '68.5', False), (_HOME, 'Menej', '69.5', False),
                                        *((d, 'Menej', '68.5', False) for d in distractors)):
            with self.subTest(label=label, tip=tip, line=line):
                self.page.locator('.ticket-match-tip').evaluate('(e,t) => e.innerText=t', f'{label} • {tip} {line} 1.90')
                info = ad._read_betslip_leg_info(leg)
                self.assertEqual(info['suspended'], not valid)
                if valid:
                    self.assertEqual((info['selection_id'], info['live_odds']), ('50466', Decimal('1.90')))
        self.assertFalse(ad.clear_betslip())  # Remove did not clear the ticket.
        for action in (ad.submit_leg, ad.cancel_leg_online):
            with self.assertRaises(LiveExecutionForbiddenError):
                action(None)

    def test_never_expand_a_conflicting_request(self):
        ad, _ = self.monaco(_group('Home total (incl. overtime)', _row('68.5')))
        for change in (dict(market='away_pts_totals_68.5'), dict(market='home_pts_totals_69.5'),
                       dict(market='home_rt_totals_68.5'), dict(market_id='364:total=68.5'),
                       dict(market_id='362:hcp=68.5'), dict(market_id='362:total=68.5,period=1'),
                       dict(selection_id='50478'), dict(selection_id='50467'), dict(selection='Viac'),
                       dict(selection='Menej Hosťujúci tím menej bodov ako ponúknutý limit'),
                       dict(selection='Menej 69.5'), dict(selection='Menej bez predĺženia'),
                       dict(selection='Menej v prvom polčase'),
                       dict(event_name='Beta - Alpha')):
            with self.subTest(change=change):
                self.assertEqual(ad._find_selection_candidates(**(_MONACO | change))[1], [])
                self.assertTrue(self.page.locator('section').is_hidden())

    def test_ambiguous_or_rebound_detail(self):
        ad, _ = self.monaco(_group(_HOME, _row('68.5') + _row('68,5')))
        self.assertEqual(ad._find_selection_candidates(**_MONACO)[1], [])
        self.page.locator('.odds-row').first.evaluate('e => e.remove()')
        _, (button,) = ad._find_selection_candidates(**_MONACO)
        self.page.locator('.special-odd-btn').evaluate("e => e.innerText='69.5'")
        self.assertFalse(ad._pick_matches_request(button, **_MONACO))
        self.page.locator('ds-bet-group').evaluate('e => e.after(e.cloneNode(true))')
        self.page.locator('.special-odd-btn').evaluate_all("es => es.forEach(e => e.innerText='68.5')")
        self.assertEqual(ad._find_selection_candidates(**_MONACO)[1], [])

    def test_detail_scan_does_not_scale_cdp_calls_with_offer_size(self):
        counts = []
        for size in (1, 60):
            ad, frame = self.monaco(_group('Away total (incl. overtime)', _row('68.5')) * size
                                    + _group(_HOME, ''.join(_row(f'{i}.5') for i in range(size)) + _row('68.5')))
            before = frame.calls
            _, (button,) = ad._find_selection_candidates(**_MONACO)
            counts.append(frame.calls - before)
            self.assertEqual(button.inner_text().split(), ['Menej', '1.90'])
        self.assertLessEqual(counts[1], counts[0] + 5)

    def synot(self):
        url = 'https://sport.synottip.sk/zapas/123'
        html = '''<meta charset="utf-8"><div class="event-detail-title">Alpha - Beta</div>
          <div class="event-detail-page"><div class="event-detail-content"><div class="game-label-wrapper">Víťaz zápasu</div>
          <div class="rate-btn selectable" data-test-role="rate">1<br>1.90</div></div></div>
          <div class="ticket-main-wrapper"><div class="ticket-empty">Váš tiket neobsahuje žiadne tipy.</div></div>
          <script>
          const obs = a => ({get length(){return a.length}, [Symbol.iterator]: () => a[Symbol.iterator]()});
          const key='123-0-90-42_7', selections=[], rate=document.querySelector('.rate-btn');
          const ticket={isLoggedUser:true,isOTBSettingSet:false,selections:obs(selections)};
          const wrapper={tickets:obs([ticket]),activeTicketIndex:0,isOTB:false};
          const root=document.querySelector('.ticket-main-wrapper');
          root.__reactFiber$1={memoizedProps:{ticketWrapper:wrapper}};
          rate.__reactFiber$1={memoizedProps:{oddKey:key,odd:{key,name:'1',isSuspended:false}}};
          rate.onclick=()=>{selections.push({key});root.innerHTML=`<div data-test-role="tips__item">
            <div class="game-name">Víťaz zápasu<br>Tip: 1</div><div class="event-name">Alpha - Beta</div>
            <div class="tip-rate">1.90</div></div>`};
          </script>'''
        self.page.route('**/*', lambda route: route.fulfill(content_type='text/html', body=html)
                        if route.request.url == url else route.abort())
        self.page.goto(url)
        driver = _LocalPage(self.page, self.page.url)
        ad = SynottipDryRunAdapter(driver)
        ad._event_id = '123'
        return ad, driver

    def test_synot_offline_open_select_readback(self):
        ad, driver = self.synot()
        self.assertTrue(ad.check_session_health(record_audit=False).healthy)
        self.assertTrue(ad._is_betslip_clean_empty()[0])
        _, (button,) = ad._find_selection_candidates(**_SYNOT)
        self.assertTrue(ad._pick_matches_request(button, **_SYNOT))
        button.assert_hit_target()
        self.assertTrue(ad._pick_matches_request(button, **_SYNOT))
        self.assertEqual(ad._read_candidate_odds(button), Decimal('1.90'))
        button.click()
        leg, = ad._betslip_leg_elements()
        info = ad._read_betslip_leg_info(leg)
        self.assertFalse(info['suspended'])
        self.assertEqual((info['selection_id'], info['live_odds']), ('7', Decimal('1.90')))
        self.page.evaluate("selections[0].key='123-0-90-42_8'")
        self.assertTrue(ad._read_betslip_leg_info(leg)['suspended'])
        self.assertFalse(ad.clear_betslip())
        for action in (ad.submit_leg, ad.cancel_leg_online):
            with self.assertRaises(LiveExecutionForbiddenError):
                action(None)

    def test_synot_rejects_conflicting_state(self):
        ad, _ = self.synot()
        for change in (dict(event_name='Beta - Alpha'), dict(market='1. polčas'),
                       dict(market_id='43'), dict(selection_id='8'), dict(selection='2')):
            with self.subTest(change=change):
                self.assertEqual(ad._find_selection_candidates(**(_SYNOT | change))[1], [])
        for mutation, reset in [('wrapper.isOTB=true', 'wrapper.isOTB=false'),
                                ('ticket.isLoggedUser=false', 'ticket.isLoggedUser=true'),
                                ('selections.push({key})', 'selections.pop()'),
                                ('rate.__reactFiber$1.memoizedProps.odd.isSuspended=true',
                                 'rate.__reactFiber$1.memoizedProps.odd.isSuspended=false'),
                                ("root.insertAdjacentHTML('beforeend','<i class=remove-link>Remove</i>')", 'root.lastChild.remove()')]:
            with self.subTest(mutation=mutation):
                self.page.evaluate(mutation)
                self.assertEqual(ad._find_selection_candidates(**_SYNOT)[1], [])
                self.page.evaluate(reset)
