"""Dry-run betslip cleanup evidence regressions (bridge + direct adapters).

A dry-run attempt may only report ``DRY_RUN_COMPLETE`` when the post-run betslip
cleanup has explicit evidence of success. An attempted-but-unverified cleanup
must downgrade to the safe non-complete ``ABORTED`` status without a financial
HALT, double submit or retry. A higher-priority FAILED/HALT is never masked.
"""
from __future__ import annotations

import unittest

from surebet.execution.pilot_contracts import (
    MockPilotAdapter,
    PILOT_LEG1_BOOKMAKER,
    PILOT_LEG2_BOOKMAKER,
    PilotAnomalyCode,
    PilotAttemptStatus,
    PilotSubmitResult,
    PilotSubmitStatus,
)
from surebet.execution.tests_pilot_engine import T0, _make_opp, _setup_live_engine, _tmp_root

_UNVERIFIED_OPP = dict(
    settlement="unverified",
    settlement_completed="unverified",
    settlement_status="unknown",
)


class _FakeExecClient:
    def __init__(self, resp: dict) -> None:
        self.resp = resp
        self.calls: list[dict] = []

    def clear_betslips_and_park(self, **kwargs):
        self.calls.append(kwargs)
        return self.resp


class _ExecClientMock(MockPilotAdapter):
    """Mock adapter that also exposes a fake broker exec client (bridge path)."""

    def __init__(self, bookmaker: str, resp: dict) -> None:
        super().__init__(bookmaker)
        self.exec_client = _FakeExecClient(resp)


class _DirectClearMock(MockPilotAdapter):
    """Mock adapter implementing the direct ``clear_betslip`` bool contract."""

    def __init__(self, bookmaker: str, *, cleared: bool) -> None:
        super().__init__(bookmaker)
        self._cleared = cleared
        self.clear_calls = 0

    def clear_betslip(self, *, audit=None, leg=None) -> bool:  # type: ignore[override]
        self.clear_calls += 1
        return self._cleared


class _DryUncertainNike(MockPilotAdapter):
    """Nike dry submit returning UNCERTAIN to force a higher-priority FAILED/HALT."""

    def submit_leg(self, request, *, dry_run: bool = True, audit=None):  # type: ignore[override]
        self.submit_calls.append((request, dry_run))
        return PilotSubmitResult(
            status=PilotSubmitStatus.UNCERTAIN,
            bookmaker=self.bookmaker,
            observed_at=request.submitted_at + 0.2,
            anomaly_code=PilotAnomalyCode.UNCERTAIN,
            reason="mock_dry_uncertain",
        )


def _run_dry(tmp: str, *, fortuna, nike):
    engine, store, journal, audit_store, msgs, bt_ledger = _setup_live_engine(
        tmp, fortuna=fortuna, nike=nike, arm_live=False, env={"PHASE_B_LIVE_EXECUTION": "0"}
    )
    engine.update_config({"mode": "dry_run", "allow_unverified_pilot": True})
    try:
        res = engine.execute_opportunity(_make_opp(**_UNVERIFIED_OPP), now_ts=T0)
        detail = engine.get_audit_detail(res.attempt_id)
        return res, detail
    finally:
        store.close()
        journal.close()


class TestDryRunCleanupEvidence(unittest.TestCase):
    def test_bridge_cleanup_verified_reports_complete(self) -> None:
        resp = {"ok": True, "cleared": [PILOT_LEG1_BOOKMAKER, PILOT_LEG2_BOOKMAKER], "failed": []}
        with _tmp_root() as tmp:
            fa = _ExecClientMock(PILOT_LEG1_BOOKMAKER, resp)
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
            res, _engine = _run_dry(tmp, fortuna=fa, nike=na)
            self.assertEqual(res.status, PilotAttemptStatus.DRY_RUN_COMPLETE)
            self.assertFalse(res.halt_triggered)
            self.assertEqual(len(fa.exec_client.calls), 1)

    def test_bridge_cleanup_unverified_is_aborted_not_complete(self) -> None:
        resp = {"ok": True, "cleared": [], "failed": [PILOT_LEG1_BOOKMAKER, PILOT_LEG2_BOOKMAKER]}
        with _tmp_root() as tmp:
            fa = _ExecClientMock(PILOT_LEG1_BOOKMAKER, resp)
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
            res, detail = _run_dry(tmp, fortuna=fa, nike=na)
            self.assertNotEqual(res.status, PilotAttemptStatus.DRY_RUN_COMPLETE)
            self.assertEqual(res.status, PilotAttemptStatus.ABORTED)
            self.assertFalse(res.halt_triggered)
            self.assertEqual(res.anomaly_code, PilotAnomalyCode.NONE)
            self.assertIn("dry_run_cleanup_incomplete", res.reason)
            self.assertEqual(detail["summary"]["status"], "ABORTED")
            self.assertEqual(len(fa.exec_client.calls), 1)  # exact single call, no retry

    def test_bridge_cleanup_error_is_aborted_not_complete(self) -> None:
        resp = {"ok": False, "error": "single_flight_busy"}
        with _tmp_root() as tmp:
            fa = _ExecClientMock(PILOT_LEG1_BOOKMAKER, resp)
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
            res, _engine = _run_dry(tmp, fortuna=fa, nike=na)
            self.assertEqual(res.status, PilotAttemptStatus.ABORTED)
            self.assertFalse(res.halt_triggered)
            self.assertIn("dry_run_cleanup_incomplete:broker_clear_error", res.reason)

    def test_direct_cleanup_success_reports_complete(self) -> None:
        with _tmp_root() as tmp:
            fa = _DirectClearMock(PILOT_LEG1_BOOKMAKER, cleared=True)
            na = _DirectClearMock(PILOT_LEG2_BOOKMAKER, cleared=True)
            res, _engine = _run_dry(tmp, fortuna=fa, nike=na)
            self.assertEqual(res.status, PilotAttemptStatus.DRY_RUN_COMPLETE)
            self.assertFalse(res.halt_triggered)
            self.assertEqual((fa.clear_calls, na.clear_calls), (1, 1))

    def test_direct_cleanup_false_is_aborted_not_complete(self) -> None:
        with _tmp_root() as tmp:
            fa = _DirectClearMock(PILOT_LEG1_BOOKMAKER, cleared=True)
            na = _DirectClearMock(PILOT_LEG2_BOOKMAKER, cleared=False)
            res, _engine = _run_dry(tmp, fortuna=fa, nike=na)
            self.assertEqual(res.status, PilotAttemptStatus.ABORTED)
            self.assertFalse(res.halt_triggered)
            self.assertIn("dry_run_cleanup_incomplete:adapter_clear_failed", res.reason)
            self.assertEqual((fa.clear_calls, na.clear_calls), (1, 1))

    def test_direct_mock_unsupported_cleanup_keeps_complete(self) -> None:
        with _tmp_root() as tmp:
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER)
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
            res, _engine = _run_dry(tmp, fortuna=fa, nike=na)
            self.assertEqual(res.status, PilotAttemptStatus.DRY_RUN_COMPLETE)
            self.assertFalse(res.halt_triggered)

    def test_cleanup_failure_does_not_mask_higher_priority_failed_halt(self) -> None:
        resp = {"ok": True, "cleared": [], "failed": [PILOT_LEG1_BOOKMAKER, PILOT_LEG2_BOOKMAKER]}
        with _tmp_root() as tmp:
            fa = _ExecClientMock(PILOT_LEG1_BOOKMAKER, resp)
            na = _DryUncertainNike(PILOT_LEG2_BOOKMAKER)
            res, _engine = _run_dry(tmp, fortuna=fa, nike=na)
            self.assertEqual(res.status, PilotAttemptStatus.FAILED)
            self.assertTrue(res.halt_triggered)
            self.assertEqual(res.anomaly_code, PilotAnomalyCode.UNCERTAIN)
            self.assertNotIn("dry_run_cleanup_incomplete", res.reason)


if __name__ == "__main__":
    unittest.main()