"""Cold Niké keepalive: one synthetic document, no browser or network."""
import unittest
from unittest.mock import Mock, patch

from . import relogin


GUEST = 'button[data-atid="header-login-button"]'
USERNAME = 'header[data-atid="header-container"] [data-atid="infobox-username"]'


class TestColdKeepalive(unittest.TestCase):
    def probe(self, *, auth_at_ms=None, keep_guest=False, status=200, twofa=False, header_flag=None):
        driver = Mock(spec=['goto', 'url', 'query_all', 'eval_json_readonly', 'wait_ms'])
        driver.url = relogin.DEFAULT_BOOKMAKER_SESSION_URLS['NikeSK']
        driver.goto.return_value = {'status': status, 'url': driver.url}
        driver.eval_json_readonly.return_value = {'gateKind': None, 'gateReason': 'ok'}
        node = Mock(spec=['is_visible', 'get_attribute'])
        node.is_visible.return_value = True
        node.get_attribute.return_value = None
        header = Mock(spec=['is_visible', 'get_attribute'])
        header.is_visible.return_value = True
        header.get_attribute.side_effect = (
            header_flag if isinstance(header_flag, Exception) else {'data-logged-in': header_flag}.get
        )
        elapsed = 0

        def wait(ms):
            nonlocal elapsed
            self.assertGreater(ms, 0)
            elapsed += ms
            self.assertLessEqual(elapsed, 2200, 'keepalive exceeded settle window plus one poll')

        def query(selector):
            authenticated = auth_at_ms is not None and elapsed >= auth_at_ms
            if selector in ('header', relogin.NIKE_HEADER_CONTAINER):
                return [header]
            visible = set()
            if not authenticated or keep_guest:
                visible.add(GUEST)
            if authenticated:
                visible.add(USERNAME)
            if twofa:
                visible.add('input[autocomplete="one-time-code"]')
            return [node] if selector in visible else []

        driver.wait_ms.side_effect = wait
        driver.query_all.side_effect = query
        with patch.object(relogin.time, 'monotonic', lambda: elapsed / 1000):
            report = relogin.run_session_keepalive(driver, 'NikeSK', settle_sec=2.0)
        driver.goto.assert_called_once()
        return report

    def test_guest_replaced_by_username_after_700_ms(self):
        report = self.probe(auth_at_ms=700)
        self.assertEqual(report['status'], 'logged_in')
        self.assertTrue(report['logged_in'])
        self.assertFalse(report['guest_detected'] or report['needs_attention'])

    def test_stable_guest(self):
        report = self.probe()
        self.assertEqual(report['status'], 'logged_out')
        self.assertTrue(report['guest_detected'])
        self.assertFalse(report['logged_in'] or report['needs_attention'])

    def test_persistent_conflict_is_inconclusive(self):
        report = self.probe(auth_at_ms=0, keep_guest=True)
        self.assertEqual(report['status'], 'needs_attention')
        self.assertTrue(report['needs_attention'])
        self.assertFalse(report['logged_in'] or report['guest_detected'])

    def test_denied_or_unreadable_header_cannot_prove_login_or_guest(self):
        for flag in ('false', RuntimeError()):
            for auth_at_ms in (0, None):
                with self.subTest(unreadable=isinstance(flag, Exception), username=auth_at_ms is not None):
                    report = self.probe(auth_at_ms=auth_at_ms, header_flag=flag)
                    self.assertEqual(report['attention_reason'], 'conflicting_session')
                    self.assertTrue(report['needs_attention'])
                    self.assertFalse(report['logged_in'] or report['guest_detected'])
                    self.assertTrue(report['balance_minor'] is None)

    def test_blocking_gate_overrides_username(self):
        for status, gate in ((403, 'http_403_forbidden'), (200, 'challenge_2fa')):
            with self.subTest(gate=gate):
                report = self.probe(auth_at_ms=0, status=status, twofa=status == 200)
                self.assertEqual(report['gate_kind'], gate)
                self.assertTrue(report['gate_blocked'])
                self.assertFalse(report['logged_in'])
