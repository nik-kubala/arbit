"""Comprehensive 100% offline unit, integration, and adversarial tests for the R21 micro-pilot engine.

Zero network calls, zero live bookmaker or Telegram HTTP requests, zero production path touches.
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import ExitStack
from dataclasses import dataclass, replace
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
    PILOT_BOOKMAKERS,
    PILOT_HARD_DAILY_LIMIT,
    PILOT_HARD_MAX_STAKE_EUR,
    PILOT_LEG1_BOOKMAKER,
    PILOT_LEG2_BOOKMAKER,
    SESSION_BOOKMAKERS,
    SESSION_BOOKMAKERS_SET,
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
    PilotPrepareRequest,
    PilotPrepareResult,
    PilotSessionStatus,
    PilotSubmitResult,
    PilotSubmitStatus,
    PilotValidationError,
    SessionHealthResult,
    TINY_VALID_PNG,
    _parse_eur_to_cents,
    _parse_minor_cents,
    adapt_kwarg_adapter,
    compute_desired_warm,
    format_eur_exact,
    is_pilot_env_live_allowed,
    safe_decimal_str,
    sanitize_pilot_payload,
    sanitize_pilot_text,
    strip_url_query,
    validate_pilot_bookmaker,
    validate_session_bookmaker,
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
from .tests_live_settlement import SimulatedEngine, lab_opp, lab_rules


def _tmp_root() -> tempfile.TemporaryDirectory[str]:
    base = "/private/tmp" if Path("/private/tmp").is_dir() else None
    return tempfile.TemporaryDirectory(prefix="pilot_engine_test_", dir=base)


def _ts_sk(year: int, month: int, day: int, hour: int, minute: int = 0, second: int = 0, fold: int = 0) -> float:
    return datetime(year, month, day, hour, minute, second, tzinfo=BRATISLAVA_TZ, fold=fold).timestamp()


T0 = _ts_sk(2026, 12, 16, 12, 0, 0)


def _make_opp(
    *,
    opp_id: str = "opp-1",
    fixture_suffix: str = "",
    book1: str = PILOT_LEG1_BOOKMAKER,
    book2: str = PILOT_LEG2_BOOKMAKER,
    price1: str | Decimal = "2.15",
    price2: str | Decimal = "2.10",
    sport: str = "soccer",
    market: str = "totals_2.5",
    leg1_outcome: str = "over",
    leg2_outcome: str = "under",
    home: str = "Slovan Bratislava",
    away: str = "Spartak Trnava",
    leg1_home: str = "Slovan Bratislava",
    leg1_away: str = "Spartak Trnava",
    leg2_home: str = "Slovan Bratislava",
    leg2_away: str = "Spartak Trnava",
    leg1_event_name: str = "",
    leg2_event_name: str = "",
    leg1_sport: str = "",
    leg2_sport: str = "",
    leg1_league: str = "",
    leg2_league: str = "",
    leg1_start: float | None = None,
    leg2_start: float | None = None,
    leg1_confirmed_at: float | None = None,
    leg2_confirmed_at: float | None = None,
    detected_at: float | None = None,
    leg1_semantics: dict[str, Any] | None = None,
    leg2_semantics: dict[str, Any] | None = None,
    leg1_type_id: str = "",
    leg2_type_id: str = "",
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
    extra: dict[str, Any] | None = None,
) -> PilotOpportunity:
    ev_start = now_ts + 7200.0
    l1 = PilotLegInput(
        bookmaker=book1,
        price=price1,
        outcome=leg1_outcome,
        fixture="fx-f-101" + fixture_suffix,
        market_id="mkt-f-1",
        selection_id="sel-f-1",
        confirmed_at=(now_ts - 1.0) if leg1_confirmed_at is None else leg1_confirmed_at,
        event_start_at=ev_start if leg1_start is None else leg1_start,
        home=leg1_home,
        away=leg1_away,
        event_name=leg1_event_name,
        sport=leg1_sport,
        league=leg1_league,
        semantics=leg1_semantics,
        type_id=leg1_type_id,
        match_url="https://www.ifortuna.sk/stavkovanie/futbal/slovan-spartak",
        selection_name=leg1_outcome,
    )
    l2 = PilotLegInput(
        bookmaker=book2,
        price=price2,
        outcome=leg2_outcome,
        fixture="fx-n-202" + fixture_suffix,
        market_id="mkt-n-1",
        selection_id="sel-n-2",
        confirmed_at=(now_ts - 1.0) if leg2_confirmed_at is None else leg2_confirmed_at,
        event_start_at=ev_start if leg2_start is None else leg2_start,
        home=leg2_home,
        away=leg2_away,
        event_name=leg2_event_name,
        sport=leg2_sport,
        league=leg2_league,
        semantics=leg2_semantics,
        type_id=leg2_type_id,
        match_url="https://www.nike.sk/tipovanie/futbal/slovan-spartak",
        selection_name=leg2_outcome,
    )
    legs = (l1, l2, extra_leg) if extra_leg is not None else (l1, l2)
    return lab_opp(PilotOpportunity(
        opportunity_id=opp_id,
        sport=sport,
        market=market,
        legs=legs,
        home=home,
        away=away,
        match_name=f"{home} - {away}",
        event_start_at=ev_start,
        detected_at=detected_at,
        is_live=is_live,
        settlement=settlement,
        settlement_status=settlement_status,
        settlement_completed=settlement_completed,
        settlement_tiers=settlement_tiers,
        identity_verified=identity_verified,
        identity_status=identity_status,
        identity_conflict=identity_conflict,
        identity_valid_until=identity_valid_until,
        extra=dict(extra) if extra else {},
    ))


def _test_ledger(tmp, clock):
    path = Path(tmp).resolve() / "bettracker.sqlite3"
    new = not path.exists()
    os.chmod(tmp, 0o700)
    now = lambda: int(clock() * 1_000_000)
    if new:
        bt_migrate(None, path, now=now())
    ledger = Ledger(path, now=now)
    if new:
        # A frozen test clock can place the first debit at now(). The opening
        # statement covers an inclusive interval ending just before that debit.
        opening_us = now() - 1
        for book in ("fortuna", "nike"):
            bt_configure(ledger, book, opening_us)
    return ledger, PilotLedgerBridge(ledger, now_us=now)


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

    if (now_ref is not None and type(fa) is MockPilotAdapter
            and not {"cancel_leg_online", "query_ticket_status"}.intersection(vars(fa))):
        # A simulated round trip consumes time even if a scripted preparation
        # advances its observation by 100 ms. Never derive receipt time from
        # the returned proofs. Custom transports control their own clocks.
        cancel = fa.cancel_leg_online

        def simulated_cancel(request, *, dry_run=True, audit=None):
            clock_box[0] += 0.25
            return cancel(request, dry_run=dry_run, audit=audit)

        fa.cancel_leg_online = simulated_cancel

    sent_msgs: list[str] = []
    bt_ledger: Ledger | None = None
    ledger_bridge: Any = None
    telegram_notifier: Any = None

    if arm_live or with_real_ledger_and_telegram:
        bt_ledger, ledger_bridge = _test_ledger(tmp, clock)
    if with_real_ledger_and_telegram:
        telegram_notifier = PilotTelegramNotifier(transport=lambda text: (sent_msgs.append(text) or ("successes", True)), clock=clock)

    engine = SimulatedEngine(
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
        if allow_unverified:
            try:
                engine.update_config(patch, now_ts=clock())
            except PilotPreconditionError as exc:
                assert 'unverified_override_live_forbidden' in exc.reasons
            else:
                raise AssertionError('unsafe LIVE override')
            patch['allow_unverified_pilot'] = False
        engine.update_config(patch, now_ts=clock())

    # Standalone simulations have a fixed snapshot unless a test supplies a moving one.
    from functools import partial
    engine.execute_opportunity = partial(engine.execute_opportunity, dispatch_claim=lambda at: True)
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
        with lab_rules(sides=("under", "over")):
            dec = PilotGate.evaluate(opp_rev, allow_unverified_pilot=False, max_stake_eur=15, now_ts=T0)
        self.assertTrue(dec.allowed)
        assert dec.leg1 is not None and dec.leg2 is not None
        self.assertEqual(dec.leg1.bookmaker, PILOT_LEG1_BOOKMAKER)
        self.assertEqual(dec.leg2.bookmaker, PILOT_LEG2_BOOKMAKER)

        # Reject any other bookmaker pair
        for bad_pair in (("Stake", "NikeSK"), ("FortunaSK", "FortunaSK")):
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
        # 1. Unverified settlement (with verified identity) blocked when allow_unverified_pilot=False
        opp_unver = _make_opp(
            settlement="unverified",
            settlement_status="unknown",
            settlement_completed="unverified",
            settlement_tiers={"completed": "unverified", "postponement": "different"},
            identity_verified=True,
            identity_status="verified",
        )
        d_strict = PilotGate.evaluate(opp_unver, allow_unverified_pilot=False, max_stake_eur=15, now_ts=T0)
        self.assertFalse(d_strict.allowed)
        self.assertIn("settlement_unverified", d_strict.blocks)

        # Permitted ONLY when allow_unverified_pilot=True, explicitly tagged unverified_pilot_override=True
        d_pilot = PilotGate.evaluate(opp_unver, allow_unverified_pilot=True, max_stake_eur=15, dry_run=True, now_ts=T0)
        self.assertTrue(d_pilot.allowed)
        self.assertTrue(d_pilot.unverified_pilot_override)
        self.assertEqual(set(d_pilot.unverified_override_reasons), {"settlement_unverified"})
        # Upstream opportunity classification is NEVER mutated
        self.assertEqual(opp_unver.settlement, "unverified")

        # R21.4: diagnostic/unverified identity is REJECTED when allow_unverified_pilot=False,
        # ACCEPTED when allow_unverified_pilot=True (with diagnostic_identity_override=True and
        # zero mutation of upstream identity_verified=False!).
        opp_unver_id = _make_opp(
            settlement="unverified",
            settlement_completed="unverified",
            identity_verified=False,
            identity_status="diagnostic",
        )
        d_unver_id_off = PilotGate.evaluate(opp_unver_id, allow_unverified_pilot=False, max_stake_eur=15, now_ts=T0)
        self.assertFalse(d_unver_id_off.allowed)
        self.assertIn("identity_unverified", d_unver_id_off.blocks)

        d_unver_id_on = PilotGate.evaluate(opp_unver_id, allow_unverified_pilot=True, max_stake_eur=15, dry_run=True, now_ts=T0)
        self.assertTrue(d_unver_id_on.allowed)
        self.assertTrue(d_unver_id_on.unverified_pilot_override)
        self.assertTrue(d_unver_id_on.diagnostic_identity_override)
        self.assertEqual(
            set(d_unver_id_on.unverified_override_reasons),
            {"diagnostic_identity", "settlement_unverified"},
        )
        self.assertFalse(opp_unver_id.identity_verified)
        self.assertEqual(opp_unver_id.identity_status, "diagnostic")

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

        # 3. STRICT HARD-BLOCK on identity conflict / mismatch / blocked / expiry / squad mismatch / sport / teams
        bad_id_cases = [
            ({"identity_conflict": True, "identity_verified": False}, "identity_conflict"),
            ({"identity_status": "mismatch", "identity_verified": False}, "identity_mismatch"),
            ({"identity_status": "conflict", "identity_verified": False}, "identity_mismatch"),
            ({"identity_status": "blocked", "identity_verified": False}, "identity_mismatch"),
            ({"identity_status": "rejected", "identity_verified": False}, "identity_mismatch"),
            ({"identity_status": "operator_blocked", "identity_verified": False}, "identity_mismatch"),
            ({"identity_status": "diagnostic", "identity_verified": False, "extra": {"operator_blocked": True}}, "identity_mismatch"),
            ({"identity_status": "diagnostic", "identity_verified": False, "extra": {"identity_blocked": True}}, "identity_mismatch"),
            ({"identity_status": "expired", "identity_verified": False}, "identity_expired"),
            ({"identity_valid_until": T0 - 1, "identity_verified": False}, "identity_expired"),
            ({"leg1_home": "Slovan Bratislava", "leg1_away": "Spartak Trnava", "leg2_home": "Real Madrid", "leg2_away": "Barcelona"}, "identity_team_mismatch"),
            ({"leg1_home": "Slavia Praha", "leg1_away": "Sparta Praha", "leg2_home": "Slavia Praha U21", "leg2_away": "Sparta Praha"}, "identity_squad_class_mismatch"),
            ({"leg1_home": "Arsenal", "leg1_away": "Chelsea", "leg2_home": "Arsenal Women", "leg2_away": "Chelsea Women"}, "identity_squad_class_mismatch"),
            ({"leg1_home": "Japan 1", "leg1_away": "Korea 1", "leg2_home": "Japan 3", "leg2_away": "Korea 1"}, "identity_team_suffix_mismatch"),
            ({"leg1_sport": "soccer", "leg2_sport": "basketball"}, "event_sport_mismatch"),
            ({"leg1_start": T0 + 3600, "leg2_start": T0 + 10800}, "event_start_mismatch"),
            ({"sport": "esports", "market": "h2h", "leg1_outcome": "home", "leg2_outcome": "away", "leg1_home": "Team Liquid", "leg1_away": "G2", "leg2_home": "Team Liquid", "leg2_away": "G2", "leg1_league": "ESL CS2", "leg2_league": "LEC LoL"}, "identity_esport_game_mismatch"),
        ]
        for kw, expected_code in bad_id_cases:
            d_bad = PilotGate.evaluate(_make_opp(**kw), allow_unverified_pilot=True, max_stake_eur=15, now_ts=T0)
            self.assertFalse(d_bad.allowed, f"Expected hard-block {expected_code} for {kw}")
            self.assertIn(expected_code, d_bad.blocks)

        # Swapped home/away orientation on side-free totals_2.5 IS allowed (with verified identity)!
        opp_swap_totals = _make_opp(
            market="totals_2.5",
            leg1_outcome="over",
            leg2_outcome="under",
            leg1_home="Slovan Bratislava",
            leg1_away="Spartak Trnava",
            leg2_home="Spartak Trnava",
            leg2_away="ŠK Slovan Bratislava",
            identity_verified=True,
            identity_status="verified",
        )
        with lab_rules():
            d_swap_totals = PilotGate.evaluate(opp_swap_totals, allow_unverified_pilot=True, max_stake_eur=15, now_ts=T0)
        self.assertTrue(d_swap_totals.allowed)

        # Swapped home/away orientation on side-oriented 2-way tennis h2h: home + home = opposite players (ALLOWED),
        # while home + away = SAME player (HARD-BLOCKED)!
        opp_swap_tennis_ok = _make_opp(
            sport="tennis",
            market="h2h",
            home="Carlos Alcaraz",
            away="Jannik Sinner",
            leg1_home="Carlos Alcaraz",
            leg1_away="Jannik Sinner",
            leg2_home="Jannik Sinner",
            leg2_away="Carlos Alcaraz",
            leg1_outcome="home",
            leg2_outcome="home",
            identity_verified=True,
            identity_status="verified",
        )
        self.assertTrue(PilotGate.evaluate(opp_swap_tennis_ok, dry_run=True, allow_unverified_pilot=False, max_stake_eur=15, now_ts=T0).allowed)
        self.assertEqual(PilotGate.evaluate(opp_swap_tennis_ok, allow_unverified_pilot=False, max_stake_eur=15, now_ts=T0).blocks,
                         ("settlement_proof_missing",))

        opp_swap_tennis_bad = _make_opp(
            sport="tennis",
            market="h2h",
            home="Carlos Alcaraz",
            away="Jannik Sinner",
            leg1_home="Carlos Alcaraz",
            leg1_away="Jannik Sinner",
            leg2_home="Jannik Sinner",
            leg2_away="Carlos Alcaraz",
            leg1_outcome="home",
            leg2_outcome="away",
            identity_verified=True,
            identity_status="verified",
        )
        d_swap_bad = PilotGate.evaluate(opp_swap_tennis_bad, allow_unverified_pilot=True, max_stake_eur=15, now_ts=T0)
        self.assertFalse(d_swap_bad.allowed)
        self.assertIn("same_outcome_not_hedge", d_swap_bad.blocks)


class TestSessionBookmakers(unittest.TestCase):
    """7 canonical session books; pair-only execution gates, VNC global, HALT semantics."""

    def test_ordered_tuple_set_and_validators(self) -> None:
        self.assertEqual(
            SESSION_BOOKMAKERS,
            ("FortunaSK", "NikeSK", "Tipos", "TipsportSK", "Synottip", "Stake", "MonacoBetSK"),
        )
        self.assertEqual(SESSION_BOOKMAKERS_SET, frozenset(SESSION_BOOKMAKERS))
        self.assertEqual(PILOT_BOOKMAKERS, ("FortunaSK", "NikeSK"))
        for bm in SESSION_BOOKMAKERS:
            self.assertEqual(validate_session_bookmaker(bm), bm)
        for bad in ("", "fortuna", "Fortuna", "Bet365", None, 42, True):
            with self.assertRaises(PilotValidationError):
                validate_session_bookmaker(bad)
        with self.assertRaises(PilotValidationError):
            validate_pilot_bookmaker('Stake')
        for bm in set(SESSION_BOOKMAKERS) - {'Stake'}:
            self.assertEqual(validate_pilot_bookmaker(bm), bm)
        # SessionHealthResult accepts extras, rejects unknown.
        ok = SessionHealthResult(bookmaker="Tipos", status=PilotSessionStatus.LOGGED_IN, logged_in=True, checked_at=T0)
        self.assertEqual(ok.bookmaker, "Tipos")
        with self.assertRaises(PilotValidationError):
            SessionHealthResult(bookmaker="Bet365", status=PilotSessionStatus.LOGGED_OUT, logged_in=False)
        # Prepare DTOs accept all 7 session books (dry-run); submit DTOs stay strictly pair-only.
        from surebet.execution.adapter import LegRole
        from surebet.execution.pilot_contracts import PilotSubmitRequest

        params = dict(
            attempt_id="a", execution_id="e", command_id="c",
            leg_role=LegRole.LEG1,
            stake_cents=200, expected_odds=Decimal("2.00"), requested_at=T0,
        )
        for bm in SESSION_BOOKMAKERS:
            self.assertEqual(PilotPrepareRequest(bookmaker=bm, **params).bookmaker, bm)
        with self.assertRaises(PilotValidationError) as ctx_unknown:
            PilotPrepareRequest(bookmaker="Bet365", **params)
        self.assertEqual(ctx_unknown.exception.code, "invalid_bookmaker")
        for extra in ("Stake",):
            with self.assertRaises(PilotValidationError) as ctx_sub:
                PilotSubmitRequest(
                    attempt_id="a", execution_id="e", intent_id="i", command_id="c",
                    leg_role=LegRole.LEG1, bookmaker=extra,
                    stake_cents=200, expected_odds=Decimal("2.00"), submitted_at=T0,
                )
            self.assertEqual(ctx_sub.exception.code, "invalid_bookmaker")
            self.assertEqual(ctx_sub.exception.http_status, 400)
            self.assertEqual(set(ctx_sub.exception.extra["allowed"]), set(SESSION_BOOKMAKERS) - {"Stake"})

    def test_status_and_get_all_sessions_expose_seven(self) -> None:
        with _tmp_root() as tmp:
            store = PilotStore(Path(tmp) / "s.sqlite3", env={}, clock=lambda: T0)
            try:
                all_sess = store.get_all_sessions()
                self.assertEqual(list(all_sess.keys()), list(SESSION_BOOKMAKERS))
                st = store.build_status(now_ts=T0)
                self.assertEqual(list(st["sessions"].keys()), list(SESSION_BOOKMAKERS))
                self.assertEqual(st["allowed_pair"], ["FortunaSK", "NikeSK"])
                self.assertEqual(st["leg_order"], ["FortunaSK", "NikeSK"])
            finally:
                store.close()

    def test_invalid_session_bookmaker_rejected_everywhere(self) -> None:
        with _tmp_root() as tmp:
            store = PilotStore(Path(tmp) / "s.sqlite3", env={}, clock=lambda: T0)
            try:
                with self.assertRaises(PilotValidationError):
                    store.get_session("Bet365")
                with self.assertRaises(PilotValidationError):
                    store.update_session_state("Bet365", {"status": "logged_out"}, now_ts=T0)
                with self.assertRaises(PilotValidationError):
                    store.record_keepalive_defer("Bet365", status="deferred_busy", now_ts=T0)
                for bm in SESSION_BOOKMAKERS[2:]:
                    before = store.get_session(bm)
                    deferred = store.record_keepalive_defer(bm, status="deferred_busy", now_ts=T0)
                    self.assertEqual(deferred.keepalive_status, "deferred_busy")
                    self.assertEqual(deferred.checked_at, before.checked_at)
                    # Non-live read-only failure records manual VNC without halting live pilot.
                    failed_sess, halted = store.record_relogin_failure(
                        bm, reason="logged_out", auto_relogin_attempted=False, now_ts=T0
                    )
                    self.assertTrue(failed_sess.manual_vnc_required)
                    self.assertFalse(halted)
                    # Auto-relogin failure path allows the 6 SK auto-relogin books (never halting live pilot)
                    # and still strictly rejects non-SK books such as Stake.
                    if bm in ("FortunaSK", "NikeSK", "Tipos", "TipsportSK", "Synottip", "MonacoBetSK"):
                        rel_sess, rel_halted = store.record_relogin_failure(
                            bm, reason="x", auto_relogin_attempted=True, now_ts=T0
                        )
                        self.assertTrue(rel_sess.manual_vnc_required)
                        self.assertFalse(rel_halted)
                    else:
                        with self.assertRaises(PilotValidationError):
                            store.record_relogin_failure(bm, reason="x", auto_relogin_attempted=True, now_ts=T0)
                with self.assertRaises(PilotValidationError):
                    validate_pilot_bookmaker("Stake")
            finally:
                store.close()

    def test_warm_stops_for_any_vnc_not_for_idle_extra_books(self) -> None:
        for mode in ("live_enabled", "dry_run"):
            for bm in SESSION_BOOKMAKERS:
                for signal in ({"login_active": True}, {"status": "login_in_progress"}):
                    with self.subTest(mode=mode, bm=bm, signal=signal):
                        self.assertEqual(compute_desired_warm({mode: True, "sessions": {bm: signal}}),
                                         (False, "vnc_login_active"))
            self.assertTrue(compute_desired_warm({mode: True, "sessions": {"Stake": {"status": "logged_out"}}})[0])

    def test_engine_hands_warm_exclusion_to_vnc_without_exposing_owner(self) -> None:
        with _tmp_root() as tmp:
            engine, store, journal, _, _, _ = _setup_live_engine(tmp)
            try:
                for gate, expected in (("none", "login_in_progress"), ("cloudflare_waf", "needs_attention")):
                    with self.subTest(gate=gate), store.session_action() as owner:
                        self.assertTrue(isinstance(owner, str) and owner)
                        busy = engine.get_status()
                        self.assertIs(busy["session_action_active"], True)
                        self.assertEqual(compute_desired_warm(busy), (False, "session_action_active"))
                        self.assertFalse(busy["can_enable_live"])
                        self.assertFalse(owner in json.dumps(busy))
                        result = engine.update_session_state(
                            "Tipos", {"status": expected, "login_active": True, "gate_kind": gate},
                            session_action_owner=owner,
                        )
                        self.assertEqual(result["status"], expected)
                        self.assertEqual(result["needs_attention"], gate != "none")
                        self.assertTrue(result["login_active"])
                        if gate != "none":
                            self.assertEqual(result["attention_reason"], gate)
                        self.assertFalse(owner in json.dumps(result))
                        active = engine.get_status()
                        self.assertIs(active["session_action_active"], False)
                        self.assertEqual(active["vnc_active_bookmaker"], "Tipos")
                        self.assertEqual(compute_desired_warm(active), (False, "vnc_login_active"))
                        self.assertFalse(active["halted"])
                    store.update_session_state("Tipos", {"status": "logged_out", "login_active": False}, confirmed_vnc_stop=True)
                    self.assertEqual(compute_desired_warm(engine.get_status()), (True, "mode_live"))
            finally:
                store.close()
                journal.close()

    def test_only_guest_evidence_means_logged_out_and_access_gates_win(self) -> None:
        with PilotStore(":memory:", clock=lambda: T0) as store:
            for raw, expected in (
                ({"profile_exists": False, "status": "logged_out"}, "needs_attention"),
                ({"profile_exists": False, "guest_detected": True}, "logged_out"),
                ({"profile_exists": False, "perms_ok": False, "guest_detected": True}, "logged_out"),
                ({"profile_exists": True, "perms_ok": False, "guest_detected": True}, "needs_attention"),
                ({"profile_exists": False, "perms_ok": False, "status": "logged_out",
                  "guest_detected": False, "reason": "profile_missing"}, "needs_attention"),
                ({"profile_exists": False, "perms_ok": False, "guest_detected": True,
                  "gate_kind": "http_403_forbidden"}, "needs_attention"),
                ({"profile_exists": False, "session_expired": True}, "logged_out"),
                ({"gate_kind": "login_required"}, "needs_attention"),
                ({"status": "guest"}, "logged_out"),
                ({"status": "logged_out", "gate_kind": "http_403_forbidden"}, "needs_attention"),
                ({"guest_detected": True, "gate_kind": "cloudflare_waf"}, "needs_attention"),
                ({"status": "captcha", "session_expired": True}, "needs_attention"),
                ({"status": "needs_attention", "guest_detected": True}, "needs_attention"),
                ({"status": "unknown"}, "needs_attention"),
                ({"logged_in": False}, "needs_attention"),
            ):
                with self.subTest(raw=raw):
                    raw["balance_minor"] = 900
                    class Probe:
                        def check_session_health(self):
                            return raw

                    check = adapt_kwarg_adapter(Probe(), bookmaker="NikeSK", clock=lambda: T0).check_session_health()
                    saved, _ = store.update_session_state("NikeSK", raw)
                    for result in (check, saved):
                        self.assertEqual(result.status.value, expected)
                        self.assertEqual(result.needs_attention, expected == "needs_attention")
                        if raw.get("reason") == "profile_missing":
                            self.assertEqual(result.attention_reason, "profile_missing")
                        self.assertFalse(result.logged_in)
                        self.assertIsNone(result.balance_minor)

    def test_global_vnc_blocks_live_but_extra_logged_out_does_not_gate(self) -> None:
        with _tmp_root() as tmp:
            now = [T0]
            store = PilotStore(Path(tmp) / "s.sqlite3", env={PHASE_B_LIVE_EXECUTION_ENV: "1"}, clock=lambda: now[0])
            try:
                for bm in PILOT_BOOKMAKERS:
                    store.update_session_state(
                        bm,
                        SessionHealthResult(bookmaker=bm, status=PilotSessionStatus.LOGGED_IN, logged_in=True, checked_at=T0, balance_minor=10000),
                        now_ts=T0,
                    )
                # Extra sessions logged_out -> must not block arming live.
                st = store.build_status(now_ts=T0)
                self.assertNotIn("session_Tipos_not_logged_in", st["enable_live_blockers"])
                self.assertTrue(st["can_enable_live"], st["enable_live_blockers"])
                store.update_config({"mode": "live"}, now_ts=T0)
                self.assertEqual(compute_desired_warm(store.build_status()), (True, "mode_live"))
                # Global VNC on an extra book blocks live arming (any login_active).
                store.update_session_state(
                    "Tipos",
                    SessionHealthResult(bookmaker="Tipos", status=PilotSessionStatus.LOGIN_IN_PROGRESS, logged_in=False, checked_at=T0, login_active=True, vnc_port=5999),
                    now_ts=T0,
                )
                st2 = store.build_status(now_ts=T0)
                self.assertEqual(st2["vnc_active_bookmaker"], "Tipos")
                self.assertEqual(compute_desired_warm(st2), (False, "vnc_login_active"))
                self.assertTrue(store.get_config().live_enabled)
                self.assertFalse(store.get_config().halted)
                self.assertIn("vnc_login_active", st2["enable_live_blockers"])
                self.assertFalse(st2["can_enable_live"])
            finally:
                store.close()

    def test_extra_logout_and_drop_never_halt_pair_drop_halts(self) -> None:
        with _tmp_root() as tmp:
            now = [T0]
            store = PilotStore(Path(tmp) / "s.sqlite3", env={PHASE_B_LIVE_EXECUTION_ENV: "1"}, clock=lambda: now[0])
            try:
                for bm in PILOT_BOOKMAKERS:
                    store.update_session_state(
                        bm,
                        SessionHealthResult(bookmaker=bm, status=PilotSessionStatus.LOGGED_IN, logged_in=True, checked_at=T0, balance_minor=10000),
                        now_ts=T0,
                    )
                store.update_session_state("Stake", SessionHealthResult(bookmaker="Stake", status=PilotSessionStatus.LOGGED_IN, logged_in=True, checked_at=T0, balance_minor=500), now_ts=T0)
                store.update_config({"mode": "live"}, now_ts=T0)
                # Extra explicit logout while live-armed: no HALT, live stays armed.
                _, halted_extra = store.update_session_state(
                    "Stake",
                    {"status": "logged_out", "logged_in": False, "last_login_at": None, "detail": "logout"},
                    now_ts=T0 + 10,
                )
                self.assertFalse(halted_extra)
                cfg = store.get_config()
                self.assertFalse(cfg.halted)
                self.assertTrue(cfg.live_enabled)
                # Extra dropped/needs_attention: still no HALT.
                _, halted_drop = store.update_session_state(
                    "MonacoBetSK",
                    SessionHealthResult(bookmaker="MonacoBetSK", status=PilotSessionStatus.NEEDS_ATTENTION, logged_in=False, checked_at=T0 + 11, needs_attention=True, attention_reason="2fa", anomaly_code=PilotAnomalyCode.CHALLENGE_2FA_CAPTCHA),
                    now_ts=T0 + 11,
                )
                self.assertFalse(halted_drop)
                self.assertFalse(store.get_config().halted)
                # Pair drop: HALT latches.
                _, halted_pair = store.update_session_state(
                    "NikeSK",
                    SessionHealthResult(bookmaker="NikeSK", status=PilotSessionStatus.NEEDS_ATTENTION, logged_in=False, checked_at=T0 + 12, needs_attention=True, attention_reason="2fa", anomaly_code=PilotAnomalyCode.CHALLENGE_2FA_CAPTCHA),
                    now_ts=T0 + 12,
                )
                self.assertTrue(halted_pair)
                self.assertTrue(store.get_config().halted)
                self.assertFalse(store.get_config().live_enabled)
            finally:
                store.close()

    def test_migration_reopen_preserves_data_extra_columns_config_audit_halt(self) -> None:
        with _tmp_root() as tmp:
            db = Path(tmp) / "pilot.sqlite3"
            # Partial upgrade: Monaco already exists but Stake is missing from CHECK.
            conn = sqlite3.connect(str(db))
            conn.execute(
                """CREATE TABLE pilot_config (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    live_enabled INTEGER NOT NULL, dry_run INTEGER NOT NULL,
                    allow_unverified_pilot INTEGER NOT NULL, max_stake_eur INTEGER NOT NULL,
                    daily_limit INTEGER NOT NULL, halted INTEGER NOT NULL,
                    halted_code TEXT, halted_reason TEXT, halted_at REAL,
                    halted_attempt_id TEXT, active_attempt_id TEXT, updated_at REAL NOT NULL
                ) STRICT"""
            )
            conn.execute(
                """CREATE TABLE pilot_sessions (
                    bookmaker TEXT PRIMARY KEY CHECK (bookmaker IN ('FortunaSK', 'NikeSK', 'Tipos', 'TipsportSK', 'Synottip', 'MonacoBetSK')),
                    status TEXT NOT NULL, logged_in INTEGER NOT NULL, needs_attention INTEGER NOT NULL,
                    attention_reason TEXT, balance_minor INTEGER, currency TEXT NOT NULL,
                    last_checked_at REAL, last_login_at REAL, login_active INTEGER NOT NULL,
                    vnc_started_at REAL, detail TEXT NOT NULL, updated_at REAL NOT NULL,
                    extra_marker TEXT NOT NULL DEFAULT 'keep-me'
                ) STRICT"""
            )
            conn.execute("INSERT INTO pilot_config VALUES (1, 0, 0, 1, 7, 3, 1, 'logged_out', 'pinned halt', 1700000000.0, 'att-1', NULL, 1700000000.0)")
            conn.execute("INSERT INTO pilot_sessions VALUES ('FortunaSK', 'logged_in', 1, 0, NULL, 4200, 'EUR', 1700000000.0, 1699999000.0, 0, NULL, 'ok', 1700000000.0, 'keep-me')")
            conn.execute("INSERT INTO pilot_sessions VALUES ('NikeSK', 'logged_out', 0, 0, NULL, NULL, 'EUR', 1700000000.0, NULL, 0, NULL, 'logout', 1700000000.0, 'keep-me')")
            conn.execute('ALTER TABLE pilot_sessions ADD COLUMN "raw ""bytes""" BLOB')
            conn.execute('ALTER TABLE pilot_sessions ADD COLUMN "select" INTEGER')
            conn.execute('ALTER TABLE pilot_sessions ADD COLUMN "fraction 1" REAL')
            conn.execute("""ALTER TABLE pilot_sessions ADD COLUMN "note" TEXT DEFAULT 'Stake'""")
            conn.execute(
                'UPDATE pilot_sessions SET "raw ""bytes"""=?, "select"=?, "fraction 1"=? WHERE bookmaker=?',
                (b"\x00\xff", 2**60 + 1, 0.125, "NikeSK"),
            )
            conn.execute("CREATE TABLE pilot_config_events (seq INTEGER PRIMARY KEY AUTOINCREMENT, event_type TEXT NOT NULL, recorded_at REAL NOT NULL, details_json TEXT NOT NULL)")
            conn.execute("INSERT INTO pilot_config_events (event_type, recorded_at, details_json) VALUES ('pinned', 1700000000.0, '{}')")
            conn.commit()
            conn.close()

            store = PilotStore(db, reset_live_on_boot=False, env={}, clock=lambda: 1700000100.0)
            try:
                cfg = store.get_config()
                self.assertEqual(cfg.max_stake_eur, 7)
                self.assertTrue(cfg.allow_unverified_pilot)
                self.assertTrue(cfg.halted)
                self.assertEqual(cfg.halted_reason, "pinned halt")
                fa = store.get_session("FortunaSK")
                self.assertTrue(fa.logged_in)
                self.assertEqual(fa.balance_minor, 4200)
                self.assertEqual(len(store.get_all_sessions()), 7)
                # CHECK widened: extra books writable via session validator.
                store.update_session_state("Tipos", {"status": "logged_in", "logged_in": True, "currency": "EUR", "balance_minor": 900, "last_checked_at": 1700000100.0}, now_ts=1700000100.0)
                self.assertEqual(store.get_session("Tipos").balance_minor, 900)
                # Extra column + audit event preserved through rebuild.
                raw = sqlite3.connect(str(db))
                cols = {r[1]: r[2] for r in raw.execute("PRAGMA table_info(pilot_sessions)")}
                self.assertEqual([cols[k] for k in ('raw "bytes"', "select", "fraction 1")], ["BLOB", "INTEGER", "REAL"])
                self.assertEqual(raw.execute(
                    'SELECT "raw ""bytes""", "select", "fraction 1" FROM pilot_sessions WHERE bookmaker=?', ("NikeSK",)
                ).fetchone(), (b"\x00\xff", 2**60 + 1, 0.125))
                self.assertEqual(raw.execute(
                    "SELECT extra_marker, note FROM pilot_sessions WHERE bookmaker='Stake'"
                ).fetchone(), ("keep-me", "Stake"))
                self.assertEqual(raw.execute("SELECT count(*) FROM pilot_config_events").fetchone()[0], 1)
                self.assertEqual(raw.execute("SELECT count(*) FROM pilot_sessions").fetchone()[0], 7)
                raw.close()
                # Idempotent reopen.
            finally:
                store.close()
            store2 = PilotStore(db, reset_live_on_boot=False, env={}, clock=lambda: 1700000200.0)
            try:
                self.assertEqual(len(store2.get_all_sessions()), 7)
                self.assertEqual(store2.get_session("FortunaSK").balance_minor, 4200)
                self.assertTrue(store2.get_config().halted)
                raw = sqlite3.connect(str(db))
                self.assertEqual(raw.execute("SELECT count(*) FROM pilot_sessions").fetchone()[0], 7)
                raw.close()
            finally:
                store2.close()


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
            st_armed = store2.update_config({"mode": "live", "allow_unverified_pilot": False})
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
            self.assertFalse(st_boot["allow_unverified_pilot"])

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

    def test_daily_counts_bratislava_dst_spring_forward_and_fall_back(self) -> None:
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
            store.update_config({"mode": "live", "active_hours_enabled": False}, now_ts=t_spring_morning)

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

            self.assertEqual(store.get_today_live_count(now_ts=t_spring_late), 3)
            # Attempts without submit intents do not consume bookmaker caps.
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


class TestPilotStakePlan(unittest.TestCase):
    def test_bad_pair_or_inconsistent_floor_never_creates_a_plan(self):
        from . import ExecutionPolicy, LegQuote

        legs = [LegQuote(leg.bookmaker, leg.price, outcome=leg.outcome, fixture=leg.fixture,
                         market_id=leg.market_id, selection_id=leg.selection_id,
                         confirmed_at=T0-1, event_start_at=T0+3600)
                for leg in _make_opp(price1="3.04", price2="1.69").legs]
        for pair, floor, limit, leg_cap in (
            ((200, 300), 141, 600, 400),   # 7c on 500c is exactly 140 bp.
            ((200, 400), 134, 600, 400),   # 8c on 600c is below 134 bp.
            ((200, 400), 133, 600, 400),   # Eligible but would drift to 300 after a full fill.
            ((200, 300), 140, 499, 400), ((200, 300), 140, 600, 299),
            ((200, 301), None, 600, 400), ((False, 300), None, 600, 400),
            ((200, 0), None, 600, 400), ((200, 300), True, 600, 400),
        ):
            with self.subTest(pair=pair, floor=floor, limit=limit, leg_cap=leg_cap), ExecutionJournal(":memory:") as j:
                policy = ExecutionPolicy(per_arb_cap_cents=limit, per_leg_cap_cents=leg_cap)
                with self.assertRaises(ValueError):
                    ExecutionStateMachine.plan(j, "plan", "pair", now_ts=T0, legs=legs, policy=policy,
                                               pilot_stakes_cents=pair, pilot_min_roi_bp=floor)
                self.assertFalse(j.list_executions())

    def test_dry_gate_pair_survives_reservation_journal_barrier_and_audit(self):
        for maximum, reverse, quote, net, roi in (
            (1000, False, "1.60", 40, "2.8571"),
            (900, True, "1.60", 40, "2.8571"),
            (999, False, "1.62", 58, "4.1428"),
        ):
            with self.subTest(maximum=maximum), ExitStack() as stack:
                root = stack.enter_context(_tmp_root())
                first = MockPilotAdapter("FortunaSK", prepare_max_stake_cents=500)
                second = MockPilotAdapter("NikeSK", prepare_max_stake_cents=maximum, prepare_odds=quote)
                engine, store, journal, *_ = _setup_live_engine(
                    root, fortuna=first, nike=second, arm_live=False, env={PHASE_B_LIVE_EXECUTION_ENV: "0"})
                stack.callback(store.close)
                stack.callback(journal.close)
                engine.update_config({"mode": "dry_run", "max_stake_eur": 15}, now_ts=T0)
                opp = _make_opp(price1="3.08", price2="1.60")
                result = engine.execute_opportunity(replace(opp, legs=opp.legs[::-1]) if reverse else opp,
                                                    now_ts=T0, expected_mode="dry_run")
                self.assertEqual(result.status, PilotAttemptStatus.DRY_RUN_COMPLETE, result.reason)
                self.assertEqual(result.guaranteed_net_cents, net)
                rec = journal.get_execution(result.execution_id)
                for data in (rec.snapshot, rec.runtime):
                    self.assertEqual((data["planned_leg1_cents"], data["planned_leg2_cents"],
                                      data["planned_worst_net_cents"]), (500, 900, 40))
                for adapter, leg, cents in zip((first, second), opp.legs, (500, 900)):
                    self.assertEqual(len(adapter.prepare_calls), 1)
                    self.assertEqual(len(adapter.submit_calls), 1)
                    self.assertTrue(adapter.submit_calls[0][1])
                    for req in (adapter.prepare_calls[0], adapter.submit_calls[0][0]):
                        self.assertEqual((req.bookmaker, req.selection_id, req.stake_cents),
                                         (leg.bookmaker, leg.selection_id, cents))
                self.assertFalse(journal.list_intents(result.execution_id))
                self.assertIsNone(store.get_config().active_attempt_id)
                self.assertFalse(store.pending_submits())
                self.assertEqual([leg["planned_cents"] for leg in store.history()["rows"][0]["legs"]], [500, 900])
                audit = engine.get_audit_detail(result.attempt_id)
                steps = {step["action"]: step for step in audit["timeline"]}
                for stage in ("plan_execution", "pre_submit_barrier"):
                    self.assertEqual(steps[stage]["stake_cents"], 1400)
                summary = audit["summary"]
                self.assertEqual((summary["total_stake_cents"], summary["guaranteed_net_profit_cents"],
                                  Decimal(str(summary["roi_pct"]))), (1400, net, Decimal(roi)))

    def test_dry_lower_limit_or_capped_result_never_substitutes_another_pair(self):
        for maximum, status in ((899, PrepareStatus.READY), (900, PrepareStatus.CAPPED)):
            with self.subTest(status=status), ExitStack() as stack:
                root = stack.enter_context(_tmp_root())
                second = MockPilotAdapter("NikeSK", prepare_max_stake_cents=maximum, prepare_status=status)
                engine, store, journal, *_ = _setup_live_engine(
                    root, nike=second, arm_live=False, env={PHASE_B_LIVE_EXECUTION_ENV: "0"})
                stack.callback(store.close)
                stack.callback(journal.close)
                engine.update_config({"mode": "dry_run", "max_stake_eur": 15}, now_ts=T0)
                result = engine.execute_opportunity(_make_opp(price1="3.08", price2="1.60"), now_ts=T0)
                self.assertEqual(result.status, PilotAttemptStatus.ABORTED)
                self.assertEqual([r.stake_cents for r in second.prepare_calls], [900])
                self.assertFalse(second.submit_calls or journal.list_intents(result.execution_id))
                self.assertIsNone(store.get_config().active_attempt_id)

    def test_threshold_pair_uses_actual_fill_and_fresh_quote_through_final_intent(self):
        # Default test policy: 25 EUR, 100 bp. At 6.31 the extra euro takes 24c below 1%.
        for price, accepted, fresh, initial_max, requests, net in (
            ("6.31", "6.31", "1.212", None, [2000, 2000], 24),
            ("6.30", "6.31", "1.212", None, [2000, 2000], 24),
            ("6.30", "6.30", "1.272", None, [2000, 2000, 1900], 116),
            ("6.30", "6.31", "1.272", None, [2000, 2000], 124),
            # The first maximum still binds when the recheck omits a maximum.
            ("6.30", "6.35", "1.212", 2099, [2000, 2000], 24),
        ):
            with self.subTest(price=price, accepted=accepted, fresh=fresh), ExitStack() as stack:
                root = stack.enter_context(_tmp_root())

                class Repriced(MockPilotAdapter):
                    def prepare_leg(self, request, *, audit=None):
                        if self.prepare_calls:
                            self.prepare_odds = Decimal(fresh)
                            self.prepare_max_stake_cents = None
                        result = super().prepare_leg(request, audit=audit)
                        return replace(result, metadata={"prepared_stake_cents": request.stake_cents})

                first = MockPilotAdapter("FortunaSK", submit_accepted_odds=accepted)
                second = Repriced("NikeSK", prepare_max_stake_cents=initial_max)
                engine, store, journal, _, _, ledger = _setup_live_engine(root, fortuna=first, nike=second)
                for resource in (store, journal, ledger):
                    stack.callback(resource.close)
                result = engine.execute_opportunity(_make_opp(price1=price, price2="1.212"), now_ts=T0)
                self.assertEqual(result.status, PilotAttemptStatus.HEDGED, result.reason)
                self.assertEqual([r.stake_cents for r in second.prepare_calls], requests)
                self.assertEqual([r.stake_cents for r, _ in first.submit_calls], [400])
                self.assertEqual([r.stake_cents for r, _ in second.submit_calls], [requests[-1]])
                self.assertEqual(result.guaranteed_net_cents, net)
                rec = journal.get_execution(result.execution_id)
                self.assertEqual(rec.runtime["planned_leg2_cents"], 2000)
                self.assertEqual(rec.runtime["leg2_recalc_cents"], requests[-1])
                self.assertEqual(rec.runtime["leg2_recalc_worst_net_cents"], net)
                self.assertEqual({i.bookmaker: i.stake_cents for i in journal.list_intents(result.execution_id)},
                                 {"FortunaSK": 400, "NikeSK": requests[-1]})
                self.assertFalse(first.cancel_calls or store.pending_submits())
                self.assertIsNone(store.get_config().active_attempt_id)
                summary = engine.get_audit_detail(result.attempt_id)["summary"]
                self.assertEqual((summary["leg2"]["planned_cents"], summary["leg2"]["stake_cents"]),
                                 (2000, requests[-1]))
                self.assertEqual(summary["leg2"]["prepared_cents"], requests[-1])
                self.assertEqual(summary["total_stake_cents"], 400 + requests[-1])

    def test_new_limit_or_second_price_change_requires_storno_without_another_attempt(self):
        for failure, requests in (("cap", [2000, 2000]), ("drift", [2000, 2000, 1900])):
            with self.subTest(failure=failure), ExitStack() as stack:
                root = stack.enter_context(_tmp_root())

                class Repriced(MockPilotAdapter):
                    def prepare_leg(self, request, *, audit=None):
                        if self.prepare_calls:
                            self.prepare_odds = Decimal("1.272" if len(self.prepare_calls) == 1 else "1.40")
                            if failure == "cap":
                                self.prepare_max_stake_cents = 1900
                        return super().prepare_leg(request, audit=audit)

                first = MockPilotAdapter("FortunaSK", submit_accepted_odds="6.31" if failure == "cap" else "6.30")
                second = Repriced("NikeSK")
                engine, store, journal, _, _, ledger = _setup_live_engine(root, fortuna=first, nike=second)
                for resource in (store, journal, ledger):
                    stack.callback(resource.close)
                result = engine.execute_opportunity(_make_opp(price1="6.30", price2="1.212"), now_ts=T0)
                self.assertEqual(result.status, PilotAttemptStatus.STORNO_CONFIRMED, result.reason)
                self.assertEqual([r.stake_cents for r in second.prepare_calls], requests)
                self.assertEqual(len(first.submit_calls), 1)
                self.assertEqual(len(first.cancel_calls), 1)
                self.assertFalse(second.submit_calls or store.pending_submits())
                self.assertNotIn("LEG2", [i.phase for i in journal.list_intents(result.execution_id)])


class TestPilotEngineExecutionFlows(unittest.TestCase):
    def test_unverified_receipt_on_either_adapter_prevents_both_live_submits(self):
        for phase in (1, 2):
            with self.subTest(phase=phase), _tmp_root() as tmp:
                fa, na = MockPilotAdapter("FortunaSK"), MockPilotAdapter("NikeSK")
                (fa if phase == 1 else na).receipt_binding_verified = False
                engine, store, journal, _, _, ledger = _setup_live_engine(tmp, fortuna=fa, nike=na)
                try:
                    result = engine.execute_opportunity(_make_opp(), now_ts=T0)
                    self.assertFalse(fa.submit_calls or na.submit_calls or fa.cancel_calls)
                    self.assertEqual(result.status, PilotAttemptStatus.ABORTED)
                    self.assertEqual(result.reason, "receipt_binding_unverified")
                finally:
                    store.close()
                    journal.close()
                    ledger.close()

    def test_prepared_deadline_only_limits_the_conditional_receipt(self):
        from .pilot_engine import _resolve_leg1_storno_deadline

        for prior, receipt, expected in ((90, None, 30), (10, None, 10), (90, 45, 45), (8, 45, 8)):
            self.assertEqual(_resolve_leg1_storno_deadline(
                "TipsportSK", T0, prior_deadline_at=T0 + prior, storno_activated=True,
                ticket_deadline_at=None if receipt is None else T0 + receipt), T0 + expected)

    def test_submit_receipt_requires_same_native_selection_on_both_legs(self):
        class WrongReceipt(MockPilotAdapter):
            def submit_leg(self, request, *, dry_run=True, audit=None):
                result = super().submit_leg(request, dry_run=dry_run, audit=audit)
                if field is None:
                    # Legacy reply, same ticket/price/stake, no native evidence.
                    return PilotSubmitResult(result.status, result.bookmaker, result.observed_at,
                                             result.ticket_id, result.accepted_cents, result.accepted_odds,
                                             result.accepted_at, result.storno_activated,
                                             metadata={"selection_id": request.selection_id})
                return replace(result, **{field: value})

        for phase in ("LEG1", "LEG2"):
            for status in (PilotSubmitStatus.ACCEPTED, PilotSubmitStatus.CAPPED, PilotSubmitStatus.REJECTED):
                for field, value in ((None, None), ("fixture", "other"), ("market_id", "other"),
                                     ("selection_id", "other"), ("selection_id", " "), ("outcome", "other")):
                    with self.subTest(phase=phase, status=status, field=field, value=value), _tmp_root() as tmp:
                        fa = (WrongReceipt("FortunaSK", submit_status=status) if phase == "LEG1"
                              else MockPilotAdapter("FortunaSK"))
                        na = (WrongReceipt("NikeSK", submit_status=status) if phase == "LEG2"
                              else MockPilotAdapter("NikeSK"))
                        engine, store, journal, audits, _, ledger = _setup_live_engine(tmp, fortuna=fa, nike=na)
                        try:
                            result = engine.execute_opportunity(_make_opp(), now_ts=T0)
                            self.assertEqual(result.status, PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED)
                            self.assertTrue(result.halt_triggered)
                            self.assertEqual(engine.get_status()["mode"], "halted")
                            self.assertEqual(result.reason, phase.lower() + "_submit_identity_mismatch")
                            summary = json.loads((audits.audit_root / result.attempt_id / "attempt.json").read_text())
                            evidence = summary[phase.lower()].get("submit_identity")
                            self.assertIsInstance(evidence, dict)
                            key = field or "selection_id"
                            self.assertTrue(evidence["planned"][key])
                            self.assertNotEqual(evidence["planned"][key], evidence["observed"][key])
                            self.assertNotIn("other", json.dumps(evidence))
                            if not value or not value.strip():
                                self.assertIsNone(evidence["observed"][key])
                            claim = store._conn.execute(
                                "SELECT outcome FROM pilot_submit_intents WHERE attempt_id=? AND phase=?",
                                (result.attempt_id, phase)).fetchone()
                            self.assertEqual(claim[0], "AMBIGUOUS_SUBMIT")
                            self.assertEqual(len(fa.submit_calls), 1)
                            self.assertEqual(len(na.submit_calls), int(phase == "LEG2"))
                            self.assertFalse(fa.cancel_calls or na.cancel_calls)
                            self.assertIn(phase + "_UNCERTAIN",
                                          [e.to_state.value for e in journal.list_entries(result.execution_id)])
                            self.assertIn("submission_unknown", [op["state"] for op in ledger.read("operations", {})["items"]])
                            journal.verify_execution_integrity(result.execution_id)
                        finally:
                            store.close()
                            journal.close()
                            ledger.close()

    def test_fill_for_another_intent_on_the_same_selection_latches_halt(self):
        class OldFill(MockPilotAdapter):
            def submit_leg(self, request, **kwargs):
                return replace(super().submit_leg(request, **kwargs), intent_id="earlier")

        for phase in ("LEG1", "LEG2"):
            for status in (PilotSubmitStatus.ACCEPTED, PilotSubmitStatus.CAPPED):
                with self.subTest(phase=phase, status=status), _tmp_root() as tmp:
                    fa = OldFill("FortunaSK", submit_status=status) if phase == "LEG1" else MockPilotAdapter("FortunaSK")
                    na = OldFill("NikeSK", submit_status=status) if phase == "LEG2" else MockPilotAdapter("NikeSK")
                    engine, store, journal, _, _, ledger = _setup_live_engine(tmp, fortuna=fa, nike=na)
                    try:
                        res = engine.execute_opportunity(_make_opp(), now_ts=T0)
                        states = [e.to_state.value for e in journal.list_entries(res.execution_id)]
                        self.assertEqual(states[-2:], [phase + "_UNCERTAIN", "MANUAL_INTERVENTION_REQUIRED"])
                        self.assertTrue(res.halt_triggered and store.get_config().halted)
                        self.assertEqual(len(fa.submit_calls), 1)
                        self.assertEqual(len(na.submit_calls), int(phase == "LEG2"))
                        self.assertFalse(fa.cancel_calls or na.cancel_calls)
                    finally:
                        store.close()
                        journal.close()
                        ledger.close()

    def test_refusal_requires_current_intent_and_ordered_evidence_before_abort_or_cancel(self):
        for phase in ("LEG1", "LEG2"):
            for fault in ("intent", "absent", "stale", "late", "deadline", "activation", "bound"):
                with self.subTest(phase=phase, fault=fault), _tmp_root() as tmp:
                    now = [T0]
                    class Refusal(MockPilotAdapter):
                        def submit_leg(self, request, *, dry_run=True, audit=None):
                            self.submit_calls.append((request, dry_run))
                            now[0] = request.submitted_at + 0.1
                            ids = (("fx-f-101", "mkt-f-1", "sel-f-1", "over") if phase == "LEG1"
                                   else ("fx-n-202", "mkt-n-1", "sel-n-2", "under"))
                            return PilotSubmitResult(PilotSubmitStatus.REJECTED, self.bookmaker,
                                request.submitted_at + {"stale": -1, "late": 60}.get(fault, 0.1),
                                fixture=ids[0], market_id=ids[1], selection_id=ids[2], outcome=ids[3],
                                intent_id={"absent": None, "intent": "foreign"}.get(fault, f"pilot-{audit.attempt_id}:{phase}"),
                                ticket_storno_deadline_at=T0 + 100 if fault == "deadline" else None,
                                storno_activated=True if fault == "activation" else None)

                    fa = (Refusal if phase == "LEG1" else MockPilotAdapter)("FortunaSK")
                    na = (Refusal if phase == "LEG2" else MockPilotAdapter)("NikeSK")
                    engine, store, journal, _, _, ledger = _setup_live_engine(tmp, fortuna=fa, nike=na, now_ref=now)
                    try:
                        res = engine.execute_opportunity(_make_opp(), now_ts=T0)
                        states = [e.to_state.value for e in journal.list_entries(res.execution_id)]
                        if fault == "bound":
                            self.assertEqual(states[-1], "ABORTED" if phase == "LEG1" else "STORNO_CONFIRMED")
                            self.assertEqual(len(fa.cancel_calls), int(phase == "LEG2"))
                        else:
                            self.assertEqual(states[-2:], [phase + "_UNCERTAIN", "MANUAL_INTERVENTION_REQUIRED"])
                            self.assertTrue(res.halt_triggered)
                            self.assertFalse(fa.cancel_calls or na.cancel_calls)
                            self.assertNotIn("STORNO_SUBMITTING", states)
                        self.assertEqual(len(na.submit_calls), int(phase == "LEG2"))
                    finally:
                        store.close()
                        journal.close()
                        ledger.close()

    def test_dry_run_stops_before_submit_records_audit_and_does_not_consume_daily_cap(self) -> None:
        with _tmp_root() as tmp:
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER)
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
            engine, store, journal, audit_store, msgs, bt_ledger = _setup_live_engine(
                tmp, fortuna=fa, nike=na, arm_live=False, with_real_ledger_and_telegram=True,
                env={PHASE_B_LIVE_EXECUTION_ENV: "0"},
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

    def test_live_reclaims_after_prepare_before_irrevocable_submit(self) -> None:
        for case in ("current", "vanished", "expired", "missing", "unavailable", "withdrawn_in_ledger"):
            with self.subTest(case=case), _tmp_root() as tmp:
                now = [T0]
                fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER)
                na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
                engine, store, journal, _, _, _ = _setup_live_engine(
                    tmp, fortuna=fa, nike=na, now_ref=now, with_real_ledger_and_telegram=True)
                seen = []
                current = True
                if case == "withdrawn_in_ledger":
                    check = engine.ledger_blockers
                    def withdraw():
                        nonlocal current
                        if fa.prepare_calls and na.prepare_calls:
                            current = False
                        return check()
                    engine.ledger_blockers = withdraw

                def claim(at):
                    prepared = bool(fa.prepare_calls and na.prepare_calls)
                    seen.append((prepared, at))
                    if not prepared:
                        now[0] += 1
                        return True
                    if case == "unavailable":
                        raise RuntimeError("no current snapshot")
                    return current and case != "vanished" and (case != "expired" or at < T0 + 1)

                result = engine.execute_opportunity(_make_opp(), now_ts=T0,
                                                    dispatch_claim=None if case == "missing" else claim)
                if case != "missing":
                    self.assertEqual(seen, [(False, T0), (True, T0 + 1)])
                journal.verify_execution_integrity(result.execution_id)
                if case == "current":
                    self.assertEqual(result.status, PilotAttemptStatus.HEDGED)
                    self.assertEqual((len(fa.submit_calls), len(na.submit_calls)), (1, 1))
                else:
                    self.assertEqual(result.status, PilotAttemptStatus.ABORTED)
                    self.assertEqual(result.execution_state, ExecutionState.ABORTED)
                    self.assertEqual(result.reason, "snapshot_superseded")
                    self.assertFalse(fa.submit_calls or na.submit_calls or store.pending_submits())
                    self.assertFalse(result.halt_triggered or result.storno_triggered)
                    self.assertEqual(store.get_today_live_count(now_ts=now[0]), 0)

    def test_live_happy_path_end_to_end_with_real_bettracker_and_telegram_and_book_cap(self) -> None:
        with _tmp_root() as tmp:
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER)
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
            now = [T0]
            engine, store, journal, audit_store, msgs, bt_ledger = _setup_live_engine(
                tmp, fortuna=fa, nike=na, now_ref=now, with_real_ledger_and_telegram=True
            )
            assert bt_ledger is not None

            for idx in range(1, 6):
                now[0] += 30.0
                opp = _make_opp(opp_id=f"opp-{idx}", fixture_suffix=str(idx), now_ts=now[0], home=f"Home{idx}", leg1_home=f"Home{idx}", leg2_home=f"Home{idx}")
                res = engine.execute_opportunity(opp, now_ts=now[0])
                self.assertTrue(res.allowed)
                self.assertEqual(res.status, PilotAttemptStatus.HEDGED)
                self.assertEqual(res.execution_state, ExecutionState.HEDGED)
                self.assertFalse(res.unverified_pilot_override)
                self.assertIsNotNone(res.leg1_ticket_id)
                self.assertIsNotNone(res.leg2_ticket_id)
                assert res.leg1_accepted_cents and res.leg2_accepted_cents and res.guaranteed_net_cents
                self.assertLessEqual(res.leg1_accepted_cents + res.leg2_accepted_cents, 2500)
                self.assertGreater(res.guaranteed_net_cents, 0)
                journal.verify_execution_integrity(res.execution_id)

            self.assertEqual(len(msgs), 10)
            self.assertIn("1 / 5", msgs[1])
            self.assertIn("5 / 5", msgs[9])
            with bt_ledger.locked() as db:
                bt_journal.verify(db)
            bt_ops = bt_ledger.read("operations", {})["items"]
            self.assertEqual(len(bt_ops), 10)
            self.assertTrue(all(op["state"] == "all_accepted" for op in bt_ops))
            self.assertEqual(store.get_today_live_count(now_ts=now[0]), 5)

            # A sixth distinct opportunity must not reach submission.
            now[0] += 30.0
            res4 = engine.execute_opportunity(_make_opp(opp_id="opp-6", now_ts=now[0]), now_ts=now[0])
            self.assertFalse(res4.allowed)
            self.assertIn("daily_limit_reached:FortunaSK", res4.blocks)
            self.assertEqual(len(fa.submit_calls), 5)

            store.close()
            journal.close()
            bt_ledger.close()

    def test_leg1_capped_fractional_cents_preserves_cents_and_cancels_without_leg2(self) -> None:
        with _tmp_root() as tmp:
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER, submit_status=PilotSubmitStatus.CAPPED, submit_accepted_cents=413)
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
            engine, store, journal, _, msgs, bt_ledger = _setup_live_engine(
                tmp, fortuna=fa, nike=na, with_real_ledger_and_telegram=True
            )
            assert bt_ledger is not None
            res = engine.execute_opportunity(_make_opp(price1="2.20", price2="2.10"), now_ts=T0)
            self.assertEqual(res.status, PilotAttemptStatus.STORNO_CONFIRMED)
            self.assertEqual(res.leg1_accepted_cents, 413)
            self.assertFalse(na.submit_calls)
            self.assertEqual(len(fa.cancel_calls), 1)
            self.assertEqual(engine.ledger_bridge.exposure_cents()["FortunaSK"], 0)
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
            res = engine.execute_opportunity(_make_opp(now_ts=T0 + 60), now_ts=T0 + 60)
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

        # 3a) R24 barrier: NikeSK 2FA/CAPTCHA during parallel prepare BEFORE Leg 1 submit -> 0 Leg 1 submits + immediate HALT!
        with _tmp_root() as tmp:
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER, cancel_mode="valid_dual_proof")
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER, prepare_anomaly=PilotAnomalyCode.CHALLENGE_2FA_CAPTCHA)
            engine, store, journal, _, msgs, bt_ledger = _setup_live_engine(
                tmp, fortuna=fa, nike=na, with_real_ledger_and_telegram=True
            )
            assert bt_ledger is not None
            res = engine.execute_opportunity(_make_opp(), now_ts=T0)
            self.assertEqual(res.status, PilotAttemptStatus.FAILED)
            self.assertEqual(len(fa.submit_calls), 0)
            self.assertTrue(res.halt_triggered)
            self.assertEqual(res.anomaly_code, PilotAnomalyCode.CHALLENGE_2FA_CAPTCHA)
            st = engine.get_status(now_ts=T0)
            self.assertEqual(st["mode"], "halted")
            self.assertEqual(st["sessions"]["NikeSK"]["status"], "needs_attention")
            self.assertTrue(any("CHALLENGE_2FA_CAPTCHA" in m for m in msgs))
            store.close()
            journal.close()
            bt_ledger.close()

        # 3a2) LIVE needs positive storno evidence on Leg 1: "unknown" stops both legs before any submit.
        with _tmp_root() as tmp:
            class _UnknownStornoFortuna(MockPilotAdapter):
                def prepare_leg(self, request: Any, *, audit: Any = None) -> PilotPrepareResult:
                    return replace(super().prepare_leg(request, audit=audit), storno_available=None)

            fa, na = _UnknownStornoFortuna(PILOT_LEG1_BOOKMAKER), MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
            engine, store, journal, _, _msgs, bt_ledger = _setup_live_engine(tmp, fortuna=fa, nike=na)
            res = engine.execute_opportunity(_make_opp(), now_ts=T0)
            self.assertEqual(res.reason, "leg1_storno_not_activated_on_betslip")
            self.assertEqual((fa.submit_calls, na.submit_calls), ([], []))
            store.close()
            journal.close()

        # 3b) NikeSK challenge on re-check after a full fill -> cancel Fortuna and latch HALT.
        with _tmp_root() as tmp:
            fa = MockPilotAdapter(
                PILOT_LEG1_BOOKMAKER,
                cancel_mode="valid_dual_proof",
            )

            class _PostLeg1TwoFANike(MockPilotAdapter):
                def prepare_leg(self, request: Any, *, audit: Any = None) -> PilotPrepareResult:
                    if len(self.prepare_calls) >= 1:
                        self.prepare_anomaly = PilotAnomalyCode.CHALLENGE_2FA_CAPTCHA
                    return super().prepare_leg(request, audit=audit)

            na = _PostLeg1TwoFANike(PILOT_LEG2_BOOKMAKER)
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
                self.cancelled = ticket_id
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
        limited = CancelTicketRequest("e2", "e2:STORNO", "c2", PILOT_LEG1_BOOKMAKER, "FT-AG-2",
                                      700, T0, T0 + 5, ticket_storno_deadline_at=T0 + 10)
        with self.assertRaises(PilotPreconditionError):
            wrapped.cancel_leg_online(limited, dry_run=False)
        self.assertEqual(raw_ag.cancelled, "FT-AG-1")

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
                self.assertEqual(s_closed.status, PilotSessionStatus.NEEDS_ATTENTION)
                self.assertEqual(s_closed.attention_reason, "profile_missing")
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
            home="Slovan Bratislava",
            away="Spartak Trnava",
        )
        opp_same = PilotOpportunity(
            opportunity_id="opp-same",
            sport="soccer",
            market="totals_2.5",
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
        # 1a) R24 barrier: Unhandled exception during initial parallel NikeSK prepare_leg -> 0 Leg 1 submits + immediate HALT!
        with _tmp_root() as tmp:
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER, cancel_mode="valid_dual_proof")
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER, prepare_exception=RuntimeError("playwright target closed"))
            engine, store, journal, _, msgs, bt_ledger = _setup_live_engine(
                tmp, fortuna=fa, nike=na, with_real_ledger_and_telegram=True
            )
            try:
                res_bar = engine.execute_opportunity(_make_opp(), now_ts=T0)
                self.assertEqual(res_bar.status, PilotAttemptStatus.FAILED)
                self.assertEqual(len(fa.submit_calls), 0)
                self.assertTrue(res_bar.halt_triggered)
                self.assertEqual(res_bar.anomaly_code, PilotAnomalyCode.UNHANDLED_EXCEPTION)
                self.assertEqual(engine.get_status(now_ts=T0)["mode"], "halted")
            finally:
                store.close()
                journal.close()
                if bt_ledger is not None:
                    bt_ledger.close()

        # 1b) Unhandled exception during post-Leg-1 NikeSK re-prepare AFTER Leg 1 filled -> STILL runs FortunaSK online storno, THEN halts!
        with _tmp_root() as tmp:
            fa = MockPilotAdapter(
                PILOT_LEG1_BOOKMAKER,
                cancel_mode="valid_dual_proof",
            )

            class _PostLeg1CrashNike(MockPilotAdapter):
                def prepare_leg(self, request: Any, *, audit: Any = None) -> PilotPrepareResult:
                    if len(self.prepare_calls) >= 1:
                        raise RuntimeError("playwright target closed")
                    return super().prepare_leg(request, audit=audit)

            na = _PostLeg1CrashNike(PILOT_LEG2_BOOKMAKER)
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
        self.assertIsNone(_parse_eur_to_cents(huge))
        self.assertIsNone(_parse_eur_to_cents("1e50000"))
        self.assertIsNone(_parse_eur_to_cents("-5.00"))
        self.assertIsNone(_parse_minor_cents(huge))
        self.assertIsNone(_parse_minor_cents("1e50000"))
        self.assertIsNone(_parse_minor_cents("-500"))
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
        self.assertEqual(h1.status, PilotSessionStatus.NEEDS_ATTENTION)
        self.assertEqual(h1.attention_reason, "profile_missing")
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
        self._check_storno_clock(advancing=True, explicit=True)

    def test_storno_original_frozen_observation_cannot_confirm_future_refund(self) -> None:
        self._check_storno_clock(advancing=False, explicit=False)

    def test_storno_frozen_observation_rejects_even_fully_evidenced_refund(self) -> None:
        self._check_storno_clock(advancing=False, explicit=True)

    def _check_storno_clock(self, *, advancing: bool, explicit: bool) -> None:
        # Synthetic positive: the independent clock advances during the provider calls.
        elapsed = [0]
        def clock() -> float:
            return T0 + elapsed[0]
        from enum import Enum
        from surebet.execution.adapter import CancelTicketRequest, DualProofCancellationEvidence, TicketStatus, TicketStatusRequest
        from surebet.execution.state_machine import CancellationProof, LedgerRefundConfirmation, CreditFinality
        from unittest.mock import patch
        self.enterContext(patch("surebet.execution.state_machine._FINAL_CREDIT_STATUSES",
                                frozenset({("FortunaSK", "ledger_refund", "fixture_final")})))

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
            bookmaker: str = "FortunaSK"
            fixture: str = "fx-f-101"
            market_id: str = "mkt-f-1"
            selection_id: str = "sel-f-1"
            outcome: str = "over"
            accepted_cents: int | None = None
            accepted_stake_cents: int | None = 700
            accepted_odds: Decimal | None = Decimal("2.15")
            observed_at: Any = None
            accepted_at: Any = None
            ticket_id: str | None = "FT-STR-1"
            intent_id: str | None = None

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
            evidence_type: str

        @dataclass
        class _PlainLr:
            ticket_id: str
            bookmaker: str
            ledger_entry_id: str
            refunded_cents: int
            confirmed_at: float
            currency: str
            source: str
            direction: str
            entry_type: str
            schema: str
            provider_status: str
            credit_finality: CreditFinality
            observed_at: float

        @dataclass
        class _AgStornoResp:
            status: Any
            verified: bool = True
            observed_at: Any = "2026-12-16T11:00:05Z"
            ticket_id_cancelled_proof: Any = None
            ledger_credit_proof: Any = None
            _core: Any = None
            bookmaker: str | None = None
            ticket_id: str | None = None

            def to_core_result(self) -> Any:
                return self._core

        guard_tokens: list[str] = []
        cancel_seen: dict[str, Any] = {}
        query_seen: dict[str, Any] = {}

        class _AgFullAdapter:
            bookmaker = PILOT_LEG1_BOOKMAKER
            adapter_name = "ag_full_mock"
            is_offline_mock = True
            receipt_binding_verified = True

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
                    "storno_available": True,
                    "observed_at": "2026-12-16T11:00:01Z",
                }

            def submit_leg(self, prepared_leg: Any, *, dry_run: bool = True, pilot_guard: Any = None, audit: Any = None, leg: Any = None) -> Any:
                if dry_run:
                    return _ShadowSubmitResp(status=_AgSubmit.DRY_RUN_HALT, ticket_id=None, accepted_stake_cents=None)
                assert pilot_guard is not None and pilot_guard["armed"]
                if advancing:
                    elapsed[0] = 2
                return _ShadowSubmitResp(status=_AgSubmit.ACCEPTED, accepted_at=T0 + 2, observed_at=T0 + 2,
                                         intent_id=f"pilot-{audit.attempt_id}:LEG1")

            def cancel_leg_online(
                self,
                ticket_id_or_request: Any,
                *,
                expected_refund_cents: int | None = None,
                expected_stake_cents: int | None = None,
                accepted_at: float | None = None,
                event_start_at: float | None = None,
                ticket_storno_deadline_at: float | None = None,
                dry_run: bool = True,
                pilot_guard: Any = None,
                audit: Any = None,
                leg: Any = None,
            ) -> Any:
                cancel_seen.update(
                    {
                        "ticket_id": ticket_id_or_request,
                        "deadline": ticket_storno_deadline_at,
                        "expected_refund_cents": expected_refund_cents,
                        "expected_stake_cents": expected_stake_cents,
                        "pilot_guard": pilot_guard,
                        "leg": leg,
                    }
                )
                if advancing:
                    elapsed[0] = 5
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
                    **({"direction": "credit", "entry_type": "storno_refund", "schema": "refund_credit/v1",
                        "credit_finality": CreditFinality.FINAL, "provider_status": "fixture_final",
                        "observed_at": T0 + 5} if explicit else {}),
                )
                if self.use_core:
                    return _AgStornoResp(
                        status=_AgStorno.STORNO_CONFIRMED,
                        **({"bookmaker": PILOT_LEG1_BOOKMAKER, "ticket_id": str(ticket_id_or_request)} if explicit else {}),
                        _core=_CoreStornoWrap(
                            status=_AgStorno.STORNO_CONFIRMED,
                            evidence=DualProofCancellationEvidence(cancellation_proof=cp, ledger_refund=lr),
                        ),
                    )
                return _AgStornoResp(
                    status=_AgStorno.STORNO_CONFIRMED,
                    bookmaker=PILOT_LEG1_BOOKMAKER, ticket_id=str(ticket_id_or_request),
                    ticket_id_cancelled_proof=_PlainCp(str(ticket_id_or_request), PILOT_LEG1_BOOKMAKER, "CREF-PLAIN-1", T0 + 5, "provider_storno_receipt"),
                    ledger_credit_proof=_PlainLr(str(ticket_id_or_request), PILOT_LEG1_BOOKMAKER, "LREF-PLAIN-1",
                        int(expected_refund_cents or 0), T0 + 5, "EUR", "ledger_refund", "credit", "storno_refund",
                        "refund_credit/v1", "fixture_final", CreditFinality.FINAL, T0 + 5),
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
                if advancing:
                    elapsed[0] = 8
                return {
                    "status": _AgTicket.CANCELLED,
                    "bookmaker": PILOT_LEG1_BOOKMAKER,
                    "ticket_id": str(ticket_id_or_request),
                    "observed_at": "2026-12-16T11:00:08Z",
                    "ledger_credit_proof": _PlainLr(str(ticket_id_or_request), PILOT_LEG1_BOOKMAKER, "LREF-Q-1", 700,
                        T0 + 8, "EUR", "ledger_refund", "credit", "storno_refund",
                        "refund_credit/v1", "fixture_final", CreditFinality.FINAL, T0 + 8),
                }

        ag = _AgFullAdapter()

        def guard_factory(tok: str) -> dict[str, Any]:
            guard_tokens.append(tok)
            return {"armed": True, "token": tok}

        with _tmp_root() as tmp:
            store = PilotStore(Path(tmp) / "s.sqlite3", env={PHASE_B_LIVE_EXECUTION_ENV: "1"}, clock=clock)
            journal = ExecutionJournal(Path(tmp) / "j.sqlite3")
            audit_store = PilotAuditStore(Path(tmp) / "audit", max_attempts=1)
            try:
                ledger, bridge = _test_ledger(tmp, clock)
                self.addCleanup(ledger.close)
                # Verify PilotEngine forwards pilot_guard_factory AND wraps kwarg-style adapter even though it defines bookmaker & query_ticket_status!
                na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER, submit_status=PilotSubmitStatus.REJECTED)
                eng = SimulatedEngine(
                    store,
                    journal,
                    audit_store,
                    fortuna_adapter=ag,
                    nike_adapter=na,
                    pilot_guard_factory=guard_factory,
                    ledger_bridge=bridge,
                    env={PHASE_B_LIVE_EXECUTION_ENV: "1"},
                    clock=clock,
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
                res = eng.execute_opportunity(_make_opp(), now_ts=T0, dispatch_claim=lambda at: at >= T0)
                if not advancing:
                    self.assertEqual(res.status, PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED)
                    self.assertFalse(res.storno_confirmed)
                    self.assertTrue(res.halt_triggered)
                    self.assertEqual(len(guard_tokens), 2)
                    self.assertEqual(cancel_seen["expected_refund_cents"], res.leg1_accepted_cents)
                    # The original scenario enters storno before Leg 2 submission.
                    self.assertEqual(len(na.submit_calls), 0)
                    return
                self.assertEqual(res.status, PilotAttemptStatus.STORNO_CONFIRMED)
                self.assertTrue(res.storno_confirmed)
                self.assertGreaterEqual(len(guard_tokens), 2)  # Leg 1 submit + storno guard
                self.assertEqual(cancel_seen["expected_refund_cents"], res.leg1_accepted_cents)
                self.assertEqual(cancel_seen["expected_stake_cents"], res.leg1_accepted_cents)
                self.assertEqual(cancel_seen["deadline"], T0 + 2 + 600)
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
                self.assertEqual(h_guest.status, PilotSessionStatus.NEEDS_ATTENTION)
                self.assertEqual(h_guest.attention_reason, "conflicting_session")

                h_lock = adapt_kwarg_adapter(_FlagAdapter({"logged_in": True, "status": "HEALTHY", "active_browser_lock": True, "vnc_login_active": False}), bookmaker=PILOT_LEG1_BOOKMAKER, clock=lambda: T0).check_session_health()
                self.assertFalse(h_lock.logged_in)
                self.assertEqual(h_lock.status, PilotSessionStatus.NEEDS_ATTENTION)
                self.assertEqual(h_lock.attention_reason, "active_browser_lock")

                # Verify AuditAttemptSession preserves before_png bytes + redacted dom_html + auto .active.lock / .audit.lock + ISO timestamps!
                s_a = audit_store.start_attempt(attempt_id="20261216-100000_locked01", started_at=T0 - 60)
                self.assertTrue((s_a.attempt_dir / ".active.lock").exists())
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

                # While s_a is active (before write_summary/close), enforce_retention MUST NOT evict it!
                s_b = audit_store.start_attempt(attempt_id="20261216-100001_locked02", started_at=T0 - 50)
                (s_b.attempt_dir / ".audit.lock").write_text("1", encoding="utf-8")
                s_b.write_summary({"mode": "DRY_RUN", "status": "DRY_RUN_COMPLETE", "started_at": T0 - 50})
                evicted_active = audit_store.enforce_retention()
                self.assertNotIn("20261216-100000_locked01", evicted_active)
                self.assertNotIn("20261216-100001_locked02", evicted_active)

                # Once s_a writes summary, .active.lock is released cleanly
                s_a.write_summary({"mode": "DRY_RUN", "status": "DRY_RUN_COMPLETE", "started_at": "2026-12-16T11:00:00Z", "finished_at": "2026-12-16T11:00:02Z"})
                self.assertFalse((s_a.attempt_dir / ".active.lock").exists())
                det = audit_store.read_attempt("20261216-100000_locked01")
                self.assertIsInstance(det["summary"]["started_at"], float)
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
                eng = SimulatedEngine(
                    store, journal, audit_store,
                    fortuna_adapter=fa, nike_adapter=na, kill_switch=ks,
                    ledger_bridge=_test_ledger(tmp, lambda: T0)[1],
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
        l1 = PilotLegInput(
            bookmaker=PILOT_LEG1_BOOKMAKER, price="2.15", outcome="over",
            fixture="f1", market_id="m1", selection_id="s1",
            confirmed_at=None, event_start_at=T0 + 3600, home="Slovan Bratislava", away="Spartak Trnava",
        )
        l2 = PilotLegInput(
            bookmaker=PILOT_LEG2_BOOKMAKER, price="2.10", outcome="under",
            fixture="f2", market_id="m2", selection_id="s2",
            confirmed_at=None, event_start_at=T0 + 3600, home="Slovan Bratislava", away="Spartak Trnava",
        )
        opp_missing_conf = PilotOpportunity(
            opportunity_id="opp-no-conf", sport="soccer", market="totals_2.5", legs=(l1, l2),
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

        # 1) A CAPPED receipt is not a full-fill guarantee, even at the requested amount.
        with _tmp_root() as tmp:
            now = [T0]

            class _SkewCappedEqAdapter(MockPilotAdapter):
                def submit_leg(self, request: Any, *, dry_run: bool = True, audit: Any = None) -> Any:
                    self.submit_calls.append((request, dry_run))
                    now[0] = request.submitted_at + 0.1
                    return PilotSubmitResult(
                        status=PilotSubmitStatus.CAPPED,
                        bookmaker=self._bookmaker,
                        observed_at=request.submitted_at + 0.1,
                        ticket_id=f"{'FT' if self._bookmaker == PILOT_LEG1_BOOKMAKER else 'NK'}-SKEW-1",
                        intent_id=request.intent_id,
                        accepted_cents=request.stake_cents,  # == planned!
                        accepted_odds=request.expected_odds,
                        accepted_at=request.submitted_at + 0.1,
                        fixture=request.fixture, market_id=request.market_id,
                        selection_id=request.selection_id, outcome=request.outcome,
                        storno_activated=True,
                        reason="capped_at_requested",
                    )

            fa = _SkewCappedEqAdapter(PILOT_LEG1_BOOKMAKER)
            na = _SkewCappedEqAdapter(PILOT_LEG2_BOOKMAKER)
            engine, store, journal, _, _, bt_ledger = _setup_live_engine(
                tmp, fortuna=fa, nike=na, now_ref=now, with_real_ledger_and_telegram=True
            )
            try:
                res = engine.execute_opportunity(_make_opp(), now_ts=T0)
                self.assertEqual(res.status, PilotAttemptStatus.STORNO_CONFIRMED)
                self.assertFalse(res.halt_triggered)
                self.assertFalse(na.submit_calls)
                self.assertEqual(len(fa.cancel_calls), 1)
                assert bt_ledger is not None
                with bt_ledger.locked() as db:
                    bt_journal.verify(db)
                ops = bt_ledger.read("operations", {})["items"]
                self.assertEqual([op["state"] for op in ops], ["fully_refunded"])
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
                        fixture="fx-f-101", market_id="mkt-f-1", selection_id="sel-f-1", outcome="over",
                        intent_id=f"pilot-{audit.attempt_id}:LEG1",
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


class TestRound2ReviewRegressions(unittest.TestCase):
    """Regression suite covering EVERY P0, P1, and P2 finding from AG-REVIEW (#41 & #44)."""

    def test_p0_1_three_way_and_non_exhaustive_markets_hard_blocked_even_with_allow_unverified(self) -> None:
        # 2-leg 3-way markets MUST be hard-blocked regardless of allow_unverified_pilot
        bad_cases = [
            ("soccer", "h2h", "home", "away", "three_way_market_not_exhaustive"),
            ("soccer", "1x2", "home", "away", "three_way_market_not_exhaustive"),
            ("soccer", "1h_h2h", "home", "away", "three_way_market_not_exhaustive"),
            ("soccer", "eh_-1.0", "home", "away", "three_way_market_not_exhaustive"),
            ("icehockey", "h2h", "home", "away", "three_way_market_not_exhaustive"),
            ("icehockey", "h2h_regtime", "home", "away", "three_way_market_not_exhaustive"),
            ("icehockey", "1x2", "home", "away", "three_way_market_not_exhaustive"),
            ("handball", "h2h", "home", "away", "three_way_market_not_exhaustive"),
            ("handball", "h2h_regtime", "home", "away", "three_way_market_not_exhaustive"),
            ("basketball", "h2h", "home", "away", "three_way_market_not_exhaustive"),
            ("basketball", "h2h_regtime", "home", "away", "three_way_market_not_exhaustive"),
            ("soccer", "totals_2.0", "over", "under", "non_half_line_not_exhaustive"),
            ("soccer", "ah_-1.0", "home", "away", "non_half_line_not_exhaustive"),
            ("soccer", "dc", "1X", "X2", "non_exhaustive_market_partition"),
            ("soccer", "dnb", "home", "away", "non_exhaustive_market_partition"),
            ("soccer", "x:h2h&totals_2.5", "home+over", "away+under", "non_exhaustive_market_partition"),
        ]
        for sport, market, o1, o2, expected_code in bad_cases:
            opp = _make_opp(sport=sport, market=market, leg1_outcome=o1, leg2_outcome=o2)
            for allow_unv in (False, True):
                dec = PilotGate.evaluate(opp, allow_unverified_pilot=allow_unv, max_stake_eur=15, now_ts=T0)
                self.assertFalse(dec.allowed, f"Expected hard-block for {(sport, market, allow_unv)}")
                self.assertIn(expected_code, dec.blocks, f"Expected {expected_code} in {dec.blocks} for {(sport, market)}")

        # Valid exhaustive 2-way partitions MUST pass!
        good_cases = [
            ("soccer", "totals_2.5", "over", "under", None, None),
            ("soccer", "btts", "yes", "no", None, None),
            ("soccer", "ah_-1.5", "home", "away", None, None),
            ("soccer", "oddeven", "odd", "even", None, None),
            ("soccer", "cross_home", "home", "X2", None, None),
            ("soccer", "h2h=home~dc=X2", "home", "X2", None, None),
            ("tennis", "h2h", "home", "away", None, None),
            (
                "icehockey",
                "h2h",
                "home",
                "away",
                {"family": "winner", "way": 2, "scope": "overtime", "ot": True},
                {"family": "winner", "way": 2, "scope": "overtime", "ot": True},
            ),
        ]
        for sport, market, o1, o2, s1, s2 in good_cases:
            opp = _make_opp(
                sport=sport,
                market=market,
                leg1_outcome=o1,
                leg2_outcome=o2,
                leg1_semantics=s1,
                leg2_semantics=s2,
            )
            dec = PilotGate.evaluate(opp, allow_unverified_pilot=False, dry_run=True, max_stake_eur=15, now_ts=T0)
            self.assertTrue(dec.allowed, f"Expected valid 2-way {(sport, market)} allowed, got blocks={dec.blocks}")
            live = PilotGate.evaluate(opp, allow_unverified_pilot=False, max_stake_eur=15, now_ts=T0)
            self.assertFalse(live.allowed)
            if market != "totals_2.5":
                self.assertEqual(live.blocks, ("settlement_proof_missing",))

    def test_p0_2_direct_semantics_comparison_with_and_without_type_id_and_crossot_and_postponement(self) -> None:
        # 1) icehockey crossot_home -> hard-blocked settlement_incompatible (with & without type_id)
        for tid in ("", "tid-1"):
            opp_crossot = _make_opp(
                sport="icehockey",
                market="crossot_home",
                leg1_outcome="home",
                leg2_outcome="X2",
                leg1_type_id=tid,
                leg2_type_id=tid,
            )
            dec = PilotGate.evaluate(opp_crossot, allow_unverified_pilot=True, max_stake_eur=15, now_ts=T0)
            self.assertFalse(dec.allowed)
            self.assertIn("settlement_incompatible", dec.blocks)

        # 2) icehockey {period:ft, ot:False} vs {period:ot, ot:True} (with & without type_id)
        for tid in ("", "tid-2"):
            opp_rt_ot = _make_opp(
                sport="icehockey",
                market="totals_5.5",
                leg1_outcome="over",
                leg2_outcome="under",
                leg1_semantics={"period": "ft", "ot": False},
                leg2_semantics={"period": "ot", "ot": True},
                leg1_type_id=tid,
                leg2_type_id=tid,
            )
            dec = PilotGate.evaluate(opp_rt_ot, allow_unverified_pilot=True, max_stake_eur=15, now_ts=T0)
            self.assertFalse(dec.allowed)
            self.assertIn("settlement_incompatible", dec.blocks)

        # 3) totals 2.5 vs 3.5 (with & without type_id)
        for tid in ("", "tid-3"):
            opp_tot_line = _make_opp(
                sport="soccer",
                market="totals_2.5",
                leg1_outcome="over",
                leg2_outcome="under",
                leg1_semantics={"family": "totals", "line": 2.5},
                leg2_semantics={"family": "totals", "line": 3.5},
                leg1_type_id=tid,
                leg2_type_id=tid,
            )
            dec = PilotGate.evaluate(opp_tot_line, allow_unverified_pilot=True, max_stake_eur=15, now_ts=T0)
            self.assertFalse(dec.allowed)
            self.assertIn("settlement_incompatible", dec.blocks)

        # 4) AH -1.5 vs AH +2.5 (with & without type_id)
        for tid in ("", "tid-4"):
            opp_ah_line = _make_opp(
                sport="soccer",
                market="ah_-1.5",
                leg1_outcome="home",
                leg2_outcome="away",
                leg1_semantics={"family": "ah", "handicap": -1.5},
                leg2_semantics={"family": "ah", "handicap": 2.5},
                leg1_type_id=tid,
                leg2_type_id=tid,
            )
            dec = PilotGate.evaluate(opp_ah_line, allow_unverified_pilot=True, max_stake_eur=15, now_ts=T0)
            self.assertFalse(dec.allowed)
            self.assertIn("settlement_incompatible", dec.blocks)

        # 5) postponement=incompatible (via semantics AND via settlement_tiers) + push/void/unit conflicts
        for kw in (
            {"leg1_semantics": {"postponement": "incompatible"}, "leg2_semantics": {"postponement": "24h"}},
            {"settlement_tiers": {"completed": "verified", "postponement": "incompatible"}},
            {"leg1_semantics": {"push": "refund"}, "leg2_semantics": {"push": "loss"}},
            {"leg1_semantics": {"unit": "goals"}, "leg2_semantics": {"unit": "corners"}},
            {"leg1_semantics": {"family": "totals"}, "leg2_semantics": {"family": "btts"}},
        ):
            dec = PilotGate.evaluate(_make_opp(**kw), allow_unverified_pilot=True, max_stake_eur=15, now_ts=T0)
            self.assertFalse(dec.allowed, f"Expected settlement_incompatible for {kw}")
            self.assertIn("settlement_incompatible", dec.blocks)

    def test_p0_3_swapped_orientation_and_outcome_synonyms_hard_blocked(self) -> None:
        # 1) Fortuna (Slovan-Trnava, outcome="home") + Nike (Trnava-Slovan, outcome="away") -> BOTH back Slovan!
        for sport, market in (("tennis", "h2h"), ("soccer", "ah_-1.5")):
            opp_same_swapped = _make_opp(
                sport=sport,
                market=market,
                leg1_home="Slovan Bratislava",
                leg1_away="Spartak Trnava",
                leg2_home="Spartak Trnava",
                leg2_away="Slovan Bratislava",
                leg1_outcome="home",
                leg2_outcome="away",
            )
            dec = PilotGate.evaluate(opp_same_swapped, allow_unverified_pilot=True, max_stake_eur=15, now_ts=T0)
            self.assertFalse(dec.allowed)
            self.assertIn("same_outcome_not_hedge", dec.blocks)

        # 2) Outcome synonyms: Fortuna "1" + Nike "home" -> same side -> hard-blocked!
        opp_syn_h2h = _make_opp(sport="tennis", market="h2h", leg1_outcome="1", leg2_outcome="home")
        dec_syn = PilotGate.evaluate(opp_syn_h2h, allow_unverified_pilot=True, max_stake_eur=15, now_ts=T0)
        self.assertFalse(dec_syn.allowed)
        self.assertIn("same_outcome_not_hedge", dec_syn.blocks)

        opp_syn_ou = _make_opp(sport="soccer", market="totals_2.5", leg1_outcome="o", leg2_outcome="over")
        dec_ou = PilotGate.evaluate(opp_syn_ou, allow_unverified_pilot=True, max_stake_eur=15, now_ts=T0)
        self.assertFalse(dec_ou.allowed)
        self.assertIn("same_outcome_not_hedge", dec_ou.blocks)

        # 3) Valid swapped cross_home: Fortuna (Slovan-Trnava, "home") + Nike (Trnava-Slovan, "1X") -> true hedge!
        opp_swap_cross_ok = _make_opp(
            sport="soccer",
            market="cross_home",
            leg1_home="Slovan Bratislava",
            leg1_away="Spartak Trnava",
            leg2_home="Spartak Trnava",
            leg2_away="Slovan Bratislava",
            leg1_outcome="1",
            leg2_outcome="1x",
        )
        self.assertTrue(PilotGate.evaluate(opp_swap_cross_ok, dry_run=True, allow_unverified_pilot=False, max_stake_eur=15, now_ts=T0).allowed)
        self.assertEqual(PilotGate.evaluate(opp_swap_cross_ok, allow_unverified_pilot=False, max_stake_eur=15, now_ts=T0).blocks,
                         ("settlement_proof_missing",))

        # 4) #48 AH sign/swapped edge cases:
        # 4a) Swapped AH double-loss (-1.5 & -1.5 on opposing teams) -> HARD-BLOCKED!
        opp_ah_swap_dbl = _make_opp(
            sport="soccer",
            market="ah_-1.5",
            leg1_home="Slovan Bratislava",
            leg1_away="Spartak Trnava",
            leg2_home="Spartak Trnava",
            leg2_away="Slovan Bratislava",
            leg1_outcome="home",
            leg2_outcome="home",
            leg1_semantics={"family": "ah", "handicap": -1.5},
            leg2_semantics={"family": "ah", "handicap": -1.5},
        )
        d_ah_dbl = PilotGate.evaluate(opp_ah_swap_dbl, allow_unverified_pilot=True, max_stake_eur=15, now_ts=T0)
        self.assertFalse(d_ah_dbl.allowed)
        self.assertIn("settlement_incompatible", d_ah_dbl.blocks)
        self.assertIn("swapped_handicap_sign_unverified", d_ah_dbl.blocks)

        # 4b) Unswapped AH o2=="home" sign mismatch (away -1.5 + home +1.5 on ah_-1.5) -> HARD-BLOCKED!
        opp_ah_o2_bad = _make_opp(
            sport="soccer",
            market="ah_-1.5",
            leg1_outcome="away",
            leg2_outcome="home",
            leg1_semantics={"family": "ah", "handicap": -1.5},
            leg2_semantics={"family": "ah", "handicap": 1.5},
        )
        d_ah_o2 = PilotGate.evaluate(opp_ah_o2_bad, allow_unverified_pilot=True, max_stake_eur=15, now_ts=T0)
        self.assertFalse(d_ah_o2.allowed)
        self.assertIn("settlement_incompatible", d_ah_o2.blocks)

        # 4c) Swapped AH without semantics line proof -> HARD-BLOCKED!
        opp_ah_swap_noproof = _make_opp(
            sport="soccer",
            market="ah_-1.5",
            leg1_home="Slovan Bratislava",
            leg1_away="Spartak Trnava",
            leg2_home="Spartak Trnava",
            leg2_away="Slovan Bratislava",
            leg1_outcome="home",
            leg2_outcome="home",
        )
        d_ah_np = PilotGate.evaluate(opp_ah_swap_noproof, allow_unverified_pilot=True, max_stake_eur=15, now_ts=T0)
        self.assertFalse(d_ah_np.allowed)
        self.assertIn("swapped_handicap_sign_unverified", d_ah_np.blocks)

        # 4d) Valid swapped AH (Slovan-Trnava home -1.5 + Trnava-Slovan home +1.5) -> ALLOWED!
        opp_ah_swap_ok = _make_opp(
            sport="soccer",
            market="ah_-1.5",
            leg1_home="Slovan Bratislava",
            leg1_away="Spartak Trnava",
            leg2_home="Spartak Trnava",
            leg2_away="Slovan Bratislava",
            leg1_outcome="home",
            leg2_outcome="home",
            leg1_semantics={"family": "ah", "handicap": -1.5},
            leg2_semantics={"family": "ah", "handicap": 1.5},
        )
        self.assertTrue(PilotGate.evaluate(opp_ah_swap_ok, dry_run=True, allow_unverified_pilot=False, max_stake_eur=15, now_ts=T0).allowed)
        self.assertEqual(PilotGate.evaluate(opp_ah_swap_ok, allow_unverified_pilot=False, max_stake_eur=15, now_ts=T0).blocks,
                         ("settlement_proof_missing",))

    def test_p0_4_identity_mandatory_and_team_collision_and_blank_teams_hard_blocked(self) -> None:
        # 1a) identity_verified=False MUST remain blocked when allow_unverified_pilot=False (0 adapter calls)
        with _tmp_root() as tmp:
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER)
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
            engine, store, journal, _, _, _ = _setup_live_engine(
                tmp, fortuna=fa, nike=na, allow_unverified=False, arm_live=True
            )
            try:
                opp_unv_id = _make_opp(identity_verified=False, identity_status="diagnostic")
                res = engine.execute_opportunity(opp_unv_id, now_ts=T0)
                self.assertFalse(res.allowed)
                self.assertIn("identity_unverified", res.blocks)
                self.assertEqual(len(fa.prepare_calls), 0)
                self.assertEqual(len(fa.submit_calls), 0)
            finally:
                store.close()
                journal.close()

        # 1b) R35: LIVE never honours allow_unverified_pilot — diagnostic identity and
        # unverified settlement are stopped at the gate with 0 adapter calls, even with the
        # option armed (the override is DRY-RUN only now).
        with _tmp_root() as tmp:
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER)
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
            engine, store, journal, _, _, _ = _setup_live_engine(
                tmp, fortuna=fa, nike=na, allow_unverified=True, arm_live=True
            )
            try:
                opp_diag = _make_opp(
                    sport="volleyball",
                    market="h2h",
                    home="GKS Katowice",
                    away="Kedzierzyn Kozle",
                    leg1_home="GKS Katowice",
                    leg1_away="Kedzierzyn Kozle",
                    leg2_home="GKS Katowice",
                    leg2_away="Kedzierzyn-Kozle",
                    leg1_outcome="home",
                    leg2_outcome="away",
                    price1="2.40",
                    price2="1.78",
                    settlement="unverified",
                    settlement_completed="unverified",
                    identity_verified=False,
                    identity_status="diagnostic",
                )
                res = engine.execute_opportunity(opp_diag, now_ts=T0)
                self.assertFalse(res.allowed)
                self.assertIn("identity_unverified", res.blocks)
                self.assertIn("settlement_unverified", res.blocks)
                self.assertEqual(len(fa.prepare_calls), 0)
                self.assertEqual(len(fa.submit_calls) + len(na.submit_calls), 0)
            finally:
                store.close()
                journal.close()

        # 2) Single-token collisions MUST be rejected
        collision_pairs = [
            ("Manchester United", "Liverpool", "Manchester City", "Liverpool"),
            ("Slovan Bratislava", "Spartak Trnava", "Slovan Liberec", "Spartak Trnava"),
            ("Real Madrid", "Barcelona", "Real Sociedad", "Barcelona"),
            ("Atletico Madrid", "Barcelona", "Real Madrid", "Barcelona"),
            ("AC Milan", "Juventus", "Inter Milan", "Juventus"),
        ]
        for h1, a1, h2, a2 in collision_pairs:
            opp = _make_opp(home=h1, away=a1, leg1_home=h1, leg1_away=a1, leg2_home=h2, leg2_away=a2)
            dec = PilotGate.evaluate(opp, allow_unverified_pilot=True, max_stake_eur=15, now_ts=T0)
            self.assertFalse(dec.allowed, f"Expected collision block for {h1!r} vs {h2!r}")
            self.assertIn("identity_team_mismatch", dec.blocks)

        # 3) Blank / missing leg team names MUST be rejected
        opp_blank = _make_opp(leg1_home="", leg1_away="", leg1_event_name="", leg2_home="", leg2_away="", leg2_event_name="")
        dec_blank = PilotGate.evaluate(opp_blank, allow_unverified_pilot=True, max_stake_eur=15, now_ts=T0)
        self.assertFalse(dec_blank.allowed)
        self.assertIn("identity_missing_leg_teams", dec_blank.blocks)

    def test_p0_5_leg2_recalc_reprepare_and_kwarg_wrapper_native_ids_and_stake_mismatch_fail_closed(self) -> None:
        # 1) Shifted Leg 2 live odds changing recalculated stake -> single re-prepare -> updated stake_eur submitted cleanly!
        with _tmp_root() as tmp:
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER)

            class _ShiftedOddsNikeAdapter(MockPilotAdapter):
                def prepare_leg(self, request: Any, *, audit: Any = None) -> PilotPrepareResult:
                    self.prepare_calls.append(request)
                    obs = request.requested_at + 0.1
                    # Call #1: odds jumped 2.10 -> 2.50 (recalc changes Leg 2 stake from 700c -> 600c!)
                    # Call #2 (re-prepare): confirms READY at 2.50 with updated 600c stake
                    is_first = len(self.prepare_calls) == 1
                    return PilotPrepareResult(
                        status=PrepareStatus.ODDS_SHIFTED if is_first else PrepareStatus.READY,
                        bookmaker=self._bookmaker,
                        observed_at=obs,
                        live_odds=Decimal("2.50"),
                        selection_open=True,
                        prepare_token=f"tok-nike-{len(self.prepare_calls)}",
                        metadata={"prepared_stake_cents": request.stake_cents},
                        reason="odds_shifted" if is_first else "ready_after_reprepare",
                    )

            na = _ShiftedOddsNikeAdapter(PILOT_LEG2_BOOKMAKER)
            engine, store, journal, _, _, bt_ledger = _setup_live_engine(
                tmp, fortuna=fa, nike=na, with_real_ledger_and_telegram=True
            )
            try:
                res = engine.execute_opportunity(_make_opp(price1="2.15", price2="2.10"), now_ts=T0)
                self.assertEqual(res.status, PilotAttemptStatus.HEDGED)
                self.assertEqual(len(na.prepare_calls), 2)
                self.assertNotEqual(na.prepare_calls[0].stake_cents, na.prepare_calls[1].stake_cents)
                self.assertEqual(len(na.submit_calls), 1)
                self.assertEqual(na.submit_calls[0][0].stake_cents, na.prepare_calls[1].stake_cents)
                self.assertEqual(na.submit_calls[0][0].prepare_token, "tok-nike-2")
                self.assertGreater(int(res.guaranteed_net_cents or 0), 0)
            finally:
                store.close()
                journal.close()
                if bt_ledger is not None:
                    bt_ledger.close()

        # 2) If re-prepare returns mismatched prepared_stake_cents -> 0 Leg 2 submits, routes cleanly to FortunaSK online storno!
        with _tmp_root() as tmp:
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER, cancel_mode="valid_dual_proof")

            now = [T0]

            class _MismatchStakeNikeAdapter(MockPilotAdapter):
                def prepare_leg(self, request: Any, *, audit: Any = None) -> PilotPrepareResult:
                    self.prepare_calls.append(request)
                    now[0] = request.requested_at + 0.1
                    return PilotPrepareResult(
                        status=PrepareStatus.READY,
                        bookmaker=self._bookmaker,
                        observed_at=request.requested_at + 0.1,
                        live_odds=Decimal("2.50"),
                        selection_open=True,
                        prepare_token=f"tok-bad-{len(self.prepare_calls)}",
                        metadata={"prepared_stake_cents": 900},  # wrong DOM betslip stake!
                        reason="wrong_dom_stake",
                    )

            na = _MismatchStakeNikeAdapter(PILOT_LEG2_BOOKMAKER)
            engine, store, journal, _, _, ledger = _setup_live_engine(
                tmp, fortuna=fa, nike=na, now_ref=now, with_real_ledger_and_telegram=True
            )
            self.addCleanup(ledger.close)
            try:
                res = engine.execute_opportunity(_make_opp(price1="2.15", price2="2.10"), now_ts=T0)
                self.assertEqual(res.status, PilotAttemptStatus.STORNO_CONFIRMED)
                self.assertTrue(res.storno_confirmed)
                self.assertEqual(len(na.submit_calls), 0)
            finally:
                store.close()
                journal.close()

        # 3) KwargPilotAdapterWrapper forwards selection_id, market_id, event_name, expected_odds AND fails closed on stake mismatch!
        seen_prep_kwargs: dict[str, Any] = {}
        inner_submits: list[dict[str, Any]] = []

        class _KwargInspectAdapter:
            adapter_name = "kwarg_inspect"
            is_offline_mock = True

            def prepare_leg(
                self,
                *,
                match_url: Any,
                market: Any,
                selection: Any,
                stake_eur: int,
                min_acceptable_odds: Any,
                expected_odds: Any = None,
                selection_id: str | None = None,
                market_id: str | None = None,
                event_name: str | None = None,
                fixture: str | None = None,
                outcome: str | None = None,
                audit: Any = None,
            ) -> dict[str, Any]:
                seen_prep_kwargs.update(
                    {
                        "stake_eur": stake_eur,
                        "expected_odds": expected_odds,
                        "selection_id": selection_id,
                        "market_id": market_id,
                        "event_name": event_name,
                        "fixture": fixture,
                        "outcome": outcome,
                    }
                )
                return {"status": "READY", "live_odds": "2.10", "stake_eur": stake_eur, "prepare_token": "tok-kw-1"}

            def submit_leg(self, *, prepared_leg: Any, stake_eur: int, dry_run: bool = True) -> dict[str, Any]:
                inner_submits.append({"stake_eur": stake_eur, "dry_run": dry_run})
                return {"status": "DRY_RUN_STOPPED"}

        wrapped = adapt_kwarg_adapter(_KwargInspectAdapter(), bookmaker=PILOT_LEG2_BOOKMAKER, clock=lambda: T0)
        from surebet.execution.adapter import LegRole
        from surebet.execution.pilot_contracts import PilotPrepareRequest, PilotSubmitRequest

        prep_res = wrapped.prepare_leg(
            PilotPrepareRequest(
                attempt_id="att-1",
                execution_id="exec-1",
                command_id="cmd-1",
                leg_role=LegRole.LEG2,
                bookmaker=PILOT_LEG2_BOOKMAKER,
                stake_cents=700,
                expected_odds=Decimal("2.10"),
                requested_at=T0,
                match_name="Slovan - Trnava",
                market="totals_2.5",
                selection="over",
                outcome="over",
                fixture="fx-1",
                market_id="mkt-99",
                selection_id="sel-77",
            )
        )
        self.assertEqual(seen_prep_kwargs["selection_id"], "sel-77")
        self.assertEqual(seen_prep_kwargs["market_id"], "mkt-99")
        self.assertEqual(seen_prep_kwargs["event_name"], "Slovan - Trnava")
        self.assertEqual(seen_prep_kwargs["expected_odds"], Decimal("2.10"))
        self.assertEqual(prep_res.metadata.get("prepared_stake_cents"), 700)

        with self.assertRaises(PilotPreconditionError) as ctx:
            wrapped.submit_leg(
                PilotSubmitRequest(
                    attempt_id="att-1",
                    execution_id="exec-1",
                    intent_id="int-1",
                    command_id="cmd-2",
                    leg_role=LegRole.LEG2,
                    bookmaker=PILOT_LEG2_BOOKMAKER,
                    stake_cents=600,  # != prepared 700c!
                    expected_odds=Decimal("2.10"),
                    submitted_at=T0,
                    prepare_token=prep_res.prepare_token,
                ),
                dry_run=True,
            )
        self.assertEqual(ctx.exception.code, "prepared_stake_mismatch")
        self.assertEqual(len(inner_submits), 0)

    def test_p1_1_freshness_policy_enforced_in_pilot_gate_before_dry_run_or_adapters(self) -> None:
        self.enterContext(lab_rules())
        # 1) 600s-stale odds fail directly in PilotGate BEFORE dry-run / check_session_health / prepare_leg!
        with _tmp_root() as tmp:
            health_called = [0]

            class _CountingHealthAdapter(MockPilotAdapter):
                def check_session_health(self, *, timeout_sec: float = 15.0) -> SessionHealthResult:
                    health_called[0] += 1
                    return super().check_session_health(timeout_sec=timeout_sec)

            fa = _CountingHealthAdapter(PILOT_LEG1_BOOKMAKER)
            na = _CountingHealthAdapter(PILOT_LEG2_BOOKMAKER)
            engine, store, journal, _, _, _ = _setup_live_engine(tmp, fortuna=fa, nike=na, arm_live=True)
            try:
                opp_stale = _make_opp(leg1_confirmed_at=T0 - 600.0, leg2_confirmed_at=T0 - 600.0, now_ts=T0)
                res = engine.execute_opportunity(opp_stale, now_ts=T0)
                self.assertFalse(res.allowed)
                self.assertIn("freshness_stale", res.blocks)
                self.assertEqual(health_called[0], 0)
                self.assertEqual(len(fa.prepare_calls), 0)
                # Also blocked in DRY_RUN before any adapter calls
                engine.update_config({"mode": "dry_run"}, now_ts=T0)
                res_dry = engine.execute_opportunity(opp_stale, now_ts=T0)
                self.assertFalse(res_dry.allowed)
                self.assertIn("freshness_stale", res_dry.blocks)
                self.assertEqual(len(fa.prepare_calls), 0)
            finally:
                store.close()
                journal.close()

        # 2) ROI >= 10% (2.30 x 2.30 -> 15% ROI) requires <= 15s age
        opp_hi10_stale = _make_opp(price1="2.30", price2="2.30", leg1_confirmed_at=T0 - 20.0, leg2_confirmed_at=T0 - 5.0, now_ts=T0)
        d10_bad = PilotGate.evaluate(opp_hi10_stale, allow_unverified_pilot=False, max_stake_eur=15, now_ts=T0)
        self.assertFalse(d10_bad.allowed)
        self.assertIn("freshness_stale_high_profit", d10_bad.blocks)

        opp_hi10_ok = _make_opp(price1="2.30", price2="2.30", leg1_confirmed_at=T0 - 10.0, leg2_confirmed_at=T0 - 10.0, now_ts=T0)
        self.assertTrue(PilotGate.evaluate(opp_hi10_ok, allow_unverified_pilot=False, max_stake_eur=15, now_ts=T0).allowed)

        # 3) ROI >= 20% (2.50 x 2.50 -> 25% ROI) requires <= 15s AND strictly post-detection (confirmed_at > detected_at)
        opp_hi20_no_reconf = _make_opp(
            price1="2.50", price2="2.50", detected_at=T0 - 2.0, leg1_confirmed_at=T0 - 2.0, leg2_confirmed_at=T0 - 1.0, now_ts=T0
        )
        d20_bad = PilotGate.evaluate(opp_hi20_no_reconf, allow_unverified_pilot=False, max_stake_eur=15, now_ts=T0)
        self.assertFalse(d20_bad.allowed)
        self.assertIn("freshness_reconfirmation_required", d20_bad.blocks)

        opp_hi20_ok = _make_opp(
            price1="2.50", price2="2.50", detected_at=T0 - 5.0, leg1_confirmed_at=T0 - 2.0, leg2_confirmed_at=T0 - 1.0, now_ts=T0
        )
        self.assertTrue(PilotGate.evaluate(opp_hi20_ok, allow_unverified_pilot=False, max_stake_eur=15, now_ts=T0).allowed)

        # 4) Clock-ahead confirmed_at > now + 5s -> blocked
        opp_ahead = _make_opp(leg1_confirmed_at=T0 + 10.0, leg2_confirmed_at=T0 - 1.0, now_ts=T0)
        d_ahead = PilotGate.evaluate(opp_ahead, allow_unverified_pilot=False, max_stake_eur=15, now_ts=T0)
        self.assertFalse(d_ahead.allowed)
        self.assertIn("freshness_clock_ahead", d_ahead.blocks)

    def test_p1_2_split_minor_cents_and_eur_to_cents_parsers(self) -> None:
        self.assertEqual(_parse_eur_to_cents(5), 500)
        self.assertEqual(_parse_eur_to_cents("5000"), 500000)
        self.assertEqual(_parse_eur_to_cents("12,50 €"), 1250)
        self.assertEqual(_parse_eur_to_cents("1\xa0250,50 EUR"), 125050)
        self.assertEqual(_parse_minor_cents(5000), 5000)
        self.assertEqual(_parse_minor_cents("5000"), 5000)
        self.assertIsNone(_parse_minor_cents(5.0))
        self.assertIsNone(_parse_minor_cents("5.00"))
        self.assertIsNone(_parse_minor_cents(Decimal("500")))

    def test_p1_3_urgent_stop_alerts_include_both_fortuna_and_nike_ticket_ids(self) -> None:
        # 1) LEG2_UNHEDGED_PARTIAL -> Telegram STOP alert carries BOTH Fortuna Leg 1 AND Nike Leg 2 Ticket IDs
        with _tmp_root() as tmp:
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER)
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER, submit_status=PilotSubmitStatus.CAPPED, submit_accepted_cents=100)
            engine, store, journal, _, msgs, bt_ledger = _setup_live_engine(
                tmp, fortuna=fa, nike=na, with_real_ledger_and_telegram=True
            )
            try:
                res = engine.execute_opportunity(_make_opp(), now_ts=T0)
                self.assertEqual(res.anomaly_code, PilotAnomalyCode.LEG2_UNHEDGED_PARTIAL)
                assert res.leg1_ticket_id and res.leg2_ticket_id
                stop_msg = msgs[-1]
                self.assertIn("Fortuna", stop_msg)
                self.assertIn("Niké", stop_msg)
                self.assertIn(res.leg1_ticket_id, stop_msg)
                self.assertIn(res.leg2_ticket_id, stop_msg)
            finally:
                store.close()
                journal.close()
                if bt_ledger is not None:
                    bt_ledger.close()

        # 2) LEG2_UNCERTAIN (with NikeSK LOGGED_OUT) -> Telegram STOP alert labels Fortuna Leg 1 Ticket ID AND Niké Leg 2
        #    AND marks NikeSK (not FortunaSK) as logged_out in PilotStore!
        with _tmp_root() as tmp:
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER)

            class _UncertainNikeLogoutAdapter(MockPilotAdapter):
                def submit_leg(self, request: Any, *, dry_run: bool = True, audit: Any = None) -> PilotSubmitResult:
                    self.submit_calls.append((request, dry_run))
                    return PilotSubmitResult(
                        status=PilotSubmitStatus.UNCERTAIN,
                        bookmaker=self._bookmaker,
                        observed_at=request.submitted_at + 0.1,
                        ticket_id="NK-UNC-777",
                        anomaly_code=PilotAnomalyCode.LOGGED_OUT,
                        reason="nike_session_dropped_mid_submit",
                    )

            na = _UncertainNikeLogoutAdapter(PILOT_LEG2_BOOKMAKER)
            engine, store, journal, _, msgs, bt_ledger = _setup_live_engine(
                tmp, fortuna=fa, nike=na, with_real_ledger_and_telegram=True
            )
            try:
                res = engine.execute_opportunity(_make_opp(), now_ts=T0)
                self.assertEqual(res.status, PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED)
                assert res.leg1_ticket_id
                stop_msg = msgs[-1]
                self.assertIn(res.leg1_ticket_id, stop_msg)
                self.assertIn("NK-UNC-777", stop_msg)
                self.assertIn("Fortuna", stop_msg)
                self.assertIn("Niké", stop_msg)
                st = engine.get_status(now_ts=T0)
                self.assertTrue(st["sessions"]["FortunaSK"]["logged_in"])
                self.assertFalse(st["sessions"]["NikeSK"]["logged_in"])
            finally:
                store.close()
                journal.close()
                if bt_ledger is not None:
                    bt_ledger.close()

    def test_p1_4_p1_5_p1_6_p1_7_and_p2_hardening_and_red_ring_audit_parity(self) -> None:
        import stat as stat_mod
        import struct
        import zlib
        from surebet.execution.adapter import CancelTicketRequest
        from surebet.execution.pilot_audit import _png_chunk

        # P1-4: Raw JWT & HTML data-test / data-atid / data-testid secret input redaction
        raw_jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJ1c2VyMTIzNDU2In0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
        for raw, secret in (
            (f"Bearerless jwt={raw_jwt} leaked", "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"),
            ('<input data-test="password-input" value="DomPassSecret42">', "DomPassSecret42"),
            ('<input data-atid="login-token" value="AtidSecret99">', "AtidSecret99"),
            ('<input value="RevOrderSecret7" data-testid="otp-secret">', "RevOrderSecret7"),
        ):
            clean = sanitize_pilot_text(raw)
            self.assertNotIn(secret, clean, f"Leaked {secret!r} in {clean!r}")

        # P1-5 + #44 + P2 (pilot_audit): 0600 .active.lock + red-ring *_marked.png rendering + mark_click/marker_source
        with _tmp_root() as tmp:
            audit_store = PilotAuditStore(Path(tmp) / "audit", max_attempts=0, max_total_bytes=1)
            sess = audit_store.start_attempt(attempt_id="20261216-120000_ring0001", started_at=T0)
            lock_path = sess.attempt_dir / ".active.lock"
            self.assertTrue(lock_path.exists())
            self.assertEqual(stat_mod.S_IMODE(lock_path.stat().st_mode), 0o600)

            # Build a clean 40x40 blue RGB PNG in pure stdlib
            w, h = 40, 40
            raw_rows = bytearray()
            for _ in range(h):
                raw_rows.append(0)
                raw_rows.extend(b"\x10\x20\xd0" * w)
            blue_png = (
                PNG_MAGIC
                + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
                + _png_chunk(b"IDAT", zlib.compress(bytes(raw_rows)))
                + _png_chunk(b"IEND", b"")
            )
            step = sess.record_step(
                bookmaker=PILOT_LEG1_BOOKMAKER,
                state="LEG1_SUBMITTING",
                action="click_submit",
                outcome="clicked",
                before_png=blue_png,
                click_xy=(20, 20),
                mark_click=True,
                marker_source="before",
                ts=T0 + 1.5,
            )
            self.assertEqual(step["mark_click"], True)
            self.assertEqual(step["marker_source"], "before")
            self.assertIsNotNone(step["before_screenshot"])
            self.assertIsNotNone(step["marked_screenshot"])
            marked_bytes = audit_store.read_screenshot_bytes("20261216-120000_ring0001", step["marked_screenshot"])
            self.assertTrue(marked_bytes.startswith(PNG_MAGIC))
            self.assertNotEqual(marked_bytes, blue_png)
            # Decode marked PNG and verify bright red (255, 32, 32) click center & ring!
            idat_start = marked_bytes.index(b"IDAT")
            idat_len = struct.unpack(">I", marked_bytes[idat_start - 4 : idat_start])[0]
            dec_rows = zlib.decompress(marked_bytes[idat_start + 4 : idat_start + 4 + idat_len])
            center_off = 20 * (1 + w * 3) + 1 + 20 * 3
            self.assertEqual(tuple(dec_rows[center_off : center_off + 3]), (255, 32, 32))

            # Active locked attempt MUST NOT be deleted by enforce_retention
            evicted = audit_store.enforce_retention()
            self.assertEqual(evicted, [])
            self.assertTrue(sess.attempt_dir.exists())
            sess.write_summary({"mode": "DRY_RUN", "status": "DRY_RUN_COMPLETE", "started_at": T0})
            self.assertFalse(lock_path.exists())

        # P1-6: _preflight_live_sessions rejects needs_attention / login_active / anomaly_code / future checked_at
        for bad_kwargs in (
            {"needs_attention": True, "attention_reason": "captcha_warning"},
            {"login_active": True},
            {"anomaly_code": PilotAnomalyCode.ACCESS_DENIED_WAF},
            {"checked_at": T0 + 120.0},
        ):
            with _tmp_root() as tmp:
                fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER)

                class _WeirdHealthAdapter(MockPilotAdapter):
                    def check_session_health(self, *, timeout_sec: float = 15.0) -> SessionHealthResult:
                        kw = {
                            "bookmaker": self._bookmaker,
                            "status": PilotSessionStatus.LOGGED_IN,
                            "logged_in": True,
                            "checked_at": T0,
                            "balance_minor": 25000,
                        }
                        kw.update(bad_kwargs)
                        return SessionHealthResult(**kw)  # type: ignore[arg-type]

                na = _WeirdHealthAdapter(PILOT_LEG2_BOOKMAKER)
                engine, store, journal, _, _, _ = _setup_live_engine(tmp, fortuna=fa, nike=na)
                try:
                    res = engine.execute_opportunity(_make_opp(), now_ts=T0)
                    self.assertFalse(res.allowed, f"Expected preflight reject for {bad_kwargs}")
                    self.assertTrue(res.halt_triggered)
                    self.assertEqual(len(fa.submit_calls), 0)
                finally:
                    store.close()
                    journal.close()

        # P1-7 + P2 (PilotStore): persist custom VNC fields, clear on stop/logout, reject future checked_at, 0600 WAL/SHM
        with _tmp_root() as tmp:
            db_path = Path(tmp) / "pilot_vnc.sqlite3"
            store = PilotStore(db_path, env={PHASE_B_LIVE_EXECUTION_ENV: "1"}, clock=lambda: T0)
            try:
                store.update_session_state(
                    PILOT_LEG1_BOOKMAKER,
                    {
                        "status": "login_in_progress",
                        "logged_in": False,
                        "login_active": True,
                        "checked_at": T0,
                        "vnc": {
                            "bind": "127.0.0.1:5998",
                            "port": 5998,
                            "vnc_url": "vnc://127.0.0.1:5998",
                            "ssh_tunnel_cmd": "ssh -N -L 127.0.0.1:5998:127.0.0.1:5998 proxmox2",
                            "idle_timeout_sec": 180,
                            "started_at": T0,
                        },
                    },
                    now_ts=T0,
                )
                st1 = store.build_status(now_ts=T0)
                vnc_out = st1["sessions"]["FortunaSK"]["vnc"]
                self.assertEqual(vnc_out["port"], 5998)
                self.assertEqual(vnc_out["idle_timeout_sec"], 180)
                self.assertIn("5998", vnc_out["ssh_tunnel_cmd"])

                # Only a confirmed login-stop clears custom VNC settings.
                store.update_session_state(
                    PILOT_LEG1_BOOKMAKER,
                    {"status": "logged_out", "logged_in": False, "login_active": False, "checked_at": T0 + 1},
                    now_ts=T0 + 1, confirmed_vnc_stop=True,
                )
                vnc_cleared = store.build_status(now_ts=T0 + 1)["sessions"]["FortunaSK"]["vnc"]
                self.assertFalse(vnc_cleared["active"])
                self.assertIsNone(vnc_cleared["vnc_url"])
                self.assertIsNone(vnc_cleared["ssh_tunnel_cmd"])
                self.assertIsNone(vnc_cleared["started_at"])
                self.assertEqual(vnc_cleared["port"], 5999)
                self.assertEqual(vnc_cleared["idle_timeout_sec"], 300)

                # Future-skewed checked_at > now + 60s fails closed
                with self.assertRaises(PilotValidationError) as ctx_ts:
                    store.update_session_state(
                        PILOT_LEG1_BOOKMAKER,
                        {"status": "logged_in", "logged_in": True, "checked_at": T0 + 120.0},
                        now_ts=T0,
                    )
                self.assertEqual(ctx_ts.exception.code, "invalid_timestamp")

                # DB & WAL/SHM permissions 0600
                for suffix in ("", "-wal", "-shm"):
                    p = Path(f"{db_path}{suffix}")
                    if p.exists():
                        self.assertEqual(stat_mod.S_IMODE(p.stat().st_mode), 0o600, f"{p.name} perms not 0600")
            finally:
                store.close()

        # P2 (pilot_contracts): unique per-attempt storno arm token + case-insensitive env parsing
        arm_tokens: list[str] = []

        class _CancelTokenCaptureAdapter:
            adapter_name = "cancel_cap"
            is_offline_mock = True

            def cancel_leg_online(self, *, ticket_id: str, expected_refund_cents: int, pilot_guard: Any = None, dry_run: bool = True) -> dict[str, Any]:
                arm_tokens.append(str(pilot_guard))
                return {"status": "REJECTED", "reason": "mock"}

        w_cap = adapt_kwarg_adapter(
            _CancelTokenCaptureAdapter(),
            bookmaker=PILOT_LEG1_BOOKMAKER,
            clock=lambda: T0,
            pilot_guard_factory=lambda tok: tok,
        )
        for i in range(2):
            w_cap.cancel_leg_online(
                CancelTicketRequest(
                    execution_id=f"exec-st-{i}",
                    intent_id=f"int-{i}",
                    command_id=f"cmd-{i}",
                    bookmaker=PILOT_LEG1_BOOKMAKER,
                    ticket_id=f"FT-{i}",
                    expected_refund_cents=500,
                    accepted_at=T0,
                    requested_at=T0 + 1,
                ),
                dry_run=False,
            )
        self.assertEqual(len(arm_tokens), 2)
        self.assertNotEqual(arm_tokens[0], arm_tokens[1])
        self.assertIn("exec-st-0", arm_tokens[0])
        for truthy in ("1", "true", "TRUE", "Yes", "on", " ON "):
            self.assertTrue(is_pilot_env_live_allowed({PHASE_B_LIVE_EXECUTION_ENV: truthy}))
        for falsey in ("", "0", "false", "no", "off", "maybe"):
            self.assertFalse(is_pilot_env_live_allowed({PHASE_B_LIVE_EXECUTION_ENV: falsey}))

        # P2 (pilot_engine): known balance_minor < planned_leg_stake_cents aborts cleanly BEFORE Leg 1 submit!
        with _tmp_root() as tmp:
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER, balance_minor=300)  # 3 EUR < planned ~7 EUR!
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER, balance_minor=25000)
            engine, store, journal, _, _, _ = _setup_live_engine(tmp, fortuna=fa, nike=na)
            try:
                res = engine.execute_opportunity(_make_opp(), now_ts=T0)
                self.assertFalse(res.allowed)
                self.assertEqual(res.status, PilotAttemptStatus.ABORTED)
                self.assertIn("leg1_insufficient_balance", res.blocks)
                self.assertFalse(res.halt_triggered)
                self.assertEqual(len(fa.prepare_calls), 0)
                self.assertEqual(len(fa.submit_calls), 0)
                self.assertEqual(store.get_today_live_count(now_ts=T0), 0)
            finally:
                store.close()
                journal.close()

        # P2 (pilot_engine): midnight-straddling attempt reports today_cnt=1 (using started_at `now`), NOT 0!
        with _tmp_root() as tmp:
            t_before_mid = _ts_sk(2026, 12, 16, 23, 59, 59)
            now_box = [t_before_mid]

            class _SlowMidAdapter(MockPilotAdapter):
                def submit_leg(self, request: Any, *, dry_run: bool = True, audit: Any = None) -> PilotSubmitResult:
                    # Leg 2 finishes 3 seconds later -> 00:00:02 on 2026-12-17 Bratislava!
                    self.submit_calls.append((request, dry_run))
                    obs = request.submitted_at + 3.0
                    now_box[0] = max(now_box[0], obs)
                    return PilotSubmitResult(
                        status=PilotSubmitStatus.ACCEPTED,
                        bookmaker=self._bookmaker,
                        observed_at=obs,
                        ticket_id=f"{'FT' if self._bookmaker == PILOT_LEG1_BOOKMAKER else 'NK'}-MID-1",
                        intent_id=request.intent_id,
                        accepted_cents=request.stake_cents,
                        accepted_odds=request.expected_odds,
                        accepted_at=obs,
                        storno_activated=True,
                        fixture=request.fixture, market_id=request.market_id,
                        selection_id=request.selection_id, outcome=request.outcome,
                        reason="accepted",
                    )

            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER)
            na = _SlowMidAdapter(PILOT_LEG2_BOOKMAKER)
            from unittest.mock import patch

            # Seed before the store persists the 2026-12-16 window (cutoff 00:35 Bratislava).
            with patch("surebet.execution.pilot_store.secrets") as store_secrets:
                store_secrets.token_hex.return_value = "1" * 32
                engine, store, journal, _, msgs, bt_ledger = _setup_live_engine(
                    tmp, fortuna=fa, nike=na, now_ref=now_box, with_real_ledger_and_telegram=True
                )
            try:
                for ts in (t_before_mid, t_before_mid + 3):
                    hours = store.get_active_hours_state(now_ts=ts)
                    self.assertTrue(hours["enabled"])
                    self.assertTrue(hours["in_window"])
                res = engine.execute_opportunity(_make_opp(now_ts=t_before_mid), now_ts=t_before_mid)
                self.assertEqual(res.status, PilotAttemptStatus.HEDGED)
                # Alert #2 MUST report "1 / 5" (the attempt's reserved Bratislava day), NOT "0 / 5"!
                self.assertIn("1 / 5", msgs[-1])
            finally:
                store.close()
                journal.close()
                if bt_ledger is not None:
                    bt_ledger.close()

    def test_leg2_reprepare_uses_recalculated_stake_and_none_checked_at_preflight(self) -> None:
        # 1) A bounded Leg 2 re-prepare submits the recalculated stake. Removing our first leg is the broker's job.
        with _tmp_root() as tmp:
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER)
            nike_prep_stakes: list[int] = []
            nike_submits: list[int] = []

            class _KwargNikeBetslipAdapter:
                adapter_name = "nike_kwarg_betslip_sim"
                is_offline_mock = True
                receipt_binding_verified = True

                def __init__(self) -> None:
                    self._call_idx = 0

                def check_session_health(self) -> dict[str, Any]:
                    return {"logged_in": True, "status": "HEALTHY", "balance_cents": 25000, "checked_at": T0}

                def prepare_leg(
                    self,
                    *,
                    match_url: Any,
                    market: Any,
                    selection: Any,
                    stake_eur: int,
                    min_acceptable_odds: Any,
                    expected_odds: Any = None,
                    selection_id: str | None = None,
                    market_id: str | None = None,
                    event_name: str | None = None,
                    audit: Any = None,
                ) -> dict[str, Any]:
                    self._call_idx += 1
                    nike_prep_stakes.append(stake_eur)
                    is_first = self._call_idx == 1
                    return {
                        "status": "ODDS_DROPPED" if is_first else "READY",
                        "live_odds": "2.50",
                        "stake_eur": stake_eur,
                        "prepare_token": f"nk-bs-{self._call_idx}",
                        "observed_at": T0 + 0.3 * self._call_idx,
                    }

                def submit_leg(
                    self,
                    *,
                    prepared_leg: Any,
                    stake_eur: int,
                    expected_odds: Any = None,
                    dry_run: bool = True,
                    audit: Any = None,
                ) -> dict[str, Any]:
                    nike_submits.append(stake_eur)
                    return {
                        "status": "ACCEPTED",
                        "ticket_id": "NK-REPREP-1",
                        "intent_id": f"pilot-{audit.attempt_id}:LEG2",
                        "bookmaker": "NikeSK", "fixture": "fx-n-202", "market_id": "mkt-n-1",
                        "selection_id": "sel-n-2", "outcome": "under",
                        "accepted_stake_cents": stake_eur * 100,
                        "accepted_odds": "2.50",
                        "accepted_at": T0 + 0.7,
                        "observed_at": T0 + 0.7,
                    }

            na_kw = _KwargNikeBetslipAdapter()
            engine, store, journal, _, _, bt_ledger = _setup_live_engine(
                tmp, fortuna=fa, nike=na_kw, with_real_ledger_and_telegram=True
            )
            try:
                res = engine.execute_opportunity(_make_opp(price1="2.15", price2="2.10"), now_ts=T0)
                self.assertEqual(res.status, PilotAttemptStatus.HEDGED)
                self.assertFalse(res.halt_triggered)
                self.assertEqual(len(fa.prepare_calls), 1)
                self.assertEqual(nike_prep_stakes, [12, 10])
                self.assertEqual(nike_submits, [10])
                self.assertEqual(res.leg1_accepted_cents, 1200)
                self.assertEqual(res.leg2_accepted_cents, 1000)
            finally:
                store.close()
                journal.close()
                if bt_ledger is not None:
                    bt_ledger.close()

        # 2) P2: _preflight_live_sessions handles health.checked_at=None cleanly without TypeError
        with _tmp_root() as tmp:
            from types import SimpleNamespace

            class _NoneCheckedAtAdapter(MockPilotAdapter):
                def check_session_health(self, *, timeout_sec: float = 15.0) -> Any:
                    return SimpleNamespace(
                        bookmaker=self._bookmaker,
                        status=PilotSessionStatus.LOGGED_IN,
                        logged_in=True,
                        checked_at=None,
                        balance_minor=25000,
                        currency="EUR",
                        needs_attention=False,
                        attention_reason=None,
                        gate=SessionHealthResult(self._bookmaker, PilotSessionStatus.LOGGED_IN, True, T0).gate,
                        anomaly_code=PilotAnomalyCode.NONE,
                        profile_exists=True,
                        perms_ok=True,
                        last_login_at=T0 - 10,
                        login_active=False,
                        vnc_started_at=None,
                        vnc_bind=None,
                        vnc_port=None,
                        vnc_url=None,
                        vnc_ssh_tunnel_cmd=None,
                        vnc_idle_timeout_sec=None,
                        detail="ok",
                    )

            fa = _NoneCheckedAtAdapter(PILOT_LEG1_BOOKMAKER)
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
            engine, store, journal, _, _, _ = _setup_live_engine(tmp, fortuna=fa, nike=na)
            try:
                ok_s, anom_s, bm_s, msg_s, bals = engine._preflight_live_sessions(T0, PILOT_BOOKMAKERS)
                self.assertTrue(ok_s, f"Unexpected preflight failure: {anom_s} {bm_s} {msg_s}")
                self.assertEqual(bals[PILOT_LEG1_BOOKMAKER], 25000)
            finally:
                store.close()
                journal.close()

    def test_all_15_slovak_dry_pairs_url_resolution_and_adapters(self) -> None:
        from surebet.execution.pilot_contracts import (
            NON_LIVE_BOOKMAKERS,
            PILOT_DRY_PAIRS,
            SESSION_BOOKMAKERS,
            is_dry_only_pair,
            pilot_pair,
        )
        from surebet.execution.pilot_exec_bridge import UnixSocketBookmakerAdapter, arb_opp_to_pilot_opportunity
        from surebet.execution import tests_pilot_warm_parallel as warm
        from surebet.execution.tests_pilot_prepare_veto import _LocalClient

        slovak = set(SESSION_BOOKMAKERS) - {"Stake"}
        self.assertEqual(len(PILOT_DRY_PAIRS), 15)
        self.assertEqual({frozenset(p) for p in PILOT_DRY_PAIRS}, {frozenset((a, b)) for a in slovak for b in slovak if a != b})
        self.assertTrue(all(p[0] != "Synottip" for p in PILOT_DRY_PAIRS))  # No online storno: never the first leg.
        self.assertIsNone(pilot_pair(("FortunaSK", "Stake"), dry_run=True))
        self.assertEqual(PILOT_DRY_PAIRS[0], ("FortunaSK", "NikeSK"))
        self.assertEqual(
            NON_LIVE_BOOKMAKERS,
            frozenset({"Tipos", "TipsportSK", "Synottip", "Stake", "MonacoBetSK"}),
        )
        self.assertFalse(is_dry_only_pair(("FortunaSK", "NikeSK")))
        self.assertEqual(pilot_pair(("FortunaSK", "NikeSK"), dry_run=False), ("FortunaSK", "NikeSK"))
        self.assertEqual(pilot_pair(("NikeSK", "FortunaSK"), dry_run=False), ("FortunaSK", "NikeSK"))

        for pair in PILOT_DRY_PAIRS:
            self.assertEqual(pilot_pair(pair, dry_run=True), pair)
            self.assertEqual(pilot_pair((pair[1], pair[0]), dry_run=True), pair)
            if pair != ("FortunaSK", "NikeSK"):
                self.assertTrue(is_dry_only_pair(pair))
                self.assertEqual(set(pilot_pair(pair, dry_run=False)), set(pair))
            opp_d = _make_opp(book1=pair[0], book2=pair[1])
            legs_unver = tuple(
                PilotLegInput(
                    bookmaker=lg.bookmaker, price=lg.price, outcome=lg.outcome,
                    fixture=lg.fixture, market_id=lg.market_id, selection_id=lg.selection_id,
                    confirmed_at=lg.confirmed_at, status=lg.status, currency=lg.currency,
                    semantics=lg.semantics, event_start_at=lg.event_start_at, is_live=lg.is_live,
                    storno_verified=lg.bookmaker not in NON_LIVE_BOOKMAKERS,
                    storno_activated=lg.bookmaker not in NON_LIVE_BOOKMAKERS,
                    match_url=lg.match_url, event_name=lg.event_name, home=lg.home, away=lg.away,
                    sport=lg.sport, league=lg.league, market_name=lg.market_name,
                    selection_name=lg.selection_name, type_id=lg.type_id, observed_at=lg.observed_at,
                )
                for lg in opp_d.legs
            )
            opp_d = PilotOpportunity(**{**opp_d.__dict__, "legs": legs_unver})
            d_dry = PilotGate.evaluate(opp_d, allow_unverified_pilot=True, max_stake_eur=15, dry_run=True, now_ts=T0)
            self.assertTrue(d_dry.allowed, f"{pair}: {d_dry.blocks}")

        # URL resolution + non-live storno flags
        def _raw_pair(b1, b2, l1_extra=None, l2_extra=None):
            raw = warm._make_arb_opp(T0, nike_odds=2.10)
            raw["legs"][0].update(bookmaker=b1, fixture="4015890", hud_event_url=None, match_url=None, url=None)
            raw["legs"][1].update(bookmaker=b2, fixture="999", hud_event_url=None, match_url=None, url=None)
            if l1_extra:
                raw["legs"][0].update(l1_extra)
            if l2_extra:
                raw["legs"][1].update(l2_extra)
            return raw

        # Synottip exact c{category_id}, extra.category_id fallback, valid /zapas/ without cxx, rejects http
        o_syn_cat = arb_opp_to_pilot_opportunity(
            _raw_pair("Synottip", "MonacoBetSK", {"extra": {"category_id": "xx89"}})
        )
        self.assertEqual(o_syn_cat.legs[0].match_url, "https://sport.synottip.sk/zapas/4015890cxx89")
        self.assertEqual(o_syn_cat.legs[1].match_url, "https://kurzy.monacobet.sk/kurzy")
        self.assertFalse(o_syn_cat.legs[0].storno_verified)
        self.assertFalse(o_syn_cat.legs[0].storno_activated)
        self.assertFalse(o_syn_cat.legs[1].storno_verified)
        self.assertFalse(o_syn_cat.legs[1].storno_activated)
        o_syn_plain = arb_opp_to_pilot_opportunity(
            _raw_pair(
                "Synottip",
                "MonacoBetSK",
                {"match_url": "https://sport.synottip.sk/zapas/liverpool-tottenham"},
                {"match_url": "https://evil.example/fake"},
            )
        )
        self.assertEqual(o_syn_plain.legs[0].match_url, "https://sport.synottip.sk/zapas/4015890")
        self.assertEqual(o_syn_plain.legs[1].match_url, "https://kurzy.monacobet.sk/kurzy")
        o_syn_evil = arb_opp_to_pilot_opportunity(
            _raw_pair("Synottip", "TipsportSK", {"match_url": "http://sport.synottip.sk/zapas/4015890"})
        )
        self.assertEqual(o_syn_evil.legs[0].match_url, "https://sport.synottip.sk/zapas/4015890")
        o_ts = arb_opp_to_pilot_opportunity(
            _raw_pair("TipsportSK", "NikeSK", {"match_url": "https://www.tipsport.sk/kurzy/zapas/a-b/12345"})
        )
        self.assertEqual(o_ts.legs[0].match_url, "https://www.tipsport.sk/kurzy/zapas/a-b/12345")
        o_ts_bad = arb_opp_to_pilot_opportunity(
            _raw_pair("TipsportSK", "NikeSK", {"match_url": "https://evil.example/kurzy/zapas/1"})
        )
        self.assertIsNone(o_ts_bad.legs[0].match_url)
        self.assertIsNone(arb_opp_to_pilot_opportunity(_raw_pair("TipsportSK", "Stake")))

        # All seven adapters register, but only admitted pairs prepare. Synottip moves to leg 2.
        with _tmp_root() as tmp:
            ads = {b: warm._FakeWarmAdapter(b, clock=lambda: T0) for b in SESSION_BOOKMAKERS}
            ads["Synottip"].live_odds = Decimal("1.85")
            ads["TipsportSK"].live_odds = Decimal("2.35")
            fixture = warm.TestPilotWarmParallelAndWaterfall()
            pool, handler = fixture._make_clear_pool_and_handler(Path(tmp), ads)
            try:
                client = _LocalClient(handler)
                env = {"PHASE_B_LIVE_EXECUTION": "0"}
                store = PilotStore(Path(tmp) / "pilot.db", env=env, clock=lambda: T0)
                journal = ExecutionJournal(Path(tmp) / "journal.db")
                try:
                    for bm in SESSION_BOOKMAKERS:
                        store.update_session_state(
                            bm,
                            SessionHealthResult(bookmaker=bm, status=PilotSessionStatus.LOGGED_IN, logged_in=True, checked_at=T0),
                            now_ts=T0,
                        )
                    store.update_config({"mode": "dry_run"}, now_ts=T0)
                    engine = PilotEngine(
                        store, journal, warm.UnixSocketExecAuditStore(client),
                        exec_client=client, env=env, clock=lambda: T0,
                    )
                    self.assertEqual(set(engine.adapters.keys()), set(SESSION_BOOKMAKERS))
                    for bm in SESSION_BOOKMAKERS:
                        self.assertIsInstance(engine.adapters[bm], UnixSocketBookmakerAdapter)
                    opp_sm = _make_opp(book1="Synottip", book2="MonacoBetSK", price1="1.85", price2="2.35")
                    self.assertEqual(engine.execute_opportunity(opp_sm, now_ts=T0).blocks, ("access_stop",))
                    self.assertFalse(ads["MonacoBetSK"].prepare_calls)
                    self.assertNotIn("start_attempt", client.ops)
                    opp_sm = _make_opp(book1="Synottip", book2="TipsportSK", price1="1.85", price2="2.35")
                    legs_sm = tuple(
                        PilotLegInput(**{**lg.__dict__, "storno_verified": False, "storno_activated": False})
                        for lg in opp_sm.legs
                    )
                    opp_sm = PilotOpportunity(**{**opp_sm.__dict__, "legs": legs_sm})
                    res = engine.execute_opportunity(opp_sm, now_ts=T0)
                    self.assertEqual(res.status, PilotAttemptStatus.DRY_RUN_COMPLETE, res.reason)
                    self.assertNotIn("submit_leg", client.ops)
                    # Verify stake alignment matches each bookmaker's own odds despite select_leg_order swap!
                    self.assertEqual(ads["Synottip"].prepare_calls[0]["expected_odds"], "1.85")
                    self.assertEqual(ads["TipsportSK"].prepare_calls[0]["expected_odds"], "2.35")
                    self.assertGreater(
                        ads["Synottip"].prepare_calls[0]["stake_eur"],
                        ads["TipsportSK"].prepare_calls[0]["stake_eur"],
                    )
                    self.assertFalse(pool.has_active_slot("Synottip"))
                    self.assertFalse(pool.has_active_slot("MonacoBetSK"))
                    self.assertFalse(pool.has_active_slot("TipsportSK"))
                finally:
                    store.close()
                    journal.close()
            finally:
                handler.cleanup_all()

    def test_stake_anchor_respects_select_leg_order_swap_repro_19(self) -> None:
        """Regression for #19/#03/#05/#18: anchor_euros must match sm.leg1 when select_leg_order swaps legs."""
        from surebet.execution import tests_pilot_warm_parallel as warm
        from surebet.execution.pilot_contracts import SESSION_BOOKMAKERS
        from surebet.execution.storno import select_leg_order
        from surebet.execution.tests_pilot_prepare_veto import _LocalClient
        cases = (
            # Exact #19 repro: TipsportSK@1.85 + Synottip@2.46, both storno_verified=False -> select_leg_order puts Synottip first
            ("TipsportSK", "Synottip", "1.85", "2.46", False, 15, 8, 6, 76, True),
            # The journal orders 3.08 first. Its minimax tie-break would silently turn 9 into 10.
            ("TipsportSK", "Synottip", "1.60", "3.08", False, 15, 9, 5, 40, True),
            # Opposite odds direction on the same swapped pair
            ("TipsportSK", "Synottip", "2.46", "1.85", False, 15, 6, 8, 76, True),
            # #03/#05 pair: Tipos + Synottip (Synottip sorts before Tipos when unverified)
            ("Tipos", "Synottip", "1.85", "2.46", False, 15, 8, 6, 76, True),
            # Equal-rank tie-break swap even when BOTH legs have storno_verified=True.
            ("TipsportSK", "Tipos", "1.85", "2.46", True, 15, 8, 6, 76, True),
            # Tight cap (max_stake_eur=5): 3 EUR @ 1.70 + 2 EUR @ 2.80 -> w=+10c (buggy swap gave -160c)
            ("TipsportSK", "Synottip", "1.70", "2.80", False, 5, 3, 2, 10, True),
            # Non-swapped dry-only control pair.
            ("Tipos", "TipsportSK", "1.85", "2.46", False, 15, 8, 6, 76, False),
        )
        for b1, b2, p1, p2, storno_ver, max_eur, exp_s1_eur, exp_s2_eur, exp_w, expect_swap in cases:
            with self.subTest(pair=(b1, b2), odds=(p1, p2), storno_ver=storno_ver, max_eur=max_eur):
                with _tmp_root() as tmp:
                    ads = {b: warm._FakeWarmAdapter(b, clock=lambda: T0) for b in SESSION_BOOKMAKERS}
                    ads[b1].live_odds = Decimal(p1)
                    ads[b2].live_odds = Decimal(p2)
                    fixture = warm.TestPilotWarmParallelAndWaterfall()
                    pool, handler = fixture._make_clear_pool_and_handler(Path(tmp), ads)
                    try:
                        client = _LocalClient(handler)
                        env = {"PHASE_B_LIVE_EXECUTION": "0"}
                        store = PilotStore(Path(tmp) / "pilot.db", env=env, clock=lambda: T0)
                        journal = ExecutionJournal(Path(tmp) / "journal.db")
                        try:
                            for bm in SESSION_BOOKMAKERS:
                                store.update_session_state(
                                    bm,
                                    SessionHealthResult(
                                        bookmaker=bm,
                                        status=PilotSessionStatus.LOGGED_IN,
                                        logged_in=True,
                                        checked_at=T0,
                                    ),
                                    now_ts=T0,
                                )
                            store.update_config({"mode": "dry_run", "max_stake_eur": max_eur}, now_ts=T0)
                            engine = PilotEngine(
                                store, journal, warm.UnixSocketExecAuditStore(client),
                                exec_client=client, env=env, clock=lambda: T0,
                            )
                            opp = _make_opp(book1=b1, book2=b2, price1=p1, price2=p2)
                            opp = PilotOpportunity(
                                **{
                                    **opp.__dict__,
                                    "legs": tuple(
                                        PilotLegInput(
                                            **{
                                                **lg.__dict__,
                                                "storno_verified": storno_ver,
                                                "storno_activated": storno_ver,
                                            }
                                        )
                                        for lg in opp.legs
                                    ),
                                }
                            )
                            ordered = select_leg_order(opp.legs)
                            self.assertEqual(ordered[0].canonical_bookmaker == b2, expect_swap)

                            res = engine.execute_opportunity(opp, now_ts=T0)
                            self.assertEqual(res.status, PilotAttemptStatus.DRY_RUN_COMPLETE, res.reason)
                            self.assertEqual(res.guaranteed_net_cents, exp_w)
                            self.assertEqual(ads[b1].prepare_calls[0]["stake_eur"], exp_s1_eur)
                            self.assertEqual(ads[b2].prepare_calls[0]["stake_eur"], exp_s2_eur)
                            self.assertNotIn("submit_leg", client.ops)

                            rec = journal.get_execution(res.execution_id)
                            self.assertEqual(rec.runtime["planned_worst_net_cents"], exp_w)
                            if expect_swap:
                                self.assertEqual(rec.runtime["leg1_bookmaker"], b2)
                                self.assertEqual(rec.runtime["planned_leg1_cents"], exp_s2_eur * 100)
                                self.assertEqual(rec.runtime["planned_leg2_cents"], exp_s1_eur * 100)
                            else:
                                self.assertEqual(rec.runtime["leg1_bookmaker"], b1)
                                self.assertEqual(rec.runtime["planned_leg1_cents"], exp_s1_eur * 100)
                                self.assertEqual(rec.runtime["planned_leg2_cents"], exp_s2_eur * 100)
                        finally:
                            store.close()
                            journal.close()
                    finally:
                        handler.cleanup_all()

        # Negative check: genuine live odds drop on the swapped #19 pair STILL aborts at pre-submit barrier.
        with _tmp_root() as tmp:
            ads = {b: warm._FakeWarmAdapter(b, clock=lambda: T0) for b in SESSION_BOOKMAKERS}
            ads["TipsportSK"].live_odds = Decimal("1.50")  # dropped from 1.85 -> non-positive combined odds
            ads["Synottip"].live_odds = Decimal("2.46")
            fixture = warm.TestPilotWarmParallelAndWaterfall()
            pool, handler = fixture._make_clear_pool_and_handler(Path(tmp), ads)
            try:
                client = _LocalClient(handler)
                env = {"PHASE_B_LIVE_EXECUTION": "0"}
                store = PilotStore(Path(tmp) / "pilot.db", env=env, clock=lambda: T0)
                journal = ExecutionJournal(Path(tmp) / "journal.db")
                try:
                    for bm in SESSION_BOOKMAKERS:
                        store.update_session_state(
                            bm,
                            SessionHealthResult(
                                bookmaker=bm,
                                status=PilotSessionStatus.LOGGED_IN,
                                logged_in=True,
                                checked_at=T0,
                            ),
                            now_ts=T0,
                        )
                    store.update_config({"mode": "dry_run"}, now_ts=T0)
                    engine = PilotEngine(
                        store, journal, warm.UnixSocketExecAuditStore(client),
                        exec_client=client, env=env, clock=lambda: T0,
                    )
                    opp = _make_opp(book1="TipsportSK", book2="Synottip", price1="1.85", price2="2.46")
                    opp = PilotOpportunity(
                        **{
                            **opp.__dict__,
                            "legs": tuple(
                                PilotLegInput(**{**lg.__dict__, "storno_verified": False, "storno_activated": False})
                                for lg in opp.legs
                            ),
                        }
                    )
                    res = engine.execute_opportunity(opp, now_ts=T0)
                    self.assertEqual(res.status, PilotAttemptStatus.ABORTED)
                    self.assertEqual(res.reason, "leg1_live_odds_shift_non_positive")
                    self.assertEqual(ads["TipsportSK"].prepare_calls[0]["stake_eur"], 8)
                    self.assertEqual(ads["Synottip"].prepare_calls[0]["stake_eur"], 6)
                    self.assertNotIn("submit_leg", client.ops)
                finally:
                    store.close()
                    journal.close()
            finally:
                handler.cleanup_all()


if __name__ == "__main__":
    unittest.main()
