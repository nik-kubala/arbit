"""Synthetic, offline Chromium. No external traffic, screenshots or real stakes."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from ..audit import AuditRecorder, read_attempt
from ..journal import LiveExecutionForbiddenError
from .base import AdapterPrepareStatus
from .tests_r33_tt import ARGS, MARKET, SPORT_HTML, URL, OfflineCase


SHELL = 'https://www.tipsport.sk/'
HEADER = '<header data-logged-in="true">Profil</header>'
EMPTY = '<aside id="js-ticketBuilder">Tiket je prázdny.</aside>'


class TipsportWarmTests(OfflineCase):
    def shell(self, detail=SPORT_HTML, *, before=HEADER + EMPTY, after=''):
        self.docs[SHELL] = f'''<!doctype html><meta charset=utf-8>{before}
            <script>window.routes = 0;
            addEventListener('popstate', () => {{
                routes++;
                document.body.innerHTML = {json.dumps(detail)};
                {after}
            }});</script>'''
        self.page.goto(SHELL)
        self.driver._invalidate_doc_cache()
        self.driver.calls.clear()
        return self.adapter(URL)

    def warm(self, adapter, **kwargs):
        with patch.dict(os.environ, PHASEB_WARM_SPA_SHELL='1'), patch.object(
                self.driver, 'goto', side_effect=AssertionError('unexpected full navigation')):
            leg = adapter.prepare_leg(URL, **{**ARGS, **kwargs})
        self.assertIs(adapter.driver, self.driver)
        return leg

    def test_warm_exact_new_pick_without_reload_and_owned_clear(self):
        adapter = self.shell()
        old = self.driver.query_all('header')[0]
        with TemporaryDirectory() as tmp, AuditRecorder(
                audit_root=Path(tmp), bookmaker=adapter.bookmaker, dry_run=True) as audit:
            with patch.object(self.driver, 'outer_html', wraps=self.driver.outer_html) as html:
                leg = self.warm(adapter, audit=audit)
            self.assertTrue(leg.ready, leg.reason)
            self.assertTrue(all(call.args[0] for call in html.call_args_list))
            self.assertLess(self.driver.calls['DOM.querySelectorAll'], 220)
            self.assertIsNot(old._document, self.driver._document)
            self.assertEqual(self.page.url, URL)
            self.assertEqual(self.page.locator('input').input_value(), '5')
            self.assertEqual(leg.potential_payout_cents, 1050)
            self.assertEqual(str(leg.observed_odds), '2.10')
            for action in (adapter.submit_leg, adapter.cancel_leg_online):
                with self.assertRaises(LiveExecutionForbiddenError):
                    action(leg)
            self.assertTrue(adapter.clear_prepared_leg(leg, audit=audit))
            self.assertEqual(self.page.evaluate('[routes,picks,submits]'), [1, 1, 0])
            actions = [s['action'] for s in read_attempt(audit.attempt_dir).steps]
            self.assertEqual(actions, ['open_match', 'check_login', 'click_selection', 'read_odds',
                                       'fill_stake', 'clear_betslip'])
            print('Tipsport warm offline ms:', {k: v for k, v in leg.metadata['timings'].items()
                                                if k.endswith('_ms')})

    def test_broker_parks_authenticated_root_not_blank(self):
        menu = ('<div class="ClientMenu-styled__Avatar">Profil</div>'
                '<a href="/moj-ucet/vlozit-peniaze">Vložiť</a>')
        self.shell(before=menu + EMPTY)
        ready = self.broker._shell_ready_js('TipsportSK', '/')
        self.assertIs(self.page.evaluate(ready), True)
        self.page.evaluate("history.pushState({}, '', '/other')")
        self.assertIs(self.page.evaluate(ready), False)
        for missing in ('a', 'div'):
            self.shell(before=menu + EMPTY)
            self.page.locator(missing).first.evaluate('el => el.remove()')
            self.assertIs(self.page.evaluate(ready), False)
        self.shell(before=menu + EMPTY + '<button id="loginBtn">Login</button>')
        self.assertEqual(self.page.evaluate(ready), 'logged_out')

    def test_history_during_hydration_only_accepts_exact_initial_target(self):
        for spa in ('1', '0'):
            for away in (False, True):
                with self.subTest(spa=spa, away=away), patch.dict(os.environ, PHASEB_WARM_SPA_SHELL=spa):
                    first = "'/other'" if away else 'original'
                    script = (f"const original=location.href; history.replaceState({{}}, '', {first});"
                              "history.replaceState({}, '', original);")
                    self.docs[URL] = SPORT_HTML + '<script>' + script + '</script>'
                    adapter = self.shell(after=script)
                    leg = adapter.prepare_leg(URL, **ARGS)
                    self.assertEqual(leg.ready, not away, leg.reason)
                    self.assertEqual(self.page.evaluate('[picks,submits]'), [int(not away), 0])
                    if leg.ready:
                        self.page.evaluate("history.replaceState({}, '', location.href)")
                        self.assertFalse(adapter.clear_prepared_leg(leg))

    def test_feed_url_targets_canonical_offer_before_navigation(self):
        for spa in ('1', '0'):
            with self.subTest(spa=spa), patch.dict(os.environ, PHASEB_WARM_SPA_SHELL=spa):
                adapter = self.shell()
                feed = URL.removesuffix('/co-sa-tipuje')
                leg = adapter.prepare_leg(feed, **ARGS)
                self.assertTrue(leg.ready, leg.reason)
                self.assertEqual(self.page.url, URL)
                self.assertEqual(leg.match_url, feed)
                self.assertTrue(adapter.clear_prepared_leg(leg))
                self.assertEqual(self.page.evaluate('[picks,submits]'), [1, 0])

    def test_old_document_or_disabled_spa_uses_broker(self):
        for before, enabled in ((SPORT_HTML, '1'), (HEADER + EMPTY, '0')):
            with self.subTest(enabled=enabled), patch.dict(os.environ, PHASEB_WARM_SPA_SHELL=enabled):
                adapter = self.shell(before=before)
                with patch.object(self.driver, 'goto', wraps=self.driver.goto) as goto:
                    leg = adapter.prepare_leg(URL, **ARGS)
                goto.assert_called_once_with(URL)
                self.assertTrue(leg.ready, leg.reason)
                self.assertEqual(self.page.evaluate('[picks,submits]'), [1, 0])

    def test_shell_without_a_router_stays_on_broker_navigation(self):
        self.docs[SHELL] = HEADER + EMPTY
        self.page.goto(SHELL)
        adapter = self.adapter(URL)
        with patch.dict(os.environ, PHASEB_WARM_SPA_SHELL='1'), patch.object(
                self.driver, 'goto', wraps=self.driver.goto) as goto:
            leg = adapter.prepare_leg(URL, **ARGS)
        goto.assert_called_once_with(URL)
        self.assertTrue(leg.ready, leg.reason)
        self.assertEqual(self.page.evaluate('[picks,submits]'), [1, 0])

    def test_route_access_denial_wins_over_rendered_prices(self):
        for status in (401, 403, 429):
            with self.subTest(status=status):
                adapter = self.shell()
                event = {'sessionId': 'offline', 'method': 'Network.responseReceived',
                         'params': {'type': 'Fetch', 'response': {'status': status}}}
                with patch.object(self.driver, '_client', Mock(drain_events=Mock(side_effect=[[], [event]]))):
                    leg = self.warm(adapter)
                self.assertFalse(leg.ready)
                self.assertEqual(self.page.evaluate('[routes,picks,submits]'), [1, 0, 0])

    def test_denial_arriving_during_hover_vetoes_press(self):
        send = self.driver._send
        for status in (401, 403, 429):
            with self.subTest(status=status):
                adapter = self.shell()
                seen = []

                def inject(method, params=None, **kw):
                    result = send(method, params, **kw)
                    if method == 'Input.dispatchMouseEvent':
                        seen.append(params['type'])
                        if params['type'] == 'mouseMoved':
                            self.driver.events.append({'method': 'Network.responseReceived',
                                                       'params': {'type': 'XHR', 'response': {'status': status}}})
                    return result

                with patch.object(self.driver, '_send', inject):
                    self.assertFalse(self.warm(adapter).ready)
                self.assertEqual(seen, ['mouseMoved'])
                self.assertEqual(self.page.evaluate('[picks,submits]'), [0, 0])

    def test_same_document_round_trip_cannot_clear_replacement(self):
        adapter = self.shell()
        leg = self.warm(adapter)
        self.assertTrue(leg.ready, leg.reason)
        self.page.evaluate("""() => {
            const url = location.href, ticket = document.querySelector('aside');
            history.pushState({}, '', '/other');
            ticket.replaceWith(ticket.cloneNode(true));
            history.replaceState({}, '', url);
        }""")
        self.assertFalse(adapter.clear_prepared_leg(leg))
        self.assertFalse(adapter.clear_prepared_leg(leg))
        self.assertEqual(self.page.locator('input').count(), 1)
        self.assertEqual(self.page.evaluate('[picks,submits]'), [1, 0])

    def test_gate_before_or_during_route_never_reloads_or_picks(self):
        for gate in ('<input type=password>', '<div class="g-recaptcha"></div>',
                     '<div id="cf-challenge-running"></div>', '<div class="maintenance-page">Off</div>',
                     '<div class="geo-block">Off</div>', '<div class="login-wall">Off</div>'):
            for before in (True, False):
                with self.subTest(gate=gate, before=before):
                    adapter = self.shell(before=HEADER + EMPTY + gate) if before else self.shell(SPORT_HTML + gate)
                    self.assertFalse(self.warm(adapter).ready)
                    self.assertEqual(self.page.evaluate('[routes,picks,submits]'), [0 if before else 1, 0, 0])

    def test_wrong_document_route_fixture_price_and_unsafe_control(self):
        for html, after in (
                (SPORT_HTML, "history.replaceState({}, '', location.href.replace('futbal', 'iny'))"),
                (SPORT_HTML.replace('||123', '||9123'), ''),
                (SPORT_HTML.replace('2.10', '1.99'), ''),
                (SPORT_HTML.replace('type=button data-id', 'type=submit data-id'), '')):
            with self.subTest(after=after, detail=html[:100]):
                adapter = self.shell(html, after=after)
                leg = self.warm(adapter)
                self.assertFalse(leg.ready)
                self.assertEqual(self.page.evaluate('[picks,submits]'), [0, 0])

    def test_slow_initial_hydration_does_not_reload_or_pick_early(self):
        adapter = self.shell(HEADER + EMPTY, after=f"""
            for (const ms of [1390, 2170])
                setTimeout(() => history.replaceState({{}}, '', location.href), ms);
            setTimeout(() => document.body.innerHTML = {json.dumps(SPORT_HTML)}, 4550);
        """)
        leg = self.warm(adapter)
        self.assertTrue(leg.ready, leg.reason)
        self.assertEqual(self.page.evaluate('[routes,picks,submits]'), [1, 1, 0])
        self.assertTrue(adapter.clear_prepared_leg(leg))

    def test_delayed_detail_uses_the_rendered_selection_not_shell_odds(self):
        menu = ('<div class="ClientMenu-styled__Avatar">Profil</div>'
                '<a href="/moj-ucet/vlozit-peniaze">Vložiť</a>')
        detail = SPORT_HTML.replace(HEADER, menu)
        adapter = self.shell(menu + EMPTY, before=menu + EMPTY,
                             after=f'setTimeout(() => document.body.innerHTML = {json.dumps(detail)}, 30)')
        with patch.object(self.driver, 'outer_html', wraps=self.driver.outer_html) as html:
            leg = self.warm(adapter)
        self.assertTrue(leg.ready, leg.reason)
        self.assertTrue(all(call.args[0] for call in html.call_args_list))
        self.assertEqual(self.page.evaluate('[routes,picks,submits]'), [1, 1, 0])

    def test_reloaded_identical_detail_cannot_clear_replacement_ticket(self):
        adapter = self.shell()
        leg = self.warm(adapter)
        self.assertTrue(leg.ready, leg.reason)
        self.docs[URL] = self.page.content()
        self.page.reload()
        self.assertFalse(adapter.clear_prepared_leg(leg))
        self.assertEqual(self.page.locator('input').count(), 1)
        self.assertEqual(self.page.evaluate('[picks,submits]'), [0, 0])

    def test_blur_must_not_change_identity_or_proofs(self):
        for change in ("history.replaceState({}, '', location.href.replace('futbal','iny'))",
                       "let u=location.href;history.pushState({},'', '/away');history.pushState({},'',u)",
                       "document.querySelector('header').remove()", "this.value='6'",
                       "this.nextElementSibling.textContent='9.00 EUR'",
                       "this.previousElementSibling.dataset.atid='oppRow||789||456||1.90||123'",
                       f"this.previousElementSibling.innerHTML='Alpha - Beta<br>{MARKET} iný: Alpha<br>2.10'"):
            with self.subTest(change=change):
                adapter = self.shell(SPORT_HTML.replace('<input ', f'<input onblur="{change}" '))
                leg = self.warm(adapter)
                self.assertFalse(leg.ready)
                self.assertEqual(self.page.evaluate('[routes,picks,submits]'), [1, 1, 0])

    def test_invalid_stake_never_routes(self):
        adapter = self.shell()
        self.assertEqual(self.warm(adapter, stake_eur=0).status, AdapterPrepareStatus.INVALID_STAKE)
        self.assertEqual(self.page.evaluate('[routes,picks,submits]'), [0, 0, 0])
