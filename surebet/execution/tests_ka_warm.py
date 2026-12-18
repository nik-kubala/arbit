"""Offline Niké header hydration through the real no-attempt exec broker."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from .adapters.base import AnomalyCode, SessionHealthResult, SessionHealthStatus
from .readers.models import AccessGateKind
from .tests_pilot_warm_parallel import EXEC_BROKER, _FakeWarmDriver


class _Visible:
    def is_visible(self):
        return True


class _HeaderDriver(_FakeWarmDriver):
    def __init__(self, scenario):
        super().__init__('NikeSK')
        self.scenario = scenario
        self.ms = 0

    def goto(self, url, *, timeout_ms=25000):
        nav = super().goto(url, timeout_ms=timeout_ms)
        if self.scenario == '403':
            nav.to_response_meta = lambda: {'url': url, 'status': 403}
        return nav

    def wait_ms(self, ms):
        self.ms += ms
        if self.ms > 30000:
            raise AssertionError('unbounded header wait')

    def query_all(self, selector):
        authenticated = self.scenario != 'guest' and self.ms >= 700
        if selector == 'button[data-atid="header-login-button"]':
            visible = self.scenario == 'overlap' or not authenticated
        elif selector in ('header[data-atid="header-container"] [data-atid="infobox-username"]',
                          '[data-atid="infobox-username"]'):
            visible = self.scenario == 'overlap' or authenticated
        else:
            visible = False
        return [_Visible()] if visible else []


class _HealthAdapter:
    def __init__(self, driver):
        self.driver = driver
        self.calls = 0

    def check_session_health(self, *, response_meta=None, audit=None, leg=None):
        self.calls += 1
        gate = AccessGateKind.NONE
        if self.calls == 1 and self.driver.scenario in ('403', '2fa'):
            status = SessionHealthStatus.NEEDS_ATTENTION
            if self.driver.scenario == '403':
                gate = AccessGateKind.HTTP_403_FORBIDDEN
                anomaly = AnomalyCode.ACCESS_DENIED_WAF
            else:
                anomaly = AnomalyCode.CHALLENGE_2FA_CAPTCHA
            detail = anomaly.value
        elif self.driver.query_all('button[data-atid="header-login-button"]'):
            # Like the adapter, guest evidence wins before username lookup.
            status = SessionHealthStatus.LOGGED_OUT
            anomaly = AnomalyCode.LOGGED_OUT
            detail = 'logged_out_selector:button[data-atid="header-login-button"]'
        else:
            status = SessionHealthStatus.LOGGED_IN
            anomaly = AnomalyCode.NONE
            detail = 'logged_in'
        logged_in = status == SessionHealthStatus.LOGGED_IN
        return SessionHealthResult(bookmaker='NikeSK', status=status, healthy=logged_in,
                                   logged_in=logged_in, needs_attention=status == SessionHealthStatus.NEEDS_ATTENTION,
                                   checked_at=1000 + self.driver.ms / 1000, gate=gate,
                                   anomaly_code=anomaly, detail=detail)


class TestNikeWarmHealth(unittest.TestCase):
    def check_header(self, scenario, expected):
        driver = _HeaderDriver(scenario)
        adapter = _HealthAdapter(driver)
        pool = Mock(spec=['warm_status', 'acquire_slot_adapter', 'park_slot'])
        pool.acquire_slot_adapter.return_value = (adapter, driver, 'warm', 0.0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            handler = EXEC_BROKER.ExecBrokerHandler(
                audit_dir=root / 'audit', profiles_dir=root / 'unused', proxy_config=root / 'unused',
                lock_file=root / 'probe.lock', browser_manager=pool, env={'PHASE_B_LIVE_EXECUTION': '0'},
            )
            result = handler.handle({'op': 'check_session_health', 'bookmaker': 'NikeSK'})
        self.assertTrue(result['ok'], result)
        self.assertEqual(len(driver.goto_urls), 1)
        health = result['health']
        self.assertEqual(health['status'], expected)
        self.assertEqual(health['logged_in'], expected == 'logged_in')
        self.assertEqual(health['healthy'], expected == 'logged_in')
        self.assertEqual(health['needs_attention'], expected == 'needs_attention')
        return driver, adapter

    def test_guest_hydrates_in_same_document(self):
        driver, _ = self.check_header('delayed', 'logged_in')
        self.assertGreaterEqual(driver.ms, 700)

    def test_stable_guest(self):
        self.check_header('guest', 'logged_out')

    def test_persistent_conflicting_header(self):
        self.check_header('overlap', 'needs_attention')

    def test_first_gate_is_terminal(self):
        for gate in ('403', '2fa'):
            with self.subTest(gate=gate):
                _, adapter = self.check_header(gate, 'needs_attention')
                self.assertEqual(adapter.calls, 1)
