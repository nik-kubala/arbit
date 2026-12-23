"""Focused offline unit tests for R32 Track C changes in ``base.py``.

Covers:
1. P1-2: fresh ``read_odds`` audit DOM capture & bounded 2x100 ms re-render retry.
2. P2: smart in-viewport ``_prepare_click_target`` single-call CDP precheck.
3. P2: atomic Step 7 verification consolidating ``_final_slip_matches`` with strict fallbacks
   and preserved failure precedence.
"""
from __future__ import annotations

import shutil
import subprocess
import unittest
from decimal import Decimal
from typing import Any, Optional
from unittest.mock import patch

from surebet.execution.adapters import base as base_mod
from surebet.execution.adapters.base import (
    ActiveSelectorMap,
    AdapterPrepareStatus,
    BaseBrowserExecutionAdapter,
    SessionHealthResult,
    SessionHealthStatus,
    StakeCapBanner,
    _CDP_CLICK_TARGET_PRECHECK_JS,
    _CDP_STEP7_FINAL_VERIFY_JS,
    _CDP_STEP7_SNAPSHOT_JS,
)
from surebet.execution.adapters.driver import (
    ActiveCdpElement,
    ActiveCdpPageDriver,
    BoundingBox,
    BrowserDriver,
    BrowserDriverError,
    ElementClickInterceptedError,
    NavigationResponse,
)


class _RecordingAudit:
    def __init__(self) -> None:
        self.steps: list[dict[str, Any]] = []

    def record_step(self, **kwargs: Any) -> int:
        seq = len(self.steps) + 1
        entry = dict(kwargs)
        entry["seq"] = seq
        self.steps.append(entry)
        return seq


class _StubDriver(BrowserDriver):
    def __init__(self, dom_sequence: Optional[list[str]] = None) -> None:
        self._url = "https://example.test/match/1"
        self.waits_ms: list[int] = []
        self._dom_sequence = list(dom_sequence or ["<div class='slip'>initial</div>"])
        self._dom_calls = 0

    @property
    def url(self) -> str:
        return self._url

    def goto(self, url: str, *, timeout_ms: int = 10000) -> NavigationResponse:
        del timeout_ms
        self._url = url
        return NavigationResponse(url=url, status=200)

    def current_url(self) -> str:
        return self._url

    def page_title(self) -> str:
        return "Match 1"

    def body_text(self) -> str:
        return "Home vs Away"

    def screenshot(self, *, full_page: bool = False) -> bytes:
        del full_page
        return b""

    def outer_html(self, selector: Optional[str] = None) -> str:
        del selector
        idx = min(self._dom_calls, len(self._dom_sequence) - 1)
        self._dom_calls += 1
        return self._dom_sequence[idx]

    def query_all(self, _selector: str) -> list[Any]:
        return []

    def wait_ms(self, ms: int) -> None:
        self.waits_ms.append(ms)


class _FakeCdpDriver(ActiveCdpPageDriver):
    """Minimal ActiveCdpPageDriver subclass for offline unit testing (no live Chrome)."""

    def __init__(self, dom_sequence: Optional[list[str]] = None) -> None:
        self._url = "https://example.test/match/1"
        self.waits_ms: list[int] = []
        self._dom_sequence = list(dom_sequence or ["<div class='slip'>initial</div>"])
        self._dom_calls = 0
        self._document = object()

    @property
    def url(self) -> str:
        return self._url

    def goto(self, url: str, *, timeout_ms: int = 10000) -> NavigationResponse:
        del timeout_ms
        self._url = url
        return NavigationResponse(url=url, status=200)

    def current_url(self) -> str:
        return self._url

    def page_title(self) -> str:
        return "Match 1"

    def body_text(self) -> str:
        return "Home vs Away"

    def screenshot(self, *, full_page: bool = False) -> bytes:
        del full_page
        return b""

    def outer_html(self, selector: Optional[str] = None) -> str:
        del selector
        idx = min(self._dom_calls, len(self._dom_sequence) - 1)
        self._dom_calls += 1
        return self._dom_sequence[idx]

    def query_all(self, _selector: str) -> list[Any]:
        return []

    def wait_ms(self, ms: int) -> None:
        self.waits_ms.append(ms)


class _PlainElement:
    def __init__(
        self,
        *,
        value: str = "",
        text: str = "",
        visible: bool = True,
        enabled: bool = True,
        attrs: Optional[dict[str, str]] = None,
        box: Optional[BoundingBox] = None,
        hit_error: Optional[Exception] = None,
    ) -> None:
        self._value = value
        self._text = text
        self._visible = visible
        self._enabled = enabled
        self._attrs = dict(attrs or {})
        self._box = box if box is not None else BoundingBox(x=10, y=20, width=100, height=40)
        self._hit_error = hit_error
        self.visible_calls = 0
        self.enabled_calls = 0
        self.scroll_calls = 0
        self.box_calls = 0
        self.hit_calls = 0
        self.click_calls = 0
        self.fill_calls = 0

    def is_visible(self) -> bool:
        self.visible_calls += 1
        return self._visible

    def is_enabled(self) -> bool:
        self.enabled_calls += 1
        return self._enabled

    def get_attribute(self, name: str) -> Optional[str]:
        return self._attrs.get(name)

    def inner_text(self) -> str:
        return self._text

    def input_value(self) -> str:
        return self._value

    def query_all(self, _selector: str) -> list[Any]:
        return []

    def bounding_box(self) -> Optional[BoundingBox]:
        self.box_calls += 1
        return self._box

    def scroll_into_view(self) -> None:
        self.scroll_calls += 1

    def assert_hit_target(self) -> None:
        self.hit_calls += 1
        if self._hit_error is not None:
            raise self._hit_error

    def click(self, *, timeout_ms: int = 5000) -> None:
        del timeout_ms
        self.click_calls += 1

    def fill(self, value: str, *, timeout_ms: int = 5000) -> None:
        del timeout_ms
        self.fill_calls += 1
        self._value = value


class _FakeCdpElement(ActiveCdpElement):
    """Minimal ActiveCdpElement subclass routing _call_on_remote to a Python handler."""

    def __init__(
        self,
        *,
        value: str = "",
        text: str = "",
        visible: bool = True,
        enabled: bool = True,
        attrs: Optional[dict[str, str]] = None,
        box: Optional[BoundingBox] = None,
        hit_error: Optional[Exception] = None,
        remote_handler=None,
    ) -> None:
        self._value = value
        self._text = text
        self._visible = visible
        self._enabled = enabled
        self._attrs = dict(attrs or {})
        self._box = box if box is not None else BoundingBox(x=10, y=20, width=100, height=40)
        self._hit_error = hit_error
        self._remote_handler = remote_handler
        self._proof = None
        self.remote_calls: list[tuple[str, Any]] = []
        self.visible_calls = 0
        self.enabled_calls = 0
        self.scroll_calls = 0
        self.box_calls = 0
        self.hit_calls = 0
        self.click_calls = 0
        self.fill_calls = 0

    def _call_on_remote(
        self,
        function_declaration: str,
        arguments: Optional[list[dict[str, Any]]] = None,
        *,
        handle: bool = False,
    ) -> Any:
        del handle
        arg_val = arguments[0]["value"] if arguments else None
        self.remote_calls.append((function_declaration, arg_val))
        if self._remote_handler is not None:
            return self._remote_handler(function_declaration, arg_val)
        return None

    def is_visible(self) -> bool:
        self.visible_calls += 1
        return self._visible

    def is_enabled(self) -> bool:
        self.enabled_calls += 1
        return self._enabled

    def get_attribute(self, name: str) -> Optional[str]:
        return self._attrs.get(name)

    def inner_text(self) -> str:
        return self._text

    def input_value(self) -> str:
        return self._value

    def query_all(self, _selector: str) -> list[Any]:
        return []

    def bounding_box(self) -> Optional[BoundingBox]:
        self.box_calls += 1
        return self._box

    def scroll_into_view(self) -> None:
        self.scroll_calls += 1

    def assert_hit_target(self) -> None:
        self.hit_calls += 1
        if self._hit_error is not None:
            raise self._hit_error

    def click(self, *, timeout_ms: int = 5000) -> None:
        del timeout_ms
        self.click_calls += 1

    def fill(self, value: str, *, timeout_ms: int = 5000) -> None:
        del timeout_ms
        self.fill_calls += 1
        self._value = value


def _make_selectors() -> ActiveSelectorMap:
    return ActiveSelectorMap(
        bookmaker="FortunaSK",
        betslip_wrapper=(".betslip",),
        betslip_leg=(".betslip-leg",),
        betslip_odds=(".betslip-odds",),
        betslip_stake_input=('input[name="stake"]',),
        betslip_payout=(".betslip-payout",),
        submit_button=("button.submit",),
        logged_in_indicators=(".user-balance",),
    )


class _TestAdapter(BaseBrowserExecutionAdapter):
    BOOKMAKER = "FortunaSK"

    def _default_selector_map(self) -> ActiveSelectorMap:
        return _make_selectors()


class _OverriddenFinalAdapter(_TestAdapter):
    def _final_slip_matches(self, identity, stake_cents, odds, payout_cents) -> bool:
        del identity, stake_cents, odds, payout_cents
        return True


def _healthy() -> SessionHealthResult:
    return SessionHealthResult(
        bookmaker="FortunaSK",
        status=SessionHealthStatus.LOGGED_IN,
        logged_in=True,
        healthy=True,
        needs_attention=False,
        detail="ok",
        checked_at=1700000000.0,
        balance_minor=50000,
    )


class _Identity:
    event_id = "ev1"


def _stake_attrs() -> dict[str, Any]:
    return {
        "data-harness-trap": None,
        "data-unsafe-action": None,
        "readonly": None,
        "type": "text",
        "autocomplete": "off",
        "id": "stake-input",
        "name": "stake",
        "aria-label": None,
        "placeholder": None,
        "title": None,
        "data-test": None,
        "data-atid": None,
    }


class TestR32ReadOddsFreshDomAndRetry(unittest.TestCase):
    def _run_prepare(
        self,
        *,
        dom_sequence: list[str],
        leg_infos: list[dict[str, Any]],
        leg_calls_sequence: Optional[list[list[Any]]] = None,
        payout_cents: int = 2000,
    ) -> tuple[Any, _StubDriver, _RecordingAudit]:
        driver = _StubDriver(dom_sequence=dom_sequence)
        audit = _RecordingAudit()
        adapter = _TestAdapter(driver, audit=audit, minimal_prep_screenshots=True)
        pick_el = _PlainElement(text="Home 2.00")
        slip_el = _PlainElement(text="Home 2.00")
        stake_el = _PlainElement(value="10", attrs={"name": "stake"})
        sub_el = _PlainElement(text="Submit")
        no_cap = StakeCapBanner(detected=False)

        info_idx = {"i": 0}
        leg_idx = {"i": 0}

        def _next_info(_el: Any) -> dict[str, Any]:
            idx = min(info_idx["i"], len(leg_infos) - 1)
            info_idx["i"] += 1
            return leg_infos[idx]

        def _next_legs() -> list[Any]:
            if leg_calls_sequence is None:
                return [slip_el]
            idx = min(leg_idx["i"], len(leg_calls_sequence) - 1)
            leg_idx["i"] += 1
            return leg_calls_sequence[idx]

        with (
            patch.object(adapter, "check_session_health", return_value=_healthy()),
            patch.object(adapter, "_is_betslip_clean_empty", return_value=(True, "ok")),
            patch.object(adapter, "_find_selection_candidates", return_value=("button[data-id='s1']", [pick_el])),
            patch.object(adapter, "_read_candidate_odds", return_value=Decimal("2.00")),
            patch.object(adapter, "_pick_matches_request", return_value=True),
            patch.object(adapter, "_prepare_click_target", return_value=((10, 10), None)),
            patch.object(adapter, "_betslip_leg_elements", side_effect=_next_legs),
            patch.object(adapter, "_read_betslip_leg_info", side_effect=_next_info),
            patch.object(adapter, "_leg_identity", return_value=_Identity()),
            patch.object(adapter, "_leg_labels_match", return_value=True),
            patch.object(adapter, "_scan_stake_cap_banner", return_value=no_cap),
            patch.object(adapter, "_locate_stake_input", return_value=('input[name="stake"]', stake_el, None)),
            patch.object(adapter, "_stake_field_matches", return_value=True),
            patch.object(adapter, "_same_leg", return_value=True),
            patch.object(adapter, "_read_betslip_payout_cents", return_value=payout_cents),
            patch.object(adapter, "_locate_submit_button", return_value=("button.submit", sub_el, None)),
            patch.object(adapter, "_final_slip_matches", return_value=True),
        ):
            res = adapter.prepare_leg(
                match_url="https://example.test/match/1",
                market="1X2",
                selection="Home",
                stake_eur=10,
                min_acceptable_odds=Decimal("1.90"),
                market_id="m1",
                selection_id="s1",
            )
        return res, driver, audit

    def test_first_try_happy_path_reuses_click_selection_dom(self) -> None:
        res, driver, audit = self._run_prepare(
            dom_sequence=["<div>nav</div>", "<div>click_dom</div>", "<div>fresh_dom</div>"],
            leg_infos=[{"live_odds": Decimal("2.00"), "suspended": False, "selection_text": "Home", "full_text": "Home 2.00"}],
        )
        self.assertTrue(res.ready, res.reason)
        self.assertEqual(driver.waits_ms, [])
        pick_step = next(s for s in audit.steps if s["action"] == "click_selection")
        odds_step = next(s for s in audit.steps if s["action"] == "read_odds")
        self.assertEqual(pick_step["dom_html"], "<div>click_dom</div>")
        self.assertEqual(odds_step["dom_html"], "<div>click_dom</div>")
        self.assertEqual(odds_step["outcome"], "ok")

    def test_retry_succeeds_on_attempt_2_and_captures_fresh_dom(self) -> None:
        res, driver, audit = self._run_prepare(
            dom_sequence=["<div>nav</div>", "<div>click_dom</div>", "<div>fresh_odds_dom</div>", "<div>after_stake</div>"],
            leg_infos=[
                {"live_odds": None, "suspended": False, "selection_text": "Home", "full_text": "Home"},
                {"live_odds": None, "suspended": False, "selection_text": "Home", "full_text": "Home"},
                {"live_odds": Decimal("2.00"), "suspended": False, "selection_text": "Home", "full_text": "Home 2.00"},
                {"live_odds": Decimal("2.00"), "suspended": False, "selection_text": "Home", "full_text": "Home 2.00"},
            ],
        )
        self.assertTrue(res.ready, res.reason)
        self.assertEqual(driver.waits_ms, [100, 100])
        odds_step = next(s for s in audit.steps if s["action"] == "read_odds")
        self.assertEqual(odds_step["dom_html"], "<div>fresh_odds_dom</div>")
        self.assertEqual(odds_step["outcome"], "ok")

    def test_retry_stops_early_on_attempt_1_for_odds_or_suspended(self) -> None:
        res_ok, drv_ok, audit_ok = self._run_prepare(
            dom_sequence=["<div>nav</div>", "<div>click_dom</div>", "<div>fresh_attempt1</div>", "<div>after_stake</div>"],
            leg_infos=[
                {"live_odds": None, "suspended": False, "selection_text": "Home", "full_text": "Home"},
                {"live_odds": Decimal("2.05"), "suspended": False, "selection_text": "Home", "full_text": "Home 2.05"},
                {"live_odds": Decimal("2.05"), "suspended": False, "selection_text": "Home", "full_text": "Home 2.05"},
            ],
            payout_cents=2050,
        )
        self.assertTrue(res_ok.ready, res_ok.reason)
        self.assertEqual(drv_ok.waits_ms, [100])
        odds_step_ok = next(s for s in audit_ok.steps if s["action"] == "read_odds")
        self.assertEqual(odds_step_ok["dom_html"], "<div>fresh_attempt1</div>")
        self.assertEqual(odds_step_ok["outcome"], "ok")

        res_susp, drv_susp, audit_susp = self._run_prepare(
            dom_sequence=["<div>nav</div>", "<div>click_dom</div>", "<div>fresh_susp1</div>"],
            leg_infos=[
                {"live_odds": None, "suspended": False, "selection_text": "Home", "full_text": "Home"},
                {"live_odds": None, "suspended": True, "selection_text": "Home", "full_text": "Home"},
            ],
        )
        self.assertFalse(res_susp.ready)
        self.assertEqual(res_susp.status, AdapterPrepareStatus.SELECTION_SUSPENDED)
        self.assertEqual(drv_susp.waits_ms, [100])
        odds_step_susp = next(s for s in audit_susp.steps if s["action"] == "read_odds")
        self.assertEqual(odds_step_susp["dom_html"], "<div>fresh_susp1</div>")
        self.assertEqual(odds_step_susp["outcome"], "odds_check_failed")

    def test_none_odds_exhausts_2_retries_captures_fresh_dom_and_fails_closed(self) -> None:
        res, driver, audit = self._run_prepare(
            dom_sequence=["<div>nav</div>", "<div>click_dom</div>", "<div>fresh_missing_dom</div>"],
            leg_infos=[{"live_odds": None, "suspended": False, "selection_text": "Home", "full_text": "Home"}],
        )
        self.assertFalse(res.ready)
        self.assertEqual(res.status, AdapterPrepareStatus.ERROR)
        self.assertEqual(res.reason, "betslip_live_odds_missing")
        self.assertEqual(driver.waits_ms, [100, 100])
        odds_step = next(s for s in audit.steps if s["action"] == "read_odds")
        self.assertEqual(odds_step["dom_html"], "<div>fresh_missing_dom</div>")
        self.assertEqual(odds_step["outcome"], "odds_check_failed")

    def test_suspended_does_not_retry_and_captures_fresh_dom(self) -> None:
        res, driver, audit = self._run_prepare(
            dom_sequence=["<div>nav</div>", "<div>click_dom</div>", "<div>fresh_susp_dom</div>"],
            leg_infos=[{"live_odds": None, "suspended": True, "selection_text": "Home", "full_text": "Home"}],
        )
        self.assertFalse(res.ready)
        self.assertEqual(res.status, AdapterPrepareStatus.SELECTION_SUSPENDED)
        self.assertEqual(driver.waits_ms, [])
        odds_step = next(s for s in audit.steps if s["action"] == "read_odds")
        self.assertEqual(odds_step["dom_html"], "<div>fresh_susp_dom</div>")
        self.assertEqual(odds_step["outcome"], "odds_check_failed")

    def test_odds_dropped_does_not_retry_and_captures_fresh_dom(self) -> None:
        res, driver, audit = self._run_prepare(
            dom_sequence=["<div>nav</div>", "<div>click_dom</div>", "<div>fresh_drop_dom</div>"],
            leg_infos=[{"live_odds": Decimal("1.50"), "suspended": False, "selection_text": "Home", "full_text": "Home 1.50"}],
        )
        self.assertFalse(res.ready)
        self.assertEqual(res.status, AdapterPrepareStatus.ODDS_DROPPED)
        self.assertEqual(driver.waits_ms, [])
        odds_step = next(s for s in audit.steps if s["action"] == "read_odds")
        self.assertEqual(odds_step["dom_html"], "<div>fresh_drop_dom</div>")
        self.assertEqual(odds_step["outcome"], "odds_check_failed")

    def test_empty_slip_after_click_never_reclicks_or_fills(self) -> None:
        from itertools import count

        with patch("time.monotonic", side_effect=count(0, 0.1)):
            res, driver, audit = self._run_prepare(
                dom_sequence=["<div>nav</div>", "<div>empty</div>"],
                leg_infos=[], leg_calls_sequence=[[]],
            )
        self.assertFalse(res.ready)
        self.assertEqual(res.reason, "unexpected_betslip_leg_count:0")
        self.assertTrue(driver.waits_ms)
        self.assertEqual([s["outcome"] for s in audit.steps if s["action"] == "click_selection"],
                         ["unexpected_leg_count:0"])
        self.assertFalse(any(s["action"] == "fill_stake" for s in audit.steps))

    def test_leg_count_change_during_retry_fails_closed(self) -> None:
        slip = _PlainElement(text="Home")
        res0, drv0, _ = self._run_prepare(
            dom_sequence=["<div>nav</div>", "<div>click_dom</div>"],
            leg_infos=[{"live_odds": None, "suspended": False, "selection_text": "Home", "full_text": "Home"}],
            leg_calls_sequence=[[slip], [slip], []],
        )
        self.assertFalse(res0.ready)
        self.assertEqual(res0.status, AdapterPrepareStatus.SELECTION_NOT_FOUND)
        self.assertEqual(res0.reason, "unexpected_betslip_leg_count:0")
        self.assertEqual(drv0.waits_ms, [100])

        res2, drv2, _ = self._run_prepare(
            dom_sequence=["<div>nav</div>", "<div>click_dom</div>"],
            leg_infos=[{"live_odds": None, "suspended": False, "selection_text": "Home", "full_text": "Home"}],
            leg_calls_sequence=[[slip], [slip], [slip, slip]],
        )
        self.assertFalse(res2.ready)
        self.assertEqual(res2.status, AdapterPrepareStatus.BETSLIP_NOT_EMPTY)
        self.assertEqual(res2.reason, "unexpected_betslip_leg_count:2")
        self.assertEqual(drv2.waits_ms, [100])


class TestR32PrepareClickTargetFastPath(unittest.TestCase):
    def _adapter(self) -> _TestAdapter:
        return _TestAdapter(_FakeCdpDriver())

    def test_in_viewport_cdp_element_skips_scroll_and_checks_hit_once(self) -> None:
        ad = self._adapter()
        el = _FakeCdpElement(
            remote_handler=lambda fn, _arg: (
                {"visible": True, "enabled": True, "in_viewport": True, "x": 100.2, "y": 200.4, "width": 80, "height": 30}
                if fn == _CDP_CLICK_TARGET_PRECHECK_JS
                else None
            )
        )
        xy, err = ad._prepare_click_target(el)
        self.assertIsNone(err)
        self.assertEqual(xy, (140, 215))
        self.assertFalse(ad._last_prepare_click_scrolled)
        self.assertEqual(el.hit_calls, 1)
        self.assertEqual(el.scroll_calls, 0)
        self.assertEqual(el.box_calls, 0)
        self.assertEqual(el.visible_calls, 0)
        self.assertEqual(el.enabled_calls, 0)

    def test_out_of_viewport_cdp_element_falls_through_and_scrolls(self) -> None:
        ad = self._adapter()
        el = _FakeCdpElement(
            box=BoundingBox(x=10, y=50, width=100, height=40),
            remote_handler=lambda fn, _arg: (
                {"visible": True, "enabled": True, "in_viewport": False, "x": 10, "y": 1500, "width": 100, "height": 40}
                if fn == _CDP_CLICK_TARGET_PRECHECK_JS
                else None
            ),
        )
        xy, err = ad._prepare_click_target(el)
        self.assertIsNone(err)
        self.assertEqual(xy, (60, 70))
        self.assertTrue(ad._last_prepare_click_scrolled)
        self.assertEqual(el.scroll_calls, 1)
        self.assertEqual(el.box_calls, 1)
        self.assertEqual(el.hit_calls, 2)

    def test_hidden_disabled_and_blocked_fail_closed(self) -> None:
        ad = self._adapter()
        hidden_el = _FakeCdpElement(
            remote_handler=lambda _fn, _arg: {
                "visible": False, "enabled": True, "in_viewport": True, "x": 0, "y": 0, "width": 0, "height": 0
            }
        )
        xy, err = ad._prepare_click_target(hidden_el)
        self.assertIsNone(xy)
        self.assertEqual(err, "element_not_visible")
        self.assertTrue(ad._last_prepare_click_scrolled)
        self.assertEqual(hidden_el.hit_calls, 0)

        disabled_el = _FakeCdpElement(
            remote_handler=lambda _fn, _arg: {
                "visible": True, "enabled": False, "in_viewport": True, "x": 10, "y": 10, "width": 50, "height": 20
            }
        )
        xy, err = ad._prepare_click_target(disabled_el)
        self.assertIsNone(xy)
        self.assertEqual(err, "element_disabled")
        self.assertTrue(ad._last_prepare_click_scrolled)
        self.assertEqual(disabled_el.hit_calls, 0)

        blocked_el = _FakeCdpElement(
            hit_error=ElementClickInterceptedError("covered", reason="occluded", cx=35, cy=20),
            remote_handler=lambda _fn, _arg: {
                "visible": True, "enabled": True, "in_viewport": True, "x": 10, "y": 10, "width": 50, "height": 20
            },
        )
        xy, err = ad._prepare_click_target(blocked_el)
        self.assertIsNone(xy)
        self.assertTrue((err or "").startswith("hit_target_blocked:"))
        self.assertTrue(ad._last_prepare_click_scrolled)
        self.assertEqual(blocked_el.scroll_calls, 0)

    def test_precheck_js_error_and_malformed_snapshot_fall_back(self) -> None:
        ad = self._adapter()

        def _boom(_fn: str, _arg: Any) -> Any:
            raise BrowserDriverError("cdp boom")

        err_el = _FakeCdpElement(remote_handler=_boom)
        xy, err = ad._prepare_click_target(err_el)
        self.assertIsNone(err)
        self.assertEqual(xy, (60, 40))
        self.assertTrue(ad._last_prepare_click_scrolled)
        self.assertEqual(err_el.scroll_calls, 1)
        self.assertEqual(err_el.hit_calls, 2)

        bad_el = _FakeCdpElement(remote_handler=lambda _fn, _arg: {"partial": True})
        xy2, err2 = ad._prepare_click_target(bad_el)
        self.assertIsNone(err2)
        self.assertEqual(xy2, (60, 40))
        self.assertTrue(ad._last_prepare_click_scrolled)
        self.assertEqual(bad_el.scroll_calls, 1)

    def test_non_cdp_element_uses_existing_path(self) -> None:
        ad = self._adapter()
        el = _PlainElement(box=BoundingBox(x=20, y=40, width=60, height=20))
        xy, err = ad._prepare_click_target(el)
        self.assertIsNone(err)
        self.assertEqual(xy, (50, 50))
        self.assertTrue(ad._last_prepare_click_scrolled)
        self.assertEqual(el.scroll_calls, 1)
        self.assertEqual(el.hit_calls, 2)


class TestR32Step7AtomicVerification(unittest.TestCase):
    def _default_snap(self) -> dict[str, Any]:
        return {
            "wrapper_text": "Home 2.00 Stake 10 Payout 20.00",
            "leg_sel": ".betslip-leg",
            "leg_count": 1,
            "leg_sig": "data-event-id=ev1|data-market-id=m1|data-selection-id=s1|data-odds=2.00|data-suspended=",
            "attr_names": [],
        }

    def _default_verify(self, **overrides: Any) -> dict[str, Any]:
        data: dict[str, Any] = {
            "connected": True,
            "visible": True,
            "enabled": True,
            "tag_name": "INPUT",
            "inner_text": "",
            "attrs": _stake_attrs(),
            "value": "10",
            "wrapper_found": True,
            "wrapper_matches": True,
            "leg_count": 1,
            "leg_sel": ".betslip-leg",
            "leg_sig": "data-event-id=ev1|data-market-id=m1|data-selection-id=s1|data-odds=2.00|data-suspended=",
        }
        data.update(overrides)
        return data

    def _stake_field_snap(self) -> dict[str, Any]:
        return {"attrs": _stake_attrs(), "inner_text": ""}

    def _run_step7(
        self,
        *,
        adapter_cls: type[_TestAdapter] = _TestAdapter,
        snap_result: Any = "DEFAULT",
        verify_result: Any = "DEFAULT",
        did_scroll: bool = False,
        monkey_patch_final: bool = False,
        final_return: bool = False,
        cap_post: Optional[StakeCapBanner] = None,
        payout: Optional[int] = 2000,
        submit_err: Optional[str] = None,
        fresh_odds: Optional[Decimal] = Decimal("2.00"),
        fresh_suspended: bool = False,
        same_leg: bool = True,
        fresh_leg_count: int = 1,
    ) -> tuple[Any, list[str], int, list[tuple[str, Any]]]:
        driver = _FakeCdpDriver(dom_sequence=["<div>nav</div>", "<div>slip</div>", "<div>after_stake</div>"])
        adapter = adapter_cls(driver, minimal_prep_screenshots=True)
        call_order: list[str] = []
        final_calls = {"n": 0}
        snap_val = self._default_snap() if snap_result == "DEFAULT" else snap_result
        verify_val = self._default_verify() if verify_result == "DEFAULT" else verify_result

        def _stake_remote(fn: str, _arg: Any) -> Any:
            if fn == base_mod._CDP_STAKE_FIELD_SNAPSHOT_JS:
                return self._stake_field_snap()
            if fn == _CDP_CLICK_TARGET_PRECHECK_JS:
                return {"visible": True, "enabled": True, "in_viewport": True, "x": 20, "y": 200, "width": 120, "height": 30}
            if fn == _CDP_STEP7_SNAPSHOT_JS:
                if isinstance(snap_val, Exception):
                    raise snap_val
                return snap_val
            if fn == _CDP_STEP7_FINAL_VERIFY_JS:
                if isinstance(verify_val, Exception):
                    raise verify_val
                return verify_val
            return None

        pick_el = _FakeCdpElement(text="Home 2.00")
        slip_el = _FakeCdpElement(text="Home 2.00")
        stake_el = _FakeCdpElement(value="10", attrs={"name": "stake"}, remote_handler=_stake_remote)
        sub_el = _FakeCdpElement(
            text="Submit",
            remote_handler=lambda fn, _arg: (
                {
                    "visible": True,
                    "enabled": True,
                    "in_viewport": not did_scroll,
                    "x": 20,
                    "y": 300 if not did_scroll else 1500,
                    "width": 120,
                    "height": 40,
                }
                if fn == _CDP_CLICK_TARGET_PRECHECK_JS
                else None
            ),
        )

        no_cap = StakeCapBanner(detected=False)
        cap_seq = [no_cap, cap_post if cap_post is not None else no_cap]
        cap_i = {"i": 0}
        leg_i = {"i": 0}
        info_i = {"i": 0}
        same_i = {"i": 0}

        def _scan_cap() -> StakeCapBanner:
            idx = min(cap_i["i"], len(cap_seq) - 1)
            cap_i["i"] += 1
            return cap_seq[idx]

        def _legs() -> list[Any]:
            leg_i["i"] += 1
            # 1: post-pick wait loop, 2: post-pick re-query, 3: step 6 _still_valid, 4+: step 7
            if leg_i["i"] <= 3:
                return [slip_el]
            return [slip_el] * fresh_leg_count

        def _info(_el: Any) -> dict[str, Any]:
            info_i["i"] += 1
            # 1: step 5 read_odds, 2: step 6 _still_valid, 3+: step 7
            if info_i["i"] <= 2:
                return {"live_odds": Decimal("2.00"), "suspended": False, "selection_text": "Home", "full_text": "Home 2.00"}
            return {"live_odds": fresh_odds, "suspended": fresh_suspended, "selection_text": "Home", "full_text": "Home"}

        def _same(_el: Any, _inf: Any, _ident: Any) -> bool:
            same_i["i"] += 1
            # 1: step 6 _still_valid, 2+: step 7
            if same_i["i"] == 1:
                return True
            return same_leg

        def _payout() -> Optional[int]:
            call_order.append("payout")
            return payout

        def _locate_submit():
            call_order.append("locate_submit")
            if submit_err is not None:
                return "button.submit", None, submit_err
            return "button.submit", sub_el, None

        def _final_spy(identity, stake_cents, odds, payout_cents) -> bool:
            del identity, stake_cents, odds, payout_cents
            final_calls["n"] += 1
            return final_return

        if monkey_patch_final:
            adapter._final_slip_matches = _final_spy  # type: ignore[method-assign]

        with (
            patch.object(adapter, "check_session_health", return_value=_healthy()),
            patch.object(adapter, "_is_betslip_clean_empty", return_value=(True, "ok")),
            patch.object(adapter, "_find_selection_candidates", return_value=("button[data-id='s1']", [pick_el])),
            patch.object(adapter, "_read_candidate_odds", return_value=Decimal("2.00")),
            patch.object(adapter, "_pick_matches_request", return_value=True),
            patch.object(adapter, "_betslip_leg_elements", side_effect=_legs),
            patch.object(adapter, "_read_betslip_leg_info", side_effect=_info),
            patch.object(adapter, "_leg_identity", return_value=_Identity()),
            patch.object(adapter, "_leg_labels_match", return_value=True),
            patch.object(adapter, "_scan_stake_cap_banner", side_effect=_scan_cap),
            patch.object(adapter, "_locate_stake_input", return_value=('input[name="stake"]', stake_el, None)),
            patch.object(adapter, "_same_leg", side_effect=_same),
            patch.object(adapter, "_read_betslip_payout_cents", side_effect=_payout),
            patch.object(adapter, "_locate_submit_button", side_effect=_locate_submit),
        ):
            res = adapter.prepare_leg(
                match_url="https://example.test/match/1",
                market="1X2",
                selection="Home",
                stake_eur=10,
                min_acceptable_odds=Decimal("1.90"),
                market_id="m1",
                selection_id="s1",
            )
        return res, call_order, final_calls["n"], stake_el.remote_calls

    def test_atomic_fastpath_skips_final_slip_matches_and_keeps_payout_before_submit(self) -> None:
        res, order, _n, remote_calls = self._run_step7(did_scroll=False)
        self.assertTrue(res.ready, res.reason)
        self.assertEqual(order, ["payout", "locate_submit"])
        step7_fns = [fn for fn, _ in remote_calls if fn in (_CDP_STEP7_SNAPSHOT_JS, _CDP_STEP7_FINAL_VERIFY_JS)]
        self.assertEqual(step7_fns, [_CDP_STEP7_SNAPSHOT_JS, _CDP_STEP7_FINAL_VERIFY_JS])

    def test_atomic_fastpath_does_not_call_final_slip_matches_when_valid(self) -> None:
        # Spy via _locate_stake_input count: unpatched atomic path locates stake ONCE (step 6),
        # whereas _final_slip_matches calls _locate_stake_input a SECOND time.
        driver = _FakeCdpDriver(dom_sequence=["<div>nav</div>", "<div>slip</div>", "<div>after_stake</div>"])
        adapter = _TestAdapter(driver, minimal_prep_screenshots=True)
        locate_stake_calls = {"n": 0}

        def _stake_remote(fn: str, _arg: Any) -> Any:
            if fn == base_mod._CDP_STAKE_FIELD_SNAPSHOT_JS:
                return self._stake_field_snap()
            if fn == _CDP_CLICK_TARGET_PRECHECK_JS:
                return {"visible": True, "enabled": True, "in_viewport": True, "x": 20, "y": 200, "width": 120, "height": 30}
            if fn == _CDP_STEP7_SNAPSHOT_JS:
                return self._default_snap()
            if fn == _CDP_STEP7_FINAL_VERIFY_JS:
                return self._default_verify()
            return None

        pick_el = _FakeCdpElement(text="Home 2.00")
        slip_el = _FakeCdpElement(text="Home 2.00")
        stake_el = _FakeCdpElement(value="10", attrs={"name": "stake"}, remote_handler=_stake_remote)
        sub_el = _FakeCdpElement(
            text="Submit",
            remote_handler=lambda fn, _arg: (
                {"visible": True, "enabled": True, "in_viewport": True, "x": 20, "y": 300, "width": 120, "height": 40}
                if fn == _CDP_CLICK_TARGET_PRECHECK_JS
                else None
            ),
        )

        def _locate_stake():
            locate_stake_calls["n"] += 1
            return 'input[name="stake"]', stake_el, None

        with (
            patch.object(adapter, "check_session_health", return_value=_healthy()),
            patch.object(adapter, "_is_betslip_clean_empty", return_value=(True, "ok")),
            patch.object(adapter, "_find_selection_candidates", return_value=("button[data-id='s1']", [pick_el])),
            patch.object(adapter, "_read_candidate_odds", return_value=Decimal("2.00")),
            patch.object(adapter, "_pick_matches_request", return_value=True),
            patch.object(adapter, "_betslip_leg_elements", return_value=[slip_el]),
            patch.object(
                adapter,
                "_read_betslip_leg_info",
                return_value={"live_odds": Decimal("2.00"), "suspended": False, "selection_text": "Home", "full_text": "Home 2.00"},
            ),
            patch.object(adapter, "_leg_identity", return_value=_Identity()),
            patch.object(adapter, "_leg_labels_match", return_value=True),
            patch.object(adapter, "_scan_stake_cap_banner", return_value=StakeCapBanner(detected=False)),
            patch.object(adapter, "_locate_stake_input", side_effect=_locate_stake),
            patch.object(adapter, "_same_leg", return_value=True),
            patch.object(adapter, "_read_betslip_payout_cents", return_value=2000),
            patch.object(adapter, "_locate_submit_button", return_value=("button.submit", sub_el, None)),
        ):
            res = adapter.prepare_leg(
                match_url="https://example.test/match/1",
                market="1X2",
                selection="Home",
                stake_eur=10,
                min_acceptable_odds=Decimal("1.90"),
                market_id="m1",
                selection_id="s1",
            )
        self.assertTrue(res.ready, res.reason)
        self.assertEqual(locate_stake_calls["n"], 1, "atomic Step 7 must skip duplicate _final_slip_matches")

    def test_atomic_fallbacks_trigger_final_slip_matches_on_any_mismatch(self) -> None:
        cases = {
            "wrapper_text_changed": {"verify_result": self._default_verify(wrapper_matches=False)},
            "stake_value_changed": {"verify_result": self._default_verify(value="20")},
            "leg_count_changed": {"verify_result": self._default_verify(leg_count=2)},
            "leg_sig_changed": {"verify_result": self._default_verify(leg_sig="data-suspended=true")},
            "stake_readonly": {"verify_result": self._default_verify(attrs={**_stake_attrs(), "readonly": ""})},
            "verify_error": {"verify_result": BrowserDriverError("detached")},
            "snapshot_none": {"snap_result": None},
            "did_scroll": {"did_scroll": True},
        }
        for name, kw in cases.items():
            with self.subTest(case=name):
                driver = _FakeCdpDriver(dom_sequence=["<div>nav</div>", "<div>slip</div>", "<div>after_stake</div>"])
                adapter = _TestAdapter(driver, minimal_prep_screenshots=True)
                snap_val = kw.get("snap_result", self._default_snap())
                verify_val = kw.get("verify_result", self._default_verify())
                did_scroll = kw.get("did_scroll", False)
                locate_stake_calls = {"n": 0}

                def _stake_remote(fn: str, _arg: Any, sv=snap_val, vv=verify_val) -> Any:
                    if fn == base_mod._CDP_STAKE_FIELD_SNAPSHOT_JS:
                        return self._stake_field_snap()
                    if fn == _CDP_CLICK_TARGET_PRECHECK_JS:
                        return {"visible": True, "enabled": True, "in_viewport": True, "x": 20, "y": 200, "width": 120, "height": 30}
                    if fn == _CDP_STEP7_SNAPSHOT_JS:
                        if isinstance(sv, Exception):
                            raise sv
                        return sv
                    if fn == _CDP_STEP7_FINAL_VERIFY_JS:
                        if isinstance(vv, Exception):
                            raise vv
                        return vv
                    return None

                pick_el = _FakeCdpElement(text="Home 2.00")
                slip_el = _FakeCdpElement(text="Home 2.00")
                stake_el = _FakeCdpElement(value="10", attrs={"name": "stake"}, remote_handler=_stake_remote)
                sub_el = _FakeCdpElement(
                    text="Submit",
                    remote_handler=lambda fn, _arg, ds=did_scroll: (
                        {"visible": True, "enabled": True, "in_viewport": not ds, "x": 20, "y": 1500 if ds else 300, "width": 120, "height": 40}
                        if fn == _CDP_CLICK_TARGET_PRECHECK_JS
                        else None
                    ),
                )

                def _locate_stake():
                    locate_stake_calls["n"] += 1
                    # Force fallback _final_slip_matches to fail cleanly on its second call.
                    if locate_stake_calls["n"] >= 2:
                        return None, None, "stake_input_not_found"
                    return 'input[name="stake"]', stake_el, None

                with (
                    patch.object(adapter, "check_session_health", return_value=_healthy()),
                    patch.object(adapter, "_is_betslip_clean_empty", return_value=(True, "ok")),
                    patch.object(adapter, "_find_selection_candidates", return_value=("button[data-id='s1']", [pick_el])),
                    patch.object(adapter, "_read_candidate_odds", return_value=Decimal("2.00")),
                    patch.object(adapter, "_pick_matches_request", return_value=True),
                    patch.object(adapter, "_betslip_leg_elements", return_value=[slip_el]),
                    patch.object(
                        adapter,
                        "_read_betslip_leg_info",
                        return_value={"live_odds": Decimal("2.00"), "suspended": False, "selection_text": "Home", "full_text": "Home 2.00"},
                    ),
                    patch.object(adapter, "_leg_identity", return_value=_Identity()),
                    patch.object(adapter, "_leg_labels_match", return_value=True),
                    patch.object(adapter, "_scan_stake_cap_banner", return_value=StakeCapBanner(detected=False)),
                    patch.object(adapter, "_locate_stake_input", side_effect=_locate_stake),
                    patch.object(adapter, "_same_leg", return_value=True),
                    patch.object(adapter, "_read_betslip_payout_cents", return_value=2000),
                    patch.object(adapter, "_locate_submit_button", return_value=("button.submit", sub_el, None)),
                ):
                    res = adapter.prepare_leg(
                        match_url="https://example.test/match/1",
                        market="1X2",
                        selection="Home",
                        stake_eur=10,
                        min_acceptable_odds=Decimal("1.90"),
                        market_id="m1",
                        selection_id="s1",
                    )
                self.assertEqual(locate_stake_calls["n"], 2, f"case {name} must fall back to _final_slip_matches")
                self.assertFalse(res.ready)
                self.assertEqual(res.status, AdapterPrepareStatus.SELECTION_AMBIGUOUS)
                self.assertEqual(res.reason, "betslip_changed_before_ready")

    def test_overridden_and_monkey_patched_final_slip_matches_bypass_atomic(self) -> None:
        res_sub, _, _, calls_sub = self._run_step7(adapter_cls=_OverriddenFinalAdapter, did_scroll=False)
        self.assertTrue(res_sub.ready, res_sub.reason)
        self.assertEqual([fn for fn, _ in calls_sub if fn in (_CDP_STEP7_SNAPSHOT_JS, _CDP_STEP7_FINAL_VERIFY_JS)], [])

        res_mp, _, mp_calls, calls_mp = self._run_step7(monkey_patch_final=True, final_return=False, did_scroll=False)
        self.assertFalse(res_mp.ready)
        self.assertEqual(res_mp.reason, "betslip_changed_before_ready")
        self.assertEqual(mp_calls, 1)
        self.assertEqual([fn for fn, _ in calls_mp if fn in (_CDP_STEP7_SNAPSHOT_JS, _CDP_STEP7_FINAL_VERIFY_JS)], [])

    def test_step7_failure_precedence_preserved(self) -> None:
        cases = [
            ("STAKE_CAPPED", {"cap_post": StakeCapBanner(detected=True, offered_max_stake_cents=500), "fresh_leg_count": 2}, AdapterPrepareStatus.STAKE_CAPPED),
            ("BETSLIP_NOT_EMPTY", {"fresh_leg_count": 2, "fresh_suspended": True}, AdapterPrepareStatus.BETSLIP_NOT_EMPTY),
            ("SELECTION_SUSPENDED", {"fresh_suspended": True, "same_leg": False}, AdapterPrepareStatus.SELECTION_SUSPENDED),
            ("SELECTION_AMBIGUOUS", {"same_leg": False, "fresh_odds": Decimal("1.10")}, AdapterPrepareStatus.SELECTION_AMBIGUOUS),
            ("ODDS_DROPPED", {"fresh_odds": Decimal("1.10"), "payout": None}, AdapterPrepareStatus.ODDS_DROPPED),
            ("PAYOUT_MISMATCH", {"payout": 100, "submit_err": "submit_button_not_found"}, AdapterPrepareStatus.PAYOUT_MISMATCH),
            ("SUBMIT_UNAVAILABLE", {"submit_err": "submit_button_not_found"}, AdapterPrepareStatus.SUBMIT_UNAVAILABLE),
        ]
        for label, kw, expected in cases:
            with self.subTest(failure=label):
                res, _, _, _ = self._run_step7(**kw)
                self.assertFalse(res.ready)
                self.assertEqual(res.status, expected)

    def test_js_helpers_parse_cleanly_if_node_available(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        for name, js in (
            ("precheck", _CDP_CLICK_TARGET_PRECHECK_JS),
            ("step7_snap", _CDP_STEP7_SNAPSHOT_JS),
            ("step7_verify", _CDP_STEP7_FINAL_VERIFY_JS),
        ):
            with self.subTest(helper=name):
                proc = subprocess.run(
                    [node, "--check"],
                    input=f"const f = ({js});\n",
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)


class TestFortunaPayoutRecalcRetryR32d(unittest.TestCase):
    def _run_fortuna(self, *, stake_eur: int, payouts: list[Optional[int]], active: bool = True):
        from surebet.execution.adapters.fortuna import FortunaSKAdapter

        driver = _FakeCdpDriver()
        adapter = FortunaSKAdapter(driver, audit=_RecordingAudit())
        remote_calls: list[str] = []

        def remote(fn, _arg):
            remote_calls.append(fn)
            if "activeElement" in fn:
                return active
            if "blur" in fn:
                return True
            return None

        pick_el = _FakeCdpElement(text="1.36", attrs={"data-id": "ufo:opt:1yr-0jc-000-00"}, remote_handler=remote)
        leg_el = _FakeCdpElement(text="Home 1.36", remote_handler=remote)
        stake_el = _FakeCdpElement(value=str(stake_eur), attrs={"data-test": "betslip-payin-input"}, remote_handler=remote)
        sub_el = _FakeCdpElement(text=f"STAVIŤ {stake_eur},00 €", remote_handler=remote)
        health = SessionHealthResult(
            bookmaker="FortunaSK",
            status=SessionHealthStatus.LOGGED_IN,
            healthy=True,
            logged_in=True,
            balance_minor=10000,
        )
        p_idx = {"i": 0}

        def next_payout():
            idx = min(p_idx["i"], len(payouts) - 1)
            p_idx["i"] += 1
            return payouts[idx]

        def payout_snapshot(driver, body, args, *, wait=False):
            from .fortuna import _PAYOUT_JS
            if body != _PAYOUT_JS:
                return None
            if wait and p_idx["i"] >= len(payouts):
                driver.wait_ms(args[0])
            cents = next_payout()
            return None if cents is None else f"Výhra: {cents // 100},{cents % 100:02d} EUR"

        leg_info = {
            "selection_id": "ufo:opt:1yr-0jc-000-00",
            "market_text": "Víťaz zápasu",
            "selection_text": "1",
            "match_text": "A - B",
            "live_odds": Decimal("1.36"),
            "suspended": False,
            "full_text": "A - B Víťaz zápasu: 1 1.36",
        }
        with (
            patch.object(adapter, "_url_matches_requested", return_value=True),
            patch.object(adapter, "check_session_health", return_value=health),
            patch.object(adapter, "_is_betslip_clean_empty", return_value=(True, None)),
            patch.object(adapter, "_find_selection_candidates", return_value=("button.odds-button", [pick_el])),
            patch.object(adapter, "_pick_matches_request", return_value=True),
            patch.object(adapter, "_read_candidate_odds", return_value=Decimal("1.36")),
            patch.object(adapter, "_betslip_leg_elements", return_value=[leg_el]),
            patch.object(adapter, "_read_betslip_leg_info", return_value=leg_info),
            patch.object(adapter, "_leg_labels_match", return_value=True),
            patch.object(adapter, "_scan_stake_cap_banner", return_value=StakeCapBanner.none()),
            patch.object(adapter, "_locate_stake_input", return_value=('input[data-test="betslip-payin-input"]', stake_el, None)),
            patch.object(adapter, "_stake_field_matches", return_value=True),
            patch.object(adapter, "_prepare_click_target", return_value=((10.0, 20.0), None)),
            patch.object(adapter, "_still_valid", return_value=True),
            patch.object(adapter, "_same_leg", return_value=True),
            patch.object(adapter, "_read_betslip_payout_cents", side_effect=next_payout),
            patch.object(adapter, "_locate_submit_button", return_value=("button[data-test='betslip-submit']", sub_el, None)),
            patch.object(adapter, "_final_slip_matches", return_value=True),
            patch.object(adapter, "_capture_dom_html", return_value="<div></div>"),
            patch.object(adapter, "_safe_screenshot", return_value=None),
        ):
            self.enterContext(patch("surebet.execution.adapters.fortuna._page_read", side_effect=payout_snapshot))
            clock = self.enterContext(patch("surebet.execution.adapters.fortuna.time"))
            clock.monotonic.side_effect = lambda: sum(driver.waits_ms) / 1000
            res = adapter.prepare_leg(
                match_url="https://www.ifortuna.sk/stavkovanie/basketbal/cesko/a-b",
                market="Víťaz zápasu",
                selection="1",
                stake_eur=stake_eur,
                min_acceptable_odds=Decimal("1.01"),
                selection_id="ufo:opt:1yr-0jc-000-00",
                event_name="A - B",
            )
        return res, driver, remote_calls, p_idx["i"]

    def test_stale_680_recovers_to_272_after_blur_and_poll(self) -> None:
        res, drv, remote_calls, payout_reads = self._run_fortuna(stake_eur=2, payouts=[680, 680, 680, 272])
        self.assertTrue(res.ready, res.reason)
        self.assertTrue(any("blur" in fn for fn in remote_calls))
        self.assertEqual(drv.waits_ms, [])
        self.assertEqual(payout_reads, 4)

    def test_matching_680_first_read_has_zero_overhead(self) -> None:
        res, drv, remote_calls, payout_reads = self._run_fortuna(stake_eur=5, payouts=[680])
        self.assertTrue(res.ready, res.reason)
        self.assertFalse(any("blur" in fn or "activeElement" in fn for fn in remote_calls))
        self.assertEqual(drv.waits_ms, [])
        self.assertEqual(payout_reads, 1)

    def test_persistently_wrong_payout_fails_closed(self) -> None:
        res, drv, remote_calls, _ = self._run_fortuna(stake_eur=2, payouts=[999])
        self.assertFalse(res.ready)
        self.assertEqual(res.status, AdapterPrepareStatus.PAYOUT_MISMATCH)
        self.assertIn("observed=999", res.reason)
        self.assertTrue(any("blur" in fn for fn in remote_calls))
        self.assertEqual(sum(drv.waits_ms), 450)


if __name__ == "__main__":
    unittest.main()
