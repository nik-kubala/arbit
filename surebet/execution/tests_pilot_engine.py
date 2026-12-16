"""Comprehensive 100% offline unit, integration, and adversarial tests for the R21 micro-pilot engine.

Zero network calls, zero live bookmaker or Telegram HTTP requests, zero production path touches.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Any

from surebet.execution import (
    ExecutionJournal,
    ExecutionState,
    ExecutionStateMachine,
    KillSwitch,
    LiveExecutionForbiddenError,
    PHASE_B_LIVE_EXECUTION_ENV,
    PrepareStatus,
    assert_offline_only,
)
from surebet.execution.pilot_audit import PNG_MAGIC, PilotAuditStore
from surebet.execution.pilot_contracts import (
    MockPilotAdapter,
    PILOT_HARD_DAILY_LIMIT,
    PILOT_HARD_MAX_STAKE_EUR,
    PILOT_LEG1_BOOKMAKER,
    PILOT_LEG2_BOOKMAKER,
    PilotAdapterAnomalyError,
    PilotAnomalyCode,
    PilotAttemptStatus,
    PilotCancelStatus,
    PilotConflictError,
    PilotLegInput,
    PilotMode,
    PilotNotFoundError,
    PilotOpportunity,
    PilotPreconditionError,
    PilotSessionStatus,
    PilotSubmitStatus,
    PilotValidationError,
    SessionHealthResult,
    TINY_VALID_PNG,
    _parse_balance_to_cents,
    adapt_kwarg_adapter,
    format_eur_exact,
    is_pilot_env_live_allowed,
    safe_decimal_str,
    sanitize_pilot_payload,
    sanitize_pilot_text,
    strip_url_query,
)
from surebet.execution.pilot_engine import PilotEngine, PilotGate, solve_whole_euro_pilot_stakes
from surebet.execution.pilot_ledger import PilotLedgerBridge
from surebet.execution.pilot_store import PilotStore
from surebet.execution.pilot_telegram import PilotTelegramNotifier, UNVERIFIED_OVERRIDE_WARNING_SK
from surebet.execution.policy import BRATISLAVA_TZ
from surebet.inspector.redesign import bettracker_journal as bt_journal
from surebet.inspector.redesign.bettracker_schema import migrate as bt_migrate
from surebet.inspector.redesign.bettracker_store import Ledger
from surebet.inspector.tests_bettracker_v2 import configure as bt_configure


def _tmp_root() -> tempfile.TemporaryDirectory[str]:
    base = "/private/tmp" if Path("/private/tmp").is_dir() else None
    return tempfile.TemporaryDirectory(prefix="pilot_engine_test_", dir=base)


def _ts_sk(year: int, month: int, day: int, hour: int, minute: int = 0, second: int = 0, fold: int = 0) -> float:
    return datetime(year, month, day, hour, minute, second, tzinfo=BRATISLAVA_TZ, fold=fold).timestamp()


T0 = _ts_sk(2026, 12, 16, 12, 0, 0)


def _make_opp(
    *,
    opp_id: str = "opp-1",
    book1: str = PILOT_LEG1_BOOKMAKER,
    book2: str = PILOT_LEG2_BOOKMAKER,
    price1: str | Decimal = "2.15",
    price2: str | Decimal = "2.10",
    sport: str = "soccer",
    market: str = "h2h",
    home: str = "Slovan Bratislava",
    away: str = "Spartak Trnava",
    leg1_home: str = "Slovan Bratislava",
    leg1_away: str = "Spartak Trnava",
    leg2_home: str = "Slovan Bratislava",
    leg2_away: str = "Spartak Trnava",
    leg1_sport: str = "",
    leg2_sport: str = "",
    leg1_league: str = "",
    leg2_league: str = "",
    leg1_start: float | None = None,
    leg2_start: float | None = None,
    settlement: str | None = "verified",
    settlement_status: str | None = "compatible",
    settlement_completed: str | None = "verified",
    settlement_tiers: dict[str, str] | None = None,
    identity_verified: bool = True,
    identity_status: str = "verified",
    identity_conflict: bool = False,
    identity_valid_until: float | None = None,
    is_live: bool = False,
    now_ts: float = T0,
    extra_leg: PilotLegInput | None = None,
) -> PilotOpportunity:
    ev_start = now_ts + 7200.0
    l1 = PilotLegInput(
        bookmaker=book1,
        price=price1,
        outcome="home",
        fixture="fx-f-101",
        market_id="mkt-f-1",
        selection_id="sel-f-1",
        confirmed_at=now_ts - 1.0,
        event_start_at=ev_start if leg1_start is None else leg1_start,
        home=leg1_home,
        away=leg1_away,
        sport=leg1_sport,
        league=leg1_league,
        match_url="https://www.ifortuna.sk/stavkovanie/futbal/slovan-spartak",
        selection_name="Slovan Bratislava",
    )
    l2 = PilotLegInput(
        bookmaker=book2,
        price=price2,
        outcome="away",
        fixture="fx-n-202",
        market_id="mkt-n-1",
        selection_id="sel-n-2",
        confirmed_at=now_ts - 1.0,
        event_start_at=ev_start if leg2_start is None else leg2_start,
        home=leg2_home,
        away=leg2_away,
        sport=leg2_sport,
        league=leg2_league,
        match_url="https://www.nike.sk/tipovanie/futbal/slovan-spartak",
        selection_name="Spartak Trnava",
    )
    legs = (l1, l2, extra_leg) if extra_leg is not None else (l1, l2)
    return PilotOpportunity(
        opportunity_id=opp_id,
        sport=sport,
        market=market,
        legs=legs,
        home=home,
        away=away,
        match_name=f"{home} - {away}",
        event_start_at=ev_start,
        is_live=is_live,
        settlement=settlement,
        settlement_status=settlement_status,
        settlement_completed=settlement_completed,
        settlement_tiers=settlement_tiers,
        identity_verified=identity_verified,
        identity_status=identity_status,
        identity_conflict=identity_conflict,
        identity_valid_until=identity_valid_until,
    )


def _setup_live_engine(
    tmp: str,
    *,
    fortuna: Any = None,
    nike: Any = None,
    env: dict[str, str] | None = None,
    now_ref: list[float] | None = None,
    allow_unverified: bool = False,
    max_stake_eur: int = 15,
    arm_live: bool = True,
    with_real_ledger_and_telegram: bool = False,
) -> tuple[PilotEngine, PilotStore, ExecutionJournal, PilotAuditStore, list[str], Ledger | None]:
    clock_box = now_ref if now_ref is not None else [T0]
    clock = lambda: clock_box[0]
    eff_env = {PHASE_B_LIVE_EXECUTION_ENV: "1"} if env is None else env

    store = PilotStore(Path(tmp) / "pilot_state.sqlite3", env=eff_env, clock=clock)
    journal = ExecutionJournal(Path(tmp) / "pilot_journal.sqlite3")
    audit_store = PilotAuditStore(Path(tmp) / "audit")

    fa = fortuna if fortuna is not None else MockPilotAdapter(PILOT_LEG1_BOOKMAKER)
    na = nike if nike is not None else MockPilotAdapter(PILOT_LEG2_BOOKMAKER)

    sent_msgs: list[str] = []
    bt_ledger: Ledger | None = None
    ledger_bridge: Any = None
    telegram_notifier: Any = None

    if with_real_ledger_and_telegram:
        bt_path = Path(tmp) / "bettracker.sqlite3"
        os.chmod(tmp, 0o700)
        bt_migrate(None, bt_path, now=int(clock() * 1_000_000))
        bt_ledger = Ledger(bt_path, now=lambda: int(clock() * 1_000_000))
        bt_configure(bt_ledger, "fortuna", int(clock() * 1_000_000))
        bt_configure(bt_ledger, "nike", int(clock() * 1_000_000))
        ledger_bridge = PilotLedgerBridge(bt_ledger, now_us=lambda: int(clock() * 1_000_000))
        telegram_notifier = PilotTelegramNotifier(transport=lambda text: (sent_msgs.append(text) or ("successes", True)), clock=clock)

    engine = PilotEngine(
        store,
        journal,
        audit_store,
        fortuna_adapter=fa,
        nike_adapter=na,
        ledger_bridge=ledger_bridge,
        telegram_notifier=telegram_notifier,
        env=eff_env,
        clock=clock,
    )

    if arm_live:
        for bm in (PILOT_LEG1_BOOKMAKER, PILOT_LEG2_BOOKMAKER):
            engine.update_session_state(
                bm,
                SessionHealthResult(
                    bookmaker=bm,
                    status=PilotSessionStatus.LOGGED_IN,
                    logged_in=True,
                    checked_at=clock(),
                    balance_minor=25000,
                ),
                now_ts=clock(),
            )
        patch: dict[str, Any] = {"mode": "live", "allow_unverified_pilot": allow_unverified, "max_stake_eur": max_stake_eur}
        engine.update_config(patch, now_ts=clock())

    return engine, store, journal, audit_store, sent_msgs, bt_ledger


class TestWholeEuroAllocAndGate(unittest.TestCase):
    def test_whole_euro_solver_exact_rational_and_hard_15eur_cap(self) -> None:
        # Raw float forbidden (zero float drift)
        with self.assertRaises(TypeError):
            solve_whole_euro_pilot_stakes(2.15, "2.10")  # type: ignore[arg-type]

        # Non-arbitrage q >= 1 never emits stakes
        self.assertIsNone(solve_whole_euro_pilot_stakes("2.00", "2.00"))
        self.assertIsNone(solve_whole_euro_pilot_stakes("1.9999", "2.0001"))
        self.assertIsNone(solve_whole_euro_pilot_stakes("2.15", "2.10", max_stake_eur=1))

        # Hard cap clamped to <= 15 EUR even if caller asks for 50 EUR
        res = solve_whole_euro_pilot_stakes("2.15", "2.10", max_stake_eur=50)
        self.assertIsNotNone(res)
        assert res is not None
        s1, s2, w, roi = res
        self.assertEqual(s1 % 100, 0)
        self.assertEqual(s2 % 100, 0)
        self.assertLessEqual(s1 + s2, 1500)
        self.assertGreater(w, 0)
        self.assertIsInstance(roi, Decimal)

        # Configurable downward cap <= 10 EUR
        res10 = solve_whole_euro_pilot_stakes("2.15", "2.10", max_stake_eur=10)
        self.assertIsNotNone(res10)
        assert res10 is not None
        self.assertLessEqual(res10[0] + res10[1], 1000)
        self.assertGreater(res10[2], 0)

        # Brute-force parity across diverse decimal odds pairs
        pairs = [("2.10", "2.10"), ("1.55", "3.20"), ("1.80", "2.45"), ("1.30", "4.80"), ("2.05", "2.05")]
        for p1, p2 in pairs:
            f1, f2 = Fraction(Decimal(p1)), Fraction(Decimal(p2))
            got = solve_whole_euro_pilot_stakes(p1, p2, max_stake_eur=15)
            best_bf = None
            for e1 in range(1, 15):
                for e2 in range(1, 16 - e1):
                    c1, c2 = e1 * 100, e2 * 100
                    net1 = (f1.numerator * c1) // f1.denominator - (c1 + c2)
                    net2 = (f2.numerator * c2) // f2.denominator - (c1 + c2)
                    wn = min(net1, net2)
                    if wn <= 0:
                        continue
                    key = (wn, Fraction(wn * 100, c1 + c2), -(c1 + c2), -e1)
                    if best_bf is None or key > best_bf[0]:
                        best_bf = (key, c1, c2, wn)
            if best_bf is None:
                self.assertIsNone(got)
            else:
                self.assertIsNotNone(got)
                assert got is not None
                self.assertEqual((got[0], got[1], got[2]), (best_bf[1], best_bf[2], best_bf[3]))

    def test_allowed_pair_gate_and_storno_ordering(self) -> None:
        # Reversed input order [NikeSK, FortunaSK] deterministically selects FortunaSK Leg 1, NikeSK Leg 2
        opp_rev = _make_opp(book1=PILOT_LEG2_BOOKMAKER, book2=PILOT_LEG1_BOOKMAKER)
        dec = PilotGate.evaluate(opp_rev, allow_unverified_pilot=False, max_stake_eur=15, now_ts=T0)
        self.assertTrue(dec.allowed)
        assert dec.leg1 is not None and dec.leg2 is not None
        self.assertEqual(dec.leg1.bookmaker, PILOT_LEG1_BOOKMAKER)
        self.assertEqual(dec.leg2.bookmaker, PILOT_LEG2_BOOKMAKER)

        # Reject any other bookmaker pair
        for bad_pair in (("FortunaSK", "Tipos"), ("NikeSK", "TipsportSK"), ("FortunaSK", "Synottip"), ("Stake", "NikeSK"), ("FortunaSK", "FortunaSK")):
            d_bad = PilotGate.evaluate(_make_opp(book1=bad_pair[0], book2=bad_pair[1]), allow_unverified_pilot=True, max_stake_eur=15, now_ts=T0)
            self.assertFalse(d_bad.allowed)
            self.assertIn("pilot_pair_not_allowed", d_bad.blocks)

        # Reject 3-leg opportunity
        l3 = PilotLegInput("Tipos", "4.00", "draw", "fx3", "m3", "s3")
        d3 = PilotGate.evaluate(_make_opp(extra_leg=l3), allow_unverified_pilot=True, max_stake_eur=15, now_ts=T0)
        self.assertFalse(d3.allowed)
        self.assertIn("pilot_two_leg_only", d3.blocks)

        # Reject LIVE and started events
        d_live = PilotGate.evaluate(_make_opp(is_live=True), allow_unverified_pilot=True, max_stake_eur=15, now_ts=T0)
        self.assertFalse(d_live.allowed)
        self.assertIn("live_not_allowed", d_live.blocks)

        d_started = PilotGate.evaluate(_make_opp(leg1_start=T0 - 1, leg2_start=T0 - 1), allow_unverified_pilot=True, max_stake_eur=15, now_ts=T0)
        self.assertFalse(d_started.allowed)
        self.assertIn("event_already_started", d_started.blocks)

    def test_allow_unverified_pilot_vs_strict_incompatible_and_identity_mismatch_hard_blocks(self) -> None:
        # 1. Unverified settlement + unverified identity blocked when allow_unverified_pilot=False
        opp_unver = _make_opp(
            settlement="unverified",
            settlement_status="unknown",
            settlement_completed="unverified",
            settlement_tiers={"completed": "unverified", "postponement": "different"},
            identity_verified=False,
            identity_status="unverified",
        )
        d_strict = PilotGate.evaluate(opp_unver, allow_unverified_pilot=False, max_stake_eur=15, now_ts=T0)
        self.assertFalse(d_strict.allowed)
        self.assertIn("settlement_unverified", d_strict.blocks)
        self.assertIn("identity_unverified", d_strict.blocks)

        # Permitted ONLY when allow_unverified_pilot=True, explicitly tagged unverified_pilot_override=True
        d_pilot = PilotGate.evaluate(opp_unver, allow_unverified_pilot=True, max_stake_eur=15, now_ts=T0)
        self.assertTrue(d_pilot.allowed)
        self.assertTrue(d_pilot.unverified_pilot_override)
        self.assertEqual(set(d_pilot.unverified_override_reasons), {"settlement_unverified", "identity_unverified"})
        # Upstream opportunity classification is NEVER mutated
        self.assertEqual(opp_unver.settlement, "unverified")
        self.assertFalse(opp_unver.identity_verified)

        # 2. STRICT HARD-BLOCK on ANY INCOMPATIBLE settlement even with allow_unverified_pilot=True!
        for kw in (
            {"settlement": "incompatible", "settlement_completed": "unverified"},
            {"settlement_status": "incompatible", "settlement_completed": "unverified"},
            {"settlement_completed": "incompatible"},
            {"settlement_tiers": {"completed": "incompatible", "postponement": "unverified"}},
            {"settlement_tiers": {"completed": "unverified", "postponement": "incompatible"}},
        ):
            d_inc = PilotGate.evaluate(_make_opp(**kw), allow_unverified_pilot=True, max_stake_eur=15, now_ts=T0)
            self.assertFalse(d_inc.allowed, f"Expected hard-block for {kw}")
            self.assertIn("settlement_incompatible", d_inc.blocks)

        # 3. STRICT HARD-BLOCK on identity conflict / mismatch / expiry / squad mismatch / sport / teams
        bad_id_cases = [
            ({"identity_conflict": True, "identity_verified": False}, "identity_conflict"),
            ({"identity_status": "mismatch", "identity_verified": False}, "identity_mismatch"),
            ({"identity_status": "conflict", "identity_verified": False}, "identity_mismatch"),
            ({"identity_status": "expired", "identity_verified": False}, "identity_expired"),
            ({"identity_valid_until": T0 - 1, "identity_verified": False}, "identity_expired"),
            ({"leg1_home": "Slovan Bratislava", "leg1_away": "Spartak Trnava", "leg2_home": "Real Madrid", "leg2_away": "Barcelona", "identity_verified": False}, "identity_team_mismatch"),
            ({"leg1_home": "Slavia Praha", "leg1_away": "Sparta Praha", "leg2_home": "Slavia Praha U21", "leg2_away": "Sparta Praha", "identity_verified": False}, "identity_squad_class_mismatch"),
            ({"leg1_home": "Arsenal", "leg1_away": "Chelsea", "leg2_home": "Arsenal Women", "leg2_away": "Chelsea Women", "identity_verified": False}, "identity_squad_class_mismatch"),
            ({"leg1_home": "Japan 1", "leg1_away": "Korea 1", "leg2_home": "Japan 3", "leg2_away": "Korea 1", "identity_verified": False}, "identity_team_suffix_mismatch"),
            ({"leg1_sport": "soccer", "leg2_sport": "basketball", "identity_verified": False}, "event_sport_mismatch"),
            ({"leg1_start": T0 + 3600, "leg2_start": T0 + 10800, "identity_verified": False}, "event_start_mismatch"),
            ({"sport": "esports", "leg1_home": "Team Liquid", "leg1_away": "G2", "leg2_home": "Team Liquid", "leg2_away": "G2", "leg1_league": "ESL CS2", "leg2_league": "LEC LoL", "identity_verified": False}, "identity_esport_game_mismatch"),
        ]
        for kw, expected_code in bad_id_cases:
            d_bad = PilotGate.evaluate(_make_opp(**kw), allow_unverified_pilot=True, max_stake_eur=15, now_ts=T0)
            self.assertFalse(d_bad.allowed, f"Expected hard-block {expected_code} for {kw}")
            self.assertIn(expected_code, d_bad.blocks)

        # Swapped home/away orientation on same teams IS allowed!
        opp_swap = _make_opp(
            leg1_home="Slovan Bratislava",
            leg1_away="Spartak Trnava",
            leg2_home="Spartak Trnava",
            leg2_away="ŠK Slovan Bratislava",
            identity_verified=False,
            identity_status="unverified",
        )
        d_swap = PilotGate.evaluate(opp_swap, allow_unverified_pilot=True, max_stake_eur=15, now_ts=T0)
        self.assertTrue(d_swap.allowed)


class TestPilotStoreSafetyLocksAndDstDailyCap(unittest.TestCase):
    def test_phase_b_offline_guard_untouched_and_pilot_env_fail_closed(self) -> None:
        # Frozen Phase B offline guard MUST keep raising LiveExecutionForbiddenError
        for val in ("1", "true", "yes"):
            with self.assertRaises(LiveExecutionForbiddenError):
                assert_offline_only({PHASE_B_LIVE_EXECUTION_ENV: val})
        self.assertFalse(is_pilot_env_live_allowed({}))
        self.assertFalse(is_pilot_env_live_allowed({PHASE_B_LIVE_EXECUTION_ENV: "0"}))
        self.assertFalse(is_pilot_env_live_allowed({PHASE_B_LIVE_EXECUTION_ENV: "maybe"}))
        self.assertTrue(is_pilot_env_live_allowed({PHASE_B_LIVE_EXECUTION_ENV: "1"}))

    def test_config_locks_max_stake_cap_boot_reset_and_stale_session_guard(self) -> None:
        with _tmp_root() as tmp:
            now = [T0]
            db_path = Path(tmp) / "pilot.sqlite3"
            store = PilotStore(db_path, env={PHASE_B_LIVE_EXECUTION_ENV: "0"}, clock=lambda: now[0])
            st = store.build_status()
            self.assertEqual(st["mode"], "off")
            self.assertEqual(st["mode_label_sk"], "VYPNUTÝ")
            self.assertFalse(st["live_enabled"])
            self.assertEqual(st["max_stake_eur"], 15)
            self.assertEqual(st["hard_max_stake_eur"], 15)
            self.assertEqual(st["daily_limit"], 3)
            self.assertEqual(st["allowed_pair"], ["FortunaSK", "NikeSK"])
            self.assertIsNone(st["sessions"]["FortunaSK"]["balance_display"])

            # Immutable cap fields -> 400 immutable_cap_field
            for imm in ("daily_limit", "hard_max_stake_eur", "allowed_pair", "whole_euro_only"):
                with self.assertRaises(PilotValidationError) as ctx:
                    store.update_config({imm: 5})
                self.assertEqual(ctx.exception.code, "immutable_cap_field")
                self.assertEqual(ctx.exception.http_status, 400)

            # max_stake_eur configurable 2..15; >15 -> 422 cap_exceeded; <2 / bool / float -> 400 invalid_field
            with self.assertRaises(PilotPreconditionError) as ctx16:
                store.update_config({"max_stake_eur": 16})
            self.assertEqual(ctx16.exception.code, "cap_exceeded")
            self.assertEqual(ctx16.exception.http_status, 422)
            for bad_ms in (1, 0, -5, True, 10.5, "10"):
                with self.assertRaises(PilotValidationError) as ctx_bad:
                    store.update_config({"max_stake_eur": bad_ms})
                self.assertEqual(ctx_bad.exception.code, "invalid_field")

            st10 = store.update_config({"max_stake_eur": 10, "allow_unverified_pilot": True})
            self.assertEqual(st10["max_stake_eur"], 10)
            self.assertEqual(st10["hard_max_stake_eur"], 15)
            self.assertTrue(st10["allow_unverified_pilot"])

            # Enabling live when PHASE_B_LIVE_EXECUTION=0 -> 422 live_locked_by_env
            for bm in (PILOT_LEG1_BOOKMAKER, PILOT_LEG2_BOOKMAKER):
                store.update_session_state(
                    bm,
                    SessionHealthResult(bookmaker=bm, status=PilotSessionStatus.LOGGED_IN, logged_in=True, checked_at=now[0], balance_minor=12450),
                )
            st_bal = store.build_status()
            self.assertEqual(st_bal["sessions"]["FortunaSK"]["balance_minor"], 12450)
            self.assertEqual(st_bal["sessions"]["FortunaSK"]["balance_eur"], "124.50")
            self.assertEqual(st_bal["sessions"]["FortunaSK"]["balance_display"], "124.50 €")

            with self.assertRaises(PilotPreconditionError) as ctx_env:
                store.update_config({"mode": "live"})
            self.assertEqual(ctx_env.exception.code, "live_locked_by_env")

            # Arm with env=1, then advance 20 min (> 15 min stale threshold) -> blocks arming fail-closed!
            store.close()
            store2 = PilotStore(db_path, env={PHASE_B_LIVE_EXECUTION_ENV: "1"}, clock=lambda: now[0])
            st_armed = store2.update_config({"mode": "live"})
            self.assertEqual(st_armed["mode"], "live")
            self.assertEqual(st_armed["mode_label_sk"], "AKTÍVNY")
            self.assertTrue(st_armed["live_enabled"])
            store2.close()

            # Reboot with reset_live_on_boot=True -> live_enabled MUST reset to False while preserving max_stake_eur & allow_unverified_pilot!
            store_reboot = PilotStore(db_path, reset_live_on_boot=True, env={PHASE_B_LIVE_EXECUTION_ENV: "1"}, clock=lambda: now[0])
            st_boot = store_reboot.build_status()
            self.assertEqual(st_boot["mode"], "off")
            self.assertFalse(st_boot["live_enabled"])
            self.assertEqual(st_boot["max_stake_eur"], 10)
            self.assertTrue(st_boot["allow_unverified_pilot"])

            # Advance clock 20 minutes -> cached sessions are now stale -> cannot arm live until re-checked
            now[0] += 1200.0
            with self.assertRaises(PilotPreconditionError) as ctx_stale:
                store_reboot.update_config({"live_enabled": True})
            self.assertEqual(ctx_stale.exception.code, "precondition_failed")
            self.assertIn("session_FortunaSK_stale", ctx_stale.exception.reasons)

            # Halt persists across reboot, and cannot acknowledge + arm live in same request
            store_reboot.latch_halt(code=PilotAnomalyCode.STORNO_FAILED, reason="storno failed", attempt_id="a1")
            store_reboot.close()

            store_after_halt = PilotStore(db_path, reset_live_on_boot=True, env={PHASE_B_LIVE_EXECUTION_ENV: "1"}, clock=lambda: now[0])
            st_h = store_after_halt.build_status()
            self.assertEqual(st_h["mode"], "halted")
            self.assertEqual(st_h["mode_label_sk"], "ZASTAVENÝ CHYBOU")
            self.assertTrue(st_h["halted"])
            with self.assertRaises(PilotValidationError) as ctx_2step:
                store_after_halt.update_config({"acknowledge_halt": True, "mode": "live"})
            self.assertEqual(ctx_2step.exception.code, "cannot_resume_and_enable_together")
            st_ack = store_after_halt.update_config({"acknowledge_halt": True, "acknowledge_reason": "checked manually"})
            self.assertFalse(st_ack["halted"])
            self.assertEqual(st_ack["mode"], "off")
            store_after_halt.close()

    def test_daily_cap_3_per_day_bratislava_dst_spring_forward_and_fall_back(self) -> None:
        with _tmp_root() as tmp:
            # 1) Spring-forward 23h day in Europe/Bratislava: 2026-03-29 (02:00 -> 03:00 skipped)
            t_spring_morning = _ts_sk(2026, 3, 29, 9, 0)
            t_spring_late = _ts_sk(2026, 3, 29, 23, 59, 50)
            t_spring_next = _ts_sk(2026, 3, 30, 0, 0, 5)
            store = PilotStore(Path(tmp) / "dst.sqlite3", env={PHASE_B_LIVE_EXECUTION_ENV: "1"}, clock=lambda: t_spring_morning)
            for bm in (PILOT_LEG1_BOOKMAKER, PILOT_LEG2_BOOKMAKER):
                store.update_session_state(
                    bm,
                    SessionHealthResult(bookmaker=bm, status=PilotSessionStatus.LOGGED_IN, logged_in=True, checked_at=t_spring_morning, balance_minor=10000),
                    now_ts=t_spring_morning,
                )
            store.update_config({"mode": "live"}, now_ts=t_spring_morning)

            for i in range(3):
                aid = f"20260329-09000{i}_aaaa000{i}"
                store.reserve_attempt(
                    attempt_id=aid, execution_id=f"pilot-{aid}", mode="LIVE",
                    started_at=t_spring_morning + i * 60, match_name="A - B",
                    sport="soccer", market="h2h", unverified_pilot_override=False,
                )
                store.finalize_attempt(
                    aid, status=PilotAttemptStatus.HEDGED, execution_state="HEDGED",
                    finished_at=t_spring_morning + i * 60 + 5, counts_toward_daily_cap=True,
                )

            # Still 3/3 at 23:59:50 Bratislava on 23-hour DST day -> 4th blocked!
            self.assertEqual(store.get_today_live_count(now_ts=t_spring_late), 3)
            with self.assertRaises(PilotPreconditionError) as ctx:
                store.reserve_attempt(
                    attempt_id="20260329-235950_bbbb0004", execution_id="pilot-4", mode="LIVE",
                    started_at=t_spring_late, match_name="A - B", sport="soccer", market="h2h", unverified_pilot_override=False,
                )
            self.assertEqual(ctx.exception.code, "daily_limit_reached")

            # At 00:00:05 next day -> resets to 0/3!
            self.assertEqual(store.get_today_live_count(now_ts=t_spring_next), 0)

            # 2) Fall-back 25h day in Europe/Bratislava: 2026-10-25 (02:00-03:00 occurs twice)
            t_fall_fold0 = _ts_sk(2026, 10, 25, 2, 30, fold=0)
            t_fall_fold1 = _ts_sk(2026, 10, 25, 2, 30, fold=1)
            t_fall_late = _ts_sk(2026, 10, 25, 23, 59, 55)
            t_fall_next = _ts_sk(2026, 10, 26, 0, 0, 5)
            self.assertEqual(t_fall_fold1 - t_fall_fold0, 3600.0)

            for idx, ts_val in enumerate((t_fall_fold0, t_fall_fold1, t_fall_late - 60)):
                aid = f"20261025-02300{idx}_cccc000{idx}"
                store.reserve_attempt(
                    attempt_id=aid, execution_id=f"pilot-{aid}", mode="LIVE",
                    started_at=ts_val, match_name="C - D", sport="soccer", market="h2h", unverified_pilot_override=False,
                )
                store.finalize_attempt(
                    aid, status=PilotAttemptStatus.HEDGED, execution_state="HEDGED",
                    finished_at=ts_val + 3, counts_toward_daily_cap=True,
                )

            self.assertEqual(store.get_today_live_count(now_ts=t_fall_late), 3)
            self.assertEqual(store.get_today_live_count(now_ts=t_fall_next), 0)
            store.close()


class TestPilotEngineExecutionFlows(unittest.TestCase):
    def test_dry_run_stops_before_submit_records_audit_and_does_not_consume_daily_cap(self) -> None:
        with _tmp_root() as tmp:
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER)
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
            engine, store, journal, audit_store, msgs, bt_ledger = _setup_live_engine(
                tmp, fortuna=fa, nike=na, arm_live=False, with_real_ledger_and_telegram=True
            )
            engine.update_config({"mode": "dry_run", "allow_unverified_pilot": True})
            opp = _make_opp(settlement="unverified", settlement_completed="unverified", settlement_status="unknown")

            res = engine.execute_opportunity(opp, now_ts=T0)
            self.assertTrue(res.allowed)
            self.assertEqual(res.mode, "DRY_RUN")
            self.assertEqual(res.status, PilotAttemptStatus.DRY_RUN_COMPLETE)
            self.assertTrue(res.unverified_pilot_override)
            self.assertIsNone(res.leg1_ticket_id)
            self.assertIsNone(res.leg2_ticket_id)
            # Both adapters called with dry_run=True ONLY (0 live submits!)
            self.assertEqual(len(fa.submit_calls), 1)
            self.assertTrue(fa.submit_calls[0][1])
            self.assertEqual(len(na.submit_calls), 1)
            self.assertTrue(na.submit_calls[0][1])
            # Zero daily live cap consumed, zero BetTracker ops, zero Telegram alerts
            self.assertEqual(store.get_today_live_count(now_ts=T0), 0)
            self.assertEqual(len(msgs), 0)
            assert bt_ledger is not None
            self.assertEqual(len(bt_ledger.read("operations", {})["items"]), 0)
            # Forensic audit bundle complete with timeline & PNG screenshots
            detail = engine.get_audit_detail(res.attempt_id)
            self.assertEqual(detail["summary"]["status"], "DRY_RUN_COMPLETE")
            self.assertGreaterEqual(len(detail["timeline"]), 3)
            self.assertGreaterEqual(len(detail["screenshots"]), 2)
            png = engine.read_audit_screenshot(res.attempt_id, detail["screenshots"][0])
            self.assertTrue(png.startswith(PNG_MAGIC))

            store.close()
            journal.close()
            bt_ledger.close()

    def test_live_happy_path_end_to_end_with_real_bettracker_and_telegram_and_3_day_cap(self) -> None:
        with _tmp_root() as tmp:
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER)
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
            now = [T0]
            engine, store, journal, audit_store, msgs, bt_ledger = _setup_live_engine(
                tmp, fortuna=fa, nike=na, now_ref=now, allow_unverified=True, with_real_ledger_and_telegram=True
            )
            assert bt_ledger is not None

            for idx in range(1, 4):
                now[0] += 30.0
                opp = _make_opp(
                    opp_id=f"opp-{idx}",
                    settlement="unverified",
                    settlement_completed="unverified",
                    settlement_status="unknown",
                    now_ts=now[0],
                )
                res = engine.execute_opportunity(opp, now_ts=now[0])
                self.assertTrue(res.allowed)
                self.assertEqual(res.status, PilotAttemptStatus.HEDGED)
                self.assertEqual(res.execution_state, ExecutionState.HEDGED)
                self.assertTrue(res.unverified_pilot_override)
                self.assertIsNotNone(res.leg1_ticket_id)
                self.assertIsNotNone(res.leg2_ticket_id)
                assert res.leg1_accepted_cents and res.leg2_accepted_cents and res.guaranteed_net_cents
                self.assertLessEqual(res.leg1_accepted_cents + res.leg2_accepted_cents, 1500)
                self.assertGreater(res.guaranteed_net_cents, 0)
                journal.verify_execution_integrity(res.execution_id)

            # Verify Telegram alerts: 2 per hedged arb = 6 messages, with unverified warning & X / 3 counter
            self.assertEqual(len(msgs), 6)
            self.assertIn(UNVERIFIED_OVERRIDE_WARNING_SK, msgs[0])
            self.assertIn("1 / 3", msgs[1])
            self.assertIn("3 / 3", msgs[5])

            # Verify BetTracker v2 ledger invariants AND all_accepted states (2 ops per 2-leg arb = 6 ops)!
            with bt_ledger.locked() as db:
                bt_journal.verify(db)
            bt_ops = bt_ledger.read("operations", {})["items"]
            self.assertEqual(len(bt_ops), 6)
            self.assertTrue(all(op["state"] == "all_accepted" for op in bt_ops))
            self.assertEqual(store.get_today_live_count(now_ts=now[0]), 3)

            # 4th execution on same day MUST be blocked by 3/day cap with 0 extra submits
            now[0] += 30.0
            res4 = engine.execute_opportunity(_make_opp(opp_id="opp-4", now_ts=now[0]), now_ts=now[0])
            self.assertFalse(res4.allowed)
            self.assertIn("daily_limit_reached", res4.blocks)
            self.assertEqual(len(fa.submit_calls), 3)

            store.close()
            journal.close()
            bt_ledger.close()

    def test_leg1_capped_fractional_cents_preserves_cents_and_hedges_whole_euro_leg2(self) -> None:
        with _tmp_root() as tmp:
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER, submit_status=PilotSubmitStatus.CAPPED, submit_accepted_cents=413)
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
            engine, store, journal, _, msgs, bt_ledger = _setup_live_engine(
                tmp, fortuna=fa, nike=na, with_real_ledger_and_telegram=True
            )
            assert bt_ledger is not None
            res = engine.execute_opportunity(_make_opp(price1="2.20", price2="2.10"), now_ts=T0)
            self.assertEqual(res.status, PilotAttemptStatus.HEDGED)
            self.assertEqual(res.leg1_accepted_cents, 413)
            assert res.leg2_accepted_cents is not None
            self.assertEqual(res.leg2_accepted_cents % 100, 0)
            self.assertLessEqual(res.leg1_accepted_cents + res.leg2_accepted_cents, 1500)
            self.assertGreater(res.guaranteed_net_cents or 0, 0)
            self.assertIn("4.13 €", msgs[0])
            with bt_ledger.locked() as db:
                bt_journal.verify(db)

            store.close()
            journal.close()
            bt_ledger.close()

    def test_leg2_rejected_triggers_online_storno_and_dual_proof_confirmed(self) -> None:
        with _tmp_root() as tmp:
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER, cancel_mode="valid_dual_proof")
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER, submit_status=PilotSubmitStatus.REJECTED)
            engine, store, journal, _, msgs, bt_ledger = _setup_live_engine(
                tmp, fortuna=fa, nike=na, with_real_ledger_and_telegram=True
            )
            assert bt_ledger is not None
            res = engine.execute_opportunity(_make_opp(), now_ts=T0)
            self.assertEqual(res.status, PilotAttemptStatus.STORNO_CONFIRMED)
            self.assertEqual(res.execution_state, ExecutionState.STORNO_CONFIRMED)
            self.assertTrue(res.storno_triggered)
            self.assertTrue(res.storno_confirmed)
            self.assertFalse(res.halt_triggered)
            self.assertEqual(len(fa.cancel_calls), 1)
            self.assertEqual(store.get_today_live_count(now_ts=T0), 0)  # Refunded -> does not consume 3/day cap
            self.assertTrue(any("Spúšťam online storno 1. nohy Fortuna..." in m for m in msgs))
            self.assertTrue(any("✅ <b>Storno 1. nohy potvrdené</b>" in m for m in msgs))
            with bt_ledger.locked() as db:
                bt_journal.verify(db)
            ops = bt_ledger.read("operations", {})["items"]
            self.assertEqual(ops[0]["state"], "fully_refunded")

            store.close()
            journal.close()
            bt_ledger.close()

    def test_split_arrival_storno_dual_proof_reconciles_with_zero_cancel_retries(self) -> None:
        with _tmp_root() as tmp:
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER, cancel_mode="split_then_dual_proof")
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER, submit_status=PilotSubmitStatus.REJECTED)
            engine, store, journal, _, _, bt_ledger = _setup_live_engine(
                tmp, fortuna=fa, nike=na, with_real_ledger_and_telegram=True
            )
            assert bt_ledger is not None
            res = engine.execute_opportunity(_make_opp(), now_ts=T0)
            self.assertEqual(res.status, PilotAttemptStatus.STORNO_CONFIRMED)
            self.assertTrue(res.storno_confirmed)
            self.assertEqual(len(fa.cancel_calls), 1)  # NEVER retried cancel!
            self.assertEqual(len(fa.query_calls), 1)   # Single read-only ledger proof poll
            store.close()
            journal.close()
            bt_ledger.close()

    def test_storno_balance_delta_only_and_bad_proof_traps_halt_immediately(self) -> None:
        for trap_mode in ("balance_delta_only", "cancel_only", "ledger_only", "recycled_ref", "wrong_amount"):
            with _tmp_root() as tmp:
                fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER, cancel_mode=trap_mode)
                na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER, submit_status=PilotSubmitStatus.REJECTED)
                engine, store, journal, _, msgs, bt_ledger = _setup_live_engine(
                    tmp, fortuna=fa, nike=na, with_real_ledger_and_telegram=True
                )
                assert bt_ledger is not None
                res = engine.execute_opportunity(_make_opp(), now_ts=T0)
                self.assertEqual(res.status, PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED, f"trap={trap_mode}")
                self.assertFalse(res.storno_confirmed, f"trap={trap_mode} must NEVER confirm!")
                self.assertTrue(res.halt_triggered, f"trap={trap_mode} must latch HALT!")
                self.assertEqual(len(fa.cancel_calls), 1)
                st = engine.get_status(now_ts=T0)
                self.assertEqual(st["mode"], "halted")
                self.assertFalse(st["live_enabled"])
                self.assertTrue(any("storno 1. nohy ZLYHALO" in m for m in msgs))
                with bt_ledger.locked() as db:
                    bt_journal.verify(db)
                ops = bt_ledger.read("operations", {})["items"]
                self.assertEqual(ops[0]["state"], "recovery_required")

                store.close()
                journal.close()
                bt_ledger.close()

    def test_circuit_breaker_stop_latch_on_uncertain_logout_2fa_captcha_and_exception(self) -> None:
        # 1) Leg 1 UNCERTAIN -> 0 retries, HALTED, submission_unknown in BetTracker, urgent Telegram
        with _tmp_root() as tmp:
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER, submit_status=PilotSubmitStatus.UNCERTAIN)
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
            engine, store, journal, _, msgs, bt_ledger = _setup_live_engine(
                tmp, fortuna=fa, nike=na, with_real_ledger_and_telegram=True
            )
            assert bt_ledger is not None
            res = engine.execute_opportunity(_make_opp(), now_ts=T0)
            self.assertEqual(res.status, PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED)
            self.assertTrue(res.halt_triggered)
            self.assertEqual(len(fa.submit_calls), 1)
            self.assertEqual(len(na.submit_calls), 0)
            self.assertEqual(engine.get_status()["mode"], "halted")
            self.assertTrue(any("circuit-breaker" in m for m in msgs))
            ops = bt_ledger.read("operations", {})["items"]
            self.assertEqual(ops[0]["state"], "submission_unknown")
            store.close()
            journal.close()
            bt_ledger.close()

        # 2) Silent background session expiration (~22-min idle expiry finding #17) caught by active preflight check!
        with _tmp_root() as tmp:
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER, logged_in=True)
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER, logged_in=True)
            engine, store, journal, _, msgs, bt_ledger = _setup_live_engine(
                tmp, fortuna=fa, nike=na, with_real_ledger_and_telegram=True
            )
            assert bt_ledger is not None
            # Cached session in PilotStore still says logged_in=True, but live NikeSK session expired!
            na.logged_in = False
            res = engine.execute_opportunity(_make_opp(), now_ts=T0 + 60)
            self.assertFalse(res.allowed)
            self.assertTrue(res.halt_triggered)
            self.assertEqual(res.anomaly_code, PilotAnomalyCode.LOGGED_OUT)
            self.assertEqual(len(fa.prepare_calls), 0)
            self.assertEqual(len(fa.submit_calls), 0)
            st = engine.get_status(now_ts=T0 + 60)
            self.assertEqual(st["mode"], "halted")
            self.assertFalse(st["sessions"]["NikeSK"]["logged_in"])
            self.assertTrue(any("LOGGED_OUT" in m for m in msgs))
            store.close()
            journal.close()
            bt_ledger.close()

        # 3) NikeSK 2FA/CAPTCHA during Leg 2 prepare AFTER Leg 1 filled -> FortunaSK storno runs to save Leg 1, AND circuit-breaker latches HALT!
        with _tmp_root() as tmp:
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER, cancel_mode="valid_dual_proof")
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER, prepare_anomaly=PilotAnomalyCode.CHALLENGE_2FA_CAPTCHA)
            engine, store, journal, _, msgs, bt_ledger = _setup_live_engine(
                tmp, fortuna=fa, nike=na, with_real_ledger_and_telegram=True
            )
            assert bt_ledger is not None
            res = engine.execute_opportunity(_make_opp(), now_ts=T0)
            self.assertEqual(res.status, PilotAttemptStatus.STORNO_CONFIRMED)
            self.assertTrue(res.storno_confirmed)
            self.assertTrue(res.halt_triggered)
            self.assertEqual(res.anomaly_code, PilotAnomalyCode.CHALLENGE_2FA_CAPTCHA)
            st = engine.get_status(now_ts=T0)
            self.assertEqual(st["mode"], "halted")
            self.assertEqual(st["sessions"]["NikeSK"]["status"], "needs_attention")
            self.assertTrue(any("CHALLENGE_2FA_CAPTCHA" in m for m in msgs))
            store.close()
            journal.close()
            bt_ledger.close()

        # 4) Unhandled exception during submit -> immediate HALT, 0 retries, active lock released
        with _tmp_root() as tmp:
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER, submit_exception=RuntimeError("browser crashed"))
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
            engine, store, journal, _, msgs, bt_ledger = _setup_live_engine(
                tmp, fortuna=fa, nike=na, with_real_ledger_and_telegram=True
            )
            assert bt_ledger is not None
            res = engine.execute_opportunity(_make_opp(), now_ts=T0)
            self.assertTrue(res.halt_triggered)
            self.assertEqual(res.anomaly_code, PilotAnomalyCode.UNHANDLED_EXCEPTION)
            self.assertEqual(len(fa.submit_calls), 1)
            st = engine.get_status(now_ts=T0)
            self.assertEqual(st["mode"], "halted")
            self.assertIsNone(st["active_attempt_id"])
            # Unhandled exception during LEG1_SUBMITTING records submission_unknown in BetTracker & consumes cap!
            self.assertEqual(store.get_today_live_count(now_ts=T0), 1)
            ops_exc = bt_ledger.read("operations", {})["items"]
            self.assertEqual(len(ops_exc), 1)
            self.assertEqual(ops_exc[0]["state"], "submission_unknown")
            store.close()
            journal.close()
            bt_ledger.close()

    def test_crash_recovery_on_startup_latches_halt_and_emergency_stop(self) -> None:
        with _tmp_root() as tmp:
            store_db = Path(tmp) / "pilot_state.sqlite3"
            journal_db = Path(tmp) / "pilot_journal.sqlite3"
            audit_dir = Path(tmp) / "audit"

            # Simulate crashed LIVE attempt left IN_PROGRESS
            s1 = PilotStore(store_db, env={PHASE_B_LIVE_EXECUTION_ENV: "1"}, clock=lambda: T0)
            for bm in (PILOT_LEG1_BOOKMAKER, PILOT_LEG2_BOOKMAKER):
                s1.update_session_state(
                    bm,
                    SessionHealthResult(bookmaker=bm, status=PilotSessionStatus.LOGGED_IN, logged_in=True, checked_at=T0, balance_minor=10000),
                    now_ts=T0,
                )
            s1.update_config({"mode": "live"}, now_ts=T0)
            s1.reserve_attempt(
                attempt_id="20261216-110000_deadbeef",
                execution_id="pilot-20261216-110000_deadbeef",
                mode="LIVE",
                started_at=T0,
                match_name="A - B",
                sport="soccer",
                market="h2h",
                unverified_pilot_override=False,
            )
            s1.close()

            msgs: list[str] = []
            notifier = PilotTelegramNotifier(transport=lambda t: (msgs.append(t) or ("successes", True)))
            s2 = PilotStore(store_db, env={PHASE_B_LIVE_EXECUTION_ENV: "1"}, clock=lambda: T0 + 30)
            j2 = ExecutionJournal(journal_db)
            a2 = PilotAuditStore(audit_dir)
            eng = PilotEngine(s2, j2, a2, telegram_notifier=notifier, env={PHASE_B_LIVE_EXECUTION_ENV: "1"}, clock=lambda: T0 + 30)
            st = eng.get_status(now_ts=T0 + 30)
            self.assertEqual(st["mode"], "halted")
            self.assertEqual(st["halted_code"], PilotAnomalyCode.CRASH_RECOVERY_UNCERTAIN.value)
            self.assertIsNone(st["active_attempt_id"])
            self.assertEqual(len(msgs), 1)

            # Emergency stop preserves more severe anomaly halt code while firing alert
            st_es = eng.emergency_stop("panic button")
            self.assertTrue(st_es["halted"])
            self.assertEqual(st_es["halted_code"], PilotAnomalyCode.CRASH_RECOVERY_UNCERTAIN.value)
            self.assertEqual(len(msgs), 2)
            s2.close()
            j2.close()


class TestAgAdaptersFnCompatAndAuditSecurity(unittest.TestCase):
    def test_kwarg_adapter_wrapper_handles_ag_adapters_fn_finalized_schemas(self) -> None:
        @dataclass
        class _FakeHealth:
            healthy: bool
            logged_in: bool
            status: str
            balance_cents: int | None
            gate_kind: str = "none"
            reason: str = ""

        @dataclass
        class _FakePrep:
            ready: bool
            status: str
            observed_odds: Decimal
            stake_eur: int
            stake_cents: int
            max_stake_cents: int | None = None
            reason: str = ""

        @dataclass
        class _FakeSubmit:
            status: str
            dry_run: bool
            ticket_id: str | None = None
            accepted_stake_cents: int | None = None
            accepted_odds: Decimal | None = None
            storno_window_seconds: int = 600
            reason: str = ""

        @dataclass
        class _FakeStorno:
            status: str
            verified: bool
            balance_delta_only: bool = False
            reason: str = ""

        class _FakeAgAdapter:
            adapter_name = "ag_fortuna_fake"
            is_offline_mock = True

            def __init__(self) -> None:
                self.health_resp = _FakeHealth(True, True, "HEALTHY", 8500)
                self.storno_resp = _FakeStorno("STORNO_CONFIRMED", False, balance_delta_only=True, reason="delta only")

            def check_session_health(self) -> Any:
                return self.health_resp

            def prepare_leg(self, match_url: Any, market: str, selection: str, stake_eur: int, min_acceptable_odds: Decimal) -> Any:
                return _FakePrep(True, "READY", Decimal("2.15"), stake_eur, stake_eur * 100)

            def submit_leg(self, prepared_leg: Any, *, dry_run: bool = True, pilot_guard: Any = None) -> Any:
                if dry_run:
                    return _FakeSubmit("DRY_RUN_HALT", True, reason="halted before submit")
                return _FakeSubmit("ACCEPTED", False, ticket_id="FT-AG-1", accepted_stake_cents=700, accepted_odds=Decimal("2.15"))

            def cancel_leg_online(self, ticket_id: str, *, dry_run: bool = True, pilot_guard: Any = None) -> Any:
                return self.storno_resp

        raw_ag = _FakeAgAdapter()
        wrapped = adapt_kwarg_adapter(raw_ag, bookmaker=PILOT_LEG1_BOOKMAKER, clock=lambda: T0)

        h_ok = wrapped.check_session_health()
        self.assertTrue(h_ok.logged_in)
        self.assertEqual(h_ok.balance_minor, 8500)
        self.assertEqual(h_ok.balance_display, "85.00 €")

        raw_ag.health_resp = _FakeHealth(False, False, "CHALLENGE_2FA", None, reason="2fa prompt")
        h_2fa = wrapped.check_session_health()
        self.assertFalse(h_2fa.logged_in)
        self.assertEqual(h_2fa.status, PilotSessionStatus.NEEDS_ATTENTION)
        self.assertEqual(h_2fa.anomaly_code, PilotAnomalyCode.CHALLENGE_2FA_CAPTCHA)

        # balance_delta_only=True MUST fail closed to STORNO_UNVERIFIED even if status said STORNO_CONFIRMED!
        from surebet.execution.adapter import CancelTicketRequest
        cres = wrapped.cancel_leg_online(
            CancelTicketRequest(
                execution_id="e1", intent_id="e1:STORNO", command_id="c1",
                bookmaker=PILOT_LEG1_BOOKMAKER, ticket_id="FT-AG-1",
                expected_refund_cents=700, accepted_at=T0, requested_at=T0 + 5,
            ),
            dry_run=False,
        )
        self.assertEqual(cres.status, PilotCancelStatus.STORNO_UNVERIFIED)
        self.assertEqual(cres.anomaly_code, PilotAnomalyCode.STORNO_UNVERIFIED)

    def test_audit_path_traversal_symlink_secret_redaction_and_retention(self) -> None:
        with _tmp_root() as tmp:
            root = Path(tmp) / "audit"
            store = PilotAuditStore(root, max_attempts=3)
            sess = store.start_attempt(attempt_id="20261216-120000_abcd1234", started_at=T0)
            png_name = sess.save_screenshot(step_seq=1, action="prepare_leg", phase="before", png_bytes=TINY_VALID_PNG)
            sess.record_step(
                bookmaker=PILOT_LEG1_BOOKMAKER,
                state="PLANNED",
                action="prepare_leg",
                outcome="ok",
                frame_url="https://user:supersecret@ifortuna.sk/?token=abc123",
                before_screenshot=png_name,
                meta={"cookie": "PHPSESSID=secret99", "password": "hunter2", "safe": 42},
                ts=T0 + 0.5,
            )
            sess.write_summary({"mode": "DRY_RUN", "status": "DRY_RUN_COMPLETE", "started_at": T0})

            detail = store.read_attempt("20261216-120000_abcd1234")
            row = detail["timeline"][0]
            self.assertNotIn("supersecret", json.dumps(detail))
            self.assertNotIn("hunter2", json.dumps(detail))
            self.assertNotIn("secret99", json.dumps(detail))
            self.assertEqual(row["meta"]["cookie"], "<REDACTED>")
            self.assertEqual(row["before_screenshot_url"], f"/api/pilot/audits/20261216-120000_abcd1234/screenshot/{png_name}")

            # Valid screenshot read succeeds
            self.assertEqual(store.read_screenshot_bytes("20261216-120000_abcd1234", png_name), TINY_VALID_PNG)

            # Reject traversal, percent-encoding, non-PNG, dots in stem, fake PNG, and symlinks!
            for bad_aid, bad_fn in (
                ("../etc", png_name),
                ("20261216-120000_abcd1234", "../passwd.png"),
                ("20261216-120000_abcd1234", "%2e%2e%2fsecret.png"),
                ("20261216-120000_abcd1234", "0001_step_dom.html"),
                ("20261216-120000_abcd1234", "timeline.jsonl"),
                ("20261216-120000_abcd1234", "attempt.json"),
                ("20261216-120000_abcd1234", "a.b.png"),
            ):
                with self.assertRaises(PilotValidationError):
                    store.read_screenshot_bytes(bad_aid, bad_fn)

            # Fake non-PNG content rejected
            (sess.attempt_dir / "9999_fake_before.png").write_bytes(b"NOT_A_PNG_FILE")
            with self.assertRaises(PilotValidationError):
                store.read_screenshot_bytes("20261216-120000_abcd1234", "9999_fake_before.png")

            # Symlink rejected via O_NOFOLLOW
            outside = Path(tmp) / "outside.png"
            outside.write_bytes(TINY_VALID_PNG)
            (sess.attempt_dir / "8888_link_before.png").symlink_to(outside)
            with self.assertRaises(PilotValidationError):
                store.read_screenshot_bytes("20261216-120000_abcd1234", "8888_link_before.png")

            # Retention keeps newest 3 attempts
            for idx in range(1, 5):
                s = store.start_attempt(attempt_id=f"20261216-12000{idx}_0000000{idx}", started_at=T0 + idx)
                s.write_summary({"mode": "DRY_RUN", "status": "DRY_RUN_COMPLETE", "started_at": T0 + idx})
            evicted = store.enforce_retention()
            self.assertEqual(len(evicted), 2)
            self.assertEqual(store.count_attempts(), 3)

    def test_store_double_auth_hook_force_off_session_drop_halt_and_logout_clear(self) -> None:
        with _tmp_root() as tmp:
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER)
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
            engine, store, journal, _, msgs, bt_ledger = _setup_live_engine(
                tmp, fortuna=fa, nike=na, arm_live=True, with_real_ledger_and_telegram=True
            )
            try:
                # 1) authorize hook runs BEFORE DB write; raising leaves DB untouched
                auth_calls = [0]

                def deny_auth() -> None:
                    auth_calls[0] += 1
                    raise PermissionError("revoked")

                with self.assertRaises(PermissionError):
                    engine.update_config({"max_stake_eur": 8}, authorize=deny_auth)
                self.assertEqual(auth_calls[0], 1)
                self.assertEqual(store.get_config().max_stake_eur, 15)

                # 2) Immutable leg_order cap field rejected with 400 immutable_cap_field
                with self.assertRaises(PilotValidationError) as ctx_imm:
                    engine.update_config({"leg_order": ["NikeSK", "FortunaSK"]})
                self.assertEqual(ctx_imm.exception.code, "immutable_cap_field")

                # 3) update_session_state while live-armed with PROXY_ERROR latches HALT preserving exact code + Telegram alert
                engine.update_session_state(
                    PILOT_LEG1_BOOKMAKER,
                    SessionHealthResult(
                        bookmaker=PILOT_LEG1_BOOKMAKER,
                        status=PilotSessionStatus.NEEDS_ATTENTION,
                        logged_in=False,
                        checked_at=T0 + 10,
                        needs_attention=True,
                        attention_reason="proxy_407",
                        anomaly_code=PilotAnomalyCode.PROXY_ERROR,
                    ),
                    now_ts=T0 + 10,
                )
                st = engine.get_status(now_ts=T0 + 10)
                self.assertEqual(st["mode"], "halted")
                self.assertEqual(st["halted_code"], PilotAnomalyCode.PROXY_ERROR.value)
                self.assertEqual(len(msgs), 1)
                self.assertIn("proxy_error", msgs[0].lower())

                # 4) force_pilot_off leaves active halt intact (never clears halt)
                engine.force_pilot_off("operator_logout", now_ts=T0 + 15)
                st2 = engine.get_status(now_ts=T0 + 15)
                self.assertTrue(st2["halted"])
                self.assertEqual(st2["mode"], "halted")

                # 5) Mapping update with profile_exists=False / healthy=False fails closed; explicit logout clears last_login_at
                s_closed, _ = store.update_session_state(
                    PILOT_LEG2_BOOKMAKER,
                    {"status": "logged_in", "logged_in": True, "profile_exists": False, "balance_minor": 5000},
                    now_ts=T0 + 20,
                )
                self.assertFalse(s_closed.logged_in)
                self.assertEqual(s_closed.status, PilotSessionStatus.LOGGED_OUT)
                self.assertIsNone(s_closed.balance_minor)

                s_unhealthy, _ = store.update_session_state(
                    PILOT_LEG2_BOOKMAKER,
                    {"status": "logged_in", "logged_in": True, "healthy": False, "needs_attention": True},
                    now_ts=T0 + 21,
                )
                self.assertFalse(s_unhealthy.logged_in)
                self.assertEqual(s_unhealthy.status, PilotSessionStatus.NEEDS_ATTENTION)

                s_out, _ = store.update_session_state(
                    PILOT_LEG2_BOOKMAKER,
                    {"status": "logged_out", "logged_in": False, "last_login_at": None, "detail": "logout"},
                    now_ts=T0 + 22,
                )
                self.assertIsNone(s_out.last_login_at)
            finally:
                store.close()
                journal.close()
                if bt_ledger is not None:
                    bt_ledger.close()

    def test_gate_nan_inf_timestamps_and_same_outcome_blocked(self) -> None:
        # NaN event_start_at must NOT bypass event_already_started or event_start_mismatch
        opp_nan = _make_opp(leg1_start=float("nan"))
        dec_nan = PilotGate.evaluate(opp_nan, allow_unverified_pilot=True, max_stake_eur=15, now_ts=T0)
        self.assertFalse(dec_nan.allowed)
        self.assertIn("invalid_event_start", dec_nan.blocks)
        self.assertIn("event_start_mismatch", dec_nan.blocks)

        # NaN identity_valid_until must fail closed as identity_expired
        opp_vu = _make_opp(identity_verified=True, identity_status="verified", identity_valid_until=float("nan"))
        dec_vu = PilotGate.evaluate(opp_vu, allow_unverified_pilot=True, max_stake_eur=15, now_ts=T0)
        self.assertFalse(dec_vu.allowed)
        self.assertIn("identity_expired", dec_vu.blocks)

        # Identical outcome on both legs is NOT a 2-way hedge -> blocked
        base = _make_opp()
        l1 = base.legs[0]
        l2 = PilotLegInput(
            bookmaker=PILOT_LEG2_BOOKMAKER,
            price=Decimal("2.10"),
            outcome=l1.outcome,
            fixture="nk-fix-1",
            market_id="nk-mkt-1",
            selection_id="nk-sel-2",
            confirmed_at=T0,
            event_start_at=T0 + 3600,
        )
        opp_same = PilotOpportunity(
            opportunity_id="opp-same",
            sport="soccer",
            market="h2h",
            legs=(l1, l2),
            home="Slovan Bratislava",
            away="Spartak Trnava",
            event_start_at=T0 + 3600,
            settlement="verified",
            settlement_completed="verified",
            settlement_status="verified",
            identity_verified=True,
            identity_status="verified",
        )
        dec_same = PilotGate.evaluate(opp_same, allow_unverified_pilot=True, max_stake_eur=15, now_ts=T0)
        self.assertFalse(dec_same.allowed)
        self.assertIn("same_outcome_not_hedge", dec_same.blocks)

    def test_leg2_prepare_exception_triggers_storno_then_halt_and_dry_run_anomaly_and_list_audits_filters(self) -> None:
        # 1) Unhandled exception during NikeSK prepare_leg AFTER Leg 1 filled -> STILL runs FortunaSK online storno, THEN halts!
        with _tmp_root() as tmp:
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER, cancel_mode="valid_dual_proof")
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER, prepare_exception=RuntimeError("playwright target closed"))
            engine, store, journal, _, msgs, bt_ledger = _setup_live_engine(
                tmp, fortuna=fa, nike=na, with_real_ledger_and_telegram=True
            )
            try:
                res = engine.execute_opportunity(_make_opp(), now_ts=T0)
                self.assertEqual(res.status, PilotAttemptStatus.STORNO_CONFIRMED)
                self.assertTrue(res.storno_confirmed)
                self.assertTrue(res.halt_triggered)
                self.assertEqual(res.anomaly_code, PilotAnomalyCode.UNHANDLED_EXCEPTION)
                self.assertEqual(len(fa.cancel_calls), 1)
                self.assertEqual(engine.get_status(now_ts=T0)["mode"], "halted")
                assert bt_ledger is not None
                ops = bt_ledger.read("operations", {})["items"]
                self.assertEqual(ops[0]["state"], "fully_refunded")

                # Also verify list_audits filters by status, mode (case-insensitive), and date
                bdate = datetime.fromtimestamp(T0, tz=BRATISLAVA_TZ).strftime("%Y-%m-%d")
                listed = engine.list_audits(status="STORNO_CONFIRMED", mode="live", date=bdate)
                self.assertEqual(listed["total"], 1)
                self.assertEqual(listed["items"][0]["attempt_id"], res.attempt_id)
                self.assertEqual(engine.list_audits(status="HEDGED", mode="live")["total"], 0)
                self.assertEqual(engine.list_audits(mode="dry_run")["total"], 0)
            finally:
                store.close()
                journal.close()
                if bt_ledger is not None:
                    bt_ledger.close()

        # 2) Dry-run Leg 2 submit anomaly/unexpected status MUST latch HALT immediately!
        with _tmp_root() as tmp:
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER)
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER)

            class _BadDrySubmitAdapter(MockPilotAdapter):
                def submit_leg(self, request: Any, *, dry_run: bool = True, audit: Any = None) -> Any:
                    from surebet.execution.pilot_contracts import PilotSubmitResult
                    return PilotSubmitResult(
                        status=PilotSubmitStatus.UNCERTAIN,
                        bookmaker=self._bookmaker,
                        observed_at=request.submitted_at + 0.1,
                        anomaly_code=PilotAnomalyCode.LOGGED_OUT,
                        reason="session_lost_in_dry_run",
                    )

            bad_na = _BadDrySubmitAdapter(PILOT_LEG2_BOOKMAKER)
            engine, store, journal, _, msgs, bt_ledger = _setup_live_engine(
                tmp, fortuna=fa, nike=bad_na, arm_live=False, with_real_ledger_and_telegram=True
            )
            try:
                engine.update_config({"mode": "dry_run"})
                res = engine.execute_opportunity(_make_opp(), now_ts=T0)
                self.assertEqual(res.status, PilotAttemptStatus.FAILED)
                self.assertTrue(res.halt_triggered)
                self.assertEqual(res.anomaly_code, PilotAnomalyCode.LOGGED_OUT)
                self.assertEqual(engine.get_status(now_ts=T0)["mode"], "halted")
                self.assertEqual(len(msgs), 1)
            finally:
                store.close()
                journal.close()
                if bt_ledger is not None:
                    bt_ledger.close()

    def test_adversarial_secret_redaction_huge_exponent_decimal_dos_and_wrapper_fail_closed(self) -> None:
        raw_hex64 = "a1b2c3d4e5f60718293a4b5c6d7e8f90" * 2
        vectors = [
            ("https://api.telegram.org/bot123456789:AAH_SecretToken1234567890-/sendMessage", "AAH_SecretToken1234567890-"),
            ("bot123456789:AAH_SecretToken1234567890-", "AAH_SecretToken1234567890-"),
            ("123456789:AAH_SecretToken1234567890-", "AAH_SecretToken1234567890-"),
            ("Authorization: Basic dXNlcjpzZWNyZXRwYXNz==", "dXNlcjpzZWNyZXRwYXNz"),
            ("Proxy-Authorization: Basic dXNlcjpwcm94eXBhc3M==", "dXNlcjpwcm94eXBhc3M"),
            ("err Cookie: sid=abc; auth=MySecretCookieVal; theme=1", "MySecretCookieVal"),
            ("err cookie=sid=abc; auth=MySecretCookieVal2; theme=1", "MySecretCookieVal2"),
            ("X-API-Key: supersecretapikey99", "supersecretapikey99"),
            ("http://user:TopSecretPass99@10.20.30.40:8080/p", "TopSecretPass99"),
            ("socks4a://u:Socks4aPass99@1.2.3.4:1080", "Socks4aPass99"),
            ("socks5://u:MySocksPass123@1.2.3.4:1080", "MySocksPass123"),
            ("vnc://:VncSecretPass@127.0.0.1:5999", "VncSecretPass"),
            ("http://OnlyTokenSecret@proxy.local:8080", "OnlyTokenSecret"),
            (f"leaked key {raw_hex64} here", raw_hex64),
            # #35 DOM/JSON/HTML secret vectors
            ("token=PlainTokSecret99 csrf_token=CsrfSecret99 secret=MySecretVal", "PlainTokSecret99"),
            ("csrf_token=CsrfSecret99 auth_token=AuthTok99 session_token=SessTok99", "CsrfSecret99"),
            ("auth_token=AuthTok99 session_token=SessTok99 phpsessid=PhpSid99 jsessionid=JavaSid99", "AuthTok99"),
            ("session_token=SessTok99 phpsessid=PhpSid99 jsessionid=JavaSid99", "SessTok99"),
            ("phpsessid=PhpSid99 jsessionid=JavaSid99", "PhpSid99"),
            ("jsessionid=JavaSid99", "JavaSid99"),
            ('{"csrf_token":"JsonCsrfSecret99","ok":true}', "JsonCsrfSecret99"),
            ('<input type="hidden" name="csrf_token" value="HtmlCsrfSecret99">', "HtmlCsrfSecret99"),
            ('<input value="HtmlCsrfRevSecret99" name="csrf_token">', "HtmlCsrfRevSecret99"),
            ('<input type="password" value="HtmlPassSecret99">', "HtmlPassSecret99"),
        ]
        for raw, secret in vectors:
            redacted = sanitize_pilot_text(raw)
            self.assertNotIn(secret, redacted, f"Secret leaked from vector: {raw!r} -> {redacted!r}")

        # #35 HTML tag preservation: <div>password=x</div> MUST NOT swallow </div>!
        self.assertEqual(sanitize_pilot_text("<div>password=hunter2</div>"), "<div>password=<REDACTED></div>")
        self.assertEqual(
            sanitize_pilot_text('{"csrf_token":"secret123","ok":true}'),
            '{"csrf_token":"<REDACTED>","ok":true}',
        )

        # #35 _uses_request_dataclass_api: MockPilotAdapter subclass using param name `req` stays unwrapped!
        class _ReqParamAdapter(MockPilotAdapter):
            def prepare_leg(self, req: Any, *, audit: Any = None) -> Any:
                return super().prepare_leg(req, audit=audit)

            def submit_leg(self, req: Any, *, dry_run: bool = True, audit: Any = None) -> Any:
                return super().submit_leg(req, dry_run=dry_run, audit=audit)

        req_adapter = _ReqParamAdapter(PILOT_LEG1_BOOKMAKER)
        self.assertIs(adapt_kwarg_adapter(req_adapter, bookmaker=PILOT_LEG1_BOOKMAKER), req_adapter)

        # Huge-exponent Decimal DoS guard (zero 50k-char expansion!)
        huge = Decimal("1e50000")
        self.assertEqual(safe_decimal_str(huge), "?")
        self.assertIsNone(_parse_balance_to_cents(huge))
        self.assertIsNone(_parse_balance_to_cents("1e50000"))
        self.assertIsNone(_parse_balance_to_cents("-5.00"))
        clean_p = sanitize_pilot_payload({"x": huge, "chat_id": "999888", "rfbauth": "/tmp/pw"})
        self.assertEqual(clean_p["x"], "?")
        self.assertEqual(clean_p["chat_id"], "<REDACTED>")
        self.assertEqual(clean_p["rfbauth"], "<REDACTED>")

        # URL query stripping on frame_url
        self.assertEqual(
            strip_url_query("https://user:pw@ifortuna.sk/betslip?sid=secret&a=1#frag"),
            "https://ifortuna.sk/betslip",
        )

        # KwargPilotAdapterWrapper fail-closed when profile_exists=False or perms_ok=False
        class _BadProfileAdapter:
            adapter_name = "bad_prof"
            is_offline_mock = True

            def __init__(self, resp: dict[str, Any]) -> None:
                self._resp = resp

            def check_session_health(self) -> dict[str, Any]:
                return self._resp

        w1 = adapt_kwarg_adapter(
            _BadProfileAdapter({"logged_in": True, "status": "logged_in", "profile_exists": False, "balance_cents": 5000}),
            bookmaker=PILOT_LEG1_BOOKMAKER,
            clock=lambda: T0,
        )
        h1 = w1.check_session_health()
        self.assertFalse(h1.logged_in)
        self.assertEqual(h1.status, PilotSessionStatus.LOGGED_OUT)
        self.assertIsNone(h1.balance_minor)

        w2 = adapt_kwarg_adapter(
            _BadProfileAdapter({"logged_in": True, "status": "logged_in", "perms_ok": False, "balance_cents": 5000}),
            bookmaker=PILOT_LEG1_BOOKMAKER,
            clock=lambda: T0,
        )
        h2 = w2.check_session_health()
        self.assertFalse(h2.logged_in)
        self.assertEqual(h2.status, PilotSessionStatus.NEEDS_ATTENTION)
        self.assertIsNone(h2.balance_minor)

    def test_verifier_p1_1_p1_2_and_cross_branch_enum_first_attr_storno_guard_and_dom_audit(self) -> None:
        from enum import Enum
        from surebet.execution.adapter import CancelTicketRequest, DualProofCancellationEvidence, TicketStatus, TicketStatusRequest
        from surebet.execution.state_machine import CancellationProof, LedgerRefundConfirmation

        # Our own (str, Enum) classes stringify cleanly to .value on Python 3.11+/3.15
        self.assertEqual(str(PilotMode.LIVE), "live")
        self.assertEqual(str(PilotSessionStatus.LOGGED_IN), "logged_in")
        self.assertEqual(str(PilotSubmitStatus.ACCEPTED), "ACCEPTED")

        class _AgHealth(str, Enum):
            HEALTHY = "HEALTHY"
            CHALLENGE_2FA = "CHALLENGE_2FA"

        class _AgPrep(str, Enum):
            READY = "READY"

        class _AgSubmit(str, Enum):
            DRY_RUN_HALT = "DRY_RUN_HALT"
            ACCEPTED = "ACCEPTED"

        class _AgStorno(str, Enum):
            STORNO_CONFIRMED = "STORNO_CONFIRMED"

        class _AgTicket(str, Enum):
            CANCELLED = "CANCELLED"

        @dataclass
        class _ShadowSubmitResp:
            status: Any
            accepted_cents: int | None = None
            accepted_stake_cents: int | None = 700
            accepted_odds: Decimal | None = Decimal("2.15")
            observed_at: Any = None
            accepted_at: Any = None
            ticket_id: str | None = "FT-STR-1"

        @dataclass
        class _CoreStornoWrap:
            status: Any
            evidence: DualProofCancellationEvidence

        @dataclass
        class _PlainCp:
            ticket_id: str
            bookmaker: str
            cancellation_ref: str
            cancelled_at: float
            evidence_type: str = "provider_storno_receipt"

        @dataclass
        class _PlainLr:
            ticket_id: str
            bookmaker: str
            ledger_entry_id: str
            refunded_cents: int
            confirmed_at: float
            currency: str = "EUR"
            source: str = "ledger_refund"

        @dataclass
        class _AgStornoResp:
            status: Any
            verified: bool = True
            observed_at: Any = "2026-12-16T11:00:05Z"
            ticket_id_cancelled_proof: Any = None
            ledger_credit_proof: Any = None
            _core: Any = None

            def to_core_result(self) -> Any:
                return self._core

        guard_tokens: list[str] = []
        cancel_seen: dict[str, Any] = {}
        query_seen: dict[str, Any] = {}

        class _AgFullAdapter:
            bookmaker = PILOT_LEG1_BOOKMAKER
            adapter_name = "ag_full_mock"
            is_offline_mock = True

            def __init__(self) -> None:
                self.use_core = True

            def check_session_health(self, *, timeout_sec: float = 15.0, audit: Any = None, leg: Any = None) -> dict[str, Any]:
                return {
                    "healthy": True,
                    "logged_in": True,
                    "status": _AgHealth.HEALTHY,
                    "balance_minor": None,
                    "balance_cents": 9250,
                    "checked_at": "2026-12-16T11:00:00Z",
                }

            def prepare_leg(self, match_url: Any, market: str, selection: str, stake_eur: int, min_acceptable_odds: Decimal, *, audit: Any = None, leg: Any = None) -> dict[str, Any]:
                return {
                    "ready": True,
                    "selection_open": True,
                    "status": _AgPrep.READY,
                    "live_odds": None,
                    "observed_odds": Decimal("2.15"),
                    "observed_at": "2026-12-16T11:00:01Z",
                }

            def submit_leg(self, prepared_leg: Any, *, dry_run: bool = True, pilot_guard: Any = None, audit: Any = None, leg: Any = None) -> Any:
                if dry_run:
                    return _ShadowSubmitResp(status=_AgSubmit.DRY_RUN_HALT, ticket_id=None, accepted_stake_cents=None)
                assert pilot_guard is not None and pilot_guard["armed"]
                return _ShadowSubmitResp(status=_AgSubmit.ACCEPTED)

            def cancel_leg_online(
                self,
                ticket_id_or_request: Any,
                *,
                expected_refund_cents: int | None = None,
                expected_stake_cents: int | None = None,
                accepted_at: float | None = None,
                event_start_at: float | None = None,
                dry_run: bool = True,
                pilot_guard: Any = None,
                audit: Any = None,
                leg: Any = None,
            ) -> Any:
                cancel_seen.update(
                    {
                        "ticket_id": ticket_id_or_request,
                        "expected_refund_cents": expected_refund_cents,
                        "expected_stake_cents": expected_stake_cents,
                        "pilot_guard": pilot_guard,
                        "leg": leg,
                    }
                )
                cp = CancellationProof(
                    ticket_id=str(ticket_id_or_request),
                    bookmaker=PILOT_LEG1_BOOKMAKER,
                    cancellation_ref="CREF-CORE-1",
                    cancelled_at=T0 + 5,
                    evidence_type="provider_storno_receipt",
                )
                lr = LedgerRefundConfirmation(
                    ticket_id=str(ticket_id_or_request),
                    bookmaker=PILOT_LEG1_BOOKMAKER,
                    ledger_entry_id="LREF-CORE-1",
                    refunded_cents=int(expected_refund_cents or 0),
                    confirmed_at=T0 + 5,
                    currency="EUR",
                    source="ledger_refund",
                )
                if self.use_core:
                    return _AgStornoResp(
                        status=_AgStorno.STORNO_CONFIRMED,
                        _core=_CoreStornoWrap(
                            status=_AgStorno.STORNO_CONFIRMED,
                            evidence=DualProofCancellationEvidence(cancellation_proof=cp, ledger_refund=lr),
                        ),
                    )
                return _AgStornoResp(
                    status=_AgStorno.STORNO_CONFIRMED,
                    ticket_id_cancelled_proof=_PlainCp(str(ticket_id_or_request), PILOT_LEG1_BOOKMAKER, "CREF-PLAIN-1", T0 + 5),
                    ledger_credit_proof=_PlainLr(str(ticket_id_or_request), PILOT_LEG1_BOOKMAKER, "LREF-PLAIN-1", int(expected_refund_cents or 0), T0 + 5),
                )

            def query_ticket_status(
                self,
                ticket_id_or_request: Any,
                *,
                expected_stake_cents: int | None = None,
                expected_refund_cents: int | None = None,
                for_cancellation: bool = False,
                audit: Any = None,
                leg: Any = None,
            ) -> dict[str, Any]:
                query_seen.update(
                    {
                        "arg": ticket_id_or_request,
                        "expected_stake_cents": expected_stake_cents,
                        "expected_refund_cents": expected_refund_cents,
                        "for_cancellation": for_cancellation,
                    }
                )
                return {
                    "status": _AgTicket.CANCELLED,
                    "ticket_id": str(ticket_id_or_request),
                    "observed_at": "2026-12-16T11:00:08Z",
                    "ledger_credit_proof": _PlainLr(str(ticket_id_or_request), PILOT_LEG1_BOOKMAKER, "LREF-Q-1", 700, T0 + 8),
                }

        ag = _AgFullAdapter()

        def guard_factory(tok: str) -> dict[str, Any]:
            guard_tokens.append(tok)
            return {"armed": True, "token": tok}

        with _tmp_root() as tmp:
            store = PilotStore(Path(tmp) / "s.sqlite3", env={PHASE_B_LIVE_EXECUTION_ENV: "1"}, clock=lambda: T0)
            journal = ExecutionJournal(Path(tmp) / "j.sqlite3")
            audit_store = PilotAuditStore(Path(tmp) / "audit", max_attempts=1)
            try:
                # Verify PilotEngine forwards pilot_guard_factory AND wraps kwarg-style adapter even though it defines bookmaker & query_ticket_status!
                na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER, submit_status=PilotSubmitStatus.REJECTED)
                eng = PilotEngine(
                    store,
                    journal,
                    audit_store,
                    fortuna_adapter=ag,
                    nike_adapter=na,
                    pilot_guard_factory=guard_factory,
                    env={PHASE_B_LIVE_EXECUTION_ENV: "1"},
                    clock=lambda: T0,
                )
                # ISO-8601 + StrEnum session update on PilotStore works cleanly
                s_iso, _ = store.update_session_state(
                    PILOT_LEG1_BOOKMAKER,
                    {"status": PilotSessionStatus.LOGGED_IN, "logged_in": True, "last_checked_at": "2026-12-16T11:00:00Z", "balance_minor": 9250},
                    now_ts=T0,
                )
                self.assertTrue(s_iso.logged_in)
                store.update_session_state(
                    PILOT_LEG2_BOOKMAKER,
                    SessionHealthResult(bookmaker=PILOT_LEG2_BOOKMAKER, status=PilotSessionStatus.LOGGED_IN, logged_in=True, checked_at=T0, balance_minor=20000),
                    now_ts=T0,
                )
                eng.update_config({"mode": "live"}, now_ts=T0)
                res = eng.execute_opportunity(_make_opp(), now_ts=T0)
                self.assertEqual(res.status, PilotAttemptStatus.STORNO_CONFIRMED)
                self.assertTrue(res.storno_confirmed)
                self.assertGreaterEqual(len(guard_tokens), 2)  # Leg 1 submit + storno guard
                self.assertEqual(cancel_seen["expected_refund_cents"], res.leg1_accepted_cents)
                self.assertEqual(cancel_seen["expected_stake_cents"], res.leg1_accepted_cents)
                self.assertEqual(cancel_seen["leg"], "LEG1")
                self.assertIsNotNone(cancel_seen["pilot_guard"])

                # Also verify plain-dataclass proof extraction & query_ticket_status StrEnum coercion directly
                ag.use_core = False
                wrapped = eng.adapters[PILOT_LEG1_BOOKMAKER]
                cres_plain = wrapped.cancel_leg_online(
                    CancelTicketRequest(
                        execution_id="e-p", intent_id="e-p:ST", command_id="c-p",
                        bookmaker=PILOT_LEG1_BOOKMAKER, ticket_id="FT-PLAIN",
                        expected_refund_cents=700, accepted_at=T0, requested_at=T0 + 5,
                    ),
                    dry_run=False,
                )
                self.assertEqual(cres_plain.status, PilotCancelStatus.CANCELLED)
                self.assertTrue(cres_plain.evidence.has_cancellation_proof)
                self.assertTrue(cres_plain.evidence.has_ledger_refund)

                qres = wrapped.query_ticket_status(
                    TicketStatusRequest(
                        execution_id="e-p", intent_id="e-p:ST", bookmaker=PILOT_LEG1_BOOKMAKER,
                        queried_at=T0 + 8, ticket_id="FT-PLAIN", expected_stake_cents=700, for_cancellation=True,
                    )
                )
                self.assertEqual(qres.status, TicketStatus.CANCELLED)
                self.assertTrue(qres.dual_proof is not None and qres.dual_proof.has_ledger_refund)
                self.assertEqual(query_seen["expected_refund_cents"], 700)

                # Verify guest_detected / active_browser_lock fail closed on KwargPilotAdapterWrapper
                class _FlagAdapter:
                    def __init__(self, payload: dict[str, Any]) -> None:
                        self._p = payload
                    def check_session_health(self) -> dict[str, Any]:
                        return self._p

                h_guest = adapt_kwarg_adapter(_FlagAdapter({"logged_in": True, "status": "HEALTHY", "guest_detected": True}), bookmaker=PILOT_LEG1_BOOKMAKER, clock=lambda: T0).check_session_health()
                self.assertFalse(h_guest.logged_in)
                self.assertEqual(h_guest.status, PilotSessionStatus.LOGGED_OUT)

                h_lock = adapt_kwarg_adapter(_FlagAdapter({"logged_in": True, "status": "HEALTHY", "active_browser_lock": True, "vnc_login_active": False}), bookmaker=PILOT_LEG1_BOOKMAKER, clock=lambda: T0).check_session_health()
                self.assertFalse(h_lock.logged_in)
                self.assertEqual(h_lock.status, PilotSessionStatus.NEEDS_ATTENTION)
                self.assertEqual(h_lock.attention_reason, "active_browser_lock")

                # Verify AuditAttemptSession preserves before_png bytes + redacted dom_html + respects .active.lock / .audit.lock + parses ISO timestamps!
                s_a = audit_store.start_attempt(attempt_id="20261216-100000_locked01", started_at=T0 - 60)
                (s_a.attempt_dir / ".active.lock").write_text("1", encoding="utf-8")
                step = s_a.record_step(
                    bookmaker=PILOT_LEG1_BOOKMAKER,
                    state="PLANNED",
                    action="check_dom",
                    outcome="ok",
                    before_png=TINY_VALID_PNG,
                    dom_html="<html>Authorization: Basic dXNlcjpzZWNyZXQ==</html>",
                    ts="2026-12-16T11:00:00Z",
                )
                self.assertIsNotNone(step["before_screenshot"])
                self.assertIsNotNone(step["dom_snapshot"])
                dom_text = (s_a.attempt_dir / str(step["dom_snapshot"])).read_text(encoding="utf-8")
                self.assertNotIn("dXNlcjpzZWNyZXQ", dom_text)
                s_a.write_summary({"mode": "DRY_RUN", "status": "DRY_RUN_COMPLETE", "started_at": "2026-12-16T11:00:00Z", "finished_at": "2026-12-16T11:00:02Z"})
                det = audit_store.read_attempt("20261216-100000_locked01")
                self.assertIsInstance(det["summary"]["started_at"], float)

                s_b = audit_store.start_attempt(attempt_id="20261216-100001_locked02", started_at=T0 - 50)
                (s_b.attempt_dir / ".audit.lock").write_text("1", encoding="utf-8")
                s_b.write_summary({"mode": "DRY_RUN", "status": "DRY_RUN_COMPLETE", "started_at": T0 - 50})
                evicted = audit_store.enforce_retention()
                self.assertNotIn("20261216-100000_locked01", evicted)
                self.assertNotIn("20261216-100001_locked02", evicted)
            finally:
                store.close()
                journal.close()

    def test_verifier_p1_3_pre_submit_emergency_stop_and_kill_switch_abort_zero_submits(self) -> None:
        # 1) Calling emergency_stop() DURING fortuna.prepare_leg() MUST abort BEFORE begin_leg1_submit with 0 submit clicks!
        with _tmp_root() as tmp:
            engine_holder: list[PilotEngine] = []

            class _StopDuringPrepAdapter(MockPilotAdapter):
                def prepare_leg(self, request: Any, *, audit: Any = None) -> Any:
                    res = super().prepare_leg(request, audit=audit)
                    engine_holder[0].emergency_stop("operator_mid_prepare_stop", now_ts=T0 + 0.2)
                    return res

            fa = _StopDuringPrepAdapter(PILOT_LEG1_BOOKMAKER)
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
            engine, store, journal, _, _, bt_ledger = _setup_live_engine(
                tmp, fortuna=fa, nike=na, with_real_ledger_and_telegram=True
            )
            engine_holder.append(engine)
            try:
                res = engine.execute_opportunity(_make_opp(), now_ts=T0)
                self.assertEqual(res.status, PilotAttemptStatus.ABORTED)
                self.assertEqual(len(fa.submit_calls), 0)
                self.assertEqual(len(na.submit_calls), 0)
                self.assertEqual(store.get_today_live_count(now_ts=T0), 0)
            finally:
                store.close()
                journal.close()
                if bt_ledger is not None:
                    bt_ledger.close()

        # 2) Tripping KillSwitch sentinel DURING fortuna.prepare_leg() MUST abort BEFORE submit with 0 submit clicks!
        with _tmp_root() as tmp:
            ks_file = Path(tmp) / "kill.sentinel"
            ks = KillSwitch(sentinel_file=ks_file)

            class _KsDuringPrepAdapter(MockPilotAdapter):
                def prepare_leg(self, request: Any, *, audit: Any = None) -> Any:
                    res = super().prepare_leg(request, audit=audit)
                    ks_file.write_text("STOP", encoding="utf-8")
                    return res

            fa = _KsDuringPrepAdapter(PILOT_LEG1_BOOKMAKER)
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
            store = PilotStore(Path(tmp) / "s.sqlite3", env={PHASE_B_LIVE_EXECUTION_ENV: "1"}, clock=lambda: T0)
            journal = ExecutionJournal(Path(tmp) / "j.sqlite3")
            audit_store = PilotAuditStore(Path(tmp) / "audit")
            try:
                for bm in (PILOT_LEG1_BOOKMAKER, PILOT_LEG2_BOOKMAKER):
                    store.update_session_state(
                        bm,
                        SessionHealthResult(bookmaker=bm, status=PilotSessionStatus.LOGGED_IN, logged_in=True, checked_at=T0, balance_minor=20000),
                        now_ts=T0,
                    )
                eng = PilotEngine(
                    store, journal, audit_store,
                    fortuna_adapter=fa, nike_adapter=na, kill_switch=ks,
                    env={PHASE_B_LIVE_EXECUTION_ENV: "1"}, clock=lambda: T0,
                )
                eng.update_config({"mode": "live"}, now_ts=T0)
                res = eng.execute_opportunity(_make_opp(), now_ts=T0)
                self.assertEqual(res.status, PilotAttemptStatus.ABORTED)
                self.assertEqual(len(fa.submit_calls), 0)
                self.assertEqual(len(na.submit_calls), 0)
            finally:
                store.close()
                journal.close()

    def test_verifier_p1_4_missing_confirmed_at_blocked_not_fabricated(self) -> None:
        base = _make_opp()
        l1 = PilotLegInput(
            bookmaker=PILOT_LEG1_BOOKMAKER, price="2.15", outcome="home",
            fixture="f1", market_id="m1", selection_id="s1",
            confirmed_at=None, event_start_at=T0 + 3600, home="Slovan Bratislava", away="Spartak Trnava",
        )
        l2 = PilotLegInput(
            bookmaker=PILOT_LEG2_BOOKMAKER, price="2.10", outcome="away",
            fixture="f2", market_id="m2", selection_id="s2",
            confirmed_at=None, event_start_at=T0 + 3600, home="Slovan Bratislava", away="Spartak Trnava",
        )
        opp_missing_conf = PilotOpportunity(
            opportunity_id="opp-no-conf", sport="soccer", market="h2h", legs=(l1, l2),
            home="Slovan Bratislava", away="Spartak Trnava", event_start_at=T0 + 3600,
            settlement="verified", settlement_completed="verified", settlement_status="compatible",
            identity_verified=True, identity_status="verified",
        )
        dec = PilotGate.evaluate(opp_missing_conf, allow_unverified_pilot=True, max_stake_eur=15, now_ts=T0)
        self.assertFalse(dec.allowed)
        self.assertIn("leg1_missing_confirmed_at", dec.blocks)
        self.assertIn("leg2_missing_confirmed_at", dec.blocks)

    def test_verifier_p1_5_capped_eq_planned_clock_skew_and_leg1_rejected_critical_anomaly(self) -> None:
        from surebet.execution.pilot_contracts import PilotSubmitResult

        # 1) CAPPED status with accepted_cents == planned_s1 + clock skew (accepted_at < submitted_at) MUST succeed cleanly!
        with _tmp_root() as tmp:
            class _SkewCappedEqAdapter(MockPilotAdapter):
                def submit_leg(self, request: Any, *, dry_run: bool = True, audit: Any = None) -> Any:
                    self.submit_calls.append((request, dry_run))
                    return PilotSubmitResult(
                        status=PilotSubmitStatus.CAPPED,
                        bookmaker=self._bookmaker,
                        observed_at=request.submitted_at + 0.1,
                        ticket_id=f"{'FT' if self._bookmaker == PILOT_LEG1_BOOKMAKER else 'NK'}-SKEW-1",
                        accepted_cents=request.stake_cents,  # == planned!
                        accepted_odds=request.expected_odds,
                        accepted_at=request.submitted_at - 2.5,  # Bookmaker clock 2.5s behind!
                        storno_activated=True,
                        reason="capped_at_requested",
                    )

            fa = _SkewCappedEqAdapter(PILOT_LEG1_BOOKMAKER)
            na = _SkewCappedEqAdapter(PILOT_LEG2_BOOKMAKER)
            engine, store, journal, _, _, bt_ledger = _setup_live_engine(
                tmp, fortuna=fa, nike=na, with_real_ledger_and_telegram=True
            )
            try:
                res = engine.execute_opportunity(_make_opp(), now_ts=T0)
                self.assertEqual(res.status, PilotAttemptStatus.HEDGED)
                self.assertFalse(res.halt_triggered)
                assert bt_ledger is not None
                with bt_ledger.locked() as db:
                    bt_journal.verify(db)
                ops = bt_ledger.read("operations", {})["items"]
                self.assertEqual(len(ops), 2)
                self.assertTrue(all(op["state"] == "all_accepted" for op in ops))
            finally:
                store.close()
                journal.close()
                if bt_ledger is not None:
                    bt_ledger.close()

        # 2) Leg 1 REJECTED with critical anomaly_code (LOGGED_OUT) MUST latch HALT + fire Telegram STOP alert!
        with _tmp_root() as tmp:
            class _RejLogoutAdapter(MockPilotAdapter):
                def submit_leg(self, request: Any, *, dry_run: bool = True, audit: Any = None) -> Any:
                    self.submit_calls.append((request, dry_run))
                    return PilotSubmitResult(
                        status=PilotSubmitStatus.REJECTED,
                        bookmaker=self._bookmaker,
                        observed_at=request.submitted_at + 0.1,
                        anomaly_code=PilotAnomalyCode.LOGGED_OUT,
                        reason="session_expired_on_submit",
                    )

            fa = _RejLogoutAdapter(PILOT_LEG1_BOOKMAKER)
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
            engine, store, journal, _, msgs, bt_ledger = _setup_live_engine(
                tmp, fortuna=fa, nike=na, with_real_ledger_and_telegram=True
            )
            try:
                res = engine.execute_opportunity(_make_opp(), now_ts=T0)
                self.assertEqual(res.status, PilotAttemptStatus.FAILED)
                self.assertTrue(res.halt_triggered)
                self.assertEqual(res.anomaly_code, PilotAnomalyCode.LOGGED_OUT)
                self.assertEqual(engine.get_status(now_ts=T0)["mode"], "halted")
                self.assertEqual(len(msgs), 1)
            finally:
                store.close()
                journal.close()
                if bt_ledger is not None:
                    bt_ledger.close()

    def test_verifier_p1_6_leg2_unhedged_records_real_nikesk_spend_in_bettracker(self) -> None:
        with _tmp_root() as tmp:
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER)
            # NikeSK accepts only 100 cents (1 EUR) instead of full hedge stake -> negative worst net -> MANUAL!
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER, submit_status=PilotSubmitStatus.CAPPED, submit_accepted_cents=100)
            engine, store, journal, _, msgs, bt_ledger = _setup_live_engine(
                tmp, fortuna=fa, nike=na, with_real_ledger_and_telegram=True
            )
            try:
                res = engine.execute_opportunity(_make_opp(), now_ts=T0)
                self.assertEqual(res.status, PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED)
                self.assertTrue(res.halt_triggered)
                self.assertEqual(res.anomaly_code, PilotAnomalyCode.LEG2_UNHEDGED_PARTIAL)
                self.assertIsNotNone(res.leg1_ticket_id)
                self.assertIsNotNone(res.leg2_ticket_id)
                assert bt_ledger is not None
                with bt_ledger.locked() as db:
                    bt_journal.verify(db)
                ops = bt_ledger.read("operations", {})["items"]
                # BOTH FortunaSK Leg 1 AND NikeSK unhedged Leg 2 real spend MUST be recorded in BetTracker v2!
                self.assertEqual(len(ops), 2)
                self.assertTrue(all(op["state"] == "recovery_required" for op in ops))
                self.assertEqual(engine.get_status(now_ts=T0)["mode"], "halted")
                self.assertGreaterEqual(len(msgs), 2)
            finally:
                store.close()
                journal.close()
                if bt_ledger is not None:
                    bt_ledger.close()

    def test_verifier_p2_1_p2_2_p2_3_enospc_audit_floor_us_and_conflicting_settlement_tiers(self) -> None:
        import errno
        from surebet.execution.pilot_engine import _sec_to_us

        # P2-2: _sec_to_us uses floor (NEVER rounds 1us ahead of Ledger.now())
        self.assertEqual(_sec_to_us(1000.0000009), 1000000000)

        # P2-3: Conflicting settlement_tiers["completed"] == "unverified" fails closed when allow_unverified_pilot=False
        opp_conflict_tier = _make_opp(
            settlement="verified",
            settlement_completed="verified",
            settlement_tiers={"completed": "unverified", "postponement": "verified"},
        )
        dec = PilotGate.evaluate(opp_conflict_tier, allow_unverified_pilot=False, max_stake_eur=15, now_ts=T0)
        self.assertFalse(dec.allowed)
        self.assertIn("settlement_unverified", dec.blocks)

        # P2-1: ENOSPC inside audit.record_step / write_summary MUST NOT prevent HALT latch or active_attempt_id release!
        with _tmp_root() as tmp:
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER, submit_exception=RuntimeError("boom"))
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
            engine, store, journal, audit_store, msgs, bt_ledger = _setup_live_engine(
                tmp, fortuna=fa, nike=na, with_real_ledger_and_telegram=True
            )
            orig_start = audit_store.start_attempt

            def _enospc_start(*args: Any, **kwargs: Any) -> Any:
                sess = orig_start(*args, **kwargs)
                orig_rec = sess.record_step

                def _bad_rec(*r_args: Any, **r_kwargs: Any) -> Any:
                    if r_kwargs.get("action") == "unhandled_exception":
                        raise OSError(errno.ENOSPC, "No space left on device")
                    return orig_rec(*r_args, **r_kwargs)

                def _bad_sum(*s_args: Any, **s_kwargs: Any) -> Any:
                    raise OSError(errno.ENOSPC, "No space left on device")

                sess.record_step = _bad_rec  # type: ignore[method-assign]
                sess.write_summary = _bad_sum  # type: ignore[method-assign]
                return sess

            audit_store.start_attempt = _enospc_start  # type: ignore[method-assign]
            try:
                res = engine.execute_opportunity(_make_opp(), now_ts=T0)
                self.assertTrue(res.halt_triggered)
                st = engine.get_status(now_ts=T0)
                self.assertEqual(st["mode"], "halted")
                self.assertFalse(st["live_enabled"])
                self.assertIsNone(st["active_attempt_id"])
                self.assertGreaterEqual(len(msgs), 1)
            finally:
                store.close()
                journal.close()
                if bt_ledger is not None:
                    bt_ledger.close()


if __name__ == "__main__":
    unittest.main()
