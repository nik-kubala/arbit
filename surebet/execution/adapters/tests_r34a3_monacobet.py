"""Offline Chromium. Synthetic portal, ticket and target routing; no network or screenshots."""
import unittest
from time import perf_counter
from unittest.mock import patch

from . import tests_r34a2_monacobet as shell
from .driver import ActiveCdpClient, BrowserDriverError


class TestBoundFrame(unittest.TestCase):
    setUpClass = classmethod(shell.TestH2H.setUpClass.__func__)
    prepare = shell.TestH2H.prepare

    def setUp(self):
        shell.TestH2H.setUp(self)
        # Feed real Page/DOM events to the same retained queue used by ActiveCdpClient.
        self.client._events = []
        self.client.drain_events = lambda: ActiveCdpClient.drain_events(self.client)

        def pump_events(**kwargs):
            self.client._events.extend(self.client.events)
            self.client.events.clear()
            return self.client.drain_events()

        self.client.pump_events = pump_events
        for sid, session in self.client.sessions.items():
            for event in ('Page.lifecycleEvent', 'Page.frameNavigated', 'Page.navigatedWithinDocument', 'Page.frameDetached',
                          'Page.frameStartedLoading', 'DOM.documentUpdated', 'Network.responseReceived'):
                session.on(event, lambda params, sid=sid, event=event: self.client._events.append(
                    {'sessionId': sid, 'method': event, 'params': params}))
        self.client.calls.clear()

    def test_session_denial_is_fresh_in_portal_and_ticket(self):
        for document, selector in ((self.page, '.ticket-wrapper'), (self.top, '.monacobet-icon--user')):
            with self.subTest(selector=selector):
                self.assertTrue(self.ad.check_session_health(record_audit=False).healthy)
                marker = document.locator(selector)
                marker.evaluate("el => el.setAttribute('data-logged-in', 'false')")
                health = self.ad.check_session_health(record_audit=False)
                self.assertEqual(health.attention_reason, 'conflicting_session')
                self.assertTrue(health.needs_attention)
                self.assertFalse(health.logged_in or health.healthy)
                self.assertTrue(health.balance_minor is None)
                marker.evaluate("el => el.removeAttribute('data-logged-in')")

    def test_session_root_rechecked_after_ticket_hydration(self):
        self.page.locator('.ticket-wrapper').evaluate('el => el.hidden = true')

        def hydrate(ms):
            self.page.evaluate("""() => {
              document.querySelector('.ticket-wrapper').hidden = false;
              const header = document.createElement('header');
              header.innerText = 'Session';
              header.setAttribute('data-logged-in', ' FALSE ');
              document.body.prepend(header);
            }""")

        with patch.object(self.driver, 'wait_ms', side_effect=hydrate):
            health = self.ad.check_session_health(record_audit=False)
        self.assertEqual(health.attention_reason, 'conflicting_session')
        self.assertFalse(health.logged_in or health.healthy)

    def test_incomplete_session_root_query_fails_closed(self):
        self.page.evaluate("() => document.body.prepend(document.createElement('header'))")
        self.assertTrue(self.ad.check_session_health(record_audit=False).healthy)
        original = self.client.send

        def send(method, params=None, **kw):
            if method == 'DOM.querySelectorAll' and params['selector'] == 'header' and kw.get('session_id') == 'frame':
                return {}
            return original(method, params, **kw)

        with patch.object(self.client, 'send', side_effect=send):
            health = self.ad.check_session_health(record_audit=False)
        self.assertEqual(health.attention_reason, 'conflicting_session')
        self.assertFalse(health.logged_in or health.healthy)

    def test_detail_navigation_rpc_budget_and_repeated_payout(self):
        self.client.urls['frame'] = shell._DETAIL.replace('123', '456')
        self.page.evaluate('''() => document.addEventListener('input', e => {
          if (e.target.id === 'change') document.querySelector('.ticket-details-max-win').innerText='1.90 €';
        })''')
        start = perf_counter()
        result = self.prepare()
        elapsed = (perf_counter() - start) * 1000
        self.assertTrue(result.ready, result.reason)
        self.assertEqual(self.client.navigations, ['frame'])
        self.assertEqual(result.potential_payout_cents, 190)
        self.assertEqual(self.page.locator('#change').input_value(), '1')
        self.assertLessEqual(self.client.calls.total(), 287, self.client.calls)
        print('R34b offline h2h + navigation', round(elapsed, 1), 'ms', self.client.calls.total(), self.client.calls)

    def test_drained_navigation_with_equal_length_refill_vetoes_press(self):
        original = self.client.send
        observed = []

        def send(method, params=None, **kw):
            value = original(method, params, **kw)
            if method == 'Input.dispatchMouseEvent' and params['type'] == 'mouseMoved':
                portal = self.ad._composite
                frame = portal.bound_frame
                self.assertEqual(frame.bound_url(), shell._DETAIL)
                self.assertEqual(portal.url, shell._PORTAL)
                n = len(self.client._events)
                self.client.urls['frame'] = shell._DETAIL.replace('123', '456')
                self.client._events.append({'sessionId': 'frame', 'method': 'Page.navigatedWithinDocument',
                                            'params': {'frameId': 'frame', 'url': self.client.urls['frame']}})
                self.client.pump_events()
                self.client._events.extend({'method': 'Page.loadEventFired', 'sessionId': 'frame'} for _ in range(n))
                observed.append((frame.bound_url(), portal.url))
            return value

        with patch.object(self.client, 'send', send):
            self.assertFalse(self.prepare().ready)
        self.assertEqual(observed, [('', '')])
        self.assertEqual(self.client.calls['Input.dispatchMouseEvent'], 1)
        self.assertTrue(self.page.locator('section').first.is_hidden())

    def test_drained_denial_after_controlled_navigation_invalidates_clear(self):
        self.client.urls['frame'] = shell._DETAIL.replace('123', '456')
        self.assertTrue(self.prepare().ready)
        frame = self.ad._composite.bound_frame
        self.assertEqual(frame.bound_url(), shell._DETAIL)
        n = len(self.client._events)
        self.client._events.append({'method': 'Network.responseReceived', 'sessionId': 'frame',
                                    'params': {'type': 'Fetch', 'response': {'status': 403}}})
        self.client.drain_events()
        self.client._events.extend({'method': 'Page.loadEventFired'} for _ in range(n + 1))
        self.assertEqual(self.ad._composite.url, '')
        self.assertEqual(frame.bound_url(), '')
        self.assertFalse(self.ad.clear_betslip())
        self.assertEqual(self.client.calls['Input.dispatchMouseEvent'], 9)

    def test_detach_during_hover_vetoes_press(self):
        original = self.client.send
        def send(method, params=None, **kw):
            value = original(method, params, **kw)
            if method == 'Input.dispatchMouseEvent' and params['type'] == 'mouseMoved':
                self.client._events.append({'method': 'Target.detachedFromTarget', 'params': {'sessionId':'frame'}})
            return value
        with patch.object(self.client, 'send', send):
            self.assertFalse(self.prepare().ready)
        self.assertEqual(self.client.calls['Input.dispatchMouseEvent'], 1)
        self.assertTrue(self.page.locator('section').first.is_hidden())

    def test_same_url_new_document_or_detached_owner_invalidates_pick(self):
        self.ad._event_id = '123'
        _, (button,) = self.ad._find_selection_candidates(**shell._REQUEST)
        self.assertTrue(self.ad._pick_matches_request(button, **shell._REQUEST))
        self.client._events.append({'method':'Page.frameNavigated', 'sessionId':'frame',
                                    'params':{'frame':{'id':'frame', 'url':shell._DETAIL}}})
        self.assertFalse(self.ad._pick_matches_request(button, **shell._REQUEST))
        self.client._events.clear()
        self.assertFalse(self.ad._pick_matches_request(button, **shell._REQUEST))
        self.assertFalse(self.ad.clear_betslip())

    def test_portal_owner_removed_before_edit(self):
        original = self.client.send
        def send(method, params=None, **kw):
            value = original(method, params, **kw)
            if method == 'Input.dispatchMouseEvent' and self.client.calls[method] == 7:
                self.top.evaluate('''() => {const old=document.querySelector('iframe'); old.replaceWith(old.cloneNode())}''')
            return value
        with patch.object(self.client, 'send', send):
            self.assertFalse(self.prepare().ready)
        self.assertEqual(self.client.calls['Input.insertText'], 0)
        self.assertEqual(self.client.calls['Input.dispatchMouseEvent'], 7)

    def test_late_denial_on_stake_focus_vetoes_edit(self):
        original = self.client.send
        def send(method, params=None, **kw):
            value = original(method, params, **kw)
            if method == 'Input.dispatchMouseEvent' and self.client.calls[method] == 9:
                self.client._events.append({'method':'Network.responseReceived', 'sessionId':'frame',
                    'params':{'type':'Fetch', 'response':{'status':403}}})
            return value
        with patch.object(self.client, 'send', send):
            self.assertFalse(self.prepare().ready)
        self.assertEqual(self.client.calls['Input.dispatchKeyEvent'], 0)
        self.assertEqual(self.client.calls['Input.insertText'], 0)

    def test_button_replacement_does_not_inherit_remote_handle(self):
        original = self.ad._pick_matches_request
        proofs = []
        def check(button, **kw):
            if proofs:
                self.page.locator('button').nth(1).evaluate('b => b.replaceWith(b.cloneNode(true))')
            proofs.append(button)
            return original(button, **kw)
        with patch.object(self.ad, '_pick_matches_request', check):
            result = self.prepare()
        self.assertFalse(result.ready)
        self.assertEqual(result.reason, 'selection_changed_before_click')
        self.assertIs(proofs[0], proofs[1])
        self.assertEqual(self.client.calls['Input.dispatchMouseEvent'], 3)
        self.ad.detach_oopif()
        with self.assertRaises(BrowserDriverError):
            proofs[0].inner_text()

    def test_text_header_and_current_frame_budget(self):
        self.page.locator('ds-match-special-header').evaluate("e => e.innerText='Alpha - Beta'")
        self.assertTrue(self.prepare().ready)
        self.assertLessEqual(self.client.calls.total(), 276, self.client.calls)
        print('R34b offline warm text header', self.client.calls.total(), self.client.calls)

    def test_same_document_route_change_during_blur(self):
        self.page.evaluate("() => {window.afterBlur=()=>location.hash='different-event'}")
        self.assertFalse(self.prepare().ready)
        self.assertEqual(self.client.calls['Input.insertText'], 1)
        self.assertFalse(self.ad.clear_betslip())

    def test_duplicate_submit_is_not_ready(self):
        self.page.evaluate('''() => window.afterBlur=()=>{
            const b=document.querySelector('.ticket-payin-btn'); b.after(b.cloneNode(true));
        }''')
        self.assertFalse(self.prepare().ready)
        self.assertEqual(self.client.calls['Input.insertText'], 1)
