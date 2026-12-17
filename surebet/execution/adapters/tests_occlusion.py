"""Focused edge tests: pre-press hit-target obstruction (promo overlays) in the active base adapter.

Covers:
- non-clicking verification via ``_prepare_click_target`` (no click/fill on obstruction),
- final pre-submit / dry_run_halt revalidation (overlay appears AFTER validation),
- ``ElementClickInterceptedError`` -> ABORTED (pre-press, never dispatched) vs
  post-press ``BrowserDriverError`` -> UNCERTAIN with strictly zero retries,
- ``clear_incomplete`` audit evidence and no blind re-click of the same control,
- sanitized occluder metadata (static token shapes only), no page text,
- legacy test doubles without ``assert_hit_target`` keep working.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from surebet.execution.adapters import (
    AdapterPrepareStatus,
    AdapterSubmitStatus,
    AnomalyCode,
    BrowserDriverError,
    FortunaSKAdapter,
    PilotArmGuard,
)
from surebet.execution.adapters.driver import ElementClickInterceptedError
from surebet.execution.adapters.tests_adapters import (
    FakeElement,
    _build_fortuna_match_driver,
)
from surebet.execution.audit import AuditRecorder, read_attempt

MATCH_URL = "https://www.ifortuna.sk/stavkovanie/futbal/slovan-trnav"


def _occluded_error(*, reason: str = "occluded") -> ElementClickInterceptedError:
    return ElementClickInterceptedError(
        f"Hit-target validation failed at center (100,50): {reason}",
        reason=reason,
        cx=100,
        cy=50,
        occluder={"tag": "div", "class": ["promo-overlay"], "role": "dialog"},
        portal={"selector": '[data-test="promo-modal"]'},
        close={"tag": "button", "class": ["promo-close"]},
    )


def _occlude_after(el: FakeElement, *, pass_times: int) -> dict[str, int]:
    """Let the first ``pass_times`` hit checks pass, then raise certified pre-press interception."""
    orig = el.assert_hit_target
    state = {"n": 0}

    def _wrapped() -> None:
        state["n"] += 1
        if state["n"] > pass_times:
            raise _occluded_error()
        orig()

    el.assert_hit_target = _wrapped  # type: ignore[method-assign]
    return state


def _prepare(adapter: FortunaSKAdapter) -> Any:
    return adapter.prepare_leg(
        MATCH_URL,
        "Zápas",
        "Slovan",
        5,
        Decimal("2.10"),
        selection_id="ufo:opt:m1-k1-1",
        market_id="ufo:mkt:m1-k1",
        leg="LEG1",
    )


class TestHitTargetObstruction(unittest.TestCase):
    def test_dry_run_halt_revalidates_and_aborts_with_zero_clicks(self) -> None:
        drv, state = _build_fortuna_match_driver(odds="2.15")
        with tempfile.TemporaryDirectory() as tmp:
            with AuditRecorder(audit_root=Path(tmp) / "audit", bookmaker="FortunaSK", dry_run=True) as rec:
                adapter = FortunaSKAdapter(drv, audit=rec, poll_interval_s=0.01)
                prep = _prepare(adapter)
                self.assertTrue(prep.ready, prep.reason)

                # Overlay appears only AFTER prepare's readiness validation:
                # submit_leg's _prepare_click_target does 2 hit checks, final halt revalidation is #3.
                _occlude_after(state["submit_btn"], pass_times=2)

                res = adapter.submit_leg(prep, dry_run=True, leg="LEG1")
                self.assertEqual(res.status, AdapterSubmitStatus.ABORTED)
                self.assertTrue(res.dry_run)
                self.assertEqual(state["submit_clicks"], 0, "dry_run must never press submit")
                self.assertIn("hit_target_blocked", res.reason)
                self.assertEqual(res.anomaly_code, AnomalyCode.DOM_SELECTOR_MISSING)

                bundle = read_attempt(rec.attempt_dir)
                blocked = [s for s in bundle.steps if s["outcome"] == "hit_target_blocked"]
                self.assertTrue(blocked, [s["action"] for s in bundle.steps])
                step = blocked[-1]
                self.assertEqual(step["state"], "DRY_RUN_HALT")
                self.assertIsNotNone(step["after_screenshot"])
                meta = step["meta"]
                self.assertEqual(meta["hit_target"], "blocked")
                self.assertEqual(meta["hit_reason"], "occluded")
                self.assertEqual(meta["occluder"]["tag"], "div")
                self.assertEqual(meta["portal"]["selector"], '[data-test="promo-modal"]')
                self.assertEqual(meta["close"]["tag"], "button")
                self.assertEqual((meta["cx"], meta["cy"]), (100, 50))

    def test_blocked_fill_never_writes_and_is_audited(self) -> None:
        drv, state = _build_fortuna_match_driver(odds="2.15")
        stake_el = state["stake_el"]
        orig_pick_click = state["pick_btn"].on_click

        def _on_pick(el: FakeElement) -> None:
            orig_pick_click(el)
            stake_el.assert_hit_target = _raise_occluded  # type: ignore[method-assign]

        state["pick_btn"].on_click = _on_pick

        adapter = FortunaSKAdapter(drv, poll_interval_s=0.01)
        prep = _prepare(adapter)
        self.assertFalse(prep.ready)
        self.assertEqual(prep.status, AdapterPrepareStatus.ERROR)
        self.assertIn("hit_target_blocked", prep.reason)
        self.assertEqual(stake_el.fill_history, [], "no input may reach an obstructed field")
        self.assertEqual(stake_el.value, "")

    def test_clear_incomplete_does_not_reclick_same_control(self) -> None:
        drv, _state = _build_fortuna_match_driver(odds="2.15", stale_leg=True)
        clear_btn = drv.elements['[data-test="betslip-clear"]'][0]

        def _click(*, timeout_ms: int = 5000) -> None:
            del timeout_ms
            clear_btn.click_count += 1
            raise _occluded_error()

        clear_btn.click = _click  # type: ignore[method-assign]

        class _Audit:
            def __init__(self) -> None:
                self.steps: list[dict[str, Any]] = []

            def record_step(self, **kwargs: Any) -> int:
                self.steps.append(kwargs)
                return len(self.steps)

        audit = _Audit()
        adapter = FortunaSKAdapter(drv, poll_interval_s=0.01)
        self.assertFalse(adapter.clear_betslip(audit=audit, leg="LEG1"))
        self.assertEqual(clear_btn.click_count, 1, "obstructed control must not be re-clicked")
        self.assertEqual(len(audit.steps), 1, "no fallback retry after a failed clear press")
        self.assertEqual(audit.steps[0]["outcome"], "clear_incomplete")
        self.assertEqual(audit.steps[0]["meta"]["hit_target"], "blocked")
        self.assertEqual(audit.steps[0]["meta"]["occluder"]["tag"], "div")

    def test_live_prepress_interception_aborts_without_uncertain(self) -> None:
        drv, state = _build_fortuna_match_driver(odds="2.15")
        guard = PilotArmGuard.armed(arm_token="arm-1", env={"PHASE_B_LIVE_EXECUTION": "1"})
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        rec = self.enterContext(AuditRecorder(audit_root=Path(tmp) / "audit", bookmaker="FortunaSK", dry_run=False))
        adapter = FortunaSKAdapter(drv, pilot_guard=guard, audit=rec, poll_interval_s=0.01)
        prep = _prepare(adapter)
        self.assertTrue(prep.ready, prep.reason)

        def _click(*, timeout_ms: int = 5000) -> None:
            del timeout_ms
            raise _occluded_error()

        state["submit_btn"].click = _click  # type: ignore[method-assign]

        res = adapter.submit_leg(prep, dry_run=False, leg="LEG1", receipt_timeout_s=0.05)
        self.assertEqual(res.status, AdapterSubmitStatus.ABORTED)
        self.assertFalse(res.dry_run)
        self.assertIsNotNone(res.audit_step_seq)
        step = next(s for s in read_attempt(rec.attempt_dir).steps if s["step_seq"] == res.audit_step_seq)
        self.assertEqual((step["action"], step["outcome"]), ("submit_click", "hit_target_blocked"))
        self.assertIsNone(res.ticket_id)
        self.assertEqual(state["submit_clicks"], 0, "pre-press interception never dispatches")

    def test_postpress_driver_failure_stays_uncertain_single_click(self) -> None:
        drv, state = _build_fortuna_match_driver(odds="2.15")
        guard = PilotArmGuard.armed(arm_token="arm-1", env={"PHASE_B_LIVE_EXECUTION": "1"})
        adapter = FortunaSKAdapter(drv, pilot_guard=guard, poll_interval_s=0.01)
        prep = _prepare(adapter)
        self.assertTrue(prep.ready, prep.reason)

        def _click(*, timeout_ms: int = 5000) -> None:
            del timeout_ms
            state["submit_clicks"] += 1
            raise BrowserDriverError("Click failed: transport drop after dispatch")

        state["submit_btn"].click = _click  # type: ignore[method-assign]

        res = adapter.submit_leg(prep, dry_run=False, leg="LEG1", receipt_timeout_s=0.05)
        self.assertEqual(res.status, AdapterSubmitStatus.UNCERTAIN)
        self.assertEqual(res.anomaly_code, AnomalyCode.UNCERTAIN)
        self.assertEqual(state["submit_clicks"], 1, "zero blind retry after a true press")

    def test_legacy_element_without_assert_hit_target_still_prepares(self) -> None:
        drv, state = _build_fortuna_match_driver(odds="2.15")
        # Legacy doubles predate assert_hit_target: non-callable attribute = no verification.
        for el in (state["pick_btn"], state["stake_el"], state["submit_btn"]):
            el.assert_hit_target = None  # type: ignore[assignment]

        adapter = FortunaSKAdapter(drv, poll_interval_s=0.01)
        prep = _prepare(adapter)
        self.assertTrue(prep.ready, prep.reason)
        res = adapter.submit_leg(prep, dry_run=True, leg="LEG1")
        self.assertEqual(res.status, AdapterSubmitStatus.DRY_RUN_HALT)
        self.assertEqual(state["submit_clicks"], 0)


def _raise_occluded() -> None:
    raise _occluded_error(reason="pointer-events-none")


if __name__ == "__main__":
    unittest.main(verbosity=2)