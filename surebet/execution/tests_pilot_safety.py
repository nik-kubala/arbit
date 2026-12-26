"""Offline Phase B safeguards. Only temporary SQLite files and in-memory adapters."""

from __future__ import annotations

import multiprocessing
import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

from . import PrepareStatus
from .pilot_contracts import (
    PILOT_BOOKMAKERS,
    PILOT_LEG1_BOOKMAKER,
    PILOT_LEG2_BOOKMAKER,
    SESSION_BOOKMAKERS,
    MockPilotAdapter,
    PilotAnomalyCode,
    PilotAttemptStatus,
    PilotConflictError,
    PilotPrepareResult,
    PilotSessionStatus,
    PilotSubmitStatus,
    PilotValidationError,
    SessionHealthResult,
    validate_pilot_bookmaker,
)
from .pilot_store import PilotStore
from .tests_pilot_engine import T0, _make_opp, _setup_live_engine, _tmp_root, _ts_sk


def _reserve(store: PilotStore, aid: str, mode: str = "LIVE") -> None:
    store.reserve_attempt(
        attempt_id=aid, execution_id="mock-" + aid, mode=mode, started_at=T0,
        match_name="A - B", sport="soccer", market="h2h", unverified_pilot_override=False,
    )


def _finish(
    store: PilotStore, aid: str, status: PilotAttemptStatus = PilotAttemptStatus.ABORTED, **kwargs,
) -> None:
    store.finalize_attempt(
        aid, status=status, execution_state=None, finished_at=T0 + 1,
        counts_toward_daily_cap=kwargs.pop("counts_toward_daily_cap", False), **kwargs,
    )


class TestReservationOwnership(unittest.TestCase):
    def setUp(self) -> None:
        tmp = _tmp_root()
        self.addCleanup(tmp.cleanup)
        db = Path(tmp.name) / "pilot.sqlite3"
        self.owner = PilotStore(db, env={}, clock=lambda: T0)
        self.addCleanup(self.owner.close)
        self.peer = PilotStore(db, env={}, clock=lambda: T0, reset_live_on_boot=False)
        self.addCleanup(self.peer.close)

    def test_two_connections_reserve_exactly_one_slot(self) -> None:
        ready = threading.Barrier(2, timeout=10)

        def reserve(store: PilotStore, aid: str) -> str:
            ready.wait()
            try:
                _reserve(store, aid)
            except PilotConflictError as exc:
                return exc.code
            return "reserved"

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(reserve, (self.owner, self.peer), ("left", "right")))
        self.assertCountEqual(outcomes, ["reserved", "execution_in_progress"])
        self.assertEqual(self.owner.get_today_live_count(), 1)
        self.assertEqual(len(self.peer.list_attempts()), 1)
        self.assertIn(self.peer.get_config().active_attempt_id, ("left", "right"))

    def test_vnc_and_attempt_exclude_each_other_on_all_books(self) -> None:
        start = {"status": "login_in_progress", "login_active": True}
        for bm in SESSION_BOOKMAKERS:
            with self.subTest(bm=bm):
                _, halted = self.owner.update_session_state(bm, start)
                self.assertFalse(halted)
                for mode in ("LIVE", "DRY_RUN"):
                    with self.assertRaises(PilotConflictError) as error:
                        _reserve(self.peer, "blocked", mode)
                    self.assertEqual((error.exception.http_status, error.exception.code), (409, "vnc_login_active"))
                with self.assertRaises(PilotConflictError) as action:
                    with self.peer.session_action():
                        self.fail("check/logout reached I/O during VNC")
                self.assertEqual(action.exception.code, "vnc_login_active")
                with self.assertRaises(PilotConflictError):
                    self.peer.update_session_state(bm, start)
                with self.assertRaises(PilotConflictError):
                    self.peer.update_session_state(bm, {"status": "logged_in", "logged_in": True})
                self.owner.update_session_state(bm, {**start, "vnc_started_at": T0, "vnc_port": 5998})
                self.assertEqual(self.peer.get_session(bm).vnc_port, 5998)
                self.owner.update_session_state(bm, {"status": "logged_out", "login_active": False}, confirmed_vnc_stop=True)
        self.assertEqual(self.owner.get_today_live_count(), 0)
        self.assertEqual(self.owner.list_attempts(), [])
        _reserve(self.owner, "winner")
        for bm in SESSION_BOOKMAKERS:
            with self.assertRaises(PilotConflictError) as error:
                self.peer.update_session_state(bm, start)
            self.assertEqual(error.exception.code, "execution_in_progress")
            self.assertFalse(self.peer.get_session(bm).login_active)
        with self.assertRaises(PilotConflictError) as action:
            with self.peer.session_action():
                self.fail("check/logout reached I/O during attempt")
        self.assertEqual(action.exception.code, "execution_in_progress")
        self.assertEqual(self.owner.get_config().active_attempt_id, "winner")

    def test_uncertain_start_survives_reopen_until_stop_even_without_profile(self) -> None:
        self.owner.update_session_state("Stake", {"status": "login_in_progress", "login_active": True})
        with PilotStore(self.owner.db_path, env={}, clock=lambda: T0 + 86400) as restarted:
            with self.assertRaises(PilotConflictError) as error:
                restarted.update_session_state("Tipos", {"status": "login_in_progress"})
            self.assertEqual(error.exception.code, "vnc_login_active")
            with self.assertRaises(PilotConflictError):
                restarted.update_session_state("Stake", {"status": "logged_out"})
            stopped, _ = restarted.update_session_state(
                "Stake", {"status": "logged_out", "login_active": False, "profile_exists": False},
                confirmed_vnc_stop=True,
            )
            self.assertFalse(stopped.login_active)
            self.assertEqual(stopped.attention_reason, "profile_missing")
        _reserve(self.peer, "after-stop")
        self.assertEqual(self.owner.get_config().active_attempt_id, "after-stop")

    def test_simultaneous_login_and_attempt_have_exactly_one_owner(self) -> None:
        ready = threading.Barrier(2, timeout=5)

        def compete(login: bool) -> str:
            ready.wait()
            try:
                if login:
                    self.owner.update_session_state("MonacoBetSK", {"status": "login_in_progress"})
                    return "login"
                _reserve(self.peer, "race")
                return "attempt"
            except PilotConflictError as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            result = tuple(pool.map(compete, (True, False)))
        self.assertIn(result, (("login", "vnc_login_active"), ("execution_in_progress", "attempt")))
        self.assertEqual(self.peer.get_session("MonacoBetSK").login_active, result[0] == "login")
        self.assertEqual(self.owner.get_today_live_count(), int(result[1] == "attempt"))

    def test_session_action_blocks_competitors_but_not_stop_and_releases_on_error(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "helper failed"):
            with self.owner.session_action():
                for mode in ("LIVE", "DRY_RUN"):
                    with self.assertRaises(PilotConflictError) as blocked:
                        _reserve(self.peer, "busy", mode)
                    self.assertEqual(blocked.exception.code, "execution_in_progress")
                with self.assertRaises(PilotConflictError) as busy:
                    with self.peer.session_action():
                        self.fail("second action reached I/O")
                self.assertEqual((busy.exception.http_status, busy.exception.code), (409, "execution_in_progress"))
                with self.assertRaises(PilotConflictError) as login:
                    self.peer.update_session_state("Stake", {"status": "login_in_progress"})
                self.assertEqual(login.exception.code, "execution_in_progress")
                self.owner.update_session_state("Stake", {"status": "logged_out"})
                self.peer.force_pilot_off("operator")
                raise RuntimeError("helper failed")
        with self.peer.session_action():
            with ThreadPoolExecutor(max_workers=1) as pool:
                stopped = pool.submit(self.peer.latch_halt, code="operator_emergency_stop", reason="STOP")
                self.assertTrue(stopped.result(timeout=3)["halted"])
        self.assertTrue(self.owner.get_config().halted)
        self.owner.update_config({"acknowledge_halt": True})
        _reserve(self.peer, "next")
        self.assertEqual(self.owner.get_config().active_attempt_id, "next")

    def test_promotion_consumes_only_current_owner_and_rolls_back_on_failed_write(self) -> None:
        start = {"status": "login_in_progress", "login_active": True}
        with self.owner.session_action() as stale:
            pass
        with self.owner.session_action() as owner:
            for token in ("", stale, "foreign"):
                with self.assertRaises(PilotConflictError) as denied:
                    self.peer.update_session_state("Tipos", start, session_action_owner=token)
                self.assertEqual(denied.exception.code, "execution_in_progress")
            with self.assertRaises(PilotConflictError):
                self.owner.update_session_state("Tipos", {"status": "logged_out"}, session_action_owner=owner)
            self.assertFalse(self.peer.get_session("Tipos").login_active)
            self.assertTrue(self.peer.build_status()["session_action_active"])
            self.owner._conn.execute(
                "CREATE TEMP TRIGGER skip_vnc BEFORE UPDATE ON pilot_sessions BEGIN SELECT RAISE(IGNORE); END"
            )
            with self.assertRaises(PilotConflictError):
                self.owner.update_session_state("Tipos", start, session_action_owner=owner)
            self.owner._conn.execute("DROP TRIGGER skip_vnc")
            with self.assertRaises(PilotConflictError) as busy:
                _reserve(self.peer, "in-gap")
            self.assertEqual(busy.exception.code, "execution_in_progress")
            self.owner.update_session_state("Tipos", start, session_action_owner=owner)
            with self.assertRaises(PilotConflictError) as blocked:
                _reserve(self.peer, "after-promotion")
            self.assertEqual(blocked.exception.code, "vnc_login_active")
        self.assertTrue(self.peer.get_session("Tipos").login_active)
        self.peer.update_session_state("Tipos", {"status": "logged_out", "login_active": False}, confirmed_vnc_stop=True)
        with self.assertRaises(PilotConflictError):
            self.owner.update_session_state("Tipos", start, session_action_owner=owner)
        _reserve(self.peer, "after-stop")

    def test_status_never_reads_between_action_and_vnc(self) -> None:
        self.peer.build_status()  # Persist the service-day schedule before the concurrent read.
        original = self.peer._read_session_tx
        with self.owner.session_action() as owner:
            def read_then_promote(bm):
                session = original(bm)
                if bm == "Tipos":
                    self.owner.update_session_state(
                        bm, {"status": "login_in_progress", "login_active": True}, session_action_owner=owner,
                    )
                return session

            with patch.object(self.peer, "_read_session_tx", read_then_promote):
                status = self.peer.build_status()
            self.assertTrue(status["session_action_active"] or status["vnc_active_bookmaker"] == "Tipos")
            self.assertEqual(self.peer.build_status()["vnc_active_bookmaker"], "Tipos")

    def test_stop_does_not_authorize_recovery_of_live_action_or_ack(self) -> None:
        with self.owner.session_action():
            with ThreadPoolExecutor(max_workers=1) as pool:
                stopped = pool.submit(self.peer.latch_halt, code="operator_emergency_stop", reason="STOP")
                self.assertTrue(stopped.result(timeout=3)["halted"])
            for store in (self.owner, self.peer):
                with self.assertRaises(PilotConflictError):
                    store.recover_orphan_session_action(expected_started_at=T0, operator_confirmed=True)
                with self.assertRaises(PilotConflictError):
                    store.update_config({"acknowledge_halt": True})
                self.assertTrue(store.get_config().halted)
                self.assertTrue(store.build_status()["session_action_active"])
        self.assertTrue(self.owner.get_config().halted)
        self.assertFalse(self.peer.build_status()["session_action_active"])
        self.peer.latch_halt(code="operator_emergency_stop", reason="STOP after action")
        with self.assertRaises(PilotConflictError):
            self.peer.recover_orphan_session_action(expected_started_at=T0, operator_confirmed=True)
        self.assertTrue(self.owner.get_config().halted)

    def test_replaced_lock_cannot_prove_live_owner_dead(self) -> None:
        with self.owner.session_action():
            self.peer.latch_halt(code="operator_emergency_stop", reason="STOP")
            lock = self.owner._session_lock_path
            lock.rename(lock.with_suffix(".original"))
            lock.touch(mode=0o600)
            with self.assertRaises(PilotConflictError):
                self.peer.recover_orphan_session_action(expected_started_at=T0, operator_confirmed=True)
            self.assertTrue(self.owner.build_status()["session_action_active"])

    def test_legacy_slot_has_no_independent_proof_of_exit(self) -> None:
        with self.owner.session_action():
            pass
        self.peer._conn.execute("INSERT INTO pilot_session_action VALUES (1, 'legacy', ?)", (T0,))
        self.peer.latch_halt(code="operator_emergency_stop", reason="STOP")
        with self.assertRaises(PilotConflictError):
            self.owner.recover_orphan_session_action(expected_started_at=T0, operator_confirmed=True)
        self.assertTrue(self.peer.build_status()["session_action_active"])

    def test_recovery_is_terminal_repeated_recovery_is_empty(self) -> None:
        _reserve(self.owner, "pending")
        self.owner.update_attempt_leg1(
            "pending", execution_state="LEG1_ACCEPTED", leg1_ticket_id="receipt",
        )
        self.assertEqual(len(self.peer.recover_crashed_in_flight(now_ts=T0 + 2)), 1)
        before = self.peer.get_attempt("pending")
        self.assertEqual(before["status"], PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED.value)
        self.assertEqual(before["leg1_ticket_id"], "receipt")
        self.assertEqual(self.peer.recover_crashed_in_flight(now_ts=T0 + 3), [])
        with self.assertRaises(PilotConflictError) as error:
            _finish(self.owner, "pending")
        self.assertEqual(error.exception.code, "attempt_not_active")
        with self.assertRaises(PilotConflictError):
            self.owner.update_attempt_leg1("pending", execution_state="LEG1_ACCEPTED")
        self.assertEqual(self.owner.get_attempt("pending"), before)
        self.assertTrue(self.peer.get_config().halted)
        self.assertEqual(self.owner.get_today_live_count(), 1)

    def test_old_completion_does_not_change_new_reservation(self) -> None:
        _reserve(self.owner, "finished")
        _finish(self.owner, "finished")
        before = self.owner.get_attempt("finished")
        _reserve(self.peer, "next")
        with self.assertRaises(PilotConflictError):
            _finish(self.owner, "finished", halt_triggered=True)
        with self.assertRaises(PilotConflictError):
            self.owner.latch_attempt_halt(
                "finished", code=PilotAnomalyCode.UNCERTAIN, reason="late", now_ts=T0 + 1,
            )
        self.assertEqual(self.peer.get_attempt("finished"), before)
        self.assertEqual(self.peer.get_config().active_attempt_id, "next")
        self.assertFalse(self.peer.get_config().halted)
        self.assertEqual(self.peer.get_today_live_count(), 1)

    def test_nonterminal_status_cannot_release_owner(self) -> None:
        _reserve(self.owner, "pending")
        with self.assertRaises(PilotValidationError):
            _finish(self.owner, "pending", PilotAttemptStatus.IN_PROGRESS)
        self.assertEqual(self.peer.get_config().active_attempt_id, "pending")
        self.assertEqual(self.peer.get_today_live_count(), 1)

    def test_stop_and_off_are_available_but_rearm_requires_finished_owner(self) -> None:
        _reserve(self.owner, "pending")
        self.peer.latch_halt(code=PilotAnomalyCode.OPERATOR_EMERGENCY_STOP, reason="STOP")
        self.peer.update_config({"mode": "off"})
        with self.assertRaises(PilotConflictError) as error:
            self.peer.update_config({"acknowledge_halt": True})
        self.assertEqual(error.exception.code, "execution_in_progress")
        self.assertTrue(self.owner.get_config().halted)
        _finish(self.owner, "pending", PilotAttemptStatus.FAILED, halt_triggered=True)
        self.assertEqual(self.peer.get_config().halted_reason, "STOP")
        self.peer.update_config({"acknowledge_halt": True})
        self.assertFalse(self.peer.get_config().halted)
        self.assertFalse(self.peer.get_config().live_enabled)

    def test_cannot_switch_modes_before_owner_finishes(self) -> None:
        _reserve(self.owner, "pending")
        with self.assertRaises(PilotConflictError) as error:
            self.peer.update_config({"mode": "dry_run"})
        self.assertEqual(error.exception.code, "execution_in_progress")
        _finish(self.owner, "pending")
        self.peer.update_config({"mode": "dry_run"})
        self.assertTrue(self.owner.get_config().dry_run)

    def test_exposure_count_is_conservative_and_dry_run_never_counts(self) -> None:
        _reserve(self.owner, "dry", mode="DRY_RUN")
        _finish(self.owner, "dry", PilotAttemptStatus.DRY_RUN_COMPLETE, counts_toward_daily_cap=True)
        self.assertEqual(self.peer.get_attempt("dry")["counts_toward_daily_cap"], 0)
        _reserve(self.owner, "open")
        self.owner.update_attempt_leg1("open", execution_state="LEG1_ACCEPTED", leg1_ticket_id="receipt")
        _finish(self.owner, "open", PilotAttemptStatus.FAILED)
        self.assertEqual(self.peer.get_today_live_count(), 1)
        _reserve(self.owner, "hedged")
        _finish(self.owner, "hedged", PilotAttemptStatus.HEDGED)
        self.assertEqual(self.peer.get_today_live_count(), 2)
        _reserve(self.owner, "manual")
        _finish(self.owner, "manual", PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED)
        self.assertEqual(self.peer.get_today_live_count(), 3)
        self.assertTrue(self.peer.get_config().halted)
        self.assertEqual(self.peer.get_config().halted_code, PilotAnomalyCode.UNCERTAIN.value)

    def test_failed_event_write_keeps_reservation_and_rolls_back_completion(self) -> None:
        _reserve(self.owner, "pending")
        with patch.object(self.owner, "_append_event_tx", side_effect=OSError("mock I/O")):
            with self.assertRaises(OSError):
                _finish(self.owner, "pending", PilotAttemptStatus.FAILED, halt_triggered=True)
        self.assertEqual(self.peer.get_config().active_attempt_id, "pending")
        self.assertEqual(self.peer.get_attempt("pending")["status"], PilotAttemptStatus.IN_PROGRESS.value)
        self.assertEqual(self.peer.get_today_live_count(), 1)
        self.assertEqual(len(self.peer.recover_crashed_in_flight()), 1)
        self.assertTrue(self.owner.get_config().halted)

    def test_repeated_latch_has_one_event_and_keeps_first_durable_reason(self) -> None:
        _reserve(self.owner, "pending")
        for store in (self.owner, self.peer):
            store.latch_attempt_halt(
                "pending", code=PilotAnomalyCode.UNCERTAIN, reason="uncertain", now_ts=T0,
            )
        _finish(self.owner, "pending", PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED)
        self.assertEqual(self.peer.get_config().halted_reason, "uncertain")
        self.assertEqual(self.peer._conn.execute(
            "SELECT count(*) FROM pilot_config_events WHERE event_type = 'circuit_breaker_halt'"
        ).fetchone()[0], 1)

    def test_halt_and_release_commit_together(self) -> None:
        self.owner.update_config({"mode": "dry_run"})
        _reserve(self.owner, "dry", mode="DRY_RUN")
        _finish(self.owner, "dry", PilotAttemptStatus.FAILED, halt_triggered=True, reason="audit_unavailable")
        cfg = self.peer.get_config()
        self.assertTrue(cfg.halted)
        self.assertFalse(cfg.dry_run)
        self.assertFalse(cfg.live_enabled)
        self.assertIsNone(cfg.active_attempt_id)
        self.assertEqual(cfg.halted_attempt_id, "dry")
        self.assertEqual(cfg.halted_code, PilotAnomalyCode.UNHANDLED_EXCEPTION.value)
        self.assertEqual(self.peer.get_today_live_count(), 0)

    def test_session_age_requires_finite_positive_number(self) -> None:
        for age in (float("nan"), float("inf"), float("-inf"), True, False, 0, -1):
            with self.subTest(age=age), self.assertRaises(ValueError):
                with PilotStore(":memory:", max_session_age_sec=age):
                    pass


def _interrupted_session_worker(db: Path) -> None:
    with PilotStore(db, env={}, clock=lambda: T0) as store, store.session_action():
        os._exit(71)


def _interrupted_mock_worker(tmp: str, phase: str) -> None:
    """Exit only this disposable test child, without context-manager cleanup."""
    fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER)
    na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
    engine, store, _, _, _, _ = _setup_live_engine(tmp, fortuna=fa, nike=na, with_real_ledger_and_telegram=True)
    if phase in ("before_first_reply", "after_first_reply"):
        target, method = fa, "submit_leg"
    elif phase == "before_store_receipt":
        target, method = store, "update_attempt_leg1"
    elif phase == "after_second_reply":
        target, method = na, "submit_leg"
    elif phase == "during_cancellation":
        na.submit_status = PilotSubmitStatus.REJECTED
        target, method = fa, "cancel_leg_online"
    elif phase == "before_final_record":
        target, method = store, "finalize_attempt"
    else:
        raise ValueError(phase)
    original = getattr(target, method)

    def interrupt(*args, **kwargs):
        if phase in ("after_first_reply", "after_second_reply"):
            original(*args, **kwargs)  # pure in-memory mock; no broker or browser
        os._exit(71)

    with patch.object(target, method, side_effect=interrupt):
        engine.execute_opportunity(_make_opp())
    raise AssertionError(f"boundary not reached: {phase}")


@unittest.skipUnless("fork" in multiprocessing.get_all_start_methods(), "POSIX fork required")
class TestProcessRecovery(unittest.TestCase):
    def test_abrupt_exit_does_not_expire_session_action(self) -> None:
        with _tmp_root() as tmp:
            db = Path(tmp) / "pilot.sqlite3"
            child = multiprocessing.get_context("fork").Process(target=_interrupted_session_worker, args=(db,))
            child.start()
            child.join(timeout=10)
            self.assertEqual(child.exitcode, 71)
            child.close()
            with PilotStore(db, env={}, clock=lambda: T0 + 86400) as store:
                self.assertIn("execution_in_progress", store.build_status()["enable_live_blockers"])
                with self.assertRaises(PilotConflictError) as error:
                    _reserve(store, "unsafe")
                self.assertEqual(error.exception.code, "execution_in_progress")
                with self.assertRaises(PilotConflictError):
                    with store.session_action():
                        self.fail("abandoned slot was silently reset")
                store.recover_crashed_in_flight()
                with self.assertRaises(PilotConflictError):
                    store.recover_orphan_session_action(expected_started_at=T0, operator_confirmed=True)
                self.assertTrue(store.latch_halt(code="operator_emergency_stop", reason="STOP")["halted"])
                with self.assertRaises(PilotConflictError):
                    store.update_config({"acknowledge_halt": True})
                for ts, confirmed in ((T0, False), (T0, 1), (T0 + 0.000001, True)):
                    with self.assertRaises(PilotConflictError):
                        store.recover_orphan_session_action(expected_started_at=ts, operator_confirmed=confirmed)
                for field, reset in (
                    ("UPDATE pilot_config SET live_enabled = 1", "UPDATE pilot_config SET live_enabled = 0"),
                    ("UPDATE pilot_config SET dry_run = 1", "UPDATE pilot_config SET dry_run = 0"),
                    ("UPDATE pilot_config SET active_attempt_id = 'busy'", "UPDATE pilot_config SET active_attempt_id = NULL"),
                    ("UPDATE pilot_sessions SET login_active = 1 WHERE bookmaker = 'Tipos'",
                     "UPDATE pilot_sessions SET login_active = 0 WHERE bookmaker = 'Tipos'"),
                    ("UPDATE pilot_sessions SET status = 'login_in_progress' WHERE bookmaker = 'Stake'",
                     "UPDATE pilot_sessions SET status = 'logged_out' WHERE bookmaker = 'Stake'"),
                ):
                    with self.subTest(field=field):
                        store._conn.execute(field)
                        with self.assertRaises(PilotConflictError):
                            store.recover_orphan_session_action(expected_started_at=T0, operator_confirmed=True)
                        store._conn.execute(reset)
                        self.assertTrue(store.build_status()["session_action_active"])
            with PilotStore(db, env={}, clock=lambda: T0 + 172800) as reopened:
                before = reopened.get_config()
                reopened.recover_orphan_session_action(expected_started_at=T0, operator_confirmed=True)
                self.assertEqual(reopened.get_config(), before)
                self.assertTrue(before.halted)
                self.assertFalse(before.live_enabled or before.dry_run)
                self.assertFalse(reopened.build_status()["session_action_active"])
                with self.assertRaises(PilotConflictError) as blocked:
                    _reserve(reopened, "still-halted")
                self.assertEqual(blocked.exception.code, "pilot_halted")
                with self.assertRaises(PilotConflictError):
                    reopened.recover_orphan_session_action(expected_started_at=T0, operator_confirmed=True)
                reopened.update_config({"acknowledge_halt": True})
                with reopened.session_action():
                    self.assertTrue(reopened.build_status()["session_action_active"])

    def test_abrupt_exit_leaves_one_manual_hold_and_no_replay(self) -> None:
        for phase, expected_state, expected_intents in (
            ("before_first_reply", "LEG1_UNCERTAIN", ["LEG1"]),
            ("after_first_reply", "LEG1_UNCERTAIN", ["LEG1"]),
            ("before_store_receipt", "LEG1_CONFIRMED", ["LEG1"]),
            ("after_second_reply", "LEG2_UNCERTAIN", ["LEG1", "LEG2"]),
            ("during_cancellation", "STORNO_UNCERTAIN", ["LEG1", "LEG2", "STORNO"]),
            ("before_final_record", "HEDGED", ["LEG1", "LEG2"]),
        ):
            with self.subTest(phase=phase), _tmp_root() as tmp:
                child = multiprocessing.get_context("fork").Process(
                    target=_interrupted_mock_worker, args=(tmp, phase), daemon=True,
                )
                child.start()
                child.join(timeout=20)
                self.assertEqual(child.exitcode, 71, f"child missed boundary: {phase}")
                child.close()
                fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER)
                na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
                engine, store, journal, _, _, ledger = _setup_live_engine(
                    tmp, fortuna=fa, nike=na, now_ref=[T0 + 30], arm_live=False, with_real_ledger_and_telegram=True,
                )
                self.addCleanup(ledger.close)
                try:
                    cfg = store.get_config()
                    self.assertTrue(cfg.halted)
                    self.assertFalse(cfg.live_enabled)
                    self.assertIsNone(cfg.active_attempt_id)
                    self.assertEqual(cfg.halted_code, PilotAnomalyCode.CRASH_RECOVERY_UNCERTAIN.value)
                    self.assertEqual(store.get_today_live_count(), 1)
                    attempts = store.list_attempts()
                    self.assertEqual(len(attempts), 1)
                    self.assertEqual(attempts[0]["status"], PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED.value)
                    eid = attempts[0]["execution_id"]
                    journal.verify_execution_integrity(eid)
                    self.assertEqual(journal.get_execution(eid).state.value, expected_state)
                    blocked = engine.execute_opportunity(_make_opp(now_ts=T0 + 30))
                    self.assertFalse(blocked.allowed)
                    self.assertIn("pilot_halted", blocked.blocks)
                    self.assertEqual([i.phase for i in journal.list_intents(eid)], expected_intents)
                    self.assertEqual(store.recover_crashed_in_flight(), [])
                    self.assertEqual(fa.submit_calls + na.submit_calls + fa.cancel_calls + na.cancel_calls, [])
                finally:
                    journal.close()
                    store.close()


class TestStopBoundaries(unittest.TestCase):
    def make_engine(self, *, now=T0, allow_unverified=False) -> None:
        tmp = _tmp_root()
        self.addCleanup(tmp.cleanup)
        self.fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER)
        self.na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
        self.clock = [now]
        self.engine, self.store, journal, self.audit, _, ledger = _setup_live_engine(
            tmp.name, fortuna=self.fa, nike=self.na, now_ref=self.clock, allow_unverified=allow_unverified,
            with_real_ledger_and_telegram=True,
        )
        self.addCleanup(ledger.close)
        self.addCleanup(self.store.close)
        self.addCleanup(journal.close)

    def test_emergency_stop_does_not_wait_for_audit_count(self) -> None:
        self.make_engine()
        authorize = Mock()
        with patch.object(self.audit, "count_attempts", side_effect=AssertionError("unexpected I/O")) as count:
            status = self.engine.emergency_stop("STOP", authorize=authorize)
        count.assert_not_called()
        authorize.assert_called_once_with()
        self.assertTrue(self.store.get_config().halted)
        self.assertFalse(self.store.get_config().live_enabled)
        self.assertEqual(status["recent_audit_count"], 0)

    def test_audit_initialization_error_latches_once_before_notifying(self) -> None:
        self.make_engine()
        seen = []

        def observe(method, *args, **kwargs):
            cfg = self.store.get_config()
            seen.append((method, cfg.halted, cfg.live_enabled, cfg.active_attempt_id))

        with patch.object(self.audit, "start_attempt", side_effect=OSError("mock I/O")), \
                patch.object(self.engine, "_safe_notify", side_effect=observe):
            with self.assertRaises(OSError):
                self.engine.execute_opportunity(_make_opp())
        self.assertEqual(seen, [("notify_anomaly_stop", True, False, None)])
        self.assertEqual(self.store.get_today_live_count(), 0)
        self.assertEqual(self.fa.submit_calls + self.na.submit_calls, [])

    def test_uncertain_or_interrupted_submit_stops_before_optional_ledger_io(self) -> None:
        for leg, interrupted in (("LEG1", False), ("LEG2", False), ("LEG1", True), ("LEG2", True)):
            with self.subTest(leg=leg, interrupted=interrupted):
                self.make_engine()
                adapter = self.fa if leg == "LEG1" else self.na
                if interrupted:
                    adapter.submit_exception = OSError("mock I/O")
                else:
                    adapter.submit_status = PilotSubmitStatus.UNCERTAIN
                observations = []

                record = self.engine._safe_ledger

                def observe(method, payload):
                    if method == "record_submit_uncertain":
                        cfg = self.store.get_config()
                        observations.append((payload["phase"], cfg.halted, cfg.live_enabled, cfg.halted_attempt_id))
                    return record(method, payload)

                with patch.object(self.engine, "_safe_ledger", side_effect=observe):
                    result = self.engine.execute_opportunity(_make_opp())
                self.assertEqual(observations, [(leg, True, False, result.attempt_id)])
                self.assertEqual(result.status, PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED)
                self.assertEqual(len(self.fa.submit_calls), 1)
                self.assertEqual(len(self.na.submit_calls), int(leg == "LEG2"))
                self.assertEqual(self.fa.cancel_calls, [])
                self.assertEqual(self.store.get_today_live_count(), 1)

    def during_prepare(self, action):
        prepare = self.fa.prepare_leg

        def guarded(request, *, audit=None):
            result = prepare(request, audit=audit)
            action()
            return result

        return patch.object(self.fa, "prepare_leg", side_effect=guarded)

    def test_lowered_limit_stops_before_first_intent(self) -> None:
        self.make_engine()
        def reduce_limit():
            import json
            p = self.store.live_policy()
            p['books']['FortunaSK']['max_eur'] = 2
            self.store._conn.execute('UPDATE pilot_policy SET settings=?', (json.dumps(p),))
        with self.during_prepare(reduce_limit):
            result = self.engine.execute_opportunity(_make_opp())
        self.assertEqual(result.status, PilotAttemptStatus.ABORTED)
        self.assertIn("live_policy_changed", result.reason)
        self.assertEqual(self.fa.submit_calls + self.na.submit_calls, [])
        self.assertEqual(self.store.get_today_live_count(), 0)

    def test_revoked_override_stops_before_first_intent(self) -> None:
        # R35: LIVE never honours allow_unverified_pilot, so an unverified opportunity is
        # stopped at the gate before any prepare; a mid-attempt revocation is moot in LIVE.
        self.make_engine(allow_unverified=True)
        opp = _make_opp(settlement="unverified", settlement_completed="unverified", settlement_status="unknown")
        result = self.engine.execute_opportunity(opp)
        self.assertEqual(result.status, PilotAttemptStatus.ABORTED)
        self.assertIn("settlement_unverified", result.blocks)
        self.assertEqual(self.fa.prepare_calls + self.na.prepare_calls, [])
        self.assertEqual(self.fa.submit_calls + self.na.submit_calls, [])
        self.assertEqual(self.store.get_today_live_count(), 0)

    def test_midnight_before_first_intent_releases_previous_day_only(self) -> None:
        start = _ts_sk(2026, 12, 16, 23, 59, 59)
        self.make_engine(now=start)
        # Test specifically exercises 23:59:59 -> 00:00:00 day-rollover regardless of daily floating cutoff.
        self.store.update_config({"active_hours_enabled": False}, now_ts=start)

        def midnight():
            self.clock[0] = start + 1

        with self.during_prepare(midnight):
            result = self.engine.execute_opportunity(_make_opp(now_ts=start))
        self.assertEqual(result.status, PilotAttemptStatus.ABORTED)
        self.assertIn("reservation_day_changed", result.reason)
        self.assertEqual(self.fa.submit_calls + self.na.submit_calls, [])
        self.assertEqual(self.store.get_today_live_count(now_ts=start), 0)
        self.assertEqual(self.store.get_today_live_count(now_ts=start + 1), 0)

    def test_recovered_owner_never_resumes_work(self) -> None:
        self.make_engine()
        with self.during_prepare(self.store.recover_crashed_in_flight):
            with self.assertRaises(PilotConflictError) as error:
                self.engine.execute_opportunity(_make_opp())
        self.assertEqual(error.exception.code, "attempt_not_active")
        self.assertEqual(self.fa.submit_calls + self.na.submit_calls, [])
        self.assertEqual(self.store.get_config().halted_code, PilotAnomalyCode.CRASH_RECOVERY_UNCERTAIN.value)
        self.assertEqual(self.store.get_today_live_count(), 1)

    def test_stop_during_second_prepare_forbids_second_submit(self) -> None:
        self.make_engine()

        def second_prepare(request, *, audit=None):
            self.na.prepare_calls.append(request)
            first = len(self.na.prepare_calls) == 1
            if not first:
                self.engine.emergency_stop("STOP")
            return PilotPrepareResult(
                status=PrepareStatus.ODDS_SHIFTED if first else PrepareStatus.READY,
                bookmaker=PILOT_LEG2_BOOKMAKER,
                observed_at=request.requested_at + 0.1,
                live_odds=Decimal("2.50"),
                selection_open=True,
                prepare_token="mock",
                metadata={"prepared_stake_cents": request.stake_cents},
            )

        with patch.object(self.na, "prepare_leg", side_effect=second_prepare):
            result = self.engine.execute_opportunity(_make_opp())
        self.assertEqual(len(self.na.prepare_calls), 2)
        self.assertEqual(len(self.fa.submit_calls), 1)
        self.assertEqual(self.na.submit_calls, [])
        self.assertTrue(self.store.get_config().halted)
        self.assertEqual(len(self.fa.cancel_calls), 1)
        self.assertEqual(result.status, PilotAttemptStatus.STORNO_CONFIRMED)
        self.assertEqual(self.store.get_today_live_count(), 0)


class TestSessionPilotLocks(unittest.TestCase):
    """Pilot-lock: dry_run=1 & live_enabled=0 preserved; pair-only HALT/gates."""

    def test_session_widening_never_arms_live_or_clears_dry_run_lock(self) -> None:
        from surebet.execution import PHASE_B_LIVE_EXECUTION_ENV

        tmp = _tmp_root()
        self.addCleanup(tmp.cleanup)
        store = PilotStore(Path(tmp.name) / "s.sqlite3", env={PHASE_B_LIVE_EXECUTION_ENV: "1"}, clock=lambda: T0)
        self.addCleanup(store.close)
        cfg = store.get_config()
        self.assertFalse(cfg.live_enabled)
        self.assertFalse(cfg.dry_run)
        # Dry-run lock: dry_run only, never live.
        store.update_config({"mode": "dry_run"}, now_ts=T0)
        st = store.build_status(now_ts=T0)
        self.assertTrue(st["dry_run"])
        self.assertFalse(st["live_enabled"])
        self.assertNotIn("session_Tipos_not_logged_in", st["enable_live_blockers"])
        # Extra session writes must not flip live_enabled=1 / dry_run.
        store.update_session_state(
            "Tipos",
            SessionHealthResult(bookmaker="Tipos", status=PilotSessionStatus.LOGGED_IN, logged_in=True, checked_at=T0, balance_minor=100),
            now_ts=T0,
        )
        st2 = store.build_status(now_ts=T0)
        self.assertFalse(st2["live_enabled"])
        self.assertTrue(st2["dry_run"])
        # Attempt reservation stays pair-bound (leg1/leg2 constants untouched).
        self.assertEqual(PILOT_BOOKMAKERS, ("FortunaSK", "NikeSK"))
        with self.assertRaises(PilotValidationError):
            validate_pilot_bookmaker("Stake")
        self.assertEqual(len(SESSION_BOOKMAKERS), 7)
        # Boot reset still fail-closed after reopen.
        store.close()
        store2 = PilotStore(Path(tmp.name) / "s.sqlite3", env={PHASE_B_LIVE_EXECUTION_ENV: "1"}, clock=lambda: T0, reset_live_on_boot=True)
        self.addCleanup(store2.close)
        self.assertFalse(store2.get_config().live_enabled)
        self.assertTrue(store2.get_config().dry_run)
        # Halt latch survives reopen (fail closed).
        store2.latch_halt(code=PilotAnomalyCode.OPERATOR_EMERGENCY_STOP, reason="STOP", now_ts=T0)
        store2.close()
        store3 = PilotStore(Path(tmp.name) / "s.sqlite3", env={PHASE_B_LIVE_EXECUTION_ENV: "1"}, clock=lambda: T0, reset_live_on_boot=True)
        self.addCleanup(store3.close)
        self.assertTrue(store3.get_config().halted)
        self.assertFalse(store3.get_config().live_enabled)
        self.assertFalse(store3.get_config().dry_run)
        self.assertEqual(len(store3.get_all_sessions()), 7)

    def test_r27_migration_from_r26_tipos_schema_and_live_pair_locks(self) -> None:
        import sqlite3
        from surebet.execution.pilot_contracts import PILOT_DRY_PAIRS, PilotConflictError, PilotValidationError

        tmp = _tmp_root()
        self.addCleanup(tmp.cleanup)
        db = Path(tmp.name) / "r26.sqlite3"
        conn = sqlite3.connect(db)
        try:
            conn.execute(
                """CREATE TABLE pilot_attempts (
                    attempt_id TEXT PRIMARY KEY CHECK (length(attempt_id) > 0),
                    execution_id TEXT NOT NULL UNIQUE CHECK (length(execution_id) > 0),
                    mode TEXT NOT NULL CHECK (mode IN ('LIVE', 'DRY_RUN')),
                    status TEXT NOT NULL CHECK (status IN (
                        'IN_PROGRESS', 'DRY_RUN_COMPLETE', 'HEDGED', 'STORNO_CONFIRMED',
                        'ABORTED', 'MANUAL_INTERVENTION_REQUIRED', 'FAILED'
                    )),
                    execution_state TEXT,
                    started_at REAL NOT NULL,
                    finished_at REAL,
                    bratislava_date TEXT NOT NULL CHECK (length(bratislava_date) = 10),
                    match_name TEXT NOT NULL,
                    sport TEXT NOT NULL,
                    market TEXT NOT NULL,
                    leg1_bookmaker TEXT NOT NULL,
                    leg2_bookmaker TEXT NOT NULL CHECK (
                        (leg1_bookmaker = 'FortunaSK' AND leg2_bookmaker = 'NikeSK') OR
                        (mode = 'DRY_RUN' AND leg1_bookmaker IN ('FortunaSK', 'NikeSK') AND leg2_bookmaker = 'Tipos')
                    ),
                    leg1_ticket_id TEXT,
                    leg2_ticket_id TEXT,
                    leg1_bt_op_id TEXT,
                    leg1_bt_ticket_id TEXT,
                    leg1_stake_cents INTEGER CHECK (leg1_stake_cents IS NULL OR leg1_stake_cents >= 0),
                    leg2_stake_cents INTEGER CHECK (leg2_stake_cents IS NULL OR leg2_stake_cents >= 0),
                    total_stake_cents INTEGER CHECK (total_stake_cents IS NULL OR total_stake_cents >= 0),
                    guaranteed_net_cents INTEGER,
                    unverified_pilot_override INTEGER NOT NULL CHECK (unverified_pilot_override IN (0, 1)),
                    anomaly_code TEXT NOT NULL,
                    halt_triggered INTEGER NOT NULL CHECK (halt_triggered IN (0, 1)),
                    counts_toward_daily_cap INTEGER NOT NULL CHECK (counts_toward_daily_cap IN (0, 1)),
                    reason TEXT NOT NULL,
                    audit_dir TEXT,
                    meta_json TEXT NOT NULL CHECK (json_valid(meta_json))
                ) STRICT"""
            )
            conn.execute(
                "INSERT INTO pilot_attempts VALUES ('att-1','ex-1','LIVE','HEDGED','DONE',1700000000,1700000010,"
                "'2023-11-14','A - B','soccer','1x2','FortunaSK','NikeSK','t1','t2',NULL,NULL,500,500,1000,50,0,"
                "'none',0,1,'ok',NULL,'{}')"
            )
            conn.execute(
                "INSERT INTO pilot_attempts VALUES ('att-2','ex-2','DRY_RUN','DRY_RUN_COMPLETE','DONE',1700000020,1700000030,"
                "'2023-11-14','C - D','soccer','1x2','FortunaSK','Tipos',NULL,NULL,NULL,NULL,500,500,1000,50,0,"
                "'none',0,0,'ok',NULL,'{}')"
            )
            conn.commit()
        finally:
            conn.close()

        store = PilotStore(db, env={"PHASE_B_LIVE_EXECUTION": "0"}, clock=lambda: T0)
        self.addCleanup(store.close)
        # Existing rows + indexes preserved
        rows = store.list_attempts()
        self.assertEqual({r["attempt_id"] for r in rows}, {"att-1", "att-2"})
        idx_names = {
            r[0]
            for r in store._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='pilot_attempts'"
            ).fetchall()
        }
        self.assertTrue({"idx_pilot_attempts_started", "idx_pilot_attempts_status"}.issubset(idx_names))

        # Roles forbidden regardless of session configuration, also in SQLite.
        for pair in [('Synottip','Tipos'), ('Stake','NikeSK'), ('Tipos','Stake')]:
            with self.assertRaises(PilotValidationError):
                store.reserve_attempt(
                    attempt_id=f"live-{pair[0]}-{pair[1]}",
                    execution_id=f"ex-live-{pair[0]}-{pair[1]}",
                    mode="LIVE",
                    started_at=T0,
                    match_name="A - B",
                    sport="soccer",
                    market="totals",
                    unverified_pilot_override=False,
                    pair=pair,
                )
            with self.assertRaises(sqlite3.IntegrityError):
                store._conn.execute(
                    "INSERT INTO pilot_attempts VALUES (?,?,'LIVE','ABORTED',NULL,?,NULL,'2026-01-01','A - B',"
                    "'soccer','totals',?,?,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,0,'none',0,0,'bad',NULL,'{}')",
                    (f"sql-live-{pair[0]}-{pair[1]}", f"ex-sql-live-{pair[0]}-{pair[1]}", T0, pair[0], pair[1]),
                )
        # Same-book pair rejected even in DRY_RUN
        with self.assertRaises(sqlite3.IntegrityError):
            store._conn.execute(
                "INSERT INTO pilot_attempts VALUES ('dup','ex-dup','DRY_RUN','ABORTED',NULL,?,NULL,'2026-01-01','A - B',"
                "'soccer','totals','Synottip','Synottip',NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,0,'none',0,0,'bad',NULL,'{}')",
                (T0,),
            )

        # Non-Tipos dry-only pair requires dry_run=True and fresh logged-in sessions
        store.update_config({"mode": "off"}, now_ts=T0)
        with self.assertRaises(PilotConflictError):
            store.reserve_attempt(
                attempt_id="dry-syn-st-off",
                execution_id="ex-dry-syn-st-off",
                mode="DRY_RUN",
                started_at=T0,
                match_name="A - B",
                sport="soccer",
                market="totals",
                unverified_pilot_override=False,
                pair=("MonacoBetSK", "Synottip"),
            )
        store.update_config({"mode": "dry_run"}, now_ts=T0)
        with self.assertRaises(PilotConflictError):
            store.reserve_attempt(
                attempt_id="dry-syn-st-unlogged",
                execution_id="ex-dry-syn-st-unlogged",
                mode="DRY_RUN",
                started_at=T0,
                match_name="A - B",
                sport="soccer",
                market="totals",
                unverified_pilot_override=False,
                pair=("MonacoBetSK", "Synottip"),
            )
        for bm in ("Synottip", "MonacoBetSK"):
            store.update_session_state(
                bm,
                SessionHealthResult(bookmaker=bm, status=PilotSessionStatus.LOGGED_IN, logged_in=True, checked_at=T0),
                now_ts=T0,
            )
        store.reserve_attempt(
            attempt_id="dry-syn-st-ok",
            execution_id="ex-dry-syn-st-ok",
            mode="DRY_RUN",
            started_at=T0,
            match_name="A - B",
            sport="soccer",
            market="totals",
            unverified_pilot_override=False,
            pair=("MonacoBetSK", "Synottip"),
        )


if __name__ == "__main__":
    unittest.main()
