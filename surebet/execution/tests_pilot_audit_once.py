"""One audit start per reservation; synthetic dry runs only."""
import tempfile
import unittest
from unittest.mock import patch

from surebet.execution.pilot_exec_bridge import PilotDeferError
from surebet.execution.tests_pilot_engine import T0, PilotAttemptStatus, _make_opp, _setup_live_engine


class TestAuditOnce(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.engine, self.store, journal, self.audit, _, _ = _setup_live_engine(
            root, arm_live=False, env={"PHASE_B_LIVE_EXECUTION": "0"}
        )
        self.addCleanup(self.store.close)
        self.addCleanup(journal.close)
        self.engine.update_config({"mode": "dry_run"}, now_ts=T0)

    def assert_released(self, *, halted):
        config = self.store.get_config()
        self.assertIsNone(config.active_attempt_id)
        self.assertIs(config.halted, halted)

    def test_internal_type_error_after_effect_does_not_repeat_start(self):
        effects = []

        def start(*, attempt_id, started_at, dry_run=None):
            self.assertEqual(self.store.get_config().active_attempt_id, attempt_id)
            effects.append(dry_run)
            raise TypeError("after audit effect")

        with patch.object(self.audit, "start_attempt", start):
            with self.assertRaisesRegex(TypeError, "after audit effect"):
                self.engine.execute_opportunity(_make_opp(), now_ts=T0)
        self.assert_released(halted=True)
        self.assertEqual(len(effects), 1)
        self.assertIs(effects[0], True)

    def test_defer_releases_without_halt(self):
        with patch.object(self.audit, "start_attempt", side_effect=PilotDeferError("single_flight_busy")) as start:
            result = self.engine.execute_opportunity(_make_opp(), now_ts=T0)
        start.assert_called_once()
        self.assertIs(start.call_args.kwargs["dry_run"], True)
        self.assertEqual(result.status, PilotAttemptStatus.ABORTED)
        self.assertIn("single_flight_busy", result.blocks)
        self.assertFalse(result.allowed)
        self.assert_released(halted=False)

    def test_local_store_completes_dry_run_once(self):
        with patch.object(self.audit, "start_attempt", wraps=self.audit.start_attempt) as start:
            result = self.engine.execute_opportunity(_make_opp(), now_ts=T0)
        start.assert_called_once_with(attempt_id=result.attempt_id, started_at=T0, dry_run=True)
        self.assertEqual(result.status, PilotAttemptStatus.DRY_RUN_COMPLETE)
        detail = self.engine.get_audit_detail(result.attempt_id)
        self.assertEqual(detail["summary"]["status"], "DRY_RUN_COMPLETE")
        self.assert_released(halted=False)
