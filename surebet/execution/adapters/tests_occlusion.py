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
from unittest.mock import Mock, patch

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from surebet.execution.adapter import CancelStatus
from surebet.execution.adapters import (
    AdapterPrepareStatus,
    AdapterSubmitStatus,
    AnomalyCode,
    BrowserDriverError,
    FortunaSKAdapter,
    NikeSKAdapter,
    PilotArmGuard,
    StornoStatus,
)
from surebet.execution.adapters.driver import ElementClickInterceptedError
from surebet.execution.adapters.tests_adapters import (
    FakeElement,
    _build_fortuna_match_driver,
    _build_nike_match_driver,
    _build_storno_driver,
    _find_chrome,
)
from surebet.execution.audit import AuditRecorder, read_attempt
from surebet.execution.pilot_audit import PilotAuditStore

MATCH_URL = "https://www.ifortuna.sk/stavkovanie/futbal/slovan-trnav"


def setUpModule() -> None:
    # These cases are about the rest of the LIVE path; tests_r36_submit covers the odds-change stop.
    unittest.enterModuleContext(patch.object(FortunaSKAdapter, "_odds_policy", lambda self: None))


def _occluded_error(*, reason: str = "occluded") -> ElementClickInterceptedError:
    return ElementClickInterceptedError(
        f"Hit-target validation failed at center (100,50): {reason}",
        reason=reason,
        cx=100,
        cy=50,
        occluder={"tag": "div", "class_tokens": ["bonus-popup-toast", "profile-987"]},
        portal={"present": True, "host_tag": "div", "host_class_tokens": ["bonus-manager-popup-root"]},
        close={"present": True, "tag": "button", "class_tokens": ["promo-close"]},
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
    def test_only_known_marker_tokens_survive_malformed_detail(self) -> None:
        drv, _ = _build_fortuna_match_driver(odds="2.15")
        adapter = FortunaSKAdapter(drv)
        long = "modal-" + "x" * 10000
        exc = ElementClickInterceptedError(
            "private page text", reason=long, cx=True, cy=10**100,
            occluder={"tag": "account-123", "id": "private", "data_test": "private", "role": "private",
                      "class_tokens": [long, "modal", "modal", {}, "overlay-123", "backdrop"]},
            portal={"present": False, "selector": "#private", "host_class_tokens": "modal"},
            close={"present": "false", "tag": long, "value": "private", "classes": ["private"]},
        )
        meta = adapter._occlusion_meta(selector=None, exc=exc)
        self.assertEqual(meta["occluder"], {"classes": ["modal", "backdrop"]})
        self.assertEqual(meta["portal"], {"present": False})
        self.assertNotIn("close", meta)
        self.assertNotIn("private", str(meta))
        self.assertNotIn("modal-", str(meta))
        self.assertNotIn("cx", meta)
        self.assertNotIn("cy", meta)

    def test_hover_timeout_evidence_never_certifies_an_interception(self) -> None:
        drv, _ = _build_fortuna_match_driver(odds="2.15")
        adapter = FortunaSKAdapter(drv)
        for detail in (None, {}, {"reason": "occluded"}, {"reason": "no-hit", "occluder": {"tag": "div"}},
                       {"reason": "occluded", "occluder": {"id": "private"}}, _occluded_error().detail):
            exc = BrowserDriverError("hover timeout")
            if detail is not None:
                exc.detail = detail
            outcome, meta, reason = adapter._input_failure(exc, selector=None)
            self.assertEqual((outcome, reason), ("input_driver_error", "input_driver_error:hover timeout"))
            if detail and "portal" in detail:
                self.assertEqual((meta["hit_target"], meta["hit_reason"]), ("unverified", "occluded"))
                self.assertEqual(meta["occluder"], {"tag": "div", "classes": ["bonus-popup-toast"]})
                self.assertEqual(meta["portal"]["host_classes"], ["bonus-manager-popup-root"])
                self.assertEqual(meta["close"]["classes"], ["promo-close"])
            else:
                self.assertEqual(meta, {"input_error": "hover timeout", "selector": None})

    def test_pilot_clear_proof_for_empty_removed_and_blocked_slips(self) -> None:
        from surebet.execution.adapters.base import _LegMark, _leg_key, _slip_lines

        for case in ("fortuna_empty", "nike_empty", "remove", "blocked", "clear"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                mark = None
                if case == "fortuna_empty":
                    drv, state = _build_fortuna_match_driver()
                    adapter = FortunaSKAdapter(drv)
                else:
                    drv, state = _build_nike_match_driver()
                    adapter = NikeSKAdapter(drv)
                    if case != "nike_empty":
                        marker = drv.elements.pop(".te-empty .te-empty-text")
                        slip = drv.elements['[data-atid="te-slip"]'][0]
                        slip.text = "Trnava"
                        sel = '[data-atid="te-pick-close-button"]' if case == "clear" else '[data-atid="ts-pick-remove"]'

                        def remove(el):
                            el.visible = False
                            slip.children['[data-atid="ts-pick-view"]'] = []
                            drv.elements['[data-atid="ts-pick-view"]'] = []
                            drv.elements[".te-empty .te-empty-text"] = marker

                        button = FakeElement(on_click=remove)
                        if case == "blocked":
                            button.click = Mock(side_effect=_occluded_error())
                        leg_el = FakeElement(
                            text="Slovan - Trnava\nZápas : Trnava\n2.15",
                            attrs={"id": "te-pick-simple-555-777"},
                            children={sel: [button]},
                        )
                        slip.children['[data-atid="ts-pick-view"]'] = [leg_el]
                        drv.elements['[data-atid="ts-pick-view"]'] = [leg_el]
                        info = adapter._read_betslip_leg_info(leg_el)
                        mark = _LegMark(_slip_lines(info["raw_text"]), _leg_key(leg_el, info))
                        # Negative check: unowned clear_betslip() leaves slip intact with 0 clicks.
                        self.assertFalse(adapter.clear_betslip())
                        self.assertEqual(button.click_count, 0)
                        self.assertEqual(len(slip.children['[data-atid="ts-pick-view"]']), 1)
                drv.outer_html = Mock(return_value='<div title="private-canary"><input value="private-canary"></div>')
                store = PilotAuditStore(tmp)
                with store.start_attempt() as audit:
                    self.assertEqual(adapter.clear_betslip(mark=mark, audit=audit), case != "blocked")
                    audit.write_summary({})
                step, = store.read_attempt(audit.attempt_id)["timeline"]
                self.assertEqual(step["action"], "clear_betslip")
                self.assertEqual(step["outcome"], "clear_incomplete" if case == "blocked" else "ok")
                self.assertEqual(state["submit_clicks"], 0)
                root = Path(tmp) / audit.attempt_id
                self.assertTrue((root / step["after_screenshot"]).read_bytes().startswith(b"\x89PNG"))
                self.assertNotIn('value="private-canary"', (root / step["dom_snapshot"]).read_text())
                self.assertEqual(step["meta"]["dom_outline"], "<div><input></div>")
                self.assertNotIn("private-canary", str(step))

    def test_pilot_audit_retains_late_promo_without_retry(self) -> None:
        from surebet.execution.adapters.base import _LegMark, _leg_key, _slip_lines

        drv, state = _build_fortuna_match_driver(odds="2.15", stale_leg=True)
        clear = drv.elements['[data-test="betslip-clear"]'][0]
        exc = _occluded_error()
        exc.close = {"present": False}
        clear.click = Mock(side_effect=exc)
        leg_el = state["betslip_wrapper"].children['[data-test="betslip-leg"]'][0]
        leg_el.children['[data-test="betslip-leg-remove-button"]'] = [clear]
        ad = FortunaSKAdapter(drv)
        info = ad._read_betslip_leg_info(leg_el)
        mark = _LegMark(_slip_lines(info["raw_text"]), _leg_key(leg_el, info))
        # Negative check: unowned clear_betslip() leaves leg intact with 0 clicks.
        self.assertFalse(ad.clear_betslip())
        clear.click.assert_not_called()
        with tempfile.TemporaryDirectory() as tmp:
            store = PilotAuditStore(Path(tmp) / "audit")
            with store.start_attempt() as audit:
                self.assertFalse(ad.clear_betslip(mark=mark, audit=audit, leg="LEG1"))
                audit.write_summary({"mode": "DRY_RUN", "status": "ABORTED"})
            clear.click.assert_called_once()
            steps = store.read_attempt(audit.attempt_id)["timeline"]
            self.assertEqual([s["outcome"] for s in steps], ["clear_incomplete"])
            meta = steps[0]["meta"]
            self.assertEqual(meta["occluder"], {"tag": "div", "classes": ["bonus-popup-toast"]})
            self.assertEqual(meta["portal"], {"present": True, "host_tag": "div",
                                              "host_classes": ["bonus-manager-popup-root"]})
            self.assertEqual(meta["close"], {"present": False})

    def test_submit_readiness_obstruction_is_audited_on_prepare_and_recheck(self) -> None:
        for phase in ("PREPARE", "RECHECK"):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as tmp:
                drv, state = _build_fortuna_match_driver(odds="2.15")
                with AuditRecorder(audit_root=Path(tmp) / "audit", bookmaker="FortunaSK", dry_run=True) as rec:
                    adapter = FortunaSKAdapter(drv, audit=rec, poll_interval_s=0.01)
                    if phase == "RECHECK":
                        prep = _prepare(adapter)
                        self.assertTrue(prep.ready, prep.reason)
                    _occlude_after(state["submit_btn"], pass_times=0)
                    res = _prepare(adapter) if phase == "PREPARE" else adapter.recheck_prepared_leg(prep)
                    self.assertFalse(res.ready)
                    self.assertEqual(res.status, AdapterPrepareStatus.SUBMIT_UNAVAILABLE)
                    self.assertEqual(state["submit_clicks"], 0)
                    step = read_attempt(rec.attempt_dir).steps[-1]
                    self.assertEqual(step["step_seq"], res.audit_step_seq)
                    self.assertEqual((step["state"], step["action"]), (phase, "pre_submit_check"))
                    self.assertEqual(step["outcome"], "hit_target_blocked")
                    self.assertEqual(step["meta"]["hit_target"], "blocked")

    def test_storno_confirmation_must_remain_unique_across_aliases(self):
        from .nike import NikeSKAdapter

        for case in ("dry", "same", "different", "otherpair", "late", "gone", "swap",
                     "error", "alias", "hidden", "single"):
            with self.subTest(case=case):
                drv, state = _build_storno_driver(bookmaker="NikeSK", ticket_id="NK-2002")
                guard = PilotArmGuard.armed(arm_token="offline-test", env={"PHASE_B_LIVE_EXECUTION": "1"})
                adapter = NikeSKAdapter(drv, pilot_guard=guard, poll_interval_s=.01)
                sels = adapter.selectors.storno_confirm_button
                row = drv.elements['[data-atid="open-ticket-row"]'][1]
                trigger = row.children['[data-atid="ticket-storno-btn"]'][0]
                show = trigger.on_click
                calls = []
                second = FakeElement(text="Potvrdiť storno", visible=case != "hidden",
                                     on_click=lambda _: calls.append("B"))

                def inject(el):
                    show(el)
                    first = drv.elements.pop(sels[0])[0]
                    first.on_click = lambda _: calls.append("A")
                    i = int(case == "otherpair")
                    drv.elements[sels[i]] = [first]
                    if case in ("late", "gone", "swap", "error"):
                        screenshot = drv.screenshot

                        def change(**kwargs):
                            if case in ("gone", "swap"):
                                drv.elements.pop(sels[0], None)
                            if case in ("late", "swap", "error"):
                                drv.elements[sels[1]] = [second]
                            if case == "error":
                                second.is_visible = Mock(side_effect=BrowserDriverError("visibility unknown"))
                            return screenshot(**kwargs)

                        first.scroll_into_view = lambda: setattr(drv, "screenshot", change)
                    elif case != "single":
                        drv.elements.setdefault(sels[i if case == "same" else i + 1], []).append(
                            first if case == "alias" else second)

                trigger.on_click = inject
                result = adapter.cancel_leg_online("NK-2002", accepted_at=1000, now_ts=1050,
                                                   expected_stake_eur=5, dry_run=case == "dry", confirm_timeout_s=.21)
                allowed = case in ("alias", "hidden", "single")
                self.assertEqual((state["storno_clicks"], calls.count("A"), calls.count("B")),
                                 (int(case != "dry"), int(allowed), 0))
                if not allowed:
                    self.assertEqual(result.status, StornoStatus.DRY_RUN_HALT if case == "dry" else StornoStatus.UNCERTAIN)
                self.assertFalse(result.verified)

    def test_storno_entry_audit_uses_ticket_limit_and_distinguishes_clock_rollback(self):
        for requested, deadline, reason, remaining in (
            (1001., 1002., "storno_window_expired", 0.),
            (1003., 1005., "storno_clock_rollback", 3.),
        ):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as tmp, AuditRecorder(
                    audit_root=Path(tmp), bookmaker="FortunaSK", dry_run=True) as rec:
                drv, state = _build_storno_driver()
                res = FortunaSKAdapter(drv, audit=rec).cancel_leg_online(
                    "FT-9001", accepted_at=1000., requested_at=requested, now_ts=1002.,
                    ticket_storno_deadline_at=deadline, dry_run=True)
                step = read_attempt(rec.attempt_dir).steps[-1]
                self.assertEqual(res.status, StornoStatus.STORNO_FAILED)
                self.assertEqual((res.reason, step["error"], step["outcome"]), (reason, reason, reason))
                self.assertEqual(step["meta"]["remaining_sec"], remaining)
                self.assertEqual(state["storno_clicks"], 0)

    def test_storno_audits_failed_deadline_binding_and_slow_screenshots_at_both_presses(self):
        from .driver import PlaywrightElement

        for confirm in (False, True):
            for fault, reason in (("slow_png", "storno_window_expired"), ("rollback", "storno_clock_rollback"),
                                  ("refused", "storno_target_unverified"), ("error", "storno_deadline_bind_error")):
                with self.subTest(confirm=confirm, fault=fault), tempfile.TemporaryDirectory() as tmp, AuditRecorder(
                        audit_root=Path(tmp), bookmaker="FortunaSK", dry_run=False) as rec:
                    drv, state = _build_storno_driver()
                    triggers = drv.elements['[data-test="open-ticket-row"]'][-1].children['[data-test="storno-button"]']
                    wall, elapsed = 1001., 0.
                    screenshot = drv.screenshot

                    def delayed_png(**kwargs):
                        nonlocal wall, elapsed
                        drv.screenshot = screenshot
                        if fault == "slow_png":
                            elapsed += 4.
                        elif fault == "rollback":
                            wall -= .5
                        return screenshot(**kwargs)

                    def inject(buttons):
                        buttons[0].scroll_into_view = lambda: setattr(drv, "screenshot", delayed_png)
                        if fault in ("refused", "error"):
                            button = Mock(spec=PlaywrightElement, wraps=buttons[0])
                            button.bind_storno_deadline = Mock(return_value=False, side_effect=(
                                BrowserDriverError("private driver text") if fault == "error" else None))
                            buttons[0] = button

                    if confirm:
                        show = triggers[0].on_click

                        def show_confirm(el):
                            show(el)
                            inject(drv.elements['[data-test="confirm-storno"]'])

                        triggers[0].on_click = show_confirm
                    else:
                        inject(triggers)
                    guard = PilotArmGuard.armed(arm_token="offline", env={"PHASE_B_LIVE_EXECUTION": "1"})
                    adapter = FortunaSKAdapter(drv, pilot_guard=guard, clock=lambda: wall, audit=rec)
                    with patch("surebet.execution.adapters.base.time.monotonic", new=lambda: elapsed):
                        res = adapter.cancel_leg_online("FT-9001", accepted_at=1000., ticket_storno_deadline_at=1005.,
                                                        expected_stake_eur=5, dry_run=False)
                    self.assertEqual((state["storno_clicks"], state["confirm_clicks"]), (int(confirm), 0))
                    self.assertEqual(res.status, StornoStatus.UNCERTAIN if confirm else StornoStatus.STORNO_FAILED)
                    audit = read_attempt(rec.attempt_dir)
                    step = audit.steps[-1]
                    self.assertEqual(step["step_seq"], res.audit_step_seq)
                    self.assertEqual(step["action"], "storno_confirm" if confirm else "storno_click")
                    self.assertIn(reason, res.reason)
                    self.assertIn(reason, step["error"])
                    self.assertNotIn("private driver text", str(step))
                    self.assertIsNone(step["marked_screenshot"])
                    self.assertIs(audit.summary.storno["triggered"], confirm)
                    self.assertTrue(step["meta"]["zero_retry"])
                    if not confirm:
                        self.assertTrue(step["meta"]["zero_storno_click"])
                    if fault == "slow_png":
                        self.assertEqual(step["meta"]["remaining_sec"], 0.)

    def test_storno_confirmation_preserves_timing_failure_during_refund_scan(self):
        for fault, wall, reason, remaining in (
            ("rollback", 1000.5, "storno_clock_rollback", .25),
            ("ticket", 1005., "storno_window_expired", 0.),
            ("phase", 1001., "storno_window_expired", 0.),
            ("driver", 1000.5, None, None),
        ):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as tmp, AuditRecorder(
                    audit_root=Path(tmp), bookmaker="FortunaSK", dry_run=False) as rec:
                drv, state = _build_storno_driver()
                frame, elapsed, samples = drv.refund_banner_frame, 0., []

                def during_scan():
                    nonlocal elapsed
                    elapsed = .5 if fault == "phase" else .25
                    # The next wall reading recovers. A fresh sample in the
                    # exception handler would lose the original timing fault.
                    samples.append(wall)
                    if fault == "driver":
                        raise BrowserDriverError("storno_clock_rollback")
                    return frame()

                drv.refund_banner_frame = during_scan
                guard = PilotArmGuard.armed(arm_token="offline", env={"PHASE_B_LIVE_EXECUTION": "1"})
                adapter = FortunaSKAdapter(drv, pilot_guard=guard, audit=rec,
                                           clock=lambda: samples.pop() if samples else 1001.)
                with patch("surebet.execution.adapters.base.time.monotonic", new=lambda: elapsed):
                    res = adapter.cancel_leg_online("FT-9001", accepted_at=1000., ticket_storno_deadline_at=1005.,
                                                    confirm_timeout_s=.5, expected_stake_eur=5, dry_run=False)
                step = read_attempt(rec.attempt_dir).steps[-1]
                self.assertEqual((state["storno_clicks"], state["confirm_clicks"]), (1, 0))
                self.assertEqual((res.status, res.anomaly_code), (StornoStatus.UNCERTAIN, AnomalyCode.UNCERTAIN))
                self.assertEqual((step["step_seq"], step["action"]), (res.audit_step_seq, "storno_confirm"))
                self.assertTrue(step["meta"]["zero_retry"])
                self.assertFalse(step["meta"]["dual_proof_confirmed"])
                self.assertIsNone(step["marked_screenshot"])
                if reason is None:
                    self.assertIn("storno_confirm_target_unverified", res.reason)
                    self.assertNotIn("storno_clock_rollback", step["error"])
                else:
                    self.assertEqual((res.reason, step["error"]), (reason, reason))
                    self.assertEqual(res.observed_at, wall)
                    self.assertEqual(step["meta"]["remaining_sec"], remaining)

    def test_storno_trigger_obstructed_before_first_press_is_audited_failure(self) -> None:
        for blocked_at in ("assert_hit_target", "click"):
            with self.subTest(blocked_at=blocked_at), tempfile.TemporaryDirectory() as tmp:
                drv, state = _build_storno_driver()
                row = next(r for r in drv.elements['[data-test="open-ticket-row"]'] if r.attrs["data-ticket-id"] == "FT-9001")
                trigger = row.children['[data-test="storno-button"]'][0]
                blocked = Mock(side_effect=_occluded_error())
                setattr(trigger, blocked_at, blocked)
                guard = PilotArmGuard.armed(arm_token="arm-storno", env={"PHASE_B_LIVE_EXECUTION": "1"})
                with AuditRecorder(audit_root=Path(tmp) / "audit", bookmaker="FortunaSK", dry_run=False) as rec:
                    adapter = FortunaSKAdapter(drv, pilot_guard=guard, audit=rec)
                    res = adapter.cancel_leg_online("FT-9001", accepted_at=1000, now_ts=1050, expected_stake_eur=5, dry_run=False)
                    self.assertEqual((res.status, res.anomaly_code), (StornoStatus.STORNO_FAILED, AnomalyCode.STORNO_FAILED))
                    self.assertFalse(res.verified)
                    self.assertEqual((state["storno_clicks"], state["confirm_clicks"]), (0, 0))
                    blocked.assert_called_once()
                    audit = read_attempt(rec.attempt_dir)
                    step = audit.steps[-1]
                    self.assertEqual(step["step_seq"], res.audit_step_seq)
                    self.assertEqual((step["action"], step["outcome"]), ("storno_click", "hit_target_blocked"))
                    self.assertEqual(step["click_xy"] is not None, blocked_at == "click")
                    self.assertEqual(step["error_code"], AnomalyCode.STORNO_FAILED.value)
                    self.assertEqual(step["meta"]["hit_target"], "blocked")
                    self.assertEqual(step["meta"]["hit_reason"], "occluded")
                    self.assertIs(step["meta"]["zero_storno_click"], True)
                    self.assertIs(audit.summary.storno["triggered"], False)
                    self.assertIs(audit.summary.storno["dual_proof_confirmed"], False)

    def test_storno_confirm_obstruction_after_trigger_is_uncertain_without_retry(self) -> None:
        for blocked_at in ("assert_hit_target", "click"):
            with self.subTest(blocked_at=blocked_at), tempfile.TemporaryDirectory() as tmp:
                drv, state = _build_storno_driver()
                row = next(r for r in drv.elements['[data-test="open-ticket-row"]'] if r.attrs["data-ticket-id"] == "FT-9001")
                trigger = row.children['[data-test="storno-button"]'][0]
                show_confirm = trigger.on_click
                blocked = Mock(side_effect=_occluded_error())

                def _on_trigger(el: FakeElement) -> None:
                    show_confirm(el)
                    confirm = drv.elements['[data-test="confirm-storno"]'][0]
                    setattr(confirm, blocked_at, blocked)

                trigger.on_click = _on_trigger
                guard = PilotArmGuard.armed(arm_token="arm-storno", env={"PHASE_B_LIVE_EXECUTION": "1"})
                with AuditRecorder(audit_root=Path(tmp) / "audit", bookmaker="FortunaSK", dry_run=False) as rec:
                    adapter = FortunaSKAdapter(drv, pilot_guard=guard, audit=rec)
                    res = adapter.cancel_leg_online("FT-9001", accepted_at=1000, now_ts=1050, expected_stake_eur=5, dry_run=False)
                    self.assertEqual((res.status, res.anomaly_code), (StornoStatus.UNCERTAIN, AnomalyCode.UNCERTAIN))
                    self.assertEqual(res.to_core_result().status, CancelStatus.UNCERTAIN)
                    self.assertFalse(res.verified)
                    self.assertEqual((state["storno_clicks"], state["confirm_clicks"]), (1, 0))
                    blocked.assert_called_once()
                    audit = read_attempt(rec.attempt_dir)
                    step = audit.steps[-1]
                    self.assertEqual(step["step_seq"], res.audit_step_seq)
                    self.assertEqual((step["state"], step["action"]), ("STORNO_UNCERTAIN", "storno_confirm"))
                    self.assertEqual(step["error_code"], AnomalyCode.UNCERTAIN.value)
                    self.assertEqual(step["outcome"], "uncertain")
                    self.assertEqual(step["meta"]["hit_target"], "blocked")
                    self.assertEqual(step["meta"]["hit_reason"], "occluded")
                    self.assertTrue(step["meta"]["zero_retry"])
                    self.assertIs(step["meta"]["dual_proof_confirmed"], False)
                    self.assertEqual(audit.summary.storno["status"], "uncertain")
                    self.assertIs(audit.summary.storno["triggered"], True)
                    self.assertIs(audit.summary.storno["dual_proof_confirmed"], False)

    def test_storno_after_png_only_records_current_interception(self) -> None:
        for case in ("overlay", "duplicate", "driver_error", "dispatch_error"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                drv, state = _build_storno_driver()
                row = next(r for r in drv.elements['[data-test="open-ticket-row"]'] if r.attrs["data-ticket-id"] == "FT-9001")
                trigger = row.children['[data-test="storno-button"]'][0]
                show = trigger.on_click
                screenshot = drv.screenshot
                dispatch = Mock(side_effect=BrowserDriverError("dispatch uncertain"))

                def inject(el):
                    show(el)
                    buttons = drv.elements['[data-test="confirm-storno"]']
                    confirm = buttons[0]
                    confirm.click = dispatch

                    def after_png(**kwargs):
                        png = screenshot(**kwargs)
                        drv.screenshot = screenshot
                        adapter._last_hit_error = _occluded_error(reason="detached")
                        if case == "duplicate":
                            buttons.append(FakeElement(text="Duplicate"))
                        elif case == "overlay":
                            confirm.assert_hit_target = Mock(side_effect=_occluded_error())
                        elif case == "driver_error":
                            confirm.assert_hit_target = Mock(side_effect=BrowserDriverError("unknown"))
                        return png

                    # Skip the trigger's own after-screenshot.
                    confirm.scroll_into_view = lambda: setattr(drv, "screenshot", after_png)

                trigger.on_click = inject
                guard = PilotArmGuard.armed(arm_token="arm-storno", env={"PHASE_B_LIVE_EXECUTION": "1"})
                with AuditRecorder(audit_root=Path(tmp) / "audit", bookmaker="FortunaSK", dry_run=False) as rec:
                    adapter = FortunaSKAdapter(drv, pilot_guard=guard, audit=rec)
                    result = adapter.cancel_leg_online("FT-9001", accepted_at=1000, now_ts=1050,
                                                       expected_stake_eur=5, dry_run=False)
                    step = read_attempt(rec.attempt_dir).steps[-1]
                    self.assertEqual(result.status, StornoStatus.UNCERTAIN)
                    self.assertEqual((state["storno_clicks"], dispatch.call_count), (1, int(case == "dispatch_error")))
                    self.assertEqual(step["action"], "storno_confirm")
                    self.assertIsNotNone(step["before_screenshot"])
                    self.assertTrue(step["meta"]["zero_retry"])
                    self.assertFalse(step["meta"]["dual_proof_confirmed"])
                    if case != "dispatch_error":
                        self.assertIsNone(step["marked_screenshot"])
                    if case == "overlay":
                        self.assertEqual(step["meta"]["hit_target"], "blocked")
                        self.assertEqual(step["meta"]["hit_reason"], "occluded")
                        self.assertEqual(step["meta"]["occluder"]["classes"], ["bonus-popup-toast"])
                    else:
                        self.assertNotIn("hit_target", step["meta"])
                        self.assertNotIn("occluder", step["meta"])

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
                self.assertEqual(meta["portal"]["host_classes"], ["bonus-manager-popup-root"])
                self.assertEqual(meta["close"], {"present": True, "tag": "button", "classes": ["promo-close"]})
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
        from surebet.execution.adapters.base import _LegMark, _leg_key, _slip_lines

        drv, state = _build_fortuna_match_driver(odds="2.15", stale_leg=True)
        clear_btn = drv.elements['[data-test="betslip-clear"]'][0]

        def _click(*, timeout_ms: int = 5000) -> None:
            del timeout_ms
            clear_btn.click_count += 1
            raise _occluded_error()

        clear_btn.click = _click  # type: ignore[method-assign]
        leg_el = state["betslip_wrapper"].children['[data-test="betslip-leg"]'][0]
        leg_el.children['[data-test="betslip-leg-remove-button"]'] = [clear_btn]

        class _Audit:
            def __init__(self) -> None:
                self.steps: list[dict[str, Any]] = []

            def record_step(self, **kwargs: Any) -> int:
                self.steps.append(kwargs)
                return len(self.steps)

        audit = _Audit()
        adapter = FortunaSKAdapter(drv, poll_interval_s=0.01)
        info = adapter._read_betslip_leg_info(leg_el)
        mark = _LegMark(_slip_lines(info["raw_text"]), _leg_key(leg_el, info))
        # Negative check: unowned clear_betslip() leaves leg intact with 0 clicks.
        self.assertFalse(adapter.clear_betslip())
        self.assertEqual(clear_btn.click_count, 0)
        self.assertFalse(adapter.clear_betslip(mark=mark, audit=audit, leg="LEG1"))
        self.assertEqual(clear_btn.click_count, 1, "obstructed control must not be re-clicked")
        self.assertEqual(len(audit.steps), 1, "no fallback retry after a failed clear press")
        self.assertEqual(audit.steps[0]["outcome"], "clear_incomplete")
        self.assertEqual(audit.steps[0]["meta"]["hit_target"], "blocked")
        self.assertEqual(audit.steps[0]["meta"]["occluder"]["tag"], "div")

    def test_live_prepress_interception_aborts_without_uncertain(self) -> None:
        self.enterContext(patch.object(FortunaSKAdapter, "receipt_binding_verified", True))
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

    def test_live_submit_covered_before_the_press_aborts_with_zero_clicks(self) -> None:
        self.enterContext(patch.object(FortunaSKAdapter, "receipt_binding_verified", True))
        drv, state = _build_fortuna_match_driver(odds="2.15")
        guard = PilotArmGuard.armed(arm_token="arm-1", env={"PHASE_B_LIVE_EXECUTION": "1"})
        adapter = FortunaSKAdapter(drv, pilot_guard=guard, poll_interval_s=0.01)
        prep = _prepare(adapter)
        self.assertTrue(prep.ready, prep.reason)
        _occlude_after(state["submit_btn"], pass_times=0)

        res = adapter.submit_leg(prep, dry_run=False, leg="LEG1", receipt_timeout_s=0.05)

        self.assertEqual(res.status, AdapterSubmitStatus.ABORTED)
        self.assertIn("hit_target_blocked", res.reason)
        self.assertEqual(state["submit_clicks"], 0)

    def test_postpress_driver_failure_stays_uncertain_single_click(self) -> None:
        self.enterContext(patch.object(FortunaSKAdapter, "receipt_binding_verified", True))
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


@unittest.skipUnless(_find_chrome(), "no chromium binary on this host")
class TestProofLifetime(unittest.TestCase):
    def test_storno_deadline_during_hover_or_press_blocks_browser_click(self):
        from playwright.sync_api import sync_playwright
        from surebet.execution.adapters.driver import ActiveCdpPageDriver, PlaywrightElement

        pw = self.enterContext(sync_playwright())
        browser = pw.chromium.launch(executable_path=_find_chrome(), args=["--disable-background-networking"])
        self.addCleanup(browser.close)
        page = browser.new_page(offline=True, service_workers="block")
        session = page.context.new_cdp_session(page)

        class Client:
            def send(self, method, params, **kwargs):
                return session.send(method, params)

        guard = PilotArmGuard.armed(arm_token="offline", env={"PHASE_B_LIVE_EXECUTION": "1"})
        for backend in ("playwright", "cdp"):
            for expire_on in ("pointermove", "pointerdown", "never"):
                with self.subTest(backend=backend, expire_on=expire_on):
                    page.set_content('<button type="button">Storno</button>')
                    page.evaluate("""event => {
                        window.clicks = 0;
                        const button = document.querySelector('button');
                        Date.now = () => 1001000;
                        button.addEventListener(event, () => { Date.now = () => 1005000; });
                        button.addEventListener('click', () => clicks++);
                    }""", expire_on)
                    if backend == "playwright":
                        button = PlaywrightElement(page.locator("button"))
                    else:
                        button = ActiveCdpPageDriver(Client(), session_id="offline").query_all("button")[0]
                    drv, _ = _build_storno_driver()
                    row = drv.elements['[data-test="open-ticket-row"]'][-1]
                    row.children['[data-test="storno-button"]'] = [button]
                    adapter = FortunaSKAdapter(drv, pilot_guard=guard, clock=lambda: 1001., poll_interval_s=0.01)
                    result = adapter.cancel_leg_online("FT-9001", accepted_at=1000., ticket_storno_deadline_at=1005.,
                                                       expected_stake_eur=5, dry_run=False, confirm_timeout_s=0.05)
                    self.assertEqual(page.evaluate("clicks"), int(expire_on == "never"))
                    if expire_on == "pointerdown":
                        self.assertEqual(result.status, StornoStatus.UNCERTAIN)
                    if expire_on == "pointermove":
                        self.assertEqual(result.status, StornoStatus.STORNO_FAILED)

    def test_terminal_proofs_on_one_document(self) -> None:
        from playwright.sync_api import Error, sync_playwright
        from surebet.execution.adapters.base import BaseBrowserExecutionAdapter
        from surebet.execution.adapters.driver import ActiveCdpPageDriver, PlaywrightElement

        pw = self.enterContext(sync_playwright())
        browser = pw.chromium.launch(executable_path=_find_chrome(), args=["--disable-background-networking"])
        self.addCleanup(browser.close)
        page = browser.new_page(offline=True, service_workers="block")
        # A zero-offset frame exercises both the owner and child proofs without a coordinate shim.
        page.set_content("""<body style="margin:0"><iframe style="border:0"
            srcdoc="<button type=button>Target</button>"></iframe>
            <button type=button>Target</button></body>""")
        child = page.frames[1]
        for frame in (page.main_frame, child):
            frame.evaluate("""() => {
                window.presses = 0;
                for (const name of ['pointerdown', 'click']) addEventListener(name, () => presses++, true);
            }""")
        session = page.context.new_cdp_session(page)

        class Client:
            def send(self, method, params, **kwargs):
                return session.send(method, params)

        cdp = ActiveCdpPageDriver(Client(), session_id="offline")

        def probe(proof):
            if isinstance(proof, str):
                return session.send("Runtime.callFunctionOn", {
                    "objectId": proof, "functionDeclaration": "function(){return true}", "returnByValue": True,
                })["result"]["value"]
            return proof.evaluate("() => true")

        def target(after_hit=None):
            el = PlaywrightElement(child.locator("button")) if framed else cdp.query_all("button")[0]
            hit = el.assert_hit_target
            saved = []

            def capture():
                hit()
                if not saved:
                    saved.extend(el._proof if framed else [el._proof])
                    self.assertEqual(len(saved), 2 if framed else 1)
                    for proof in saved:
                        self.assertTrue(probe(proof))
                    if after_hit:
                        after_hit()

            el.assert_hit_target = capture
            return el, saved

        def released(el, saved):
            self.assertTrue(saved)
            self.assertFalse(el._proof)
            for proof in saved:
                with self.assertRaisesRegex(Error, r"(?i)disposed|has been closed|could not find object|object not found"):
                    probe(proof)
            self.assertEqual(child.locator("button").inner_text(), "Target")
            self.assertEqual(page.locator("button").inner_text(), "Target")

        for framed in (True, False):
            with self.subTest(backend="pw" if framed else "cdp"):
                drv, _ = _build_fortuna_match_driver()
                adapter = FortunaSKAdapter(drv)
                adapter._locate_submit_button = lambda: ("button", button, None)
                adapter._submit_label_shows_stake = False  # The shared button is a bare "Target".
                button, refs = target()
                prep = _prepare(adapter)
                self.assertTrue(prep.ready, prep.reason)
                released(button, refs)

                for _ in range(20):
                    button, refs = target()
                    self.assertTrue(adapter.recheck_prepared_leg(prep).ready)
                    released(button, refs)
                    button, refs = target()
                    self.assertEqual(adapter.submit_leg(prep, dry_run=True).status, AdapterSubmitStatus.DRY_RUN_HALT)
                    released(button, refs)

                # Place the button below the fold so _prepare_click_target exercises the post-hit scroll+bbox path.
                if not framed:
                    page.evaluate("() => { document.querySelector('button').style.marginTop = '2000px'; }")
                button, refs = target(lambda: setattr(button, "bounding_box", lambda: None))
                self.assertFalse(adapter.recheck_prepared_leg(prep).ready)
                released(button, refs)
                if not framed:
                    page.evaluate("() => { document.querySelector('button').style.marginTop = ''; }")

                # Two nested calls: the innermost raises after acquiring its proof.
                # The outer proof must remain usable across both inner exits.
                from surebet.execution.adapters.base import _LegMark, _leg_key, _slip_lines

                clean, clean_state = _build_fortuna_match_driver(stale_leg=True)
                inner, inner_refs = target(Mock(side_effect=RuntimeError("interrupted after hit")))
                clean_leg = clean_state["betslip_wrapper"].children['[data-test="betslip-leg"]'][0]
                clean_leg.children['[data-test="betslip-leg-remove-button"]'] = [inner]
                clean_adapter = FortunaSKAdapter(clean)
                clean_info = clean_adapter._read_betslip_leg_info(clean_leg)
                clean_mark = _LegMark(_slip_lines(clean_info["raw_text"]), _leg_key(clean_leg, clean_info))
                # Negative check: unowned clear_betslip() fails closed without touching inner target.
                self.assertFalse(BaseBrowserExecutionAdapter.clear_betslip(clean_adapter))
                self.assertEqual(inner_refs, [])

                def interrupt():
                    with self.assertRaisesRegex(RuntimeError, "interrupted after hit"):
                        BaseBrowserExecutionAdapter.clear_betslip(clean_adapter, mark=clean_mark)
                    released(inner, inner_refs)
                    self.assertTrue(all(map(probe, middle_refs)))

                def nested():
                    result = FortunaSKAdapter(cancel).cancel_leg_online(
                        "FT-9001", accepted_at=1000, now_ts=1050, expected_stake_eur=5, dry_run=True)
                    self.assertEqual(result.status, StornoStatus.DRY_RUN_HALT, result.reason)
                    released(middle, middle_refs)
                    self.assertTrue(all(map(probe, refs)))

                cancel, _ = _build_storno_driver()
                row = cancel.elements['[data-test="open-ticket-row"]'][-1]
                middle, middle_refs = target(interrupt)
                row.children['[data-test="storno-button"]'] = [middle]
                button, refs = target(nested)
                self.assertTrue(adapter.recheck_prepared_leg(prep).ready)
                released(button, refs)
                button, refs = target()
                self.assertEqual(adapter.submit_leg(prep, dry_run=True).status, AdapterSubmitStatus.DRY_RUN_HALT)
                released(button, refs)
                self.assertEqual([frame.evaluate("presses") for frame in (page.main_frame, child)], [0, 0])


def _raise_occluded() -> None:
    raise _occluded_error(reason="pointer-events-none")


if __name__ == "__main__":
    unittest.main(verbosity=2)
