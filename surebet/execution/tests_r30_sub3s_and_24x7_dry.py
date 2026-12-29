"""R30 Track A tests: atomic CDP batching, Tipos single-JS scan/tab-switch, 24/7 DRY-RUN, warm_sync."""
from __future__ import annotations

from contextlib import ExitStack
from decimal import Decimal
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from surebet.execution import pilot_exec_bridge as bridge
from surebet.execution.adapters import base as adapter_base
from surebet.execution.adapters import tipos as tipos_mod
from surebet.execution.adapters.base import (
    ActiveSelectorMap,
    AnomalyCode,
    BaseBrowserExecutionAdapter,
    SessionHealthStatus,
    _CDP_BETSLIP_LEG_INFO_JS,
    _CDP_STAKE_FIELD_SNAPSHOT_JS,
    _join_safe_css,
    _joined_css_query,
)
from surebet.execution.adapters.driver import (
    ActiveCdpElement,
    ActiveCdpPageDriver,
    BrowserDriverError,
    NavigationResponse,
)
from surebet.execution.adapters.fortuna import FORTUNA_ACTIVE_SELECTORS, FortunaSKAdapter
from surebet.execution.adapters.nike import NIKE_ACTIVE_SELECTORS, NikeSKAdapter
from surebet.execution.adapters.tipos import (
    TIPOS_ACTIVE_SELECTORS,
    TiposDryRunAdapter,
    _READ_GROUP_TABS_META_JS,
    _SCAN_VISIBLE_RATES_JS,
    _TAB_SELECTED_AND_RATES_JS,
    _RATE,
)
from surebet.execution.pilot_contracts import (
    PILOT_ACTIVE_HOURS_SKIP_REASON,
    PILOT_LEG1_BOOKMAKER,
    PILOT_LEG2_BOOKMAKER,
    MockPilotAdapter,
    PilotAttemptStatus,
    PilotPreconditionError,
    PilotSessionStatus,
    SessionHealthResult,
)
from surebet.execution.pilot_store import PilotStore
from surebet.execution.state_machine import PHASE_B_LIVE_EXECUTION_ENV
from surebet.execution.tests_pilot_active_hours import _force_service_day_cutoff
from surebet.execution.tests_pilot_engine import _make_opp, _setup_live_engine, _ts_sk
from surebet.execution.tests_r38_receipts import dispatch_row


class _FallbackEl:
    def __init__(self, *, text="", attrs=None, children=None, visible=True, enabled=True, value=""):
        self._text = text
        self._attrs = {k.lower(): v for k, v in (attrs or {}).items()}
        self._children = dict(children or {})
        self._visible = visible
        self._enabled = enabled
        self._value = value
        self.attr_calls = 0
        self.text_calls = 0
        self.qsa_calls = 0

    def get_attribute(self, name):
        self.attr_calls += 1
        return self._attrs.get(name.lower())

    def inner_text(self):
        self.text_calls += 1
        return self._text

    def text_content(self):
        return self._text

    def input_value(self):
        return self._value

    def is_visible(self):
        return self._visible

    def is_enabled(self):
        return self._enabled

    def query_all(self, selector):
        self.qsa_calls += 1
        return list(self._children.get(selector, ()))

    def assert_hit_target(self):
        return None


class _MockCdpEl(ActiveCdpElement):
    def __init__(
        self,
        driver,
        node_id,
        *,
        text="",
        attrs=None,
        visible=True,
        enabled=True,
        children=None,
        remote_fn=None,
        remote_error=None,
    ):
        self._driver = driver
        self._document = driver._document
        self._id = node_id
        self._proof = None
        self._point = None
        self._text = text
        self._attrs = {k.lower(): v for k, v in (attrs or {}).items()}
        self._visible = visible
        self._enabled = enabled
        self._children = dict(children or {})
        self._remote_fn = remote_fn
        self._remote_error = remote_error
        self.remote_calls = []
        self.attr_calls = 0
        self.text_calls = 0
        self.qsa_calls = 0

    def _call_on_remote(self, function_declaration, arguments=None, *, handle=False):
        self.remote_calls.append((function_declaration, arguments, handle))
        if self._remote_error is not None:
            raise self._remote_error
        if self._remote_fn is not None:
            return self._remote_fn(function_declaration, arguments)
        return None

    def get_attribute(self, name):
        self.attr_calls += 1
        return self._attrs.get(name.lower())

    def inner_text(self):
        self.text_calls += 1
        return self._text

    def is_visible(self):
        return self._visible

    def is_enabled(self):
        return self._enabled

    def query_all(self, selector):
        self.qsa_calls += 1
        return list(self._children.get(selector, ()))

    def assert_hit_target(self):
        return None

    def dispose_hit_proof(self):
        return None

    def click(self, *, timeout_ms=5000):
        del timeout_ms
        return None


class _MockCdpDriver(ActiveCdpPageDriver):
    def __init__(self, *, url="https://example.test/", title_text="", elements=None, eval_handler=None):
        self._url = url
        self._title = title_text
        self._document = object()
        self._cached_root_id = 1
        self._session_id = "test-sess"
        self._client = None
        self.elements = dict(elements or {})
        self.eval_handler = eval_handler
        self.qsa_calls = []
        self.send_calls = []
        self.waits = []
        self.url_reads = 0

    @property
    def url(self):
        self.url_reads += 1
        return self._url

    def title(self):
        return self._title

    def goto(self, url, *, timeout_ms=20000):
        del timeout_ms
        self._url = url
        return NavigationResponse(url=url, status=200, content_type="text/html")

    def _send(self, method, params=None, *, timeout=None):
        del timeout
        self.send_calls.append((method, dict(params or {})))
        if method == "Runtime.evaluate":
            if self.eval_handler is not None:
                return self.eval_handler(params["expression"])
            return {}
        if method == "DOM.querySelectorAll":
            sel = (params or {}).get("selector", "")
            nid = (params or {}).get("nodeId")
            for els in self.elements.values():
                for el in els:
                    if getattr(el, "_id", None) == nid:
                        out = []
                        for part in sel.split(","):
                            p = part.strip()
                            for c in el._children.get(p, ()):
                                if getattr(c, "_id", None) not in out:
                                    out.append(c._id)
                        return {"nodeIds": out}
            return {"nodeIds": []}
        return {}

    def query_all(self, selector):
        self.qsa_calls.append(selector)
        if selector in self.elements:
            return list(self.elements[selector])
        out = []
        seen = set()
        for part in selector.split(","):
            p = part.strip()
            for el in self.elements.get(p, ()):
                eid = id(el)
                if eid not in seen:
                    seen.add(eid)
                    out.append(el)
        return out

    def screenshot(self, *, full_page=False):
        del full_page
        return b""

    def outer_html(self, selector=None):
        del selector
        return ""

    def wait_ms(self, ms):
        self.waits.append(ms)


class TestR30JsSyntax(unittest.TestCase):
    def test_all_new_js_snippets_parse_with_node(self) -> None:
        node = shutil.which("node")
        if node is None:
            self.skipTest("node binary not available")
        snippets = {
            "base._CDP_STAKE_FIELD_SNAPSHOT_JS": _CDP_STAKE_FIELD_SNAPSHOT_JS,
            "base._CDP_BETSLIP_LEG_INFO_JS": _CDP_BETSLIP_LEG_INFO_JS,
            "tipos._SCAN_VISIBLE_RATES_JS": _SCAN_VISIBLE_RATES_JS,
            "tipos._READ_GROUP_TABS_META_JS": _READ_GROUP_TABS_META_JS,
            "tipos._TAB_SELECTED_AND_RATES_JS": _TAB_SELECTED_AND_RATES_JS,
        }
        for name, src in snippets.items():
            with self.subTest(snippet=name):
                proc = subprocess.run(
                    [node, "-e", "const s = process.argv[1]; new Function('return (' + s + ')');", src],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(proc.returncode, 0, f"{name} JS syntax error: {proc.stderr}")


class TestR30BaseAtomicBatching(unittest.TestCase):
    def test_stake_field_matches_atomic_cdp_and_fallback_parity(self) -> None:
        drv = _MockCdpDriver()
        selector = 'input[data-test="betslip-payin-input"][type="number"]'
        cases = (
            ("valid", selector, {"type": "number", "data-test": "betslip-payin-input", "autocomplete": "off"}, "", True),
            ("valid_alt_type_tel", 'input[data-test="betslip-payin-input"]', {"type": "tel", "data-test": "betslip-payin-input"}, "", True),
            ("mismatch_type_tel_vs_number_sel", selector, {"type": "tel", "data-test": "betslip-payin-input"}, "", False),
            ("missing_attr", selector, {"type": "number"}, "", False),
            ("wrong_attr_val", selector, {"type": "number", "data-test": "other"}, "", False),
            ("readonly", selector, {"type": "number", "data-test": "betslip-payin-input", "readonly": ""}, "", False),
            ("type_password", selector, {"type": "password", "data-test": "betslip-payin-input"}, "", False),
            ("autocomplete_on", selector, {"type": "number", "data-test": "betslip-payin-input", "autocomplete": "on"}, "", False),
            ("sensitive_name", selector, {"type": "number", "data-test": "betslip-payin-input", "name": "sms_code"}, "", False),
            ("sensitive_pin", selector, {"type": "number", "data-test": "betslip-payin-input", "placeholder": "Enter pin"}, "", False),
            ("spin_allowed", selector, {"type": "number", "data-test": "betslip-payin-input", "aria-label": "spin stake"}, "", True),
            ("unsafe_trap", selector, {"type": "number", "data-test": "betslip-payin-input", "data-harness-trap": "1"}, "", False),
            ("unsafe_action", selector, {"type": "number", "data-test": "betslip-payin-input", "data-unsafe-action": "1"}, "", False),
            ("unsafe_label", selector, {"type": "number", "data-test": "betslip-payin-input", "aria-label": "Podať tiket"}, "", False),
            ("unsafe_text", selector, {"type": "number", "data-test": "betslip-payin-input"}, "Podať", False),
        )
        for label, case_sel, attrs, text, expected in cases:
            with self.subTest(case=label):
                def _snap(_decl, args, _attrs=attrs, _text=text):
                    names = args[0]["value"]
                    low = {k.lower(): v for k, v in _attrs.items()}
                    return {
                        "attrs": {k: low.get(k.lower()) for k in names},
                        "inner_text": _text,
                        "tag_name": "INPUT",
                        "role": low.get("role"),
                        "disabled": low.get("disabled"),
                        "class_name": "",
                    }

                cdp_el = _MockCdpEl(drv, 10, attrs=attrs, text=text, remote_fn=_snap)
                fb_el = _FallbackEl(attrs=attrs, text=text)
                self.assertEqual(BaseBrowserExecutionAdapter._stake_field_matches(cdp_el, case_sel), expected)
                self.assertEqual(BaseBrowserExecutionAdapter._stake_field_matches(fb_el, case_sel), expected)
                self.assertEqual(len(cdp_el.remote_calls), 1)
                self.assertEqual(cdp_el.attr_calls, 0)
                self.assertEqual(cdp_el.text_calls, 0)
                self.assertGreater(fb_el.attr_calls, 0)

        # Detached / remote error fails closed
        err_el = _MockCdpEl(drv, 99, remote_error=BrowserDriverError("detached"))
        self.assertFalse(BaseBrowserExecutionAdapter._stake_field_matches(err_el, selector))

        # Empty selector fails closed with 0 remote calls
        noop_el = _MockCdpEl(drv, 100, remote_fn=lambda *_: self.fail("must not call"))
        self.assertFalse(BaseBrowserExecutionAdapter._stake_field_matches(noop_el, ""))

    def test_read_betslip_leg_info_atomic_cdp_matches_fallback(self) -> None:
        selectors = ActiveSelectorMap(
            bookmaker="TestBook",
            betslip_selection_id=("[data-selection-id]",),
            betslip_match=(".m",),
            betslip_selection=(".s",),
            betslip_odds=(".o",),
            betslip_suspended=(".susp",),
        )
        drv = _MockCdpDriver()
        adapter = BaseBrowserExecutionAdapter(drv, bookmaker="TestBook", selectors=selectors)
        cases = (
            (
                "normal",
                {
                    "raw_text": "Home - Away\n1\n2.15",
                    "data_selection_id": "sel-1",
                    "identity_conflict": False,
                    "match_text": "Home - Away",
                    "selection_text": "1",
                    "raw_odds_text": "2.15",
                    "data_odds": None,
                    "suspended": False,
                    "data_suspended": None,
                },
                {
                    "attrs": {"data-selection-id": "sel-1"},
                    "children": {
                        "[data-selection-id]": [_FallbackEl(attrs={"data-selection-id": "sel-1"})],
                        ".m": [_FallbackEl(text="Home - Away")],
                        ".s": [_FallbackEl(text="1")],
                        ".o": [_FallbackEl(text="2.15")],
                    },
                },
            ),
            (
                "conflict_and_data_odds_and_data_suspended",
                {
                    "raw_text": "A - B\n2",
                    "data_selection_id": "sel-2",
                    "identity_conflict": True,
                    "match_text": "A - B",
                    "selection_text": "2",
                    "raw_odds_text": "",
                    "data_odds": "1.95",
                    "suspended": False,
                    "data_suspended": "true",
                },
                {
                    "attrs": {"data-selection-id": "sel-1", "data-odds": "1.95", "data-suspended": "true"},
                    "children": {
                        "[data-selection-id]": [_FallbackEl(attrs={"data-selection-id": "sel-2"})],
                        ".m": [_FallbackEl(text="A - B")],
                        ".s": [_FallbackEl(text="2")],
                    },
                },
            ),
            (
                "text_odds_fallback_and_visible_suspended",
                {
                    "raw_text": "A - B\nOver 2.5\n@ 3.10",
                    "data_selection_id": None,
                    "identity_conflict": False,
                    "match_text": "",
                    "selection_text": "",
                    "raw_odds_text": "",
                    "data_odds": None,
                    "suspended": True,
                    "data_suspended": None,
                },
                {
                    "attrs": {},
                    "children": {
                        ".susp": [_FallbackEl(text="Suspended", visible=True)],
                    },
                },
            ),
        )
        for label, snap, fb_kw in cases:
            with self.subTest(case=label):
                cdp_el = _MockCdpEl(drv, 11, remote_fn=lambda _d, _a, s=snap: dict(s))
                fb_el = _FallbackEl(text=snap["raw_text"], **fb_kw)
                got_cdp = adapter._read_betslip_leg_info(cdp_el)
                got_fb = adapter._read_betslip_leg_info(fb_el)
                self.assertEqual(got_cdp, got_fb)
                self.assertEqual(len(cdp_el.remote_calls), 1)
                self.assertEqual(cdp_el.attr_calls, 0)
                self.assertEqual(cdp_el.text_calls, 0)
                self.assertEqual(cdp_el.qsa_calls, 0)

        # Subclass key compatibility (Fortuna, Nike)
        fortuna_drv = _MockCdpDriver()
        fortuna = FortunaSKAdapter(fortuna_drv, selectors=FORTUNA_ACTIVE_SELECTORS)
        f_el = _MockCdpEl(
            fortuna_drv,
            12,
            remote_fn=lambda *_: {
                "raw_text": "Team A - Team B\nZápas: Team A\n2.10",
                "data_selection_id": "ufo-1",
                "identity_conflict": False,
                "match_text": "Team A - Team B",
                "selection_text": "Zápas: Team A",
                "raw_odds_text": "2.10",
                "data_odds": None,
                "suspended": False,
                "data_suspended": None,
            },
        )
        f_info = fortuna._read_betslip_leg_info(f_el)
        self.assertEqual(f_info["selection_id"], "ufo-1")
        self.assertEqual(f_info["live_odds"], Decimal("2.10"))
        self.assertFalse(f_info["identity_conflict"])
        self.assertEqual(len(f_el.remote_calls), 1)

        nike_drv = _MockCdpDriver()
        nike = NikeSKAdapter(nike_drv, selectors=NIKE_ACTIVE_SELECTORS)
        n_el = _MockCdpEl(
            nike_drv,
            13,
            attrs={"id": "te-pick-simple-44-99"},
            remote_fn=lambda *_: {
                "raw_text": "Team A - Team B\n1\n2.05",
                "data_selection_id": "99",
                "identity_conflict": False,
                "match_text": "Team A - Team B",
                "selection_text": "1",
                "raw_odds_text": "2.05",
                "data_odds": None,
                "suspended": False,
                "data_suspended": None,
            },
        )
        n_info = nike._read_betslip_leg_info(n_el)
        self.assertEqual(n_info["market_id"], "44")
        self.assertEqual(n_info["selection_id"], "99")
        self.assertEqual(n_info["live_odds"], Decimal("2.05"))
        self.assertFalse(n_info["suspended"])
        self.assertEqual(len(n_el.remote_calls), 1)

    def test_unknown_book_and_foreign_documents_cannot_pass_fast_prechecks(self):
        selectors = ActiveSelectorMap(bookmaker="TestBook", logged_in_indicators=(".li-ok",))
        for url in ("https://example.test/", "https://example.test/ok"):
            with self.subTest(url=url):
                drv = _MockCdpDriver(url=url)
                drv.elements = {".li-ok": [_MockCdpEl(drv, 62, visible=True)]}
                ad = BaseBrowserExecutionAdapter(drv, bookmaker="TestBook", selectors=selectors)
                health = ad.check_session_health(record_audit=False)
                self.assertFalse(health.healthy)
                self.assertEqual(health.attention_reason, "unexpected_origin")

    def test_joined_css_fast_prechecks_and_check_session_health(self) -> None:
        self.assertIsNone(_join_safe_css([".only-one"]))
        self.assertIsNone(_join_safe_css([".a", 'div:has-text("x")']))
        self.assertIsNone(_join_safe_css([".a,", ".b"]))
        self.assertEqual(_join_safe_css([".a", " .b "]), ".a,.b")

        selectors = ActiveSelectorMap(
            bookmaker="FortunaSK",
            betslip_wrapper=(".wrap-a", ".wrap-b"),
            betslip_stake_input=('input.s1', 'input.s2'),
            submit_button=('button.sub1', 'button.sub2'),
            stake_cap_banner=(".cap1", ".cap2", ".cap3"),
            extra_captcha_selectors=(".cap-a", ".cap-b"),
            extra_waf_selectors=(".waf-a", ".waf-b"),
            two_fa_selectors=(".tfa-a", ".tfa-b"),
            logged_out_indicators=(".lo-a", ".lo-b"),
            logged_in_indicators=(".li-ok",),
        )
        # Empty fast-exit paths -> 1 joined query each
        drv = _MockCdpDriver(url="http://localhost:8765/")
        ad = BaseBrowserExecutionAdapter(drv, bookmaker="FortunaSK", selectors=selectors)
        self.assertFalse(ad._scan_stake_cap_banner().detected)
        self.assertEqual(drv.qsa_calls, [".cap1,.cap2,.cap3"])

        drv.qsa_calls.clear()
        self.assertIsNone(ad._betslip_root())
        self.assertEqual(drv.qsa_calls, [".wrap-a,.wrap-b"])

        drv.qsa_calls.clear()
        self.assertEqual(ad._locate_stake_input(), (None, None, "stake_input_not_found"))
        self.assertEqual(drv.qsa_calls, [".wrap-a,.wrap-b", "input.s1,input.s2"])

        drv.qsa_calls.clear()
        self.assertEqual(ad._locate_submit_button(), (None, None, "submit_button_not_found"))
        self.assertEqual(drv.qsa_calls, [".wrap-a,.wrap-b", "button.sub1,button.sub2"])

        # Single betslip root returned directly without re-querying ordered loop
        only_root = _MockCdpEl(drv, 50, visible=True)
        drv.elements = {".wrap-b": [only_root]}
        drv.qsa_calls.clear()
        self.assertIs(ad._betslip_root(), only_root)
        self.assertEqual(drv.qsa_calls, [".wrap-a,.wrap-b"])

        # Empty root + empty driver for submit_button uses joined DOM.querySelectorAll on root
        drv.qsa_calls.clear()
        drv.send_calls.clear()
        self.assertEqual(ad._locate_submit_button(), (None, None, "submit_button_not_found"))
        self.assertEqual(drv.send_calls, [("DOM.querySelectorAll", {"nodeId": 50, "selector": "button.sub1,button.sub2"})])
        self.assertEqual(drv.qsa_calls, [".wrap-a,.wrap-b", "button.sub1,button.sub2"])

        # Hit on extra_captcha_selectors falls back to ordered loop and triggers NEEDS_ATTENTION
        cap_el = _MockCdpEl(drv, 60, visible=True)
        body_el = _MockCdpEl(drv, 61, text="normal body text", visible=True)
        drv.elements = {"body": [body_el], ".cap-b": [cap_el]}
        drv.qsa_calls.clear()
        with patch.object(adapter_base, "detect_access_gate") as mock_gate:
            mock_gate.return_value = MagicMock(blocked=False, kind=adapter_base.AccessGateKind.NONE, reason="ok")
            health = ad.check_session_health(record_audit=False)
        self.assertEqual(health.status, SessionHealthStatus.NEEDS_ATTENTION)
        self.assertEqual(health.anomaly_code, AnomalyCode.CHALLENGE_2FA_CAPTCHA)
        self.assertEqual(health.detail, "captcha_selector:.cap-b")
        self.assertIn(".cap-a,.cap-b", drv.qsa_calls)
        self.assertNotIn("body", drv.qsa_calls)  # deferred past resolved step 2!

        # Healthy check reuses single-call memoized body & url, and joins extra_captcha/extra_waf/2fa/logged_out
        li_el = _MockCdpEl(drv, 62, visible=True)
        body_el2 = _MockCdpEl(drv, 63, text="hello logged in", visible=True)
        drv2 = _MockCdpDriver(url="http://localhost:8765/ok", elements={"body": [body_el2], ".li-ok": [li_el]})

        def _fake_gate(ro_view, *_a, **_kw):
            _ = ro_view.url
            _ = ro_view.locator("body").first.inner_text()
            return MagicMock(
                blocked=False,
                kind=adapter_base.AccessGateKind.NONE,
                reason="ok",
                signals=MagicMock(has_login_input=False),
            )

        ad2 = BaseBrowserExecutionAdapter(drv2, bookmaker="FortunaSK", selectors=selectors)
        with patch.object(adapter_base, "detect_access_gate", side_effect=_fake_gate):
            # The BrowserDriver protocol check can read the URL during adapter construction.
            url_reads_before = drv2.url_reads
            health2 = ad2.check_session_health(record_audit=False)
        self.assertTrue(health2.healthy)
        self.assertEqual(drv2.url_reads - url_reads_before, 1)
        self.assertEqual(drv2.qsa_calls.count("body"), 1)
        self.assertEqual(body_el2.text_calls, 1)
        self.assertIn(".cap-a,.cap-b", drv2.qsa_calls)
        self.assertIn(".waf-a,.waf-b", drv2.qsa_calls)
        self.assertIn(".tfa-a,.tfa-b", drv2.qsa_calls)
        self.assertIn(".lo-a,.lo-b", drv2.qsa_calls)

        # Joined query raising BrowserDriverError falls back safely to ordered loop
        bad_drv = _MockCdpDriver()
        bad_drv.elements = {".cap3": [_MockCdpEl(bad_drv, 70, text="Max 5 EUR", visible=True)]}
        orig_qsa = bad_drv.query_all

        def _fail_joined(sel):
            if "," in sel:
                raise BrowserDriverError("syntax error")
            return orig_qsa(sel)

        bad_drv.query_all = _fail_joined
        bad_ad = BaseBrowserExecutionAdapter(bad_drv, bookmaker="TestBook", selectors=selectors)
        self.assertTrue(bad_ad._scan_stake_cap_banner().detected)


class TestR30TiposSingleJs(unittest.TestCase):
    def _make_adapter(self, drv):
        ad = TiposDryRunAdapter(drv)
        ad._event_id = "555"
        return ad

    def test_scan_visible_rates_single_js_paths(self) -> None:
        base_entry = {
            "idx": 1,
            "key": "555-0-19d778-778_901",
            "bad": None,
            "selectable": True,
            "hdr_text": "Víťaz zápasu",
            "odd_name": "Domáci",
            "label_text": "Domáci",
            "odds_text": "2.15",
        }
        el0 = _MockCdpEl(None, 1, text="Other\n1.50") if False else None
        # Helper creating a driver returning controlled Runtime.evaluate result
        def _run_case(matches, rate_els=None):
            drv = _MockCdpDriver(
                url="https://tipkurz.etipos.sk/zapas/555cxx1",
                eval_handler=lambda _expr: {"result": {"type": "object", "value": {"matches": matches}}},
            )
            if rate_els is not None:
                drv.elements[_RATE] = rate_els(drv)
            ad = self._make_adapter(drv)
            res = ad._scan_visible_rates(
                market="Víťaz zápasu",
                selection="1",
                market_id="778",
                selection_id="901",
                title="Domáci - Hostia",
                allowed_labels={"1", "domáci"},
            )
            return ad, drv, res

        # 1) Match (1 DOM hit, verifies _is_unsafe_control & _read_candidate_odds)
        ad, drv, res = _run_case(
            [dict(base_entry)],
            lambda d: [_MockCdpEl(d, 1, text="X\n3.10"), _MockCdpEl(d, 2, text="Domáci\n2.15")],
        )
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]._id, 2)
        self.assertEqual(ad._target, ("555-0-19d778-778_901", "Domáci - Hostia", "Víťaz zápasu", "Domáci", "1", "901"))
        self.assertEqual(len([m for m, _ in drv.send_calls if m == "Runtime.evaluate"]), 1)
        self.assertEqual(drv.qsa_calls, [_RATE])

        # 2) Empty -> 1 Runtime.evaluate, 0 query_all(_RATE)
        ad, drv, res = _run_case([])
        self.assertEqual(res, [])
        self.assertFalse(ad._scan_rejected)
        self.assertIsNone(ad._target)
        self.assertEqual(drv.qsa_calls, [])

        # 3) Ambiguous (2 valid matches) -> returns both, _target is None
        m2 = dict(base_entry, idx=0, key="555-0-20d778-778_901")
        ad, drv, res = _run_case(
            [m2, dict(base_entry)],
            lambda d: [_MockCdpEl(d, 1, text="Domáci\n2.15"), _MockCdpEl(d, 2, text="Domáci\n2.15")],
        )
        self.assertEqual(len(res), 2)
        self.assertIsNone(ad._target)

        # 4) Reject reasons
        for field, val, expected_reason in (
            ("bad", "suspended", "suspended"),
            ("bad", "tooltip", "tooltip"),
            ("bad", "market_ambiguous", "market_ambiguous"),
            ("selectable", False, "not_selectable"),
            ("hdr_text", "Iný trh", "market_match"),
            ("label_text", "Hostia", "label_mismatch"),
            ("odd_name", "Iné meno", "odd_name"),
            ("odds_text", "bad", "odds"),
        ):
            with self.subTest(reject=expected_reason):
                entry = dict(base_entry)
                entry[field] = val
                ad, drv, res = _run_case([entry])
                self.assertEqual(res, [])
                self.assertTrue(ad._scan_rejected)
                self.assertEqual(ad._last_scan_reject_reason, expected_reason)
                self.assertEqual(drv.qsa_calls, [])

        # 5) Unsafe control / stale index / odds changed on fetched element
        ad, _drv, res = _run_case(
            [dict(base_entry)],
            lambda d: [
                _MockCdpEl(d, 1, text="X\n3.0"),
                _MockCdpEl(d, 2, text="Domáci\n2.15", attrs={"data-unsafe-action": "1"}),
            ],
        )
        self.assertEqual(res, [])
        self.assertEqual(ad._last_scan_reject_reason, "unsafe_control")

        ad, _drv, res = _run_case([dict(base_entry)], lambda d: [_MockCdpEl(d, 1, text="X\n3.0")])
        self.assertEqual(res, [])
        self.assertEqual(ad._last_scan_reject_reason, "stale_index")

        ad, _drv, res = _run_case(
            [dict(base_entry)],
            lambda d: [_MockCdpEl(d, 1, text="X\n3.0"), _MockCdpEl(d, 2, text="Domáci\n1.90")],
        )
        self.assertEqual(res, [])
        self.assertEqual(ad._last_scan_reject_reason, "stale_index")

    def test_tab_meta_and_atomic_20ms_poll(self) -> None:
        eval_log = []
        poll_count = [0]

        def _eval(expr):
            eval_log.append(expr)
            if "unsafe_trap" in expr:
                return {
                    "result": {
                        "type": "object",
                        "value": [
                            {
                                "idx": 0,
                                "data_id": "10",
                                "text": "Hlavné",
                                "aria_label": None,
                                "selected": True,
                                "visible": True,
                                "unsafe_trap": False,
                                "unsafe_action": False,
                                "type_attr": None,
                            },
                            {
                                "idx": 1,
                                "data_id": "20",
                                "text": "Podať tiket",
                                "aria_label": None,
                                "selected": False,
                                "visible": True,
                                "unsafe_trap": False,
                                "unsafe_action": False,
                                "type_attr": None,
                            },
                            {
                                "idx": 2,
                                "data_id": "30",
                                "text": "Handicap",
                                "aria_label": None,
                                "selected": False,
                                "visible": True,
                                "unsafe_trap": False,
                                "unsafe_action": False,
                                "type_attr": None,
                            },
                        ],
                    }
                }
            if "rates_loaded" in expr:
                poll_count[0] += 1
                return {
                    "result": {
                        "type": "object",
                        "value": {
                            "rates_loaded": poll_count[0] >= 3,
                            "tabs": [{"text": "Handicap", "selected": poll_count[0] >= 3}],
                        },
                    }
                }
            return {"result": {"type": "object", "value": {"matches": []}}}

        drv = _MockCdpDriver(url="https://tipkurz.etipos.sk/zapas/555cxx1?gameGroup=30", eval_handler=_eval)
        tab0 = _MockCdpEl(drv, 1, text="Hlavné", attrs={"data-id": "10", "class": "selected"})
        tab1 = _MockCdpEl(drv, 2, text="Podať tiket", attrs={"data-id": "20"})
        tab2_inner = _MockCdpEl(drv, 4, text="Handicap")
        tab2 = _MockCdpEl(drv, 3, text="Handicap", attrs={"data-id": "30"}, children={"div": [tab2_inner]})
        drv.elements[tipos_mod._TAB_CONTAINER_SEL] = [tab0, tab1, tab2]
        drv.elements[".event-detail-title"] = [_MockCdpEl(drv, 5, text="Domáci - Hostia")]
        ad = self._make_adapter(drv)
        self.assertTrue(ad._on_event())  # R27i ?gameGroup=<digits> preserved
        with (
            patch.object(ad, "_cookie_visible", return_value=[]),
            patch.object(ad, "_rates_loaded", return_value=True),
            patch.object(ad, "_is_betslip_clean_empty", return_value=(True, "ok")),
            patch.object(tipos_mod, "_evaluate", return_value=True),
            patch.object(ad, "_prepare_click_target", return_value=((100, 300), None)),
        ):
            sel, cands = ad._find_selection_candidates(
                market="Handicap -1.5",
                selection="1",
                market_id="778",
                selection_id="901",
                event_name="Domáci - Hostia",
            )
        self.assertEqual((sel, cands), (_RATE, []))
        self.assertEqual(poll_count[0], 3)  # Not double-polled on attempt 0!
        # Two 20ms waits before ready on poll #3, then 30ms settle
        self.assertEqual(drv.waits.count(20), 2)
        self.assertIn(30, drv.waits)
        # First skip trace records selected tab 10 and unsafe tab 20
        self.assertEqual(ad._last_tab_trace[0]["tab_id"], "10")
        self.assertEqual(ad._last_tab_trace[0]["reason"], "selected")
        self.assertEqual(ad._last_tab_trace[1]["tab_id"], "20")
        self.assertEqual(ad._last_tab_trace[1]["reason"], "unsafe")


class TestR30ActiveHours24x7DryAndWarmSync(unittest.TestCase):
    def _seed_sessions(self, store: PilotStore, ts: float) -> None:
        for bm in (PILOT_LEG1_BOOKMAKER, PILOT_LEG2_BOOKMAKER):
            store.update_session_state(
                bm,
                SessionHealthResult(
                    bookmaker=bm,
                    status=PilotSessionStatus.LOGGED_IN,
                    logged_in=True,
                    checked_at=ts,
                    balance_minor=10000,
                ),
                now_ts=ts,
            )

    def test_dispatcher_24x7_dry_bypass_and_strict_live_blocks(self) -> None:
        now = _ts_sk(2026, 12, 17, 3, 30, 0)
        batch = [dispatch_row(now)]
        hours_closed = {"enabled": True, "in_window": False, "window_label": "08:00 – 00:42"}
        fake_res = MagicMock(allowed=True, mode="DRY_RUN", attempt_id="a1", reason="ok")
        fake_res.status.value = "ABORTED"

        # Strict dry-run only -> bypasses outside_active_hours!
        eng = MagicMock()
        eng.session_keeper.access_stopped.return_value = False
        eng.get_status.return_value = {
            "mode": "dry_run",
            "dry_run": True,
            "live_enabled": False,
            "master_env_live_allowed": False,
            "active_hours": hours_closed,
        }
        eng.execute_opportunity.return_value = fake_res
        disp = bridge.PilotArbDispatcher(eng, clock=lambda: now)
        self.assertIs(disp.process_batch(batch, now_ts=now), fake_res)
        eng.execute_opportunity.assert_called_once()
        eng.record_skip.assert_not_called()

        # Any non-strict-dry state MUST still block outside_active_hours
        blocked_statuses = (
            ("live_mode", {"mode": "live", "dry_run": False, "live_enabled": True, "master_env_live_allowed": True}),
            ("env_live_allowed", {"mode": "dry_run", "dry_run": True, "live_enabled": False, "master_env_live_allowed": True}),
            ("live_enabled_true", {"mode": "dry_run", "dry_run": True, "live_enabled": True, "master_env_live_allowed": False}),
            ("dry_run_false", {"mode": "dry_run", "dry_run": False, "live_enabled": False, "master_env_live_allowed": False}),
        )
        for label, st_patch in blocked_statuses:
            with self.subTest(case=label):
                e = MagicMock()
                e.get_status.return_value = {**st_patch, "active_hours": hours_closed}
                d = bridge.PilotArbDispatcher(e, clock=lambda: now)
                self.assertIsNone(d.process_batch(batch, now_ts=now))
                e.execute_opportunity.assert_not_called()
                e.record_skip.assert_called_once()
                self.assertEqual(e.record_skip.call_args.kwargs["reason_code"], "outside_active_hours")

    def test_engine_overnight_dry_run_and_cold_fallback_and_strict_rejects(self) -> None:
        t_night = _ts_sk(2026, 12, 17, 3, 30, 0)
        with ExitStack() as stack:
            # 1) Overnight DRY-RUN with PHASE_B_LIVE_EXECUTION=0 executes (cold_fallback) and records audit trail
            tmp1 = stack.enter_context(tempfile.TemporaryDirectory(prefix="pilot_r30_dry_"))
            now_ref = [t_night]
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER)
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
            engine, store, journal, _audit, _msgs, _ledger = _setup_live_engine(
                tmp1,
                fortuna=fa,
                nike=na,
                env={PHASE_B_LIVE_EXECUTION_ENV: "0"},
                now_ref=now_ref,
                arm_live=False,
                with_real_ledger_and_telegram=False,
            )
            stack.callback(store.close)
            stack.callback(journal.close)
            _force_service_day_cutoff(store, "2026-12-16", 72)
            store.update_config({"mode": "dry_run", "allow_unverified_pilot": True}, now_ts=t_night)
            self._seed_sessions(store, t_night)
            res = engine.execute_opportunity(_make_opp(now_ts=t_night), now_ts=t_night)
            self.assertTrue(res.allowed, res.blocks)
            self.assertIn(PILOT_ACTIVE_HOURS_SKIP_REASON, res.live_would_skip_reasons)
            self.assertFalse(store.get_config().halted)
            self.assertEqual(store.get_today_live_count(now_ts=t_night), 0)
            self.assertEqual(len(fa.prepare_calls), 1)
            self.assertEqual(len(na.prepare_calls), 1)
            self.assertEqual(len(fa.submit_calls), 1)
            self.assertTrue(fa.submit_calls[0][1])  # dry_run=True only!
            self.assertEqual(len(na.submit_calls), 1)
            self.assertTrue(na.submit_calls[0][1])  # dry_run=True only!

            # 2) Overnight DRY-RUN with PHASE_B_LIVE_EXECUTION=1 MUST reject outside_active_hours
            tmp2 = stack.enter_context(tempfile.TemporaryDirectory(prefix="pilot_r30_env1_"))
            engine2, store2, journal2, _audit2, _msgs2, _ledger2 = _setup_live_engine(
                tmp2,
                env={PHASE_B_LIVE_EXECUTION_ENV: "1"},
                now_ref=now_ref,
                arm_live=False,
                with_real_ledger_and_telegram=False,
            )
            stack.callback(store2.close)
            stack.callback(journal2.close)
            _force_service_day_cutoff(store2, "2026-12-16", 72)
            store2.update_config({"mode": "dry_run", "allow_unverified_pilot": True}, now_ts=t_night)
            self._seed_sessions(store2, t_night)
            res2 = engine2.execute_opportunity(_make_opp(now_ts=t_night), now_ts=t_night)
            self.assertFalse(res2.allowed)
            self.assertEqual(res2.blocks, (PILOT_ACTIVE_HOURS_SKIP_REASON,))

            # 3) Overnight single_dry_when_off=True MUST still reject outside_active_hours
            tmp3 = stack.enter_context(tempfile.TemporaryDirectory(prefix="pilot_r30_sdo_"))
            engine3, store3, journal3, _audit3, _msgs3, _ledger3 = _setup_live_engine(
                tmp3,
                env={PHASE_B_LIVE_EXECUTION_ENV: "0"},
                now_ref=now_ref,
                arm_live=False,
                with_real_ledger_and_telegram=False,
            )
            stack.callback(store3.close)
            stack.callback(journal3.close)
            _force_service_day_cutoff(store3, "2026-12-16", 72)
            self._seed_sessions(store3, t_night)
            res3 = engine3.execute_opportunity(
                _make_opp(now_ts=t_night), now_ts=t_night, allow_single_dry_run_when_off=True
            )
            self.assertFalse(res3.allowed)
            self.assertEqual(res3.blocks, (PILOT_ACTIVE_HOURS_SKIP_REASON,))

    def test_store_reserve_attempt_defense_in_depth(self) -> None:
        t_night = _ts_sk(2026, 12, 17, 3, 30, 0)
        with tempfile.TemporaryDirectory(prefix="pilot_r30_store_") as tmp:
            db = Path(tmp) / "pilot.sqlite3"
            # 1) LIVE mode enforces active hours even when enforce_active_hours=False
            with PilotStore(db, env={PHASE_B_LIVE_EXECUTION_ENV: "1"}, clock=lambda: t_night) as store:
                _force_service_day_cutoff(store, "2026-12-16", 72)
                with self.assertRaises(PilotPreconditionError) as ctx:
                    store.reserve_attempt(
                        attempt_id="a-live",
                        execution_id="e-live",
                        mode="LIVE",
                        started_at=t_night,
                        match_name="A - B",
                        sport="football",
                        market="1x2",
                        unverified_pilot_override=False,
                        enforce_active_hours=False,
                    )
                self.assertEqual(ctx.exception.code, PILOT_ACTIVE_HOURS_SKIP_REASON)

                # 2) DRY_RUN with env live allowed enforces active hours even when enforce_active_hours=False
                with self.assertRaises(PilotPreconditionError) as ctx2:
                    store.reserve_attempt(
                        attempt_id="a-dry-env1",
                        execution_id="e-dry-env1",
                        mode="DRY_RUN",
                        started_at=t_night,
                        match_name="A - B",
                        sport="football",
                        market="1x2",
                        unverified_pilot_override=False,
                        enforce_active_hours=False,
                    )
                self.assertEqual(ctx2.exception.code, PILOT_ACTIVE_HOURS_SKIP_REASON)

            # 3) cfg.live_enabled=True enforces active hours even when env=0 and enforce_active_hours=False
            db2 = Path(tmp) / "pilot2.sqlite3"
            with PilotStore(db2, env={PHASE_B_LIVE_EXECUTION_ENV: "0"}, clock=lambda: t_night) as store2:
                _force_service_day_cutoff(store2, "2026-12-16", 72)
                store2._conn.execute("UPDATE pilot_config SET live_enabled = 1, dry_run = 0 WHERE id = 1")
                with self.assertRaises(PilotPreconditionError) as ctx3:
                    store2.reserve_attempt(
                        attempt_id="a-dry-cfg-live",
                        execution_id="e-dry-cfg-live",
                        mode="DRY_RUN",
                        started_at=t_night,
                        match_name="A - B",
                        sport="football",
                        market="1x2",
                        unverified_pilot_override=False,
                        enforce_active_hours=False,
                    )
                self.assertEqual(ctx3.exception.code, PILOT_ACTIVE_HOURS_SKIP_REASON)

                # 4) Strict dry-run (env=0, live_enabled=0) allows enforce_active_hours=False overnight
                store2._conn.execute("UPDATE pilot_config SET live_enabled = 0, dry_run = 1 WHERE id = 1")
                store2.reserve_attempt(
                    attempt_id="a-dry-ok",
                    execution_id="e-dry-ok",
                    mode="DRY_RUN",
                    started_at=t_night,
                    match_name="A - B",
                    sport="football",
                    market="1x2",
                    unverified_pilot_override=False,
                    enforce_active_hours=False,
                )

    def test_warm_sync_logged_in_bookmakers_payload(self) -> None:
        client = bridge.UnixSocketExecClient("unused.sock")
        with patch.object(client, "call", return_value={"ok": True}) as mock_call:
            client.warm_sync(True, reason="test")
            sent_none = mock_call.call_args.args[0]
            self.assertNotIn("logged_in_bookmakers", sent_none)

            client.warm_sync(True, reason="test", logged_in_bookmakers=("FortunaSK", "Tipos"))
            sent_some = mock_call.call_args.args[0]
            self.assertEqual(sent_some["logged_in_bookmakers"], ["FortunaSK", "Tipos"])

            client.warm_sync(True, reason="test", logged_in_bookmakers=[])
            sent_empty = mock_call.call_args.args[0]
            self.assertEqual(sent_empty["logged_in_bookmakers"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
