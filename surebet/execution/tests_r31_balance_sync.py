"""Offline unit tests for R31 balance extraction, sync, and audit privacy hardening."""
from __future__ import annotations

import importlib.machinery
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

from surebet.execution.adapters.base import (
    ActiveSelectorMap,
    BaseBrowserExecutionAdapter,
    SessionHealthStatus,
)
from surebet.execution.adapters.driver import ActiveCdpPageDriver, BoundingBox
from surebet.execution.adapters.monacobet import MONACOBET_BALANCE_SELECTORS, MonacoBetDryRunAdapter
from surebet.execution.adapters.tipos import (
    TIPOS_BALANCE_SELECTORS,
    TiposDryRunAdapter,
    _extract_strict_eur_cents,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SESSION_PROBE_PATH = REPO_ROOT / "deploy" / "phase-b" / "readonly-pilot" / "bin" / "phaseb-session-probe"
EXEC_BROKER_PATH = REPO_ROOT / "deploy" / "phase-b" / "pilot-broker" / "phaseb-exec-broker"


def _load_script(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


PROBE = _load_script("phaseb_session_probe_r31", SESSION_PROBE_PATH)
BROKER = _load_script("phaseb_exec_broker_r31", EXEC_BROKER_PATH)


class _El:
    def __init__(
        self,
        text: str = "",
        *,
        visible: bool = True,
        enabled: bool = True,
        attrs: dict[str, str] | None = None,
        raise_on_text: Exception | None = None,
    ) -> None:
        self._text = text
        self._visible = visible
        self._enabled = enabled
        self._attrs = dict(attrs or {})
        self._raise_on_text = raise_on_text

    def is_visible(self) -> bool:
        return self._visible

    def is_enabled(self) -> bool:
        return self._enabled

    def is_disabled(self) -> bool:
        return not self._enabled

    def get_attribute(self, name: str):
        return self._attrs.get(name)

    def inner_text(self) -> str:
        if self._raise_on_text is not None:
            raise self._raise_on_text
        return self._text

    def text_content(self) -> str:
        return self.inner_text()

    def outer_html(self) -> str:
        return "<div></div>"

    def bounding_box(self) -> BoundingBox:
        return BoundingBox(0.0, 0.0, 100.0, 24.0)

    def query_all(self, selector: str):
        del selector
        return []


class _Locator:
    def __init__(self, nodes) -> None:
        self._nodes = list(nodes)

    def count(self) -> int:
        return len(self._nodes)

    def nth(self, idx: int) -> "_Locator":
        return _Locator([self._nodes[idx]]) if 0 <= idx < len(self._nodes) else _Locator([])

    @property
    def first(self) -> "_Locator":
        return self.nth(0)

    def is_visible(self) -> bool:
        return bool(self._nodes) and self._nodes[0].is_visible()

    def inner_text(self) -> str:
        return self._nodes[0].inner_text() if self._nodes else ""

    def get_attribute(self, name: str):
        return self._nodes[0].get_attribute(name) if self._nodes else None

    def session_identity(self):
        return id(self._nodes[0])

    def query_all(self, selector):
        return [_Locator([node]) for node in self._nodes[0].query_all(selector)]

    def is_disabled(self) -> bool:
        return bool(self._nodes) and self._nodes[0].is_disabled()


class _RoView:
    def __init__(self, url: str, elements: dict[str, list[_El]], title_text: str = "") -> None:
        self.url = url
        self._elements = elements
        self._title = title_text
        self.frames = []

    def title(self) -> str:
        return self._title

    def locator(self, selector: str) -> _Locator:
        nodes: list[_El] = []
        for part in selector.split(","):
            nodes.extend(self._elements.get(part.strip(), ()))
        return _Locator(nodes)


class _CdpClient:
    def __init__(self, targets: list[dict] | None = None) -> None:
        self.targets = list(targets or [])
        self._seq = 0

    def send(self, method: str, params=None, *, session_id=None, timeout=None):
        del params, session_id, timeout
        if method == "Target.getTargets":
            return {"targetInfos": list(self.targets)}
        if method == "Target.attachToTarget":
            self._seq += 1
            return {"sessionId": f"oopif-{self._seq}"}
        return {}


class _FakeCdpDriver(ActiveCdpPageDriver):
    def __init__(
        self,
        url: str,
        elements: dict[str, list[_El]] | None = None,
        *,
        title_text: str = "",
        client: _CdpClient | None = None,
        query_errors: set[str] | None = None,
    ) -> None:
        self._url = url
        self._elements = dict(elements or {})
        self._title = title_text
        self._client = client or _CdpClient()
        self._query_errors = set(query_errors or ())

    @property
    def url(self) -> str:
        return self._url

    def title(self) -> str:
        return self._title

    def query_all(self, selector: str):
        if selector in self._query_errors:
            raise RuntimeError(f"query failed: {selector}")
        if selector in self._elements:
            return list(self._elements[selector])
        out: list[_El] = []
        for part in selector.split(","):
            key = part.strip()
            if key in self._query_errors:
                raise RuntimeError(f"query failed: {key}")
            out.extend(self._elements.get(key, ()))
        return out

    def outer_html(self, selector: str | None = None) -> str:
        del selector
        return "<header></header>"

    def screenshot(self, *, full_page: bool = False) -> bytes:
        del full_page
        return b""

    def wait_ms(self, ms: int) -> None:
        del ms

    def readonly_page_view(self):
        return _RoView(self._url, self._elements, self._title)

    def _send(self, method: str, params=None, *, timeout=None):
        del method, params, timeout
        return {}


class _RecordingAudit:
    def __init__(self) -> None:
        self.steps: list[dict] = []

    def record_step(self, **kwargs):
        self.steps.append(dict(kwargs))
        return len(self.steps)


class _StubWrapperAdapter:
    def __init__(self, wrapper_val):
        self._wrapper_val = wrapper_val

    def _wrapper(self):
        return self._wrapper_val


class TestStrictEurParsing(unittest.TestCase):
    def test_valid_and_invalid_eur_amounts_across_all_parsers(self) -> None:
        valid = (
            ("42,50 €", 4250),
            ("42.50 EUR", 4250),
            ("42,5 €", 4250),
            ("100 €", 10000),
            ("0,00 €", 0),
            ("1 234,56 €", 123456),
            ("1\u00a0234,56\u00a0€", 123456),
            ("1.234,56 €", 123456),
            ("1,234.56 EUR", 123456),
            ("€ 19.75", 1975),
            ("EUR\u00a088,20", 8820),
            ("123 b. 55,00 €", 5500),
        )
        invalid = (
            "",
            "123 b.",
            "1 234 b.",
            "EUR 123 b.",
            "2.15",
            "12,50",
            "100 euro",
            "-12,50 €",
            "\u221212,50 €",
            "- 12,50 €",
            "-€12,50",
            "€-12,50",
            "EUR -12.50",
            "Zostatok: -12,50 €",
            "12.3456 €",
            "1.234.56 €",
            "1,234,56 €",
        )
        for text, expected in valid:
            with self.subTest(valid=text):
                self.assertEqual(PROBE._parse_eur_balance_from_text(text)[0], expected)
                self.assertEqual(_extract_strict_eur_cents(text), expected)
                drv = _FakeCdpDriver(
                    "https://sport.synottip.sk/",
                    {BROKER._TIER23_SHELL_BALANCE_SELECTORS["Synottip"][0]: [_El(text)]},
                )
                self.assertEqual(BROKER._extract_shell_balance_minor("Synottip", drv), expected)

        for text in invalid:
            with self.subTest(invalid=text):
                self.assertIsNone(PROBE._parse_eur_balance_from_text(text)[0])
                self.assertIsNone(_extract_strict_eur_cents(text))
                drv = _FakeCdpDriver(
                    "https://sport.synottip.sk/",
                    {BROKER._TIER23_SHELL_BALANCE_SELECTORS["Synottip"][0]: [_El(text)]},
                )
                self.assertIsNone(BROKER._extract_shell_balance_minor("Synottip", drv))


class TestExecBrokerShellBalance(unittest.TestCase):
    def test_synottip_stake_tipsport_balance_only_when_logged_in(self) -> None:
        syn_bal = BROKER._TIER23_SHELL_BALANCE_SELECTORS["Synottip"][0]
        syn_drv = _FakeCdpDriver(
            "https://sport.synottip.sk/",
            {
                syn_bal: [_El("123 b. 45,60 €")],
                'a[data-test-role="menu__toggle menu__toggle--player"]': [_El("Môj účet")],
                'a[data-test-role="header--deposit"]': [_El("Vklad")],
            },
        )
        # Wrapper True branch
        r_syn_w = BROKER._check_tier23_shell_session_health("Synottip", syn_drv, _StubWrapperAdapter((True,)), {"status": 200})
        self.assertEqual(r_syn_w.status, SessionHealthStatus.LOGGED_IN)
        self.assertEqual(r_syn_w.balance_minor, 4560)
        self.assertIsNone(r_syn_w.balance_text)
        # Account + deposit branch
        r_syn_a = BROKER._check_tier23_shell_session_health("Synottip", syn_drv, _StubWrapperAdapter(None), {"status": 200})
        self.assertEqual(r_syn_a.status, SessionHealthStatus.LOGGED_IN)
        self.assertEqual(r_syn_a.balance_minor, 4560)
        # Bonus points only -> balance_minor None, still LOGGED_IN
        syn_pts_drv = _FakeCdpDriver(
            "https://sport.synottip.sk/",
            {
                syn_bal: [_El("123 b.")],
                'a[data-test-role="menu__toggle menu__toggle--player"]': [_El("Môj účet")],
                'a[data-test-role="header--deposit"]': [_El("Vklad")],
            },
        )
        r_syn_pts = BROKER._check_tier23_shell_session_health("Synottip", syn_pts_drv, _StubWrapperAdapter(None), {"status": 200})
        self.assertEqual(r_syn_pts.status, SessionHealthStatus.LOGGED_IN)
        self.assertIsNone(r_syn_pts.balance_minor)
        # Guest -> balance_minor None
        syn_out = _FakeCdpDriver(
            "https://sport.synottip.sk/",
            {
                syn_bal: [_El("45,60 €")],
                '[data-test-role="login"]': [_El("Prihlásiť")],
            },
        )
        conflict = BROKER._check_tier23_shell_session_health(
            "Synottip", syn_out, _StubWrapperAdapter((True,)), {"status": 200})
        self.assertEqual(conflict.status, SessionHealthStatus.NEEDS_ATTENTION)
        self.assertEqual(conflict.attention_reason, "conflicting_session")
        self.assertIsNone(conflict.balance_minor)
        r_syn_out = BROKER._check_tier23_shell_session_health("Synottip", syn_out, _StubWrapperAdapter((False,)), {"status": 200})
        self.assertEqual(r_syn_out.status, SessionHealthStatus.LOGGED_OUT)
        self.assertIsNone(r_syn_out.balance_minor)

        # Stake
        stake_bal = BROKER._TIER23_SHELL_BALANCE_SELECTORS["Stake"][0]
        stake_drv = _FakeCdpDriver("https://stake.com/", {stake_bal: [_El("€ 1\u00a0002.25")]})
        r_stake = BROKER._check_tier23_shell_session_health("Stake", stake_drv, _StubWrapperAdapter(None), {"status": 200})
        self.assertEqual(r_stake.status, SessionHealthStatus.LOGGED_IN)
        self.assertEqual(r_stake.balance_minor, 100225)
        self.assertIsNone(r_stake.balance_text)
        # Stake HTTP 403 -> NEEDS_ATTENTION, balance None
        r_stake_403 = BROKER._check_tier23_shell_session_health("Stake", stake_drv, _StubWrapperAdapter(None), {"status": 403})
        self.assertEqual(r_stake_403.status, SessionHealthStatus.NEEDS_ATTENTION)
        self.assertIsNone(r_stake_403.balance_minor)

        # TipsportSK + selector exception does not break LOGGED_IN
        ts_bal = BROKER._TIER23_SHELL_BALANCE_SELECTORS["TipsportSK"][0]
        ts_drv = _FakeCdpDriver(
            "https://www.tipsport.sk/",
            {
                'a[href*="odhlas" i]': [_El("Odhlásiť sa")],
                ts_bal: [_El("77,40 €")],
            },
        )
        r_ts = BROKER._check_tier23_shell_session_health("TipsportSK", ts_drv, _StubWrapperAdapter(None), {"status": 200})
        self.assertEqual(r_ts.status, SessionHealthStatus.LOGGED_IN)
        self.assertEqual(r_ts.balance_minor, 7740)
        self.assertIsNone(r_ts.balance_text)
        self.assertNotIn("77", r_ts.detail)

        ts_err = _FakeCdpDriver(
            "https://www.tipsport.sk/",
            {
                'a[href*="odhlas" i]': [_El("Odhlásiť sa")],
                ts_bal: [_El("77,40 €", raise_on_text=RuntimeError("boom"))],
            },
            query_errors={BROKER._TIER23_SHELL_BALANCE_SELECTORS["TipsportSK"][1]},
        )
        r_ts_err = BROKER._check_tier23_shell_session_health("TipsportSK", ts_err, _StubWrapperAdapter(None), {"status": 200})
        self.assertEqual(r_ts_err.status, SessionHealthStatus.LOGGED_IN)
        self.assertIsNone(r_ts_err.balance_minor)


class TestTiposAndMonacoDryRunBalances(unittest.TestCase):
    def test_tipos_dry_run_balance_strict_and_no_raw_text(self) -> None:
        drv = _FakeCdpDriver(
            "https://tipkurz.etipos.sk/",
            {
                TIPOS_BALANCE_SELECTORS[0]: [_El("TestUser 1 234,50 €")],
            },
        )
        adapter = TiposDryRunAdapter(drv)
        with patch.object(adapter, "_wrapper", return_value=(True, False, None)):
            # A broad header selector cannot distinguish a name from a promotion.
            self.assertTrue(adapter._read_logged_in_and_balance() == (True, None, None, ".ticket-main-wrapper"))
            cell, = drv.query_all(TIPOS_BALANCE_SELECTORS[0])
            cell._text = cell._text.replace("TestUser ", "TestUser · Zostatok: ")
            self.assertTrue(adapter._read_logged_in_and_balance() == (True, None, None, ".ticket-main-wrapper"))
            cell._text = cell._text.removeprefix("TestUser · ")
            logged_in, bal_minor, bal_text, sel = adapter._read_logged_in_and_balance()
        self.assertTrue(logged_in)
        self.assertEqual(bal_minor, 123450)
        self.assertIsNone(bal_text)
        self.assertEqual(sel, ".ticket-main-wrapper")

        # Logged out -> (False, None, None, None)
        with patch.object(adapter, "_wrapper", return_value=(False, False, None)):
            self.assertEqual(adapter._read_logged_in_and_balance(), (False, None, None, None))

        # Missing balance / error / bare odds -> still logged_in=True, balance_minor=None
        drv_bare = _FakeCdpDriver(
            "https://tipkurz.etipos.sk/",
            {TIPOS_BALANCE_SELECTORS[0]: [_El("2.15")]},
        )
        ad_bare = TiposDryRunAdapter(drv_bare)
        with patch.object(ad_bare, "_wrapper", return_value=(True, False, None)):
            self.assertEqual(ad_bare._read_logged_in_and_balance(), (True, None, None, ".ticket-main-wrapper"))

        drv_err = _FakeCdpDriver(
            "https://tipkurz.etipos.sk/",
            {TIPOS_BALANCE_SELECTORS[0]: [_El("10,00 €", raise_on_text=RuntimeError("stale"))]},
        )
        ad_err = TiposDryRunAdapter(drv_err)
        with patch.object(ad_err, "_wrapper", return_value=(True, False, None)):
            self.assertEqual(ad_err._read_logged_in_and_balance(), (True, None, None, ".ticket-main-wrapper"))

    def test_monacobet_dry_run_reads_top_frame_only_and_no_raw_text(self) -> None:
        portal = "https://kurzy.monacobet.sk/kurzy"
        oopif_url = "https://ibet-monaco.dualsoft.bet/offer/sk"
        client = _CdpClient([{"targetId": "t1", "type": "iframe", "url": oopif_url}])
        top = _FakeCdpDriver(
            portal,
            {
                'a.shf-button[data-test-role="menu__toggle menu__toggle--player"]': [_El("TestUser 64,20 €")],
                'a.shf-button[data-test-role="menu__toggle menu__toggle--player"] .monacobet-icon--user': [_El("")],
                "iframe#dynamicIframe": [_El("")],
            },
            client=client,
        )
        oopif = _FakeCdpDriver(
            oopif_url,
            {
                "ds-ticket .ticket-wrapper": [_El("")],
                MONACOBET_BALANCE_SELECTORS[0]: [_El("999,99 €")],  # must NEVER be read!
            },
            client=client,
        )
        adapter = MonacoBetDryRunAdapter(top)
        with patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif):
            logged_in, minor, text, selector = adapter._read_logged_in_and_balance()
            self.assertTrue(logged_in and minor is None and text is None)
            self.assertIn("monacobet-icon--user", selector)
            cell, = top.query_all(MONACOBET_BALANCE_SELECTORS[-1])
            cell._text = cell._text.replace("TestUser ", "TestUser · Zostatok: ")
            logged_in, minor, text, _ = adapter._read_logged_in_and_balance()
            self.assertTrue(logged_in and minor is None and text is None)
            cell._text = cell._text.removeprefix("TestUser · ")
            logged_in, bal_minor, bal_text, sel = adapter._read_logged_in_and_balance()
        self.assertTrue(logged_in)
        self.assertEqual(bal_minor, 6420)
        self.assertIsNone(bal_text)
        self.assertIn("monacobet-icon--user", sel)

        # Balance only inside iframe -> stays None
        top_no_bal = _FakeCdpDriver(
            portal,
            {
                'a.shf-button[data-test-role="menu__toggle menu__toggle--player"]': [_El("TestUser")],
                'a.shf-button[data-test-role="menu__toggle menu__toggle--player"] .monacobet-icon--user': [_El("")],
                "iframe#dynamicIframe": [_El("")],
            },
            client=client,
        )
        ad_no_bal = MonacoBetDryRunAdapter(top_no_bal)
        with patch("surebet.execution.adapters.monacobet.ActiveCdpPageDriver", return_value=oopif):
            logged_in2, bal_minor2, bal_text2, _ = ad_no_bal._read_logged_in_and_balance()
        self.assertTrue(logged_in2)
        self.assertIsNone(bal_minor2)
        self.assertIsNone(bal_text2)


class TestBaseAuditPrivacyHardening(unittest.TestCase):
    def test_check_login_audit_omits_numeric_balance_and_raw_text(self) -> None:
        selectors = ActiveSelectorMap(
            bookmaker="FortunaSK",
            dom_source="unit-test",
            logged_in_indicators=("#acct",),
            balance_display=("#bal",),
        )
        drv = _FakeCdpDriver(
            "https://www.ifortuna.sk/stavkovanie",
            {
                "#acct": [_El("Account")],
                "#bal": [_El("123,45 €")],
            },
        )
        adapter = BaseBrowserExecutionAdapter(drv, bookmaker="FortunaSK", selectors=selectors)
        audit = _RecordingAudit()
        res = adapter.check_session_health(audit=audit, record_audit=True, observed_at=1000.0)
        self.assertTrue(res.healthy)
        self.assertEqual(res.balance_minor, 12345)
        self.assertEqual(res.balance_text, "123,45 €")
        self.assertEqual(len(audit.steps), 1)
        step = audit.steps[0]
        self.assertEqual(step["action"], "check_login")
        self.assertIsNone(step["element_text"])
        self.assertNotIn("balance_minor", step["meta"])
        self.assertIs(step["meta"]["balance_present"], True)
        meta_blob = str(step["meta"])
        self.assertNotIn("12345", meta_blob)
        self.assertNotIn("123,45", meta_blob)
        self.assertNotIn("123.45", meta_blob)

        # Absent balance sets balance_present=False
        drv_empty = _FakeCdpDriver(
            "https://www.ifortuna.sk/stavkovanie",
            {"#acct": [_El("Account")]},
        )
        ad_empty = BaseBrowserExecutionAdapter(drv_empty, bookmaker="FortunaSK", selectors=selectors)
        audit_empty = _RecordingAudit()
        res_empty = ad_empty.check_session_health(audit=audit_empty, record_audit=True, observed_at=1001.0)
        self.assertTrue(res_empty.healthy)
        self.assertIsNone(res_empty.balance_minor)
        self.assertIsNone(audit_empty.steps[0]["element_text"])
        self.assertNotIn("balance_minor", audit_empty.steps[0]["meta"])
        self.assertIs(audit_empty.steps[0]["meta"]["balance_present"], False)


if __name__ == "__main__":
    unittest.main()
