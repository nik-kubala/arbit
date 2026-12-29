"""Comprehensive offline tests for R23 Owner Availability Active Hours.

Covers:
- Service-day semantics in ``Europe/Bratislava`` (08:00 D .. 07:59:59.999 D+1)
- Centered triangular floating daily cutoff in [23:30, 01:30] persisted in SQLite WAL
- Idempotent migration from pre-R23 ``pilot_config`` schema (default ``active_hours_enabled=True``)
- Exact boundary enforcement before 08:00, inside 08:00-23:30, cross-midnight 00:20 < 00:42,
  and >= 00:42 until next 08:00
- Exact restart persistence (reopening DB preserves same service day's cutoff)
- Spring-forward (2026-03-29) & fall-back (2026-10-25, fold=0/fold=1) DST weekends
- In-flight safety: Leg 1 started before cutoff ALWAYS finishes Leg 2, Leg 2 re-prepare,
  and Leg 1 online storno cleanly past cutoff
- Clean ``outside_active_hours`` skip telemetry in ``pilot_skips`` without HALT or daily-cap charge
- 24/7 bypass when ``active_hours_enabled=False`` + toggling in OFF/DRY_RUN/LIVE/HALTED
- Daily 3/day Europe/Bratislava cap preserved alongside active hours
"""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from .journal import ExecutionJournal
from .pilot_contracts import (
    PILOT_ACTIVE_HOURS_SKIP_LABEL_SK,
    PILOT_ACTIVE_HOURS_SKIP_REASON,
    PILOT_LEG1_BOOKMAKER,
    PILOT_LEG2_BOOKMAKER,
    PILOT_TIMEZONE,
    MockPilotAdapter,
    PilotAnomalyCode,
    PilotAttemptStatus,
    PilotPrepareResult,
    PilotSessionStatus,
    PilotSubmitStatus,
    PilotValidationError,
    PrepareStatus,
    SessionHealthResult,
    active_hours_window_for_service_day,
    compute_active_hours_offset,
    pilot_service_day,
)
from .pilot_engine import PilotGate
from .pilot_exec_bridge import PilotArbDispatcher, classify_skip_reason
from .pilot_store import PilotStore
from .state_machine import PHASE_B_LIVE_EXECUTION_ENV
from .tests_pilot_engine import _make_opp, _setup_live_engine, _ts_sk
from .tests_pilot_r21_3 import _make_skjern_opp


def _force_service_day_cutoff(store: PilotStore, service_day: str, cutoff_offset_min: int) -> dict:
    """Persist an exact cutoff_offset_min for a service day in SQLite (simulating a previously rolled cutoff)."""
    win = active_hours_window_for_service_day(service_day, cutoff_offset_min)
    with store._lock:
        store._conn.execute("BEGIN IMMEDIATE")
        try:
            store._conn.execute(
                "INSERT OR REPLACE INTO pilot_active_hours_schedule("
                "service_day, start_local, cutoff_local, cutoff_offset_min, cutoff_ts, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?)",
                (
                    win["service_day"],
                    win["start_local"],
                    win["cutoff_local"],
                    win["cutoff_offset_min"],
                    win["cutoff_ts"],
                    win["start_ts"],
                ),
            )
            store._conn.execute("COMMIT")
        except BaseException:
            if store._conn.in_transaction:
                store._conn.execute("ROLLBACK")
            raise
    return win


class TestActiveHoursScheduleAndPersistence(unittest.TestCase):
    def test_default_enabled_and_triangular_distribution_bounds(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pilot_ah_dist_") as tmp:
            t_noon = _ts_sk(2026, 12, 16, 12, 0, 0)
            with PilotStore(Path(tmp) / "pilot.sqlite3", clock=lambda: t_noon) as store:
                cfg = store.get_config()
                self.assertTrue(cfg.active_hours_enabled)
                st = store.build_status(now_ts=t_noon)
                self.assertTrue(st["active_hours_enabled"])
                ah = st["active_hours"]
                self.assertTrue(ah["enabled"])
                self.assertEqual(ah["timezone"], PILOT_TIMEZONE)
                self.assertEqual(ah["service_day"], "2026-12-16")
                self.assertEqual(ah["start_local"], "08:00")
                self.assertTrue(ah["in_window"])
                self.assertIsNone(ah["next_open_at"])
                self.assertEqual(ah["window_label"], f"08:00 – {ah['cutoff_local']}")
                # active_hours_seed must NEVER appear in status payload
                self.assertNotIn("active_hours_seed", st)
                self.assertNotIn("active_hours_seed", ah)

        # Distribution bounds & centered triangular shape across 365 days
        offsets = [compute_active_hours_offset("fixed-seed-test-01", f"2026-01-01+{i}") for i in range(365)]
        self.assertTrue(all(0 <= o <= 120 for o in offsets))
        self.assertTrue(any(o < 30 for o in offsets), "Expected some cutoffs in 23:30..23:59")
        self.assertTrue(any(30 <= o <= 90 for o in offsets), "Expected cutoffs around 00:00..01:00")
        self.assertTrue(any(o > 90 for o in offsets), "Expected some cutoffs in 01:01..01:30")
        mean_offset = sum(offsets) / len(offsets)
        self.assertGreater(mean_offset, 50.0)
        self.assertLess(mean_offset, 70.0)

    def test_restart_preserves_exact_persisted_cutoff(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pilot_ah_restart_") as tmp:
            db_path = Path(tmp) / "pilot.sqlite3"
            t_day = _ts_sk(2026, 12, 16, 14, 0, 0)
            with PilotStore(db_path, clock=lambda: t_day) as store1:
                ah1 = store1.get_active_hours_state(now_ts=t_day)
                # Also verify a cross-midnight check belongs to the exact same service day
                ah1_late = store1.get_active_hours_state(now_ts=_ts_sk(2026, 12, 17, 0, 10, 0))
                self.assertEqual(ah1_late["service_day"], "2026-12-16")
                self.assertEqual(ah1_late["cutoff_local"], ah1["cutoff_local"])
                self.assertEqual(ah1_late["cutoff_at"], ah1["cutoff_at"])

            # Reopen fresh store instance (simulating systemd restart) -> MUST NOT re-roll!
            with PilotStore(db_path, clock=lambda: _ts_sk(2026, 12, 16, 22, 30, 0)) as store2:
                ah2 = store2.get_active_hours_state(now_ts=_ts_sk(2026, 12, 16, 22, 30, 0))
                self.assertEqual(ah2["service_day"], ah1["service_day"])
                self.assertEqual(ah2["cutoff_local"], ah1["cutoff_local"])
                self.assertEqual(ah2["cutoff_at"], ah1["cutoff_at"])
                self.assertEqual(ah2["window_label"], ah1["window_label"])

    def test_idempotent_migration_from_pre_r23_database(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pilot_ah_mig_") as tmp:
            db_path = Path(tmp) / "legacy_r22.sqlite3"
            t0 = _ts_sk(2026, 12, 16, 11, 0, 0)
            # Create a pre-R23 pilot_config table WITHOUT active_hours_enabled / active_hours_seed
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute(
                    """CREATE TABLE pilot_config (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        live_enabled INTEGER NOT NULL,
                        dry_run INTEGER NOT NULL,
                        allow_unverified_pilot INTEGER NOT NULL,
                        max_stake_eur INTEGER NOT NULL,
                        daily_limit INTEGER NOT NULL,
                        halted INTEGER NOT NULL,
                        halted_code TEXT,
                        halted_reason TEXT,
                        halted_at REAL,
                        halted_attempt_id TEXT,
                        active_attempt_id TEXT,
                        auto_keepalive_enabled INTEGER NOT NULL DEFAULT 1,
                        auto_relogin_enabled INTEGER NOT NULL DEFAULT 0,
                        keepalive_interval_sec INTEGER NOT NULL DEFAULT 1200,
                        updated_at REAL NOT NULL
                    ) STRICT"""
                )
                conn.execute(
                    "INSERT INTO pilot_config VALUES (1, 1, 0, 0, 12, 3, 0, NULL, NULL, NULL, NULL, NULL, 1, 0, 1200, ?)",
                    (t0,),
                )
                conn.commit()
            finally:
                conn.close()

            with PilotStore(db_path, clock=lambda: t0) as store:
                cfg = store.get_config()
                self.assertTrue(cfg.active_hours_enabled)
                self.assertFalse(cfg.live_enabled)  # R21 boot reset preserved
                self.assertEqual(cfg.max_stake_eur, 12)
                st = store.build_status(now_ts=t0)
                self.assertTrue(st["active_hours_enabled"])
                self.assertEqual(st["active_hours"]["service_day"], "2026-12-16")
                cutoff_first = st["active_hours"]["cutoff_local"]

            # Second open is idempotent and keeps the same cutoff
            with PilotStore(db_path, clock=lambda: t0 + 60) as store2:
                st2 = store2.build_status(now_ts=t0 + 60)
                self.assertEqual(st2["active_hours"]["cutoff_local"], cutoff_first)

    def test_dst_spring_forward_and_fall_back_weekends(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pilot_ah_dst_") as tmp:
            with PilotStore(Path(tmp) / "dst.sqlite3", clock=lambda: _ts_sk(2026, 3, 28, 12, 0)) as store:
                # 1) Spring-forward night: 2026-03-28 -> 2026-03-29 (02:00 -> 03:00 skipped)
                # Force cutoff_offset_min=120 -> 01:30 CET on 2026-03-29
                win_spring = _force_service_day_cutoff(store, "2026-03-28", 120)
                self.assertEqual(win_spring["cutoff_local"], "01:30")
                self.assertEqual(win_spring["cutoff_ts"], _ts_sk(2026, 3, 29, 1, 30, 0))
                self.assertEqual(win_spring["next_open_ts"], _ts_sk(2026, 3, 29, 8, 0, 0))

                # 01:29:59 CET allowed; 01:30:00 CET blocked; 03:05:00 CEST blocked; 08:00:00 CEST opens next day!
                ah_before = store.get_active_hours_state(now_ts=_ts_sk(2026, 3, 29, 1, 29, 59))
                self.assertTrue(ah_before["in_window"])
                self.assertEqual(ah_before["service_day"], "2026-03-28")

                ah_at_cut = store.get_active_hours_state(now_ts=_ts_sk(2026, 3, 29, 1, 30, 0))
                self.assertFalse(ah_at_cut["in_window"])
                self.assertEqual(ah_at_cut["next_open_at"], _ts_sk(2026, 3, 29, 8, 0, 0))

                ah_after_jump = store.get_active_hours_state(now_ts=_ts_sk(2026, 3, 29, 3, 5, 0))
                self.assertFalse(ah_after_jump["in_window"])
                self.assertEqual(ah_after_jump["service_day"], "2026-03-28")
                self.assertEqual(ah_after_jump["next_open_at"], _ts_sk(2026, 3, 29, 8, 0, 0))

                ah_reopen = store.get_active_hours_state(now_ts=_ts_sk(2026, 3, 29, 8, 0, 0))
                self.assertTrue(ah_reopen["in_window"])
                self.assertEqual(ah_reopen["service_day"], "2026-03-29")
                self.assertIsNone(ah_reopen["next_open_at"])

                # 2) Fall-back night: 2026-10-24 -> 2026-10-25 (02:00..03:00 repeated with fold=0 and fold=1)
                win_fall = _force_service_day_cutoff(store, "2026-10-24", 120)
                self.assertEqual(win_fall["cutoff_local"], "01:30")
                self.assertEqual(win_fall["cutoff_ts"], _ts_sk(2026, 10, 25, 1, 30, 0))
                self.assertEqual(win_fall["next_open_ts"], _ts_sk(2026, 10, 25, 8, 0, 0))
                # Duration between 01:30 CEST and 08:00 CET on fall-back night is 7.5 hours (27000s)!
                self.assertEqual(win_fall["next_open_ts"] - win_fall["cutoff_ts"], 7.5 * 3600.0)

                ah_fb_before = store.get_active_hours_state(now_ts=_ts_sk(2026, 10, 25, 1, 29, 59))
                self.assertTrue(ah_fb_before["in_window"])
                for fold in (0, 1):
                    ah_fold = store.get_active_hours_state(now_ts=_ts_sk(2026, 10, 25, 2, 30, 0, fold=fold))
                    self.assertFalse(ah_fold["in_window"], f"fold={fold} must be blocked")
                    self.assertEqual(ah_fold["service_day"], "2026-10-24")
                    self.assertEqual(ah_fold["next_open_at"], _ts_sk(2026, 10, 25, 8, 0, 0))

                ah_fb_pre8 = store.get_active_hours_state(now_ts=_ts_sk(2026, 10, 25, 7, 59, 59))
                self.assertFalse(ah_fb_pre8["in_window"])
                ah_fb_open = store.get_active_hours_state(now_ts=_ts_sk(2026, 10, 25, 8, 0, 0))
                self.assertTrue(ah_fb_open["in_window"])
                self.assertEqual(ah_fb_open["service_day"], "2026-10-25")

    def test_config_toggle_anytime_and_validation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pilot_ah_cfg_") as tmp:
            t0 = _ts_sk(2026, 12, 16, 12, 0, 0)
            with PilotStore(Path(tmp) / "cfg.sqlite3", env={PHASE_B_LIVE_EXECUTION_ENV: "1"}, clock=lambda: t0) as store:
                # Non-bool rejected
                for bad in ("true", 1, 0, None):
                    with self.assertRaises(PilotValidationError):
                        store.update_config({"active_hours_enabled": bad}, now_ts=t0)
                # Toggle while OFF
                st_off = store.update_config({"active_hours_enabled": False}, now_ts=t0)
                self.assertFalse(st_off["active_hours_enabled"])
                self.assertFalse(st_off["active_hours"]["enabled"])
                # Toggle while HALTED
                store.latch_halt(code=PilotAnomalyCode.OPERATOR_EMERGENCY_STOP, reason="test", now_ts=t0 + 1)
                st_h = store.update_config({"active_hours_enabled": True}, now_ts=t0 + 2)
                self.assertTrue(st_h["halted"])
                self.assertTrue(st_h["active_hours_enabled"])
                self.assertTrue(st_h["active_hours"]["enabled"])
                # active_hours_seed forbidden via update_config
                with self.assertRaises(PilotValidationError):
                    store.update_config({"active_hours_seed": "deadbeef"}, now_ts=t0 + 3)


class TestActiveHoursEnforcementAndInFlightSafety(unittest.TestCase):
    def _build_engine(
        self,
        stack: ExitStack,
        *,
        now_ref: list[float],
        arm_live: bool = True,
        fortuna: MockPilotAdapter | None = None,
        nike: MockPilotAdapter | None = None,
    ):
        tmp = stack.enter_context(tempfile.TemporaryDirectory(prefix="pilot_ah_eng_"))
        fa = fortuna or MockPilotAdapter(PILOT_LEG1_BOOKMAKER)
        na = nike or MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
        engine, store, journal, audit_store, msgs, bt_ledger = _setup_live_engine(
            tmp,
            fortuna=fa,
            nike=na,
            now_ref=now_ref,
            arm_live=arm_live,
            with_real_ledger_and_telegram=True,
            max_stake_eur=8,
        )
        stack.callback(bt_ledger.close)
        stack.callback(store.close)
        stack.callback(journal.close)
        return engine, store, fa, na

    def _refresh_sessions(self, store: PilotStore, ts: float) -> None:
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

    def test_boundaries_before_0800_cross_midnight_and_after_cutoff(self) -> None:
        with ExitStack() as stack:
            t_init = _ts_sk(2026, 12, 16, 7, 59, 59)
            now_ref = [t_init]
            engine, store, fa, na = self._build_engine(stack, now_ref=now_ref, arm_live=True)
            # Persist exact cutoff 00:42 (offset 72) for service day 2026-12-16
            _force_service_day_cutoff(store, "2026-12-16", 72)
            # Also force 2026-12-15 cutoff to 00:10 (offset 40) so 2026-12-16 07:59:59 is definitely closed
            _force_service_day_cutoff(store, "2026-12-15", 40)

            # 1) Before 08:00 (07:59:59) -> blocked with outside_active_hours, no halt, no daily cap, 0 adapter calls
            t_pre8 = _ts_sk(2026, 12, 16, 7, 59, 59)
            now_ref[0] = t_pre8
            self._refresh_sessions(store, t_pre8)
            res_pre8 = engine.execute_opportunity(_make_opp(now_ts=t_pre8), now_ts=t_pre8)
            self.assertFalse(res_pre8.allowed)
            self.assertEqual(res_pre8.status, PilotAttemptStatus.ABORTED)
            self.assertEqual(res_pre8.blocks, (PILOT_ACTIVE_HOURS_SKIP_REASON,))
            self.assertFalse(res_pre8.halt_triggered)
            self.assertFalse(store.get_config().halted)
            self.assertEqual(store.get_today_live_count(now_ts=t_pre8), 0)
            self.assertEqual(len(fa.prepare_calls), 0)
            self.assertEqual(len(fa.submit_calls), 0)
            st_pre8 = store.build_status(now_ts=t_pre8)
            self.assertIsNotNone(st_pre8["last_skip"])
            self.assertEqual(st_pre8["last_skip"]["reason_code"], PILOT_ACTIVE_HOURS_SKIP_REASON)
            self.assertEqual(st_pre8["last_skip"]["reason_label_sk"], PILOT_ACTIVE_HOURS_SKIP_LABEL_SK)

            # 2) At 08:00:00 -> allowed! (counts 1/3 for 2026-12-16)
            t_8 = _ts_sk(2026, 12, 16, 8, 0, 0)
            now_ref[0] = t_8
            self._refresh_sessions(store, t_8)
            res_8 = engine.execute_opportunity(_make_opp(now_ts=t_8), now_ts=t_8)
            self.assertTrue(res_8.allowed, res_8.reason)
            self.assertEqual(res_8.status, PilotAttemptStatus.HEDGED)
            self.assertEqual(store.get_today_live_count(now_ts=t_8), 1)

            # 3) At 23:25:00 -> allowed! (counts 2/3 for 2026-12-16)
            t_late = _ts_sk(2026, 12, 16, 23, 25, 0)
            now_ref[0] = t_late
            self._refresh_sessions(store, t_late)
            res_late = engine.execute_opportunity(_make_opp(opp_id="late", fixture_suffix="late", now_ts=t_late), now_ts=t_late)
            self.assertTrue(res_late.allowed, res_late.reason)
            self.assertEqual(res_late.status, PilotAttemptStatus.HEDGED)
            self.assertEqual(store.get_today_live_count(now_ts=t_late), 2)

            # 4) Cross-midnight 00:20 < 00:42 -> allowed! (counts 1/3 for new calendar day 2026-12-17!)
            t_0020 = _ts_sk(2026, 12, 17, 0, 20, 0)
            now_ref[0] = t_0020
            self._refresh_sessions(store, t_0020)
            res_0020 = engine.execute_opportunity(_make_opp(opp_id="midnight", fixture_suffix="midnight", now_ts=t_0020), now_ts=t_0020)
            self.assertTrue(res_0020.allowed)
            self.assertEqual(res_0020.status, PilotAttemptStatus.HEDGED)
            self.assertEqual(store.get_today_live_count(now_ts=t_0020), 1)

            # 5) At exact cutoff 00:42:00 and 00:43:00 -> blocked until 08:00!
            for minute in (42, 43):
                t_closed = _ts_sk(2026, 12, 17, 0, minute, 0)
                now_ref[0] = t_closed
                self._refresh_sessions(store, t_closed)
                prev_prep = len(fa.prepare_calls)
                res_cl = engine.execute_opportunity(_make_opp(now_ts=t_closed), now_ts=t_closed)
                self.assertFalse(res_cl.allowed, f"00:{minute:02d} must be blocked")
                self.assertEqual(res_cl.blocks, (PILOT_ACTIVE_HOURS_SKIP_REASON,))
                self.assertFalse(res_cl.halt_triggered)
                self.assertEqual(len(fa.prepare_calls), prev_prep)
                self.assertEqual(store.get_today_live_count(now_ts=t_closed), 1)

            # 6) Disable active_hours_enabled=False -> 03:15 CET executes 24/7!
            t_0315 = _ts_sk(2026, 12, 17, 3, 15, 0)
            now_ref[0] = t_0315
            self._refresh_sessions(store, t_0315)
            store.update_config({"active_hours_enabled": False}, now_ts=t_0315)
            res_247 = engine.execute_opportunity(_make_opp(opp_id="always", fixture_suffix="always", now_ts=t_0315), now_ts=t_0315)
            self.assertTrue(res_247.allowed)
            self.assertEqual(res_247.status, PilotAttemptStatus.HEDGED)
            self.assertEqual(store.get_today_live_count(now_ts=t_0315), 2)

            # 7) Per-book daily counter resets at midnight.
            t_0320 = _ts_sk(2026, 12, 17, 3, 20, 0)
            now_ref[0] = t_0320
            res_3 = engine.execute_opportunity(_make_opp(opp_id="third", fixture_suffix="third", now_ts=t_0320), now_ts=t_0320)
            self.assertTrue(res_3.allowed)
            self.assertEqual(store.get_today_live_count(now_ts=t_0320), 3)
            for i in range(4, 7):
                opp = _make_opp(opp_id=str(i), fixture_suffix=str(i), home=f"Home {i}", leg1_home=f"Home {i}", leg2_home=f"Home {i}", now_ts=t_0320)
                result = engine.execute_opportunity(opp, now_ts=t_0320)
                self.assertEqual(result.allowed, i <= 5, result.reason)
            self.assertIn("daily_limit_reached:FortunaSK", result.blocks)

    def test_in_flight_leg1_finishes_leg2_cleanly_past_cutoff(self) -> None:
        """Leg 1 starts at 00:41:58 (< 00:42 cutoff); clock advances to 00:42:15 during Leg 2 prepare -> HEDGED!"""
        with ExitStack() as stack:
            t_start = _ts_sk(2026, 12, 17, 0, 41, 58)
            now_ref = [t_start]
            engine, store, fa, na = self._build_engine(stack, now_ref=now_ref, arm_live=True)
            _force_service_day_cutoff(store, "2026-12-16", 72)  # cutoff = 00:42:00
            self._refresh_sessions(store, t_start)

            orig_prepare = na.prepare_leg

            def _prepare_crossing_cutoff(request, *, audit=None):
                result = orig_prepare(request, audit=audit)
                if fa.submit_calls:
                    now_ref[0] = _ts_sk(2026, 12, 17, 0, 42, 15)
                    return replace(result, observed_at=now_ref[0])
                return result

            with patch.object(na, "prepare_leg", side_effect=_prepare_crossing_cutoff):
                res = engine.execute_opportunity(_make_opp(now_ts=t_start), now_ts=t_start)

            self.assertTrue(res.allowed)
            self.assertEqual(res.status, PilotAttemptStatus.HEDGED)
            self.assertEqual(len(fa.submit_calls), 1)
            self.assertEqual(len(na.submit_calls), 1)
            self.assertFalse(store.get_config().halted)
            self.assertEqual(store.get_today_live_count(now_ts=now_ref[0]), 1)

            # Next NEW opportunity at 00:42:20 IS blocked by active hours
            now_ref[0] = _ts_sk(2026, 12, 17, 0, 42, 20)
            res_next = engine.execute_opportunity(_make_opp(now_ts=now_ref[0]), now_ts=now_ref[0])
            self.assertFalse(res_next.allowed)
            self.assertEqual(res_next.blocks, (PILOT_ACTIVE_HOURS_SKIP_REASON,))

    def test_in_flight_leg2_reprepare_finishes_cleanly_past_cutoff(self) -> None:
        """Leg 1 starts at 00:41:58; Leg 2 hits ODDS_SHIFTED & re-prepares at 00:42:20 -> HEDGED!"""
        with ExitStack() as stack:
            t_start = _ts_sk(2026, 12, 17, 0, 41, 58)
            now_ref = [t_start]
            engine, store, fa, na = self._build_engine(stack, now_ref=now_ref, arm_live=True)
            _force_service_day_cutoff(store, "2026-12-16", 72)
            self._refresh_sessions(store, t_start)

            def _reprepare_crossing_cutoff(request, *, audit=None):
                na.prepare_calls.append(request)
                first = len(na.prepare_calls) == 1
                now_ref[0] = _ts_sk(2026, 12, 17, 0, 42, 10 if first else 20)
                return PilotPrepareResult(
                    status=PrepareStatus.ODDS_SHIFTED if first else PrepareStatus.READY,
                    bookmaker=PILOT_LEG2_BOOKMAKER,
                    observed_at=now_ref[0],
                    live_odds=Decimal("2.50"),
                    selection_open=True,
                    prepare_token="mock-reprep",
                    metadata={"prepared_stake_cents": request.stake_cents},
                )

            with patch.object(na, "prepare_leg", side_effect=_reprepare_crossing_cutoff):
                res = engine.execute_opportunity(_make_opp(now_ts=t_start), now_ts=t_start)

            self.assertTrue(res.allowed)
            self.assertEqual(res.status, PilotAttemptStatus.HEDGED)
            self.assertEqual(len(na.prepare_calls), 2)
            self.assertEqual(len(fa.submit_calls), 1)
            self.assertEqual(len(na.submit_calls), 1)
            self.assertFalse(store.get_config().halted)

    def test_in_flight_leg1_storno_finishes_cleanly_past_cutoff(self) -> None:
        """Leg 1 starts at 00:41:58; Leg 2 rejects at 00:42:25 -> Leg 1 online storno completes STORNO_CONFIRMED!"""
        with ExitStack() as stack:
            t_start = _ts_sk(2026, 12, 17, 0, 41, 58)
            now_ref = [t_start]
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER, submit_status=PilotSubmitStatus.REJECTED)
            engine, store, fa, na = self._build_engine(stack, now_ref=now_ref, arm_live=True, nike=na)
            _force_service_day_cutoff(store, "2026-12-16", 72)
            self._refresh_sessions(store, t_start)

            orig_submit, orig_prepare = na.submit_leg, na.prepare_leg

            def _recheck_after_cutoff(request, *, audit=None):
                result = orig_prepare(request, audit=audit)
                if fa.submit_calls:
                    # The 15s refusal limit starts at Leg 2 dispatch, after the recheck.
                    now_ref[0] = _ts_sk(2026, 12, 17, 0, 42, 15)
                    return replace(result, observed_at=now_ref[0])
                return result

            def _submit_crossing_cutoff(request, **kwargs):
                self.assertEqual(request.submitted_at, _ts_sk(2026, 12, 17, 0, 42, 15))
                now_ref[0] = _ts_sk(2026, 12, 17, 0, 42, 25)
                return replace(orig_submit(request, **kwargs), observed_at=now_ref[0])

            with patch.object(na, "prepare_leg", side_effect=_recheck_after_cutoff), \
                    patch.object(na, "submit_leg", side_effect=_submit_crossing_cutoff):
                res = engine.execute_opportunity(_make_opp(now_ts=t_start), now_ts=t_start)

            self.assertTrue(res.allowed)
            self.assertEqual(res.status, PilotAttemptStatus.STORNO_CONFIRMED)
            self.assertEqual(len(fa.submit_calls), 1)
            self.assertEqual(len(fa.cancel_calls), 1)
            self.assertFalse(store.get_config().halted)
            self.assertEqual(store.get_today_live_count(now_ts=now_ref[0]), 0)

    def test_dispatcher_and_pilot_gate_outside_active_hours(self) -> None:
        with ExitStack() as stack:
            t_night = _ts_sk(2026, 12, 17, 3, 30, 0)
            now_ref = [t_night]
            engine, store, fa, na = self._build_engine(stack, now_ref=now_ref, arm_live=True)
            store.update_config({"allow_unverified_pilot": True}, now_ts=t_night)

            # Stateless PilotGate.evaluate honors explicit active_hours_allowed=False
            gate = PilotGate.evaluate(
                _make_opp(now_ts=t_night),
                allow_unverified_pilot=True,
                max_stake_eur=15,
                now_ts=t_night,
                active_hours_allowed=False,
            )
            self.assertFalse(gate.allowed)
            self.assertEqual(gate.blocks, (PILOT_ACTIVE_HOURS_SKIP_REASON,))

            # classify_skip_reason maps outside_active_hours to exact Slovak label
            self.assertEqual(
                classify_skip_reason([PILOT_ACTIVE_HOURS_SKIP_REASON]),
                (PILOT_ACTIVE_HOURS_SKIP_REASON, PILOT_ACTIVE_HOURS_SKIP_LABEL_SK),
            )

            # PilotArbDispatcher records exactly 1 skip and does NOT touch adapters or halt
            disp = PilotArbDispatcher(engine, attempt_cooldown_sec=0.0, skip_dedup_sec=0.0, clock=lambda: t_night)
            res = disp.process_batch([_make_skjern_opp(t_night)], now_ts=t_night)
            self.assertIsNone(res)
            self.assertEqual(len(fa.prepare_calls), 0)
            self.assertEqual(len(na.prepare_calls), 0)
            self.assertFalse(store.get_config().halted)
            skips = store.get_recent_skips(limit=10)
            self.assertEqual(len(skips), 1)
            self.assertEqual(skips[0]["reason_code"], PILOT_ACTIVE_HOURS_SKIP_REASON)
            self.assertEqual(skips[0]["reason_label_sk"], PILOT_ACTIVE_HOURS_SKIP_LABEL_SK)
            self.assertEqual(pilot_service_day(t_night).isoformat(), "2026-12-16")


if __name__ == "__main__":
    unittest.main(verbosity=2)
