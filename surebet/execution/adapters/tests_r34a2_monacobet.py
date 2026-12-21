"""Offline h2h: actual Chromium DOM, hit fences and input. Only target routing/navigation is synthetic."""
from collections import Counter
from decimal import Decimal
from time import perf_counter
import unittest
from unittest.mock import patch

from . import monacobet
from . import tests_r33_ms as fixture
from .driver import ActiveCdpElement, ActiveCdpPageDriver
from .monacobet import MonacoBetDryRunAdapter, _MONACOBET_DETAIL_URL_TEMPLATE, _PORTAL
from .tests_r32e_monacobet_detail import _RecordingAudit


_REQUEST = dict(event_name='Alpha - Beta', market='Winner', market_id='1213:NULL',
                selection='Beta', selection_id='3')
_DETAIL = _MONACOBET_DETAIL_URL_TEMPLATE.format(fixture='123')
_WINNER = '''<div class="odds-row">
  <ds-odd><button class="odd-btn">1 <span class="odd-btn--odd">1.90</span></button></ds-odd>
  <ds-odd><button class="odd-btn">2 <span class="odd-btn--odd">1.90</span></button></ds-odd></div>'''


class _LocalTargets:
    def __init__(self, top, detail):
        self.sessions = {key: page.context.new_cdp_session(page) for key, page in [('top', top), ('frame', detail)]}
        self.urls = {'top': _PORTAL, 'frame': _DETAIL}
        self.calls = Counter()
        self.events = []
        self.target = 'frame'
        self.owner = 'frame'
        self.on_navigation = None
        self.navigations = []

    def send(self, method, params=None, *, session_id=None, timeout=None):
        self.calls[method] += 1
        if method == 'Target.getTargets':
            return {'targetInfos': [{'type': 'iframe', 'targetId': self.target, 'url': self.urls['frame']}]}
        if method == 'Target.attachToTarget':
            return {'sessionId': 'frame'}
        if method == 'Target.detachFromTarget':
            return {}
        if method == 'Page.navigate':
            self.navigations.append(session_id)
            if self.on_navigation:
                self.on_navigation()
            self.urls[session_id] = params['url']
            self.events = [dict(sessionId=session_id, method='Network.responseReceived', params={
                'frameId': session_id, 'type': 'Document', 'response': {'status': 200}}),
                dict(sessionId=session_id, method='Page.domContentEventFired')]
            return {'frameId': session_id}
        if method == 'Page.captureScreenshot':
            raise AssertionError(method)
        result = self.sessions[session_id].send(method, params or {})
        if method == 'DOM.describeNode' and result['node']['nodeName'] == 'IFRAME':
            result['node']['frameId'] = self.owner
        if method == 'Page.getFrameTree':
            result['frameTree']['frame'].update(url=self.urls[session_id], id=session_id)
        return result

    def drain_events(self, **kwargs):
        events, self.events = self.events, []
        return events

    pump_events = drain_events


class TestCrossOriginShell(unittest.TestCase):
    def test_real_oopif_owner_and_warm_document(self):
        from playwright.sync_api import sync_playwright
        from tools.e2e.mock_bookmakers import chromium_executable

        # No DNS, sockets, HTTP server or real origin. Chromium still creates a true OOPIF.
        portal, offer = 'https://portal.invalid/kurzy', 'https://offer.invalid/detail'
        pages = {portal: f'<iframe id="dynamicIframe" src="{offer}"></iframe>', offer: '<div>Offer</div>'}
        with sync_playwright() as pw, patch.object(monacobet, '_PORTAL', portal), \
                patch.object(monacobet, '_MONACOBET_ALLOWED_ORIGIN', offer):
            browser = pw.chromium.launch(executable_path=chromium_executable(pw), headless=True,
                args=['--host-resolver-rules=MAP * ~NOTFOUND', '--site-per-process'])
            context = browser.new_context(offline=True, service_workers='block')
            context.route('**/*', lambda r: r.fulfill(body=pages[r.request.url], content_type='text/html')
                          if r.request.url in pages else r.abort())
            top = context.new_page()
            top.goto(portal, timeout=3000)
            session = context.new_cdp_session(top)
            targets = [t for t in session.send('Target.getTargets')['targetInfos']
                       if t['type'] == 'iframe' and t['url'] == offer]
            target, = targets
            child = context.new_cdp_session(top.frame(url=offer))
            self.assertEqual(child.send('Page.getFrameTree')['frameTree']['frame']['id'], target['targetId'])

            class Sessions:
                def send(self, method, params=None, *, session_id=None, timeout=None):
                    if method == 'Target.attachToTarget' and params['targetId'] == target['targetId']:
                        return {'sessionId': 'child'}
                    if method in ('Page.navigate', 'Page.captureScreenshot'):
                        raise AssertionError(method)
                    return (child if session_id == 'child' else session).send(method, params or {})

            driver = ActiveCdpPageDriver(Sessions(), session_id='top')
            composite = MonacoBetDryRunAdapter(driver)._composite
            self.assertEqual(composite.goto(portal).status, 200)
            self.assertEqual(composite.oopif().url, offer)
            top.evaluate("""() => {
                document.querySelector('iframe').removeAttribute('id');
                const other = document.createElement('iframe');
                other.id = 'dynamicIframe';
                document.body.appendChild(other);
            }""")
            self.assertIsNone(composite.oopif())
            browser.close()


class TestH2H(unittest.TestCase):
    setUpClass = classmethod(fixture.TestOfflineSelection.setUpClass.__func__)

    def setUp(self):
        fixture.TestOfflineSelection.setUp(self)
        self.top = self.page.context.new_page()
        self.top.set_content('''<iframe id="dynamicIframe"></iframe>
          <a class="shf-button" data-test-role="menu__toggle menu__toggle--player">
            <span class="monacobet-icon--user">[redacted]</span></a>''')
        self.page.set_content('''<style>ds-match-special-header,ds-bet-group {display:block}</style>
          <span class="ticket-header--matches-nmb">0</span><div class="empty-ticket--wrapper">Empty</div>
          <ds-ticket><div class="ticket-wrapper">Ticket</div></ds-ticket>
          <ds-match-special><ds-match-special-header><span class="home">Alpha</span>
          vs <span class="away">Beta</span></ds-match-special-header>'''
          + fixture._group('Víťaz zápasu', _WINNER) + fixture._group('1X2', _WINNER) * 20 + '</ds-match-special>')
        self.page.evaluate('''() => {
          for (const b of document.querySelectorAll('button')) b.onclick = () => {
            document.querySelector('.ticket-header--matches-nmb').innerText='1';
            document.querySelector('.empty-ticket--wrapper').hidden=true;
            const group = b.closest('ds-bet-group').querySelector('.match-special-bet-pick-group--label').innerText;
            document.querySelector('.ticket-wrapper').innerHTML=`<ds-ticket-match><div class="ticket-match--wrapper">
              <span class="ticket-match-teams--team">Alpha</span><span class="ticket-match-teams--team away">Beta</span>
              <div class="ticket-match-tip">${group} • ${b.innerText}</div></div></ds-ticket-match>
              <input class="ticket-payin-input-field" type="number" id="change">
              <div class="ticket-details-max-win">0.00 €</div><button class="ticket-payin-btn" type="button">Blocked</button>`;
            document.querySelector('.ticket-payin-btn').onclick = () => document.body.dataset.forbidden='yes';
            document.querySelector('#change').onblur = e => {
              document.querySelector('.ticket-details-max-win').innerText=(+e.target.value * 1.90).toFixed(2)+' €';
              window.afterBlur?.();
            };
          };
        }''')
        # The offline documents live at about:blank. Only emulate navigation metadata.
        self.top.evaluate('''url => {
          const nav = performance.getEntriesByType('navigation')[0];
          Object.defineProperties(nav, {name:{value:url},responseStatus:{get:()=>window.statusCode ?? 200}});
        }''', _PORTAL)
        self.client = _LocalTargets(self.top, self.page)
        self.driver = ActiveCdpPageDriver(self.client, session_id='top', url=_PORTAL)
        self.audit = _RecordingAudit()
        self.ad = MonacoBetDryRunAdapter(self.driver, audit=self.audit, minimal_prep_screenshots=True)
        self.ad._safe_screenshot = lambda: None

    def prepare(self):
        result = self.ad.prepare_leg(_PORTAL, fixture='123', stake_eur=1, min_acceptable_odds=Decimal('1.90'), **_REQUEST)
        self.assertIsNone(self.page.locator('body').get_attribute('data-forbidden'))
        return result

    def test_warm_h2h_profile(self):
        self.client.calls.clear()
        start = perf_counter()
        result = self.prepare()
        elapsed = (perf_counter() - start) * 1000
        self.assertTrue(result.ready, result.reason)
        self.assertEqual(result.potential_payout_cents, 190)
        self.assertEqual(self.page.locator('#change').input_value(), '1')
        self.assertEqual(self.client.navigations, [])
        self.assertLess(self.client.calls.total(), 600)
        print('R34a2 offline h2h', round(elapsed, 1), 'ms', self.client.calls.total(), 'calls',
              self.client.calls, {k:v for k,v in result.metadata['timings'].items() if k.endswith('_ms')})

    def test_reuse_requires_current_frame_owner_and_clean_ticket(self):
        self.client.owner = 'different'
        self.assertFalse(self.prepare().ready)
        self.assertEqual(self.client.calls['Input.dispatchMouseEvent'], 0)
        self.assertFalse(self.ad.clear_betslip())

    def test_warm_dirty_ticket_never_navigates_or_clears(self):
        self.page.locator('.ticket-header--matches-nmb').evaluate("e => e.innerText='1'")
        self.page.evaluate("""() => {
          document.querySelector('.ticket-wrapper').innerHTML = `<button class="ticket-header--button">
            <span class="icon-delete">X</span></button>`;
        }""")
        self.assertFalse(self.prepare().ready)
        self.assertFalse(self.ad.clear_betslip())
        self.assertEqual(self.client.navigations, [])
        self.assertEqual(self.client.calls['Input.dispatchMouseEvent'], 0)

    def mutate_before_fence(self, expression):
        original = ActiveCdpElement.assert_hit_target
        def mutate(el):
            if el._proof is None:
                self.page.evaluate(expression)
            original(el)
        return patch.object(ActiveCdpElement, 'assert_hit_target', mutate)

    def test_header_becomes_unsafe_before_fence(self):
        with self.mutate_before_fence("""() => document.querySelector('.match-special-bet-pick-group')
                .setAttribute('data-dualsoft-role', 'submit')"""):
            self.assertFalse(self.prepare().ready)
        self.assertEqual(self.page.locator('.match-special-bet-pick-group').first.get_attribute('data-dualsoft-role'), 'submit')
        self.assertEqual(self.client.calls['Input.dispatchMouseEvent'], 0)

    def test_extra_leg_before_remove_fence_stops_cleanup(self):
        self.assertTrue(self.prepare().ready)
        self.page.locator('.ticket-match--wrapper').evaluate("""e =>
          e.insertAdjacentHTML('beforeend','<div class="ticket-match-close-btn">Remove</div>')""")
        before = self.client.calls['Input.dispatchMouseEvent']
        with self.mutate_before_fence("""() => {
          const leg=document.querySelector('.ticket-match--wrapper');
          leg.after(leg.cloneNode(true));
        }"""):
            self.assertFalse(self.ad.clear_betslip())
        self.assertEqual(self.page.locator('.ticket-match--wrapper').count(), 2)
        self.assertEqual(self.client.calls['Input.dispatchMouseEvent'], before)

    def test_clear_requires_safe_remove_and_verified_empty(self):
        self.assertTrue(self.prepare().ready)
        self.page.evaluate("""() => {
          const close = document.createElement('div');
          close.className = 'ticket-match-close-btn ticket-express-btn';
          close.innerText = 'Remove';
          close.onclick = () => {
            document.querySelector('.ticket-header--matches-nmb').innerText = '0';
            document.querySelector('.ticket-wrapper').innerText = 'Ticket';
            document.querySelector('.empty-ticket--wrapper').hidden = false;
          };
          document.querySelector('.ticket-match--wrapper').append(close);
        }""")
        before = self.client.calls['Input.dispatchMouseEvent']
        self.assertFalse(self.ad.clear_betslip())
        self.assertEqual(self.client.calls['Input.dispatchMouseEvent'], before)
        self.page.locator('.ticket-match-close-btn').evaluate("e => e.classList.remove('ticket-express-btn')")
        self.assertTrue(self.ad.clear_betslip())
        self.assertEqual(self.page.locator('.ticket-header--matches-nmb').inner_text(), '0')

    def test_rebound_denial_or_owner_change_after_blur(self):
        self.page.evaluate("""() => {window.afterBlur=()=>Object.defineProperty(
          performance.getEntriesByType('navigation')[0],'responseStatus',{value:403})}""")
        self.assertFalse(self.prepare().ready)
        self.assertEqual(self.client.calls['Input.insertText'], 1)
        self.assertFalse(self.ad.clear_betslip())

    def test_failed_network_reenable_aborts_before_reuse(self):
        self.driver.ensure_network_enabled = lambda: False
        self.assertFalse(self.prepare().ready)
        self.assertEqual(self.client.navigations, [])
        self.assertEqual(self.client.calls['Input.dispatchMouseEvent'], 0)

    def test_no_response_status_uses_normal_navigation(self):
        self.top.evaluate("performance.getEntriesByType=()=>[{}]")
        self.assertTrue(self.prepare().ready)
        self.assertEqual(self.client.navigations, ['top'])

    def test_denied_rebound_frame(self):
        self.page.evaluate("""Object.defineProperty(performance.getEntriesByType('navigation')[0],
                              'responseStatus',{value:429})""")
        self.assertFalse(self.prepare().ready)
        self.assertEqual(self.client.navigations, [])
        self.assertEqual(self.client.calls['Input.dispatchMouseEvent'], 0)

    def test_portal_denial_on_recheck(self):
        self.ad._event_id = '123'
        _, (button,) = self.ad._find_selection_candidates(**_REQUEST)
        self.assertTrue(self.ad._pick_matches_request(button, **_REQUEST))
        self.top.evaluate('window.statusCode=403')
        self.assertFalse(self.ad._pick_matches_request(button, **_REQUEST))

    def test_declared_button_ids_and_suspension_veto_matching_text(self):
        self.ad._event_id = '123'
        _, (button,) = self.ad._find_selection_candidates(**_REQUEST)
        choice = self.page.locator('button').nth(1)
        for key, value in (('data-event-id', '456'), ('data-market-id', '12:NULL'),
                           ('data-selection-id', '1'), ('data-suspended', 'true')):
            with self.subTest(key=key):
                choice.evaluate('(e,kv)=>e.setAttribute(...kv)', [key, value])
                self.assertFalse(self.ad._pick_matches_request(button, **_REQUEST))
                choice.evaluate('(e,k)=>e.removeAttribute(k)', key)
        self.assertTrue(self.ad._pick_matches_request(button, **_REQUEST))
        self.client.urls['frame'] += '&matchCode='
        self.assertFalse(self.ad._pick_matches_request(button, **_REQUEST))

    def test_denial_is_not_reloaded(self):
        self.top.evaluate('window.statusCode=403')
        self.assertFalse(self.prepare().ready)
        self.assertEqual(self.client.navigations, [])
        self.assertEqual(self.client.calls['Input.dispatchMouseEvent'], 0)

    def test_cold_navigation_and_late_detail(self):
        self.client.urls['top'] = 'about:blank'
        self.client.urls['frame'] = _DETAIL.replace('123', '456')
        def mount():
            if self.client.navigations == ['top', 'frame']:
                self.page.evaluate('''() => {
                  const panel = document.querySelector('ds-match-special');
                  panel.remove();
                  setTimeout(() => document.body.append(panel), 45);
                }''')
        self.client.on_navigation = mount
        result = self.prepare()
        self.assertTrue(result.ready, result.reason)
        self.assertEqual(self.client.navigations, ['top', 'frame'])

    def test_auth_projection_excludes_attributes_and_descendants(self):
        self.top.locator('.monacobet-icon--user').evaluate('''el => {
          el.title='EUR'; el.setAttribute('data-debug','€');
          el.innerHTML='<span aria-label="EUR">[redacted]</span>';
        }''')
        self.assertTrue(self.ad.check_session_health().healthy)
        snapshot, = self.audit.dom_snapshots
        self.assertIn('[redacted]', snapshot)
        self.assertLessEqual(len(snapshot.encode()), 93)
        self.assertNotRegex(snapshot, r'EUR|€|data-debug|<\w+\s')

    def test_both_pick_proofs_are_fresh(self):
        self.ad._event_id = '123'
        _, (button,) = self.ad._find_selection_candidates(**_REQUEST)
        for page, html in ((self.top, '<div id="challenge-running"></div>'),
                           (self.page, '<div id="captcha"></div>'),
                           (self.page, '<input type="password">'),
                           (self.page, '<input autocomplete="one-time-code">'),
                           (self.top, '<dialog open>Blocked</dialog>')):
            with self.subTest(html=html):
                self.assertTrue(self.ad._pick_matches_request(button, **_REQUEST))
                page.evaluate("html => document.body.insertAdjacentHTML('beforeend',html)", html)
                self.assertFalse(self.ad._pick_matches_request(button, **_REQUEST))
                page.evaluate('document.body.lastElementChild.remove()')
        self.client.target = self.client.owner = 'new-frame'
        self.assertFalse(self.ad._pick_matches_request(button, **_REQUEST))

    def test_late_duplicate_or_relabel_cannot_reuse_bound_button(self):
        self.ad._event_id = '123'
        _, (button,) = self.ad._find_selection_candidates(**_REQUEST)
        self.assertTrue(self.ad._pick_matches_request(button, **_REQUEST))
        self.page.evaluate('''() => {
          const b = document.querySelectorAll('button')[1];
          b.parentNode.append(b.cloneNode(true));
        }''')
        self.assertFalse(self.ad._pick_matches_request(button, **_REQUEST))
        self.page.evaluate('''() => {
          const b = document.querySelectorAll('button')[1];
          b.nextSibling.remove();
          b.firstChild.textContent = '1 ';
        }''')
        self.assertFalse(self.ad._pick_matches_request(button, **_REQUEST))

    def test_occluded_header_never_clicks(self):
        self.page.evaluate('''() => {
          const shield = document.createElement('div');
          shield.style='position:fixed;inset:0;z-index:99';
          document.body.append(shield);
        }''')
        self.assertFalse(self.prepare().ready)
        self.assertEqual(self.client.calls['Input.dispatchMouseEvent'], 0)

        self.assertEqual(self.audit.steps[-1]['meta']['hit_target_reason'], 'occluded')

    def test_unsafe_control(self):
        # Start expanded: a legitimate header click would also emit three mouse events.
        self.page.locator('section').first.evaluate('e=>e.hidden=false')
        self.page.locator('button').nth(1).evaluate("b=>b.setAttribute('data-unsafe-action','1')")
        self.assertFalse(self.prepare().ready)
        self.assertEqual(self.client.calls['Input.dispatchMouseEvent'], 0)

    def test_price_below_floor(self):
        self.page.locator('.odd-btn--odd').nth(1).evaluate("e=>e.innerText='1.89'")
        self.assertFalse(self.prepare().ready)
        self.assertEqual(self.client.calls['Input.insertText'], 0)

    def test_changed_team_on_blur(self):
        self.page.evaluate("() => {window.afterBlur=()=>document.querySelector('.ticket-match-teams--team').innerText='Gamma'}")
        self.assertFalse(self.prepare().ready)
        self.assertEqual(self.client.calls['Input.insertText'], 1)

    def test_duplicate_stake_outside_ticket(self):
        self.page.evaluate("""() => {
          document.body.insertAdjacentHTML('beforeend', '<input class="ticket-payin-input-field" type="number" id="change">');
        }""")
        self.assertFalse(self.prepare().ready)
        self.assertEqual(self.client.calls['Input.insertText'], 0)

    def test_blur_makes_field_sensitive(self):
        self.page.evaluate("""() => {
          window.afterBlur=()=>document.querySelector('#change').setAttribute('autocomplete','one-time-code');
        }""")
        self.assertFalse(self.prepare().ready)
        self.assertEqual(self.client.calls['Input.insertText'], 1)

    def test_blur_replaces_ticket_with_ambiguous_payout(self):
        self.page.evaluate("""() => {window.afterBlur=()=>{
            const payout=document.querySelector('.ticket-details-max-win');
            payout.after(payout.cloneNode(true));
        }}""")
        self.assertFalse(self.prepare().ready)
        self.assertEqual(self.client.calls['Input.insertText'], 1)

    def test_async_payout_and_late_group(self):
        self.page.evaluate("""() => {
          const g = document.querySelector('ds-bet-group');
          g.onclick=null;
          g.firstElementChild.onclick=()=>setTimeout(()=>g.querySelector('section').hidden=false, 20);
          window.afterBlur=()=>{
            const payout=document.querySelector('.ticket-details-max-win');
            const value=payout.innerText;
            payout.innerText='0.00 €';
            setTimeout(()=>payout.innerText=value, 30);
          };
        }""")
        self.assertTrue(self.prepare().ready)

    def test_recalculation_changes_stake(self):
        self.page.evaluate("() => {window.afterBlur=()=>document.querySelector('#change').value='2'}")
        self.assertFalse(self.prepare().ready)
        self.assertEqual(self.client.calls['Input.insertText'], 1)

    def test_recalculation_changes_price(self):
        self.page.evaluate("""() => {window.afterBlur=()=>{
            const tip=document.querySelector('.ticket-match-tip');
            tip.innerText=tip.innerText.replace('1.90','1.80');
        }}""")
        self.assertFalse(self.prepare().ready)
        self.assertEqual(self.client.calls['Input.insertText'], 1)

    def test_wrong_payout(self):
        self.page.evaluate("() => {window.afterBlur=()=>document.querySelector('.ticket-details-max-win').innerText='1.70 €'}")
        self.assertFalse(self.prepare().ready)
        self.assertEqual(self.client.calls['Input.insertText'], 1)
