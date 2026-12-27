"""REL-XY-17: refusals only. No account, external network or persistent profile."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import shlex
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from .. import tests_pilot_session_resilience as sessions
from . import relogin


class TestSessionStops(unittest.TestCase):
    def setUp(self):
        self.driver = Mock(spec=['goto', 'url', 'query_all', 'eval_json_readonly', 'wait_ms', '_send'])
        self.driver.url = relogin.DEFAULT_BOOKMAKER_SESSION_URLS['NikeSK']
        self.driver.goto.return_value = {'status': 200, 'url': self.driver.url}
        self.driver.eval_json_readonly.return_value = {'gateKind': None, 'gateReason': 'ok'}
        self.visible = {relogin.NIKE_HEADER_CONTAINER, relogin.NIKE_POSITIVE_AUTH_SELECTORS[0]}
        self.driver.query_all.side_effect = lambda sel: [Mock()] if sel in self.visible else []

    def test_logout_rg_never_reaches_autofill(self):
        self.driver.url += "logout-rg"
        self.refused("logout_rg")

    def test_intermediate_logout_rg_keeps_its_reason_after_redirect(self):
        nav = {"status": 200, "url": self.driver.url,
               "redirect_chain": [{"status": 302, "url": self.driver.url, "location": "/logout-rg"}]}
        result = relogin.inspect_session_dom(self.driver, "NikeSK", nav)
        self.assertTrue(result["gate_blocked"])
        self.assertEqual(result["reason"], "logout_rg")
        self.assertFalse(result["logged_in"])

    def refused(self, reason=None):
        result = relogin.run_autofill_relogin(self.driver, 'NikeSK')
        self.assertTrue(result['manual_vnc_required'])
        self.assertFalse(result['logged_in'])
        self.assertEqual(result['submit_clicks'], 0)
        if reason:
            self.assertEqual(result['attention_reason'], reason)
        self.driver._send.assert_not_called()

    def test_bad_runtime_never_authenticates(self):
        for value in (None, {}, {'gateKind': None}, {'gateReason': 'ok'}, {'gateKind': False, 'gateReason': 'ok'}):
            with self.subTest(value=value):
                self.driver.eval_json_readonly.return_value = value
                self.refused()
        self.driver.eval_json_readonly.side_effect = TimeoutError
        self.refused()

    def test_conflicting_session_is_not_a_guest(self):
        self.visible.add(relogin.NIKE_LOGIN_TRIGGER_SELECTORS[0])
        self.refused()
        report = relogin.run_session_keepalive(self.driver, 'NikeSK')
        self.assertTrue(report['needs_attention'])
        self.assertFalse(report['guest_detected'])

    def test_gate_precedes_authenticated_and_ambiguous_headers(self):
        for sel, reason in ((relogin.TWOFA_SELECTORS[0], 'challenge_2fa'),
                            (relogin.WAF_SELECTORS[0], 'waf_blocked'),
                            (relogin.CAPTCHA_SELECTORS[0], 'captcha')):
            self.visible.add(sel)
            self.refused(reason)
            self.visible.remove(sel)
        self.driver.eval_json_readonly.return_value = {'gateKind': 'geo_block', 'gateReason': 'geo_block:test'}
        self.refused('geo_block')
        self.driver.goto.return_value['status'] = 403
        self.refused('http_403_forbidden')

    def test_timeout_after_press_is_never_retried(self):
        self.visible = {relogin.NIKE_HEADER_CONTAINER, relogin.NIKE_LOGIN_TRIGGER_SELECTORS[0],
                        'input[type="password"]'}
        self.driver._client = Mock()
        self.driver.eval_json_readonly.side_effect = lambda expr: (
            {'hasForm': True, 'userFilled': True, 'passFilled': True, 'passAutofillPseudo': True}
            if expr == relogin._BOOLEAN_AUTOFILL_CHECK_JS else {'gateKind': None, 'gateReason': 'ok'})
        events = []

        def send(method, params=None):
            if method == 'Runtime.evaluate':
                return {'result': {'type': 'function', 'objectId': 'guard'}}
            if method == 'Runtime.callFunctionOn':
                return {'result': {'value': {'x': 25, 'y': 35}}}
            if method == 'Input.dispatchMouseEvent':
                events.append(params['type'])
                if params['type'] == 'mousePressed':
                    raise TimeoutError
            return {}

        self.driver._send.side_effect = send
        result = relogin.run_autofill_relogin(self.driver, 'NikeSK')
        self.assertTrue(result['manual_vnc_required'])
        self.assertEqual(result['attention_reason'], 'dispatch_uncertain')
        self.assertEqual(result['submit_clicks'], 1)
        self.assertEqual(events, ['mouseMoved', 'mousePressed'])

    def test_foreign_redirect_and_http_failure(self):
        self.driver.goto.return_value['redirect_chain'] = [{'location': 'https://other.invalid/login'}]
        self.refused()
        self.driver.goto.return_value = {'status': 400, 'url': self.driver.url}
        self.refused()


@unittest.skipUnless(sessions._find_chrome_bin(), 'offline Chromium unavailable')
class TestBlockedForm(unittest.TestCase):
    def test_never_posts_or_clicks_an_unverified_target(self):
        # Reuse the original offline CLI contract with a disposable loopback-only server.
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path != '/nike':
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.end_headers()
                self.wfile.write(self.server.html.encode())

            def do_POST(self):
                self.server.posts.append(self.path)
                self.send_error(400)

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.addCleanup(server.server_close)
        server.posts = []
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        fixture = sessions.TestOfflineChromiumSessionResilienceE2E()
        fixture.port = server.server_port
        fixture.chrome_bin = sessions._find_chrome_bin()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        # Exercise the form guards independently of the test host's /proc load.
        env = self.enterContext(patch.dict(os.environ))
        env.pop('PHASE_B_KEEPALIVE_CPU_PSI_MAX_AVG10', None)
        env.pop('PHASE_B_RO_MEM_MIN_GIB', None)
        psi = root / 'psi'
        meminfo = root / 'meminfo'
        psi.write_text('some avg10=12.40 avg60=10.00 avg300=9.00 total=1\n')
        meminfo.write_text('MemTotal: 32768000 kB\nMemAvailable: 16777216 kB\n')
        if sys.platform == 'darwin':
            # A fresh profile alone does not isolate Chrome from the macOS Keychain.
            launcher = root / 'chrome'
            launcher.write_text(f'#!/bin/sh\nexec {shlex.quote(fixture.chrome_bin)} --use-mock-keychain "$@"\n')
            launcher.chmod(0o700)
            fixture.chrome_bin = str(launcher)

        button = '<button type="submit" data-atid="login-submit-btn">Prihlásiť</button>'
        fields = ('<input autocomplete="username"><input type="password" autocomplete="current-password">'
                  '<script>for(const i of document.querySelectorAll("input")) i.value="x";</script>')
        for case, inside, outside in (
            ('unbound', fields, '<form method="post">' + button + '</form>'),
            ('generic', fields + '<button type="submit">Login</button>', ''),
            ('duplicate', fields + button + button, ''),
            ('ambiguous', fields + '<input autocomplete="username">' + button, ''),
            ('other_action', fields + button.replace('<button', '<button formaction="/other"'), ''),
            ('covered_input', fields + button, '<div style="position:fixed;left:0;top:0;width:170px;height:120px"></div>'),
            ('covered', fields + button, '<div style="position:fixed;inset:0"></div>'),
            ('moved', fields + button.replace('<button', '<button onmouseenter="this.style.marginTop=\'70px\'"'), ''),
            ('replaced', fields + button.replace('<button', '<button onmouseenter="this.replaceWith(this.cloneNode(true))"'), ''),
            ('otp_hover', fields + button.replace('<button', '<button onmouseenter="document.getElementById(\'otp\').hidden=false"'),
             '<input hidden id="otp" autocomplete="one-time-code">'),
        ):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                server.html = ('<header data-atid="header-container"><button data-atid="header-login-button">Login</button></header>'
                               '<form method="post" action="/login">' + inside + '</form>' + outside +
                               '<script>document.onmousedown=()=>navigator.sendBeacon("/pressed");</script>')
                rc, result, _, _ = fixture._run_cli(
                    action='relogin', bookmaker='NikeSK', path='/nike',
                    profile_dir=Path(tmp) / 'profile', lock_file=Path(tmp) / 'lock',
                    cpu_psi_path=psi, meminfo_path=meminfo,
                )
                self.assertEqual(rc, 0)
                self.assertTrue(result['manual_vnc_required'])
                self.assertEqual(result['submit_clicks'], 0)
                self.assertEqual(server.posts, [])
                if case == 'otp_hover':
                    self.assertEqual(result['attention_reason'], 'challenge_2fa')
