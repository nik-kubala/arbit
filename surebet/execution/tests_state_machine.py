"""Exhaustive deterministic unit tests for surebet.execution (100% offline, stdlib only)."""
from __future__ import annotations

import decimal
import json
import math
import os
import sqlite3
import sys
import tempfile
import unittest
from dataclasses import asdict, replace
from datetime import datetime, timezone
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from zoneinfo import ZoneInfo

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from surebet.execution import coerce_exact_odds, odds_to_fraction, parse_price, parse_price_fraction
from surebet.execution.calculator import (
    CapSpec,
    actual_roi_fraction,
    actual_roi_pct,
    best_counterpart,
    caps_whole,
    clamp_whole,
    fit_fixed,
    fit_suggested,
    format_eur,
    implied_roi_fraction,
    implied_roi_pct,
    parse_cents,
    scenario_nets_cents,
    valid_price,
    whole_euros,
    worst_net_cents,
)
from surebet.execution.journal import (
    BalanceDeltaInsufficientError,
    ExecutionError,
    ExecutionJournal,
    ExecutionState,
    IdempotencyConflictError,
    InvalidStateTransitionError,
    JournalIntegrityError,
    LiveExecutionForbiddenError,
    StornoConfirmationError,
    TERMINAL_STATES,
    UncertainOutcomeRetryForbiddenError,
    canonical_json,
    payload_sha256,
    recover_all_inflight,
    recover_execution,
)
from surebet.execution.policy import (
    AcceptedTicketRecord,
    ActiveHoldRecord,
    BOOKMAKER_POSTPONEMENT_WINDOWS,
    BRATISLAVA_TZ,
    DEFAULT_BLOCKED_BOOKMAKER_PAIRS,
    EventIdentity,
    ExecutionPolicy,
    LegQuote,
    OpenExposure,
    PolicyConfigError,
    bratislava_day_bounds,
    bratislava_local_dt,
    evaluate_policy,
    extract_direction,
    infer_r18_postponement_tier,
    is_within_active_hours,
    same_event,
)
from surebet.execution.state_machine import (
    ALLOWED_TRANSITIONS,
    BalanceDeltaObservation,
    CancellationProof,
    CreditFinality,
    ExecutionStateMachine,
    Leg1ReceiptProof,
    SubmissionProof,
    LedgerRefundConfirmation,
    ProviderOutcomeProof,
    active_holds_from_journal,
    assert_offline_only,
    is_live_execution_requested,
)
from surebet.execution.storno import (
    CANONICAL_BOOKMAKERS,
    STORNO_MATRIX,
    VERIFIED_ONLINE_CANCELLABLE,
    canonical_bookmaker,
    evaluate_storno_window,
    get_storno_rule,
    select_leg_order,
)


def _ts_bratislava(year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0, *, fold: int = 0) -> float:
    return datetime(year, month, day, hour, minute, second, tzinfo=BRATISLAVA_TZ, fold=fold).timestamp()


class StornoTests(unittest.TestCase):
    def test_exact_r16_matrix(self) -> None:
        self.assertEqual(
            set(STORNO_MATRIX.keys()),
            {"FortunaSK", "NikeSK", "Tipos", "TipsportSK", "MonacoBetSK", "Synottip", "Stake"},
        )
        self.assertEqual((STORNO_MATRIX["FortunaSK"].rank, STORNO_MATRIX["FortunaSK"].online, STORNO_MATRIX["FortunaSK"].window_minutes), (1, "verified", 10))
        self.assertEqual((STORNO_MATRIX["NikeSK"].rank, STORNO_MATRIX["NikeSK"].online, STORNO_MATRIX["NikeSK"].window_minutes), (2, "verified", 5))
        self.assertEqual((STORNO_MATRIX["Tipos"].rank, STORNO_MATRIX["Tipos"].online, STORNO_MATRIX["Tipos"].window_minutes), (3, "verified", 1))
        self.assertEqual((STORNO_MATRIX["TipsportSK"].rank, STORNO_MATRIX["TipsportSK"].online, STORNO_MATRIX["TipsportSK"].min_window_seconds, STORNO_MATRIX["TipsportSK"].online_conditional), (4, "verified", 30, True))
        self.assertEqual((STORNO_MATRIX["MonacoBetSK"].rank, STORNO_MATRIX["MonacoBetSK"].online, STORNO_MATRIX["MonacoBetSK"].min_window_seconds, STORNO_MATRIX["MonacoBetSK"].online_conditional), (4, "verified", 30, True))
        self.assertEqual((STORNO_MATRIX["Synottip"].rank, STORNO_MATRIX["Synottip"].online, STORNO_MATRIX["Synottip"].phone_only), (5, "unavailable", True))
        self.assertEqual((STORNO_MATRIX["Stake"].rank, STORNO_MATRIX["Stake"].online, STORNO_MATRIX["Stake"].jurisdiction_blocked), (6, "unavailable", True))

    def test_non_cancellable_never_leg1_when_paired_with_verified(self) -> None:
        non_cancellable = ["Synottip", "Stake", "UnknownBook", "TipsportCZ"]
        for good in sorted(VERIFIED_ONLINE_CANCELLABLE):
            for bad in non_cancellable:
                for pair in ([{"bookmaker": bad}, {"bookmaker": good}], [{"bookmaker": good}, {"bookmaker": bad}]):
                    ordered = select_leg_order(pair)
                    self.assertEqual(ordered[0].canonical_bookmaker, good, f"Failed for {pair}")
                    self.assertTrue(ordered[0].is_verified_online_cancellable)
                    self.assertFalse(ordered[1].is_verified_online_cancellable)

    def test_monacobet_tipsport_deterministic_tiebreak_and_ranks(self) -> None:
        for pair in ([{"bookmaker": "TipsportSK"}, {"bookmaker": "MonacoBetSK"}], [{"bookmaker": "MonacoBetSK"}, {"bookmaker": "TipsportSK"}]):
            ordered = select_leg_order(pair)
            self.assertEqual([o.canonical_bookmaker for o in ordered], ["MonacoBetSK", "TipsportSK"])

        ordered_all = select_leg_order([{"bookmaker": b} for b in reversed(CANONICAL_BOOKMAKERS)])
        self.assertEqual(
            [o.canonical_bookmaker for o in ordered_all],
            ["FortunaSK", "NikeSK", "Tipos", "MonacoBetSK", "TipsportSK", "Synottip", "Stake"],
        )

        # Conditional storno deactivated or unverified leg drops behind active online storno.
        ordered_unver = select_leg_order(
            [{"bookmaker": "FortunaSK", "storno_verified": False}, {"bookmaker": "TipsportSK"}]
        )
        self.assertEqual(ordered_unver[0].canonical_bookmaker, "TipsportSK")

    def test_storno_window_checks(self) -> None:
        t0 = 1_765_800_000.0
        self.assertTrue(evaluate_storno_window("FortunaSK", t0, t0 + 600.0).eligible)
        self.assertFalse(evaluate_storno_window("FortunaSK", t0, t0 + 600.1).eligible)
        self.assertTrue(evaluate_storno_window("NikeSK", t0, t0 + 300.0).eligible)
        self.assertFalse(evaluate_storno_window("NikeSK", t0, t0 + 300.1).eligible)
        self.assertTrue(evaluate_storno_window("Tipos", t0, t0 + 60.0).eligible)
        self.assertFalse(evaluate_storno_window("Tipos", t0, t0 + 61.0).eligible)
        self.assertTrue(evaluate_storno_window("TipsportSK", t0, t0 + 30.0).eligible)
        self.assertFalse(evaluate_storno_window("TipsportSK", t0, t0 + 31.0).eligible)
        self.assertTrue(evaluate_storno_window("TipsportSK", t0, t0 + 45.0, ticket_deadline_at=t0 + 60.0).eligible)
        self.assertFalse(evaluate_storno_window("MonacoBetSK", t0, t0 + 10.0, storno_activated=False).eligible)
        self.assertFalse(evaluate_storno_window("FortunaSK", t0, t0 + 10.0, event_start_at=t0 + 10.0).eligible)
        self.assertFalse(evaluate_storno_window("FortunaSK", t0, t0 + 10.0, is_live=True).eligible)
        self.assertFalse(evaluate_storno_window("Synottip", t0, t0 + 10.0).eligible)
        self.assertFalse(evaluate_storno_window("Stake", t0, t0 + 10.0).eligible)
        self.assertEqual(get_storno_rule("TipsportCZ").online, "unverified")

    def test_unicode_canonicalization_deactivated_storno_and_exact_window_boundaries(self) -> None:
        # Unicode accents and spacing normalize cleanly while preserving TipsportCZ as unverified.
        self.assertEqual(canonical_bookmaker("Niké"), "NikeSK")
        self.assertEqual(canonical_bookmaker("NikéSK"), "NikeSK")
        self.assertEqual(canonical_bookmaker("Niké SK"), "NikeSK")
        self.assertEqual(canonical_bookmaker("SYNOT tip"), "Synottip")
        self.assertEqual(canonical_bookmaker("Fortuna SK"), "FortunaSK")
        self.assertEqual(canonical_bookmaker("eTipos"), "Tipos")
        self.assertEqual(canonical_bookmaker("Stake.com"), "Stake")
        self.assertEqual(canonical_bookmaker("TipsportCZ"), "TipsportCZ")
        self.assertEqual(get_storno_rule("TipsportCZ").rank, 99)

        # Deactivated storno on non-conditional FortunaSK is demoted behind active NikeSK,
        # yet stays ahead of Stake (never jumps behind rank-6 jurisdiction-blocked Stake).
        ord_deact = select_leg_order([{"bookmaker": "FortunaSK", "storno_activated": False}, {"bookmaker": "NikeSK"}])
        self.assertEqual([o.canonical_bookmaker for o in ord_deact], ["NikeSK", "FortunaSK"])
        self.assertTrue(ord_deact[0].is_verified_online_cancellable)
        self.assertFalse(ord_deact[1].is_verified_online_cancellable)

        ord_vs_stake = select_leg_order([{"bookmaker": "Stake"}, {"bookmaker": "FortunaSK", "storno_activated": False}])
        self.assertEqual([o.canonical_bookmaker for o in ord_vs_stake], ["FortunaSK", "Stake"])

        # Deactivated storno fails closed in evaluate_storno_window for ALL bookmakers.
        t0 = 1_765_800_000.1
        sw_deact = evaluate_storno_window("FortunaSK", t0, t0 + 10.0, storno_activated=False)
        self.assertFalse(sw_deact.eligible)
        self.assertEqual(sw_deact.reason, "storno_not_activated")

        # Exact Decimal deadline avoids float subtraction drift at 1_765_800_000.1 + 60.0.
        sw_exact = evaluate_storno_window("Tipos", t0, 1_765_800_060.1)
        self.assertTrue(sw_exact.eligible)
        self.assertEqual(sw_exact.remaining_sec, 0.0)

        # Huge int timestamp (10**400) never raises OverflowError.
        sw_huge = evaluate_storno_window("FortunaSK", t0, 10**400)
        self.assertFalse(sw_huge.eligible)
        self.assertEqual(sw_huge.reason, "invalid_timestamps")


class CalculatorTests(unittest.TestCase):
    def test_fraction_odds_preserve_all_digits_independent_of_context(self) -> None:
        below = Fraction(201, 100) - Fraction(1, 10**28)
        values = (below, Fraction(9, 8), Fraction(26, 25), Fraction(123), 1 + Fraction(1, 10**100))
        for prec, rounding in ((28, decimal.ROUND_HALF_EVEN), (2, decimal.ROUND_DOWN), (2, decimal.ROUND_UP)):
            for convert in (parse_price, coerce_exact_odds):
                with (
                    self.subTest(prec=prec, rounding=rounding, convert=convert.__name__),
                    decimal.localcontext(prec=prec, rounding=rounding) as ctx,
                ):
                    ctx.clear_flags()
                    for value in values:
                        price = convert(value)
                        self.assertIsInstance(price, Decimal)
                        self.assertEqual(odds_to_fraction(price), value)
                    self.assertFalse(ctx.flags[decimal.Rounded])

    def test_exact_odds_keep_decimal_limits_and_rational_input_rules(self) -> None:
        for raw in (2, "2,00", "2e0", Decimal("2.00"), "2e100", "2." + "0" * 99 + "1"):
            with self.subTest(raw=raw):
                expected = Decimal(str(raw).replace(",", "."))
                self.assertEqual(parse_price(raw), expected)
                self.assertEqual(coerce_exact_odds(raw), expected)
        for raw in (Fraction(1), Fraction(-3, 2), Fraction(4, 3), "4/3", Decimal("NaN"),
                    "2e101", Decimal("2." + "0" * 100 + "1")):
            with self.subTest(raw=raw):
                self.assertIsNone(parse_price(raw))
                with self.assertRaises(ValueError):
                    coerce_exact_odds(raw)
        for raw in (True, 2.5):
            with self.assertRaises(TypeError):
                coerce_exact_odds(raw)
        self.assertEqual(parse_price(2.5), Decimal("2.5"))
        self.assertEqual(parse_price_fraction(Fraction(4, 3)), Fraction(4, 3))
        # A direct rational is exact even beyond the adapter's decimal exponent limit.
        long_price = 2 + Fraction(1, 10**101)
        self.assertEqual(parse_price(long_price), long_price)
        with self.assertRaises(ValueError):
            coerce_exact_odds(long_price)

    def test_parse_cents_and_price_exact(self) -> None:
        self.assertEqual(parse_cents("4,13"), 413)
        self.assertEqual(parse_cents("4.139"), 413)
        self.assertEqual(parse_cents("4,999"), 499)
        self.assertEqual(parse_cents(Decimal("4.139")), 413)
        self.assertIsNone(parse_cents("abc"))
        self.assertIsNone(parse_cents(""))
        self.assertIsNone(parse_cents(True))
        self.assertEqual(whole_euros(413), 4)
        self.assertEqual(whole_euros(1500), 15)

        self.assertEqual(parse_price("2,10"), Decimal("2.10"))
        self.assertEqual(parse_price("2.10"), Decimal("2.10"))
        self.assertIsNone(parse_price("1,00"))
        self.assertIsNone(parse_price("abc"))
        self.assertIsNone(parse_price(float("nan")))
        self.assertEqual(format_eur(-53), "-0,53 €")

    def test_caps_and_execution_js_parity(self) -> None:
        pol = {"leg_limit": 15, "daily_limit": 4, "daily_cap": 0, "start": "08:00", "end": "22:00", "spacing": 0, "two_only": True, "stake": 25}
        cap = caps_whole(pol)
        self.assertEqual((cap.leg_cap_euros, cap.total_cap_cents, cap.total_cap_euros), (15, 2500, 25))
        self.assertEqual(caps_whole({**pol, "leg_limit": 4.13}).leg_cap_euros, 4)
        self.assertEqual(caps_whole({**pol, "stake": 4.99}).total_cap_euros, 4)
        self.assertEqual(caps_whole({**pol, "daily_cap": 20}).total_cap_cents, 2000)

        b = best_counterpart(413, "2.0", "1.9", cap)
        self.assertEqual(b.stake_euros, 4)
        self.assertEqual(b.stake_cents, 400)
        self.assertEqual(b.worst_net_cents, -53)

        self.assertEqual(best_counterpart(1000, "3.0", "1.5", cap).stake_euros, 15)
        self.assertEqual(best_counterpart(2400, "2.0", "2.0", cap).stake_euros, 1)
        self.assertEqual(best_counterpart(0, "2.0", "2.0", cap).stake_euros, 0)
        self.assertEqual(best_counterpart(1000, "1.0", "2.0", cap).stake_euros, 0)

    def test_fit_fixed_and_fit_suggested_and_float_precision(self) -> None:
        pol = {"leg_limit": 2, "daily_limit": 4, "daily_cap": 0, "start": "08:00", "end": "22:00", "spacing": 0, "two_only": True, "stake": 3}
        cap_small = caps_whole(pol)
        s = fit_fixed(0, 413, ("2.0", "1.9"), cap_small)
        self.assertEqual(s[0], 413)
        self.assertEqual(s[1] % 100, 0)
        self.assertLessEqual(s[1], 200)

        cap_4 = caps_whole({**pol, "stake": 4})
        s2 = fit_fixed(0, 413, ("2.0", "1.9"), cap_4)
        self.assertEqual(s2, (413, 0))

        cap = caps_whole({**pol, "leg_limit": 15, "stake": 25})
        self.assertEqual(fit_suggested(0, 15, ("2.0", "2.0"), cap), (1500, 1000))
        cap413 = caps_whole({**pol, "leg_limit": 4.13, "stake": 25})
        self.assertEqual(clamp_whole(413, cap413), 4)
        s3 = fit_suggested(0, clamp_whole(413, cap), ("2.0", "2.0"), cap413)
        self.assertLessEqual(s3[0], 400)
        self.assertLessEqual(s3[1], 400)

        # Classic IEEE-754 float trap: 1000 * (1.29 - 1) = 289.99999999999994 in float64; Decimal/Fraction gives exact 290.
        nets = scenario_nets_cents(1000, 1.29, 200, 6.50)
        self.assertEqual(nets, (90, 100))
        self.assertEqual(worst_net_cents(1000, "2.0", 1000, "2.0"), 0)
        self.assertIsNone(worst_net_cents(1000, "1.0", 1000, "2.0"))
        self.assertGreater(implied_roi_pct("2.10", "2.10"), Decimal("4.9"))

    def test_lab_lean_bug07_bug08_and_exact_rational_roi_invariants(self) -> None:
        # BUG-07 & WholeEuroAlloc.lean counterexamples: zero float epsilon drift.
        self.assertEqual(worst_net_cents(100, "2.009999995", 100, "2.009999995"), 0)
        self.assertEqual(worst_net_cents(100, 2.009999995, 100, 2.009999995), 0)
        self.assertEqual(worst_net_cents(100, "1.999999995", 100, "2.0"), -1)
        self.assertEqual(worst_net_cents(100, 1.999999995, 100, 2.0), -1)

        cap15 = CapSpec(leg_cap_euros=15, total_cap_cents=2500, total_cap_euros=25)
        cp_eps = best_counterpart(100, "3.01", "2.009999995", cap15)
        self.assertEqual((cp_eps.stake_euros, cp_eps.worst_net_cents), (2, 1))
        self.assertEqual(worst_net_cents(100, "3.01", 100, "2.009999995"), 0)
        self.assertEqual(worst_net_cents(100, "3.01", 200, "2.009999995"), 1)

        # WholeEuroAlloc.lean example_413_odds_move_storno_and_minimax
        cp_413_ok = best_counterpart(413, "2.00", "2.10", cap15)
        self.assertEqual((cp_413_ok.stake_euros, cp_413_ok.worst_net_cents), (4, 13))
        cp_413_bad = best_counterpart(413, "2.00", "1.90", cap15)
        self.assertEqual((cp_413_bad.stake_euros, cp_413_bad.worst_net_cents), (4, -53))
        self.assertEqual(worst_net_cents(413, "2.00", 500, "1.90"), -87)

        # BUG-08: scientific notation, comma strings, tiny finite positive caps -> 0 (NEVER None/unlimited!).
        self.assertEqual(parse_cents("1e-7"), 0)
        self.assertEqual(parse_cents("1e-500"), 0)
        self.assertEqual(parse_cents("1.5e2"), 15000)
        self.assertEqual(parse_cents("1,5e2"), 15000)
        self.assertEqual(parse_cents(Fraction(413, 100)), 413)
        self.assertIsNone(parse_cents("٤.١٣"))  # non-ASCII Arabic-Indic digits rejected
        self.assertIsNone(parse_price("٢.٥"))

        self.assertEqual(caps_whole({"leg_limit": 1e-7}).leg_cap_euros, 0)
        self.assertEqual(caps_whole({"leg_limit": "1e-7"}).leg_cap_euros, 0)
        self.assertEqual(caps_whole({"leg_limit": "1e-500"}).leg_cap_euros, 0)
        self.assertEqual(caps_whole({"leg_limit": "4,13"}).leg_cap_euros, 4)
        self.assertEqual(caps_whole({"leg_limit": "1.5e1"}).leg_cap_euros, 15)

        # Negative / bool / malformed caps fail closed (BUG-16).
        for bad_pol in (
            {"leg_limit": -5},
            {"per_leg_cap_cents": -100},
            {"stake": -10},
            {"daily_cap": -1},
            {"leg_limit": True},
            {"leg_limit": "abc"},
            {"leg_limit": float("inf")},
        ):
            with self.assertRaises(ValueError):
                caps_whole(bad_pol)
        with self.assertRaises(ValueError):
            CapSpec(leg_cap_euros=-1)
        with self.assertRaises(ValueError):
            CapSpec(total_cap_cents=True)  # type: ignore[arg-type]

        # Exact Fraction price & ROI independent of Decimal context precision.
        self.assertEqual(parse_price(Fraction(21, 10)), Decimal("2.1"))
        self.assertEqual(parse_price_fraction(Fraction(10, 3)), Fraction(10, 3))
        self.assertTrue(valid_price(Fraction(10, 3)))
        self.assertEqual(scenario_nets_cents(300, Fraction(10, 3), 300, Fraction(10, 3)), (400, 400))

        # Exact 10% vs strictly below 10% even under low Decimal precision (prec=6).
        self.assertEqual(implied_roi_fraction("2.2", "2.2"), Fraction(10, 1))
        near_10 = Fraction(219999999999999999999, 100000000000000000000)
        with decimal.localcontext() as ctx:
            ctx.prec = 6
            self.assertEqual(implied_roi_pct(near_10, Fraction(11, 5)), Decimal("9.9999"))
            self.assertLess(implied_roi_fraction(near_10, Fraction(11, 5)), Fraction(10, 1))
            self.assertEqual(actual_roi_fraction(500, "2.2", 500, "2.2"), Fraction(10, 1))
            self.assertEqual(actual_roi_pct(500, "2.2", 500, "2.2"), Decimal("10.0000"))


class PolicyTests(unittest.TestCase):
    def _pair(self, now_ts: float, *, p1: str = "2.10", p2: str = "2.10", age1: float = 2.0, age2: float = 2.0) -> tuple[LegQuote, LegQuote]:
        return (
            LegQuote(
                bookmaker="FortunaSK",
                price=p1,
                outcome="home",
                fixture="fx1",
                confirmed_at=now_ts - age1,
                semantics={"family": "winner", "way": 3},
            ),
            LegQuote(
                bookmaker="NikeSK",
                price=p2,
                outcome="away",
                fixture="fx2",
                confirmed_at=now_ts - age2,
                semantics={"family": "winner", "way": 3},
            ),
        )

    def test_r16_dict_validation(self) -> None:
        pol = ExecutionPolicy.from_r16_dict(
            {"leg_limit": 15, "daily_limit": 4, "daily_cap": 0, "start": "08:00", "end": "22:00", "spacing": 0, "two_only": True, "stake": 25}
        )
        self.assertEqual((pol.per_leg_cap_cents, pol.per_arb_cap_cents, pol.daily_ticket_limit), (1500, 2500, 4))
        with self.assertRaises(PolicyConfigError):
            ExecutionPolicy(active_hours_start="08:00", active_hours_end="08:00")
        with self.assertRaises(PolicyConfigError):
            ExecutionPolicy.from_r16_dict({"leg_limit": 15, "daily_limit": 0, "daily_cap": 0, "start": "08:00", "end": "22:00", "spacing": 0, "two_only": True, "stake": 25})

    def test_dst_spring_forward_and_fall_back_and_overnight_hours(self) -> None:
        # 2026-03-29 in Europe/Bratislava: spring-forward (02:00 -> 03:00), 23h local day.
        s_start, s_end = bratislava_day_bounds(_ts_bratislava(2026, 3, 29, 12, 0))
        self.assertEqual(s_end - s_start, 23 * 3600)

        # Just before jump (00:59 UTC = 01:59 CET) and immediately after (01:00 UTC = 03:00 CEST)
        pre_jump = datetime(2026, 3, 29, 0, 59, tzinfo=timezone.utc).timestamp()
        post_jump = datetime(2026, 3, 29, 1, 0, tzinfo=timezone.utc).timestamp()
        self.assertTrue(is_within_active_hours(pre_jump, "22:00", "05:00")[0])
        self.assertTrue(is_within_active_hours(post_jump, "22:00", "05:00")[0])
        self.assertFalse(is_within_active_hours(pre_jump, "02:00", "03:00")[0])
        self.assertFalse(is_within_active_hours(post_jump, "02:00", "03:00")[0])

        # 2026-10-25 in Europe/Bratislava: fall-back (03:00 -> 02:00), 25h local day.
        f_start, f_end = bratislava_day_bounds(_ts_bratislava(2026, 10, 25, 12, 0))
        self.assertEqual(f_end - f_start, 25 * 3600)
        fold0 = _ts_bratislava(2026, 10, 25, 2, 30, fold=0)
        fold1 = _ts_bratislava(2026, 10, 25, 2, 30, fold=1)
        self.assertEqual(fold1 - fold0, 3600)
        self.assertTrue(is_within_active_hours(fold0, "02:00", "03:00")[0])
        self.assertTrue(is_within_active_hours(fold1, "02:00", "03:00")[0])
        self.assertTrue(is_within_active_hours(fold1, "22:00", "05:00")[0])

        # Daily ticket & turnover aggregation counts across entire 25h fall-back day.
        pol = ExecutionPolicy(daily_ticket_limit=3, daily_turnover_cap_cents=3000, active_hours_start="00:00", active_hours_end="23:59")
        early = _ts_bratislava(2026, 10, 25, 0, 15)
        late = _ts_bratislava(2026, 10, 25, 23, 45)
        tix = [
            AcceptedTicketRecord("e1", early, 1000, "EUR"),
            AcceptedTicketRecord("e2", fold1, 1000, "EUR"),
        ]
        res = evaluate_policy(
            pol,
            self._pair(late),
            late,
            stakes_cents=(500, 500),
            accepted_tickets=tix,
            settlement_completed="verified",
            identity_verified=True,
        )
        self.assertFalse(res.allowed)
        self.assertIn("policy_daily_limit", res.block_codes)  # 2 used + 2 needed = 4 > 3
        res_cont = evaluate_policy(
            pol,
            self._pair(late),
            late,
            stakes_cents=(500, 500),
            accepted_leg_indices=frozenset({0}),
            accepted_tickets=tix,
            settlement_completed="verified",
            identity_verified=True,
        )
        self.assertTrue(res_cont.allowed, res_cont.blocks)  # 2 used + 1 remaining = 3 <= 3, 2000 + 500 <= 3000

    def test_spacing_across_midnight_and_eur_only_turnover(self) -> None:
        t_day1 = _ts_bratislava(2026, 12, 14, 23, 50)
        t_day2 = _ts_bratislava(2026, 12, 15, 0, 10)
        pol = ExecutionPolicy(
            daily_ticket_limit=4,
            daily_turnover_cap_cents=3000,
            active_hours_start="22:00",
            active_hours_end="05:00",
            spacing_sec=3600,
        )
        # External ticket across midnight blocks spacing.
        ext = [AcceptedTicketRecord("ext-op", t_day1, 2000, "EUR")]
        res = evaluate_policy(
            pol,
            self._pair(t_day2),
            t_day2,
            stakes_cents=(500, 500),
            accepted_tickets=ext,
            settlement_completed="verified",
            identity_verified=True,
        )
        self.assertIn("policy_spacing", res.block_codes)

        # Own Leg 1 accepted at 23:50 does NOT trigger spacing against Leg 2 at 00:10,
        # and does NOT count against Day 2's daily ticket/turnover limit!
        own = [AcceptedTicketRecord("op-self", t_day1, 1500, "EUR")]
        res_self = evaluate_policy(
            pol,
            self._pair(t_day2),
            t_day2,
            stakes_cents=(1500, 1000),
            accepted_leg_indices=frozenset({0}),
            current_op_id="op-self",
            accepted_tickets=own,
            settlement_completed="verified",
            identity_verified=True,
        )
        self.assertTrue(res_self.allowed, res_self.blocks)

        # Non-EUR turnover does not count toward EUR daily_turnover_cap_cents.
        usd_tix = [AcceptedTicketRecord("usd-op", _ts_bratislava(2026, 12, 15, 10, 0), 999_999, "USD")]
        now_noon = _ts_bratislava(2026, 12, 15, 12, 0)
        pol_day = ExecutionPolicy(daily_ticket_limit=10, daily_turnover_cap_cents=3000)
        res_usd = evaluate_policy(
            pol_day,
            self._pair(now_noon),
            now_noon,
            stakes_cents=(1000, 1000),
            accepted_tickets=usd_tix,
            settlement_completed="verified",
            identity_verified=True,
        )
        self.assertTrue(res_usd.allowed, res_usd.blocks)

    def test_direction_exposure_and_freshness_and_settlement(self) -> None:
        now = _ts_bratislava(2026, 12, 15, 12, 0)
        pol = ExecutionPolicy()
        ev = EventIdentity(event_id="ev1", sport="soccer", home="A", away="B", start=int(now) + 3600)
        verified_kw = {"settlement_completed": "verified", "identity_verified": True}

        # Same direction on FortunaSK allowed; opposite direction blocked; incomparable blocked by default unless review_approved.
        exp_home = OpenExposure("op-old", "FortunaSK", ev, outcome="home", semantics={"family": "handicap", "way": 2, "line": -1})
        res_same = evaluate_policy(pol, self._pair(now), now, stakes_cents=(1000, 1000), event=ev, open_exposures=[exp_home], **verified_kw)
        self.assertTrue(res_same.allowed, res_same.blocks)

        exp_away = OpenExposure("op-old2", "FortunaSK", ev, outcome="away", semantics={"family": "winner", "way": 3})
        res_opp = evaluate_policy(pol, self._pair(now), now, stakes_cents=(1000, 1000), event=ev, open_exposures=[exp_away], **verified_kw)
        self.assertFalse(res_opp.allowed)
        self.assertIn("same_direction_opposite", res_opp.block_codes)

        self.assertEqual(extract_direction({"family": "double_chance"}, "12"), "unknown")
        totals_pair = (
            LegQuote("FortunaSK", "2.10", outcome="Over 2.5", confirmed_at=now - 2, semantics={"family": "totals", "way": 2}),
            LegQuote("NikeSK", "2.10", outcome="Under 2.5", confirmed_at=now - 2, semantics={"family": "totals", "way": 2}),
        )
        # Default policy fails closed on incomparable exposure without explicit review_approved=True.
        res_inc_blk = evaluate_policy(pol, totals_pair, now, stakes_cents=(1000, 1000), event=ev, open_exposures=[exp_home], **verified_kw)
        self.assertFalse(res_inc_blk.allowed)
        self.assertTrue(res_inc_blk.requires_review)
        self.assertIn("same_direction_unknown", res_inc_blk.block_codes)

        res_inc_ok = evaluate_policy(
            pol, totals_pair, now, stakes_cents=(1000, 1000), event=ev, open_exposures=[exp_home], review_approved=True, **verified_kw
        )
        self.assertTrue(res_inc_ok.allowed, res_inc_ok.blocks)
        self.assertTrue(res_inc_ok.requires_review)
        self.assertIn("same_direction_unknown", res_inc_ok.warning_codes)

        pol_relaxed_rev = ExecutionPolicy(require_review_approval_for_incomparable=False)
        res_inc_relaxed = evaluate_policy(
            pol_relaxed_rev, totals_pair, now, stakes_cents=(1000, 1000), event=ev, open_exposures=[exp_home], **verified_kw
        )
        self.assertTrue(res_inc_relaxed.allowed, res_inc_relaxed.blocks)
        self.assertTrue(res_inc_relaxed.requires_review)
        self.assertIn("same_direction_unknown", res_inc_relaxed.warning_codes)

        # Freshness <= 30s normal, <= 15s + post-detection reconfirmation for ROI >= 20%.
        self.assertTrue(evaluate_policy(pol, self._pair(now, age1=30.0), now, stakes_cents=(1000, 1000), **verified_kw).allowed)
        self.assertIn("freshness_stale", evaluate_policy(pol, self._pair(now, age1=30.1), now, stakes_cents=(1000, 1000), **verified_kw).block_codes)

        rich = self._pair(now, p1="2.50", p2="2.50", age1=2.0, age2=2.0)  # 25% ROI
        r_no_reconf = evaluate_policy(pol, rich, now, stakes_cents=(1000, 1000), detected_at=now - 2.0, **verified_kw)
        self.assertIn("freshness_reconfirmation_required", r_no_reconf.block_codes)
        r_ok = evaluate_policy(pol, rich, now, stakes_cents=(1000, 1000), detected_at=now - 5.0, **verified_kw)
        self.assertTrue(r_ok.allowed, r_ok.blocks)
        rich_old = self._pair(now, p1="2.50", p2="2.50", age1=16.0, age2=2.0)
        self.assertIn(
            "freshness_stale_high_roi",
            evaluate_policy(pol, rich_old, now, stakes_cents=(1000, 1000), detected_at=now - 20.0, **verified_kw).block_codes,
        )

        # Settlement completed gate.
        self.assertIn(
            "settlement_completed_unverified",
            evaluate_policy(pol, self._pair(now), now, stakes_cents=(1000, 1000), settlement_completed="unverified", identity_verified=True).block_codes,
        )
        self.assertIn(
            "settlement_completed_incompatible",
            evaluate_policy(pol, self._pair(now), now, stakes_cents=(1000, 1000), settlement_completed="incompatible", identity_verified=True).block_codes,
        )
        self.assertTrue(same_event({"legs": [{"bookmaker": "fortuna", "fixture": "fx1"}]}, {"legs": [{"bookmaker": "FortunaSK", "fixture": "fx1"}]}))

    def test_bug16_active_holds_and_r16_subcent_and_override_guards(self) -> None:
        now = _ts_bratislava(2026, 12, 15, 12, 0)
        pol = ExecutionPolicy(daily_ticket_limit=2, daily_turnover_cap_cents=2500)
        verified_kw = {"settlement_completed": "verified", "identity_verified": True}
        holds_other = [
            ActiveHoldRecord("op-other", 1200, "EUR", "FortunaSK", ticket_count=1),
            ActiveHoldRecord("op-other", 1300, "EUR", "NikeSK", ticket_count=1),
        ]
        # Other op's active holds MUST block prospective daily limit & EUR cap.
        res_blk = evaluate_policy(
            pol, self._pair(now), now, stakes_cents=(1200, 1300), current_op_id="op-mine", active_holds=holds_other, **verified_kw
        )
        self.assertFalse(res_blk.allowed)
        self.assertIn("policy_daily_limit", res_blk.block_codes)
        self.assertIn("policy_daily_cap", res_blk.block_codes)
        self.assertEqual((res_blk.daily_accepted_count, res_blk.daily_turnover_cents), (0, 0))
        self.assertEqual((res_blk.active_held_count, res_blk.active_held_turnover_cents), (2, 2500))

        # Own op holds do NOT self-block; legacy_unknown holds are ignored.
        res_self = evaluate_policy(
            pol, self._pair(now), now, stakes_cents=(1200, 1300), current_op_id="op-other", active_holds=holds_other, **verified_kw
        )
        self.assertTrue(res_self.allowed, res_self.blocks)
        legacy_holds = [ActiveHoldRecord("op-old", 5000, "EUR", "FortunaSK", ticket_count=5, kind="legacy_unknown")]
        self.assertTrue(
            evaluate_policy(pol, self._pair(now), now, stakes_cents=(1200, 1300), active_holds=legacy_holds, **verified_kw).allowed
        )

        # Non-EUR hold counts toward ticket slots but NOT EUR daily turnover cap.
        pol_tix4 = ExecutionPolicy(daily_ticket_limit=4, daily_turnover_cap_cents=2500)
        usd_hold = [ActiveHoldRecord("op-usd", 99999, "USD", "Stake", ticket_count=2)]
        res_usd = evaluate_policy(pol_tix4, self._pair(now), now, stakes_cents=(1200, 1300), active_holds=usd_hold, **verified_kw)
        self.assertTrue(res_usd.allowed, res_usd.blocks)
        self.assertEqual((res_usd.active_held_count, res_usd.active_held_turnover_cents), (2, 0))

        # Invalid overrides fail closed.
        for kw in (
            {"daily_accepted_count_override": -1},
            {"daily_accepted_count_override": True},
            {"daily_turnover_cents_override": -100},
            {"last_external_accepted_at_override": float("nan")},
        ):
            r = evaluate_policy(pol_tix4, self._pair(now), now, stakes_cents=(1000, 1000), **verified_kw, **kw)  # type: ignore[arg-type]
            self.assertFalse(r.allowed)
            self.assertIn("invalid_ledger_override", r.block_codes)

        # BUG-12 / BUG-16 R16 dict validation: rejects bool, sub-cent precision, negative, out-of-range.
        base_r16 = {"leg_limit": 15, "daily_limit": 4, "daily_cap": 0, "start": "08:00", "end": "22:00", "spacing": 0, "two_only": True, "stake": 25}
        for bad in (
            {**base_r16, "leg_limit": False},
            {**base_r16, "daily_cap": False},
            {**base_r16, "stake": 25.555},
            {**base_r16, "leg_limit": 0.005},
            {**base_r16, "leg_limit": -1},
            {**base_r16, "stake": 0.5},
            {**base_r16, "stake": 1_000_001},
            {**base_r16, "daily_cap": float("nan")},
        ):
            with self.assertRaises(PolicyConfigError):
                ExecutionPolicy.from_r16_dict(bad)

    def test_bug17_all_five_exposure_symmetry_guards(self) -> None:
        now = _ts_bratislava(2026, 12, 15, 12, 0)
        pol = ExecutionPolicy()

        # 1) Outcome direction fixes: double-chance 12/home_or_away is unknown; 1X/X2 without semantics work.
        self.assertEqual(extract_direction(None, "home_or_away"), "unknown")
        self.assertEqual(extract_direction(None, "away_or_home"), "unknown")
        self.assertEqual(extract_direction(None, "12"), "unknown")
        self.assertEqual(extract_direction(None, "1X"), "home")
        self.assertEqual(extract_direction(None, "X2"), "away")
        self.assertEqual(extract_direction({"family": "double_chance"}, "home_or_draw"), "home")
        self.assertEqual(extract_direction({"family": "double_chance"}, "draw_or_away"), "away")
        self.assertEqual(extract_direction({"family": "winner"}, "home_or_away"), "unknown")

        # 2) Swapped (home, away) orientation + Unicode diacritic bookmaker alias.
        ev_ab = EventIdentity(sport="soccer", home="Slovan", away="Trnava", start=int(now) + 3600)
        ev_ba = EventIdentity(sport="Soccer", home="trnava", away="SLOVAN", start=int(now) + 3600)
        self.assertTrue(same_event(ev_ab, ev_ba))

        exp_slovan = OpenExposure("op-ext", "Niké SK", ev_ab, outcome="home", semantics={"family": "winner", "way": 3})
        # On swapped ev_ba (home=Trnava, away=Slovan), betting home (Trnava) at NikeSK is OPPOSITE!
        pair_swapped_opp = (
            LegQuote("FortunaSK", "2.10", outcome="away", confirmed_at=now - 1, semantics={"family": "winner", "way": 3}),
            LegQuote("nike", "2.10", outcome="home", confirmed_at=now - 1, semantics={"family": "winner", "way": 3}),
        )
        res_swap_blk = evaluate_policy(
            pol, pair_swapped_opp, now, stakes_cents=(1000, 1000), event=ev_ba, open_exposures=[exp_slovan],
            settlement_completed="verified", identity_verified=True,
        )
        self.assertIn("same_direction_opposite", res_swap_blk.block_codes)

        # On swapped ev_ba, betting away (Slovan) at NikeSK is SAME team -> ALLOWED!
        pair_swapped_same = (
            LegQuote("FortunaSK", "2.10", outcome="home", confirmed_at=now - 1, semantics={"family": "winner", "way": 3}),
            LegQuote("nike", "2.10", outcome="away", confirmed_at=now - 1, semantics={"family": "winner", "way": 3}),
        )
        res_swap_ok = evaluate_policy(
            pol, pair_swapped_same, now, stakes_cents=(1000, 1000), event=ev_ba, open_exposures=[exp_slovan],
            settlement_completed="verified", identity_verified=True,
        )
        self.assertTrue(res_swap_ok.allowed, res_swap_ok.blocks)

        # 3) Intra-operation opposite legs on same canonical bookmaker blocked EVEN when open_exposures=().
        intra_pair = (
            LegQuote("FortunaSK", "2.10", outcome="home", confirmed_at=now - 1),
            LegQuote("fortuna", "2.10", outcome="away", confirmed_at=now - 1),
        )
        res_intra = evaluate_policy(
            pol, intra_pair, now, stakes_cents=(1000, 1000), open_exposures=(),
            settlement_completed="verified", identity_verified=True,
        )
        self.assertIn("same_direction_opposite", res_intra.block_codes)

        # 4) Multi-leg same bookmaker {"home", "unknown"} vs open "away" STILL blocks (no collapse to unknown!).
        pol_3 = ExecutionPolicy(two_leg_only=False)
        three_legs = (
            LegQuote("FortunaSK", "3.20", outcome="home", confirmed_at=now - 1, semantics={"family": "winner"}),
            LegQuote("Fortuna SK", "3.20", outcome="12", confirmed_at=now - 1, semantics={"family": "double_chance"}),
            LegQuote("NikeSK", "3.20", outcome="away", confirmed_at=now - 1, semantics={"family": "winner"}),
        )
        exp_empty_op = OpenExposure("", "fortuna", ev_ab, outcome="away", semantics={"family": "winner"})
        # Also tests that op_id="" with current_op_id="" is NOT skipped!
        res_multi = evaluate_policy(
            pol_3, three_legs, now, stakes_cents=(500, 500, 500), current_op_id="", event=ev_ab, open_exposures=[exp_empty_op],
            settlement_completed="verified", identity_verified=True,
        )
        self.assertIn("same_direction_opposite", res_multi.block_codes)

        # 5) Explicit unknown/Totals OpenExposure MUST NOT be overwritten by unrelated event.legs;
        #    empty outcome/semantics still falls back to event.legs; bool start never matches int 1.
        ev_with_winner_leg = EventIdentity(
            event_id="ev-tot-1",
            sport="soccer",
            home="Slovan",
            away="Trnava",
            start=int(now) + 3600,
            legs=({"bookmaker": "FortunaSK", "outcome": "away", "semantics": {"family": "winner", "way": 3}},),
        )
        exp_totals = OpenExposure(
            op_id="op-tot",
            bookmaker="FortunaSK",
            event=ev_with_winner_leg,
            outcome="Over 2.5",
            semantics={"family": "totals", "way": 2},
        )
        res_tot_blk = evaluate_policy(
            pol, self._pair(now), now, stakes_cents=(1000, 1000), event=ev_with_winner_leg, open_exposures=[exp_totals],
            settlement_completed="verified", identity_verified=True,
        )
        self.assertFalse(res_tot_blk.allowed)
        self.assertEqual(res_tot_blk.block_codes, ("same_direction_unknown",))
        self.assertTrue(res_tot_blk.requires_review)

        res_tot = evaluate_policy(
            pol, self._pair(now), now, stakes_cents=(1000, 1000), event=ev_with_winner_leg, open_exposures=[exp_totals],
            settlement_completed="verified", identity_verified=True, review_approved=True,
        )
        self.assertTrue(res_tot.allowed, res_tot.blocks)
        self.assertEqual(res_tot.warning_codes, ("same_direction_unknown",))
        self.assertTrue(res_tot.requires_review)

        exp_no_explicit = OpenExposure(
            op_id="op-fallback",
            bookmaker="FortunaSK",
            event=ev_with_winner_leg,
            outcome="",
            semantics=None,
        )
        res_fb = evaluate_policy(
            pol, self._pair(now), now, stakes_cents=(1000, 1000), event=ev_with_winner_leg, open_exposures=[exp_no_explicit],
            settlement_completed="verified", identity_verified=True,
        )
        self.assertIn("same_direction_opposite", res_fb.block_codes)

        self.assertFalse(
            same_event(
                EventIdentity(sport="soccer", home="Slovan", away="Trnava", start=True),  # type: ignore[arg-type]
                EventIdentity(sport="soccer", home="Slovan", away="Trnava", start=1),
            )
        )

    def test_pair_risk_block_kill_switch_exact_hours_dst_datetimes_and_roi_guards(self) -> None:
        now = _ts_bratislava(2026, 12, 15, 12, 0)
        pol = ExecutionPolicy()
        verified_kw = {"settlement_completed": "verified", "identity_verified": True}

        # Stake x SYNOTtip blocked regardless of order or aliases!
        for b1, b2 in (("Stake", "Synottip"), ("Synottip", "Stake"), ("stake.com", "SYNOT tip")):
            pair = (
                LegQuote(b1, "2.10", outcome="home", confirmed_at=now - 1),
                LegQuote(b2, "2.10", outcome="away", confirmed_at=now - 1),
            )
            res = evaluate_policy(pol, pair, now, stakes_cents=(1000, 1000), **verified_kw)
            self.assertFalse(res.allowed)
            self.assertIn("policy_blocked_pair", res.block_codes)
            self.assertIn("leg1_not_online_cancellable", res.block_codes)
            self.assertIn("jurisdiction_blocked", res.block_codes)

        # Kill-switch blocks new entry (accepted_leg_indices empty), allows hedging already-accepted Leg 1.
        res_ks = evaluate_policy(pol, self._pair(now), now, stakes_cents=(1000, 1000), kill_switch_active=True, **verified_kw)
        self.assertIn("policy_kill_switch", res_ks.block_codes)
        res_ks_hedge = evaluate_policy(
            pol, self._pair(now), now, stakes_cents=(1000, 1000), accepted_leg_indices=frozenset({0}), kill_switch_active=True, **verified_kw
        )
        self.assertNotIn("policy_kill_switch", res_ks_hedge.block_codes)
        self.assertTrue(res_ks_hedge.allowed, res_ks_hedge.blocks)

        # Active hours exact boundaries (08:00:00 inclusive, 22:00:00 exclusive) & datetime safety.
        self.assertFalse(is_within_active_hours(datetime(2026, 12, 15, 7, 59, 59, tzinfo=BRATISLAVA_TZ), "08:00", "22:00")[0])
        self.assertTrue(is_within_active_hours(datetime(2026, 12, 15, 8, 0, 0, tzinfo=BRATISLAVA_TZ), "08:00", "22:00")[0])
        self.assertTrue(is_within_active_hours(datetime(2026, 12, 15, 21, 59, 59, tzinfo=BRATISLAVA_TZ), "08:00", "22:00")[0])
        self.assertFalse(is_within_active_hours(datetime(2026, 12, 15, 22, 0, 0, tzinfo=BRATISLAVA_TZ), "08:00", "22:00")[0])

        # Naive datetime and nonexistent spring-forward DST wall time rejected fail-closed!
        with self.assertRaises(ValueError):
            bratislava_local_dt(datetime(2026, 12, 15, 12, 0))  # naive
        with self.assertRaises(ValueError):
            bratislava_local_dt(datetime(2026, 3, 29, 2, 30, tzinfo=BRATISLAVA_TZ))  # spring-forward gap
        with self.assertRaises(ValueError):
            bratislava_local_dt(10**400)
        with self.assertRaises(PolicyConfigError):
            is_within_active_hours(now, 800, "22:00")  # type: ignore[arg-type]

        # Explicit lower roi_pct cannot hide actual 25% ROI reconfirmation gate; NaN roi_pct fails closed.
        rich = self._pair(now, p1="2.50", p2="2.50", age1=2.0, age2=2.0)
        res_hide = evaluate_policy(pol, rich, now, stakes_cents=(1000, 1000), detected_at=now - 2.0, roi_pct=3.0, **verified_kw)
        self.assertIn("freshness_reconfirmation_required", res_hide.block_codes)
        res_nan = evaluate_policy(pol, self._pair(now), now, stakes_cents=(1000, 1000), roi_pct=float("nan"), **verified_kw)
        self.assertIn("invalid_roi_pct", res_nan.block_codes)

        # Incompatible settlement ALWAYS blocked even when require_verified_completed_settlement=False.
        pol_relaxed = ExecutionPolicy(require_verified_completed_settlement=False)
        res_incomp = evaluate_policy(
            pol_relaxed, self._pair(now), now, stakes_cents=(1000, 1000), settlement_completed="INCOMPATIBLE", identity_verified=True
        )
        self.assertIn("settlement_completed_incompatible", res_incomp.block_codes)

        # Invalid leg price and invalid accepted_leg_indices rejected.
        bad_price_pair = self._pair(now, p1="1.00", p2="2.10")
        self.assertIn("invalid_leg_price", evaluate_policy(pol, bad_price_pair, now, stakes_cents=(1000, 1000), **verified_kw).block_codes)
        with self.assertRaises(ValueError):
            evaluate_policy(pol, self._pair(now), now, stakes_cents=(1000, 1000), accepted_leg_indices={True}, **verified_kw)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            evaluate_policy(pol, self._pair(now), now, stakes_cents=(1000, 1000), accepted_leg_indices={5}, **verified_kw)

    def test_p0_5_fail_closed_defaults_jurisdiction_incomparable_and_r18_postponement(self) -> None:
        now = _ts_bratislava(2026, 12, 15, 12, 0)
        pol = ExecutionPolicy()
        self.assertTrue(pol.block_jurisdiction_blocked)
        self.assertTrue(pol.require_review_approval_for_incomparable)
        self.assertTrue(pol.require_verified_completed_settlement)
        self.assertTrue(pol.require_online_cancellable_leg1)

        stake_pair = (
            LegQuote("FortunaSK", "2.10", outcome="home", fixture="fx1", confirmed_at=now - 1, semantics={"family": "winner", "way": 3}),
            LegQuote("Stake", "2.10", outcome="away", fixture="fx2", confirmed_at=now - 1, semantics={"family": "winner", "way": 3}),
        )

        # 1) Exact AG-REVIEW repro: omitting settlement_completed & identity_verified on ["FortunaSK", "Stake"] MUST fail closed!
        res_repro = evaluate_policy(pol, stake_pair, now, stakes_cents=(1000, 1000))
        self.assertFalse(res_repro.allowed)
        self.assertIn("identity_unverified", res_repro.block_codes)
        self.assertIn("settlement_completed_unverified", res_repro.block_codes)
        self.assertIn("jurisdiction_blocked", res_repro.block_codes)

        # Even if stakes_cents is omitted, jurisdiction_blocked + identity/settlement blocks are still reported!
        res_repro_no_stakes = evaluate_policy(pol, stake_pair, now)
        self.assertFalse(res_repro_no_stakes.allowed)
        self.assertIn("identity_unverified", res_repro_no_stakes.block_codes)
        self.assertIn("settlement_completed_unverified", res_repro_no_stakes.block_codes)
        self.assertIn("jurisdiction_blocked", res_repro_no_stakes.block_codes)
        self.assertIn("policy_stake_unknown", res_repro_no_stakes.block_codes)

        # 2) Omitting settlement_completed alone on valid non-Stake pair MUST fail closed (also empty/unknown/non-str).
        for bad_sc in (None, "", "   ", "unverified", "unknown", 123):
            kw = {"identity_verified": True} if bad_sc is None else {"settlement_completed": bad_sc, "identity_verified": True}
            r_sc = evaluate_policy(pol, self._pair(now), now, stakes_cents=(1000, 1000), **kw)  # type: ignore[arg-type]
            self.assertFalse(r_sc.allowed, f"Expected fail-closed for settlement_completed={bad_sc!r}")
            self.assertIn("settlement_completed_unverified", r_sc.block_codes)

        # 3) Omitting identity_verified alone on valid non-Stake pair MUST fail closed (also False/None/non-bool).
        r_id_default = evaluate_policy(pol, self._pair(now), now, stakes_cents=(1000, 1000), settlement_completed="verified")
        self.assertFalse(r_id_default.allowed)
        self.assertIn("identity_unverified", r_id_default.block_codes)
        for bad_id in (False, None, "true", 1):
            r_id = evaluate_policy(
                pol, self._pair(now), now, stakes_cents=(1000, 1000), settlement_completed="verified", identity_verified=bad_id  # type: ignore[arg-type]
            )
            self.assertFalse(r_id.allowed, f"Expected fail-closed for identity_verified={bad_id!r}")
            self.assertIn("identity_unverified", r_id.block_codes)

        # 4) ["FortunaSK", "Stake"] (and alias "Stake.com") with explicit verified settlement & identity STILL blocked by default!
        for stake_alias in ("Stake", "Stake.com"):
            sp = (
                LegQuote("FortunaSK", "2.10", outcome="home", confirmed_at=now - 1),
                LegQuote(stake_alias, "2.10", outcome="away", confirmed_at=now - 1),
            )
            r_jur = evaluate_policy(pol, sp, now, stakes_cents=(1000, 1000), settlement_completed="verified", identity_verified=True)
            self.assertFalse(r_jur.allowed)
            self.assertEqual(r_jur.block_codes, ("jurisdiction_blocked",))

        # 5) Incomparable exposure without review_approved=True MUST fail closed by default.
        ev = EventIdentity(event_id="ev-p05", sport="soccer", home="A", away="B", start=int(now) + 3600)
        exp_home = OpenExposure("op-prev", "FortunaSK", ev, outcome="home", semantics={"family": "winner", "way": 3})
        totals_pair = (
            LegQuote("FortunaSK", "2.10", outcome="Over 2.5", confirmed_at=now - 1, semantics={"family": "totals", "way": 2}),
            LegQuote("NikeSK", "2.10", outcome="Under 2.5", confirmed_at=now - 1, semantics={"family": "totals", "way": 2}),
        )
        r_inc_fail = evaluate_policy(
            pol, totals_pair, now, stakes_cents=(1000, 1000), event=ev, open_exposures=[exp_home],
            settlement_completed="verified", identity_verified=True,
        )
        self.assertFalse(r_inc_fail.allowed)
        self.assertTrue(r_inc_fail.requires_review)
        self.assertIn("same_direction_unknown", r_inc_fail.block_codes)

        # 6) R18 Tier-2 postponement honesty checks.
        self.assertEqual(BOOKMAKER_POSTPONEMENT_WINDOWS["FortunaSK"], "D+1")
        self.assertEqual(BOOKMAKER_POSTPONEMENT_WINDOWS["NikeSK"], "24h")
        self.assertEqual(BOOKMAKER_POSTPONEMENT_WINDOWS["Tipos"], "D+2")
        self.assertEqual(infer_r18_postponement_tier(self._pair(now), sport="soccer"), "different")
        self.assertEqual(infer_r18_postponement_tier(self._pair(now), sport="tennis"), "unverified")
        self.assertEqual(infer_r18_postponement_tier(self._pair(now), sport="tabletennis"), "unverified")
        self.assertEqual(
            infer_r18_postponement_tier(
                (LegQuote("MonacoBetSK", "2.10"), LegQuote("TipsportSK", "2.10")), sport="soccer"
            ),
            "different",
        )
        self.assertEqual(
            infer_r18_postponement_tier((LegQuote("FortunaSK", "2.10"), LegQuote("Stake", "2.10")), sport="soccer"),
            "different",
        )
        self.assertEqual(
            infer_r18_postponement_tier((LegQuote("FortunaSK", "2.10"), LegQuote("Stake", "2.10")), sport="icehockey"),
            "unverified",
        )

        for status in ("different", "unverified"):
            for completed in ("verified", "unverified", "incompatible"):
                result = evaluate_policy(pol, self._pair(now), now, stakes_cents=(1000, 1000),
                                         settlement_tiers={"completed": completed, "postponement": status},
                                         settlement_status="compatible", identity_verified=True)
                self.assertEqual(result.allowed, completed == "verified", result.blocks)
                self.assertIn("settlement_postponement_" + status, result.warning_codes)
                if result.allowed:
                    self.assertFalse(result.requires_review)

        # Incompatible postponement ALWAYS fails closed — even with review_approved=True & relaxed completed!
        r_p_inc = evaluate_policy(
            ExecutionPolicy(require_verified_completed_settlement=False),
            self._pair(now),
            now,
            stakes_cents=(1000, 1000),
            settlement_completed="verified",
            settlement_postponement="incompatible",
            identity_verified=True,
            review_approved=True,
        )
        self.assertFalse(r_p_inc.allowed)
        self.assertIn("settlement_postponement_incompatible", r_p_inc.block_codes)

        r_tiers_missing_postp = evaluate_policy(
            pol, self._pair(now), now, stakes_cents=(1000, 1000),
            settlement_tiers={"completed": "verified"},
            identity_verified=True,
        )
        self.assertFalse(r_tiers_missing_postp.allowed)
        self.assertIn("settlement_postponement_unverified", r_tiers_missing_postp.block_codes)

        r_tiers_bad = evaluate_policy(
            pol, self._pair(now), now, stakes_cents=(1000, 1000),
            settlement_tiers="not-a-dict",  # type: ignore[arg-type]
            identity_verified=True,
        )
        self.assertFalse(r_tiers_bad.allowed)
        self.assertIn("settlement_tiers_invalid", r_tiers_bad.block_codes)

        # The same rule applies to event metadata.
        r_ev_tiers = evaluate_policy(
            pol, self._pair(now), now, stakes_cents=(1000, 1000),
            event={"event_id": "ev-r18", "settlement_tiers": {"completed": "verified", "postponement": "different"}},
            identity_verified=True,
        )
        self.assertTrue(r_ev_tiers.allowed)

        r_ev_compat = evaluate_policy(
            pol, self._pair(now), now, stakes_cents=(1000, 1000),
            event={"event_id": "ev-r18-2", "settlement_compatibility": "unknown"},
            settlement_completed="verified",
            identity_verified=True,
        )
        self.assertFalse(r_ev_compat.allowed)
        self.assertIn("settlement_status_unverified", r_ev_compat.block_codes)

        # Event vs settlement_tiers postponement conflict fails closed (even if event claims 'verified').
        r_ev_conflict = evaluate_policy(
            pol, self._pair(now), now, stakes_cents=(1000, 1000),
            event={"event_id": "ev-r18-conflict", "settlement_postponement": "verified"},
            settlement_tiers={"completed": "verified", "postponement": "different"},
            identity_verified=True,
        )
        self.assertFalse(r_ev_conflict.allowed)
        self.assertIn("settlement_postponement_different", r_ev_conflict.block_codes)

        # Strict require_verified_postponement_settlement=True blocks omitted AND reviewed-different postponement!
        pol_strict_postp = ExecutionPolicy(require_verified_postponement_settlement=True)
        r_sp_omit = evaluate_policy(
            pol_strict_postp, self._pair(now), now, stakes_cents=(1000, 1000),
            settlement_completed="verified", identity_verified=True,
        )
        self.assertFalse(r_sp_omit.allowed)
        self.assertIn("settlement_postponement_unverified", r_sp_omit.block_codes)
        r_sp_diff = evaluate_policy(
            pol_strict_postp, self._pair(now), now, stakes_cents=(1000, 1000),
            settlement_completed="verified", settlement_postponement="different", identity_verified=True, review_approved=True,
        )
        self.assertFalse(r_sp_diff.allowed)
        self.assertIn("settlement_postponement_different", r_sp_diff.block_codes)

        # Valid verified R18 inputs succeed cleanly!
        r_r18_ok = evaluate_policy(
            pol_strict_postp, self._pair(now), now, stakes_cents=(1000, 1000),
            settlement_tiers={"completed": "verified", "postponement": "verified"},
            settlement_status="compatible",
            identity_verified=True,
        )
        self.assertTrue(r_r18_ok.allowed, r_r18_ok.blocks)

        # 7) Reconciled R18 dict loading from surebet/execution_policy.py preserves fail-closed defaults & pair blocks.
        r18_pol = ExecutionPolicy.from_r16_dict(
            {
                "leg_limit": 15,
                "daily_limit": 4,
                "daily_cap": 0,
                "start": "08:00",
                "end": "22:00",
                "spacing": 15,
                "two_only": True,
                "stake": 25,
                "double_no_storno_action": "block",
                "blocked_pairs": ["FortunaSK × Tipos"],
                "pair_risk_overrides": {"FortunaSK × NikeSK": "block"},
            }
        )
        self.assertTrue(r18_pol.block_jurisdiction_blocked)
        self.assertTrue(r18_pol.require_review_approval_for_incomparable)
        for pair_t in (DEFAULT_BLOCKED_BOOKMAKER_PAIRS[0], ("FortunaSK", "Tipos"), ("FortunaSK", "NikeSK")):
            self.assertIn(tuple(sorted(pair_t)), r18_pol.blocked_bookmaker_pairs)
        with self.assertRaises(PolicyConfigError):
            ExecutionPolicy.from_r16_dict(
                {
                    "leg_limit": 15, "daily_limit": 4, "daily_cap": 0, "start": "08:00", "end": "22:00",
                    "spacing": 0, "two_only": True, "stake": 25, "double_no_storno_action": "invalid",
                }
            )


class ReceiptProtectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = _ts_bratislava(2026, 12, 15, 12)
        self.legs = [
            LegQuote(book, "2.10", outcome=side, fixture="f", market_id="m", selection_id=side,
                     confirmed_at=self.now - 1, event_start_at=self.now + 3600)
            for book, side in (("FortunaSK", "home"), ("Tipos", "away"))
        ]

    def _submit(self, journal, *, reconcile=False):
        sm = ExecutionStateMachine.plan(journal, "plan", "pair", legs=self.legs, now_ts=self.now, anchor_euros=10)
        self.assertTrue(sm.begin_leg1_submit("submit", self.now).external_submit_allowed)
        if reconcile:
            sm.mark_leg1_uncertain("unknown", self.now + 1)
        return sm

    def _accept(self, sm, route, **evidence):
        args = dict(accepted_cents=1000 if route in ("confirm", "confirmed") else 999,
                    accepted_odds="2.10", accepted_at=self.now + 1)
        if route in ("confirmed", "capped"):
            proof = Leg1ReceiptProof("FortunaSK", "proof", self.now + 1, ticket_id="receipt",
                                     intent_id="pair:LEG1",
                                     fixture="f", market_id="m", selection_id="home", outcome="home",
                                     accepted_at=self.now + 1, storno_activated=True,
                                     ticket_storno_deadline_at=self.now + 100)
            return sm.reconcile_leg1("fill", self.now + 1, outcome=route, proof=proof, **args, **evidence)
        accept = sm.confirm_leg1 if route == "confirm" else sm.cap_leg1
        return accept("fill", self.now + 1, ticket_id="receipt", **args, **evidence)

    def _uncertain(self, journal, phase):
        sm = self._submit(journal, reconcile=phase == 1)
        if phase == 2:
            self._accept(sm, "confirm")
            quote = replace(sm.leg2, confirmed_at=self.now + 2)
            sm.enter_leg2_recalc("recalc", self.now + 2, leg2_quote=quote)
            self.assertTrue(sm.evaluate_and_begin_leg2_submit("hedge", self.now + 2).external_submit_allowed)
            sm.mark_leg2_uncertain("unknown", self.now + 3)
        return sm

    def test_unbound_outcomes_never_authorize_hedge_or_rejection(self):
        for phase, outcome in ((1, "rejected"), (2, "rejected"), (2, "confirmed")):
            for kind in ("provider_ticket_query", "provider_rejection_receipt"):
                for offset in (-1, 4, 6):
                    with self.subTest(phase=phase, outcome=outcome, kind=kind, offset=offset), ExecutionJournal(":memory:") as j:
                        sm = self._uncertain(j, phase)
                        proof = ProviderOutcomeProof(sm.runtime[f"leg{phase}_bookmaker"], "other-intent",
                                                     self.now + offset, ticket_id="other", evidence_type=kind)
                        args = {} if outcome == "rejected" else dict(accepted_at=self.now + 3,
                                accepted_cents=sm.runtime["leg2_recalc_cents"], accepted_odds="2.10")
                        reconcile = sm.reconcile_leg1 if phase == 1 else sm.reconcile_leg2
                        with self.assertRaises(ExecutionError):
                            reconcile("query", self.now + 5, outcome=outcome, proof=proof, **args)
                        reconcile("manual", self.now + 5, outcome="manual")
                        self.assertEqual(sm.state, ExecutionState.MANUAL_INTERVENTION_REQUIRED)
                        self.assertEqual(len(j.list_intents("pair")), phase)

    def test_planned_deadline_cannot_reopen_for_first_submit(self):
        legs = [replace(self.legs[0], ticket_storno_deadline_at=self.now + 12), self.legs[1]]
        with ExecutionJournal(":memory:") as journal:
            sm = ExecutionStateMachine.plan(journal, "plan", "pair", legs=legs, now_ts=self.now + 13, anchor_euros=10,
                                            detected_at=self.now - 1)
            self.assertFalse(sm.begin_leg1_submit("submit", self.now + 4).external_submit_allowed)
            self.assertEqual(len(journal.list_intents("pair")), 0)

    def test_recorded_expiry_survives_reload_and_clock_rollback(self):
        for book in ("FortunaSK", "Tipos", "TipsportSK"):
            self.legs = [replace(self.legs[0], bookmaker=book), replace(self.legs[1], bookmaker="Synottip")]
            for query, reopen in ((q, r) for q in (False, True) for r in ("recalc", "refused", "earlier")):
                with self.subTest(book=book, query=query, reopen=reopen), tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "clock.db"
                    with ExecutionJournal(path) as journal:
                        sm = self._submit(journal, reconcile=query)
                        if query:
                            proof = Leg1ReceiptProof(book, "query", self.now + 2, ticket_id="receipt",
                                intent_id="pair:LEG1", fixture="f", market_id="m", selection_id="home", outcome="home",
                                accepted_at=self.now + 1, storno_activated=True, ticket_storno_deadline_at=self.now + 12)
                            sm.reconcile_leg1("query", self.now + 2, outcome="confirmed", accepted_cents=1000,
                                              accepted_odds="2.10", accepted_at=self.now + 1, proof=proof)
                        else:
                            self._accept(sm, "confirm", storno_activated=True, ticket_storno_deadline_at=self.now + 12)
                        at = self.now + (12 if reopen == "refused" else 13)
                        quote = replace(sm.leg2, confirmed_at=at)
                        sm.enter_leg2_recalc("recalc", at, leg2_quote=quote)
                        if reopen == "refused":
                            sm.evaluate_and_begin_leg2_submit("hedge", at, leg2_quote=quote)
                            self.assertIn("storno_window_expired", sm.runtime["leg2_reject_reasons"])
                        if reopen == "earlier":
                            sm.fail_leg2_prepare("failed", self.now + 3, reason="unavailable")
                    with ExecutionJournal(path) as journal:
                        sm, _ = ExecutionStateMachine.recover(journal, "pair", now_ts=self.now + 4)
                        if reopen == "recalc":
                            fresh = replace(sm.leg2, confirmed_at=self.now + 4)
                            out = sm.evaluate_and_begin_leg2_submit("hedge", self.now + 4, leg2_quote=fresh)
                            self.assertFalse(out.external_submit_allowed)
                            self.assertEqual(out.state, ExecutionState.LEG2_REJECTED_STORNO_NEEDED)
                    with ExecutionJournal(path) as journal:
                        sm, _ = ExecutionStateMachine.recover(journal, "pair", now_ts=self.now + 4)
                        self.assertFalse(sm.begin_storno("cancel", self.now + 4).external_submit_allowed)
                        self.assertEqual(sm.state, ExecutionState.MANUAL_INTERVENTION_REQUIRED)
                        self.assertEqual(len(journal.list_intents("pair")), 1)

    def test_only_exact_outcome_evidence_can_resolve_an_unknown_submit(self):
        for phase, outcome in ((1, "rejected"), (2, "rejected"), (2, "confirmed")):
            with self.subTest(phase=phase, outcome=outcome), ExecutionJournal(":memory:") as journal:
                sm = self._uncertain(journal, phase)
                side = "home" if phase == 1 else "away"
                filled = outcome == "confirmed"
                terms = dict(ticket_id="second", accepted_at=self.now + 3, accepted_cents=1000,
                             accepted_odds="2.10") if filled else {}
                proof = SubmissionProof("FortunaSK" if phase == 1 else "Tipos", "query", self.now + 4,
                    intent_id=f"pair:LEG{phase}", fixture="f", market_id="m", selection_id=side, outcome=side,
                    evidence_type="provider_ticket_query" if filled else "provider_rejection_receipt", **terms)
                reconcile = sm.reconcile_leg1 if phase == 1 else sm.reconcile_leg2
                wrong = [dict(intent_id="other"), dict(fixture="other"), dict(market_id="other"),
                         dict(selection_id="other"), dict(outcome="other"), dict(ticket_id="other"),
                         dict(observed_at=self.now - 1), dict(observed_at=self.now + 6),
                         dict(accepted_at=self.now + 4), dict(accepted_cents=999), dict(accepted_odds="2.20"),
                         dict(evidence_type="provider_rejection_receipt" if filled else "provider_ticket_query")]
                if filled:
                    wrong.append(dict(observed_at=self.now + 2))
                    with self.assertRaises(ExecutionError):
                        reconcile("query", self.now + 5, outcome=outcome, proof=proof, **{**terms, "ticket_id": None})
                for mutation in wrong:
                    with self.subTest(mutation=mutation), self.assertRaises(ExecutionError):
                        reconcile("query", self.now + 5, outcome=outcome, proof=replace(proof, **mutation), **terms)
                result = reconcile("query", self.now + 5, outcome=outcome, proof=proof, **terms)
                expected = (ExecutionState.HEDGED if filled else ExecutionState.LEG1_REJECTED if phase == 1
                            else ExecutionState.LEG2_REJECTED_STORNO_NEEDED)
                self.assertEqual(result.state, expected)
                replay = reconcile("query", self.now + 5, outcome=outcome, proof=proof, **terms)
                self.assertTrue(replay.replayed)
                self.assertFalse(replay.external_submit_allowed)
                journal.verify_execution_integrity("pair")

    def test_legacy_reconciled_rejection_without_provenance_requires_manual_after_reload(self):
        for phase in (1, 2):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "legacy.db"
                with ExecutionJournal(path) as journal:
                    sm = self._uncertain(journal, phase)
                    leg = sm.leg1 if phase == 1 else sm.leg2
                    proof = SubmissionProof(leg.bookmaker, "query", self.now + 4, intent_id=f"pair:LEG{phase}",
                        fixture=leg.fixture, market_id=leg.market_id, selection_id=leg.selection_id,
                        outcome=leg.outcome, evidence_type="provider_rejection_receipt")
                    reconcile = sm.reconcile_leg1 if phase == 1 else sm.reconcile_leg2
                    reconcile("query", self.now + 4, outcome="rejected", proof=proof)
                    journal.connection.execute("UPDATE executions SET runtime_json=json_remove(runtime_json, ?)",
                                               (f"$.leg{phase}_rejection_intent",))
                with ExecutionJournal(path) as journal:
                    sm, _ = ExecutionStateMachine.recover(journal, "pair", now_ts=self.now + 5)
                    finish = sm.abort if phase == 1 else sm.begin_storno
                    self.assertFalse(finish("finish", self.now + 5).external_submit_allowed)
                    self.assertEqual(sm.state, ExecutionState.MANUAL_INTERVENTION_REQUIRED)
                    self.assertEqual(len(journal.list_intents("pair")), phase)
                    journal.verify_execution_integrity("pair")

    def test_lost_acceptance_cannot_borrow_protection_from_plan_or_unbound_hints(self):
        class Crash(BaseException):
            pass

        def crash(stage):
            if stage == "before_commit":
                raise Crash

        for book in ("FortunaSK", "Tipos", "TipsportSK", "MonacoBetSK"):
            self.legs = [replace(self.legs[0], bookmaker=book, ticket_storno_deadline_at=self.now + 90),
                         replace(self.legs[1], bookmaker="Synottip")]
            for capped in (False, True):
                for hedge in (False, True):
                    with self.subTest(book=book, capped=capped, hedge=hedge), tempfile.TemporaryDirectory() as tmp:
                        path = Path(tmp) / "restart.db"
                        with ExecutionJournal(path) as journal:
                            sm = self._submit(journal)
                            with self.assertRaises(Crash):
                                self._accept(sm, "cap" if capped else "confirm", storno_activated=False,
                                             ticket_storno_deadline_at=self.now + 2, crash_hook=crash)
                        with ExecutionJournal(path) as journal:
                            sm, _ = ExecutionStateMachine.recover(journal, "pair", now_ts=self.now + 2)
                            self.assertEqual(sm.state, ExecutionState.LEG1_UNCERTAIN)
                            args = dict(outcome="capped" if capped else "confirmed", accepted_cents=999 if capped else 1000,
                                        accepted_at=self.now + 1, accepted_odds="2.10",
                                        proof=ProviderOutcomeProof(book, "query", self.now + 2, ticket_id="receipt"))
                            if capped:
                                args.update(storno_activated=True, ticket_storno_deadline_at=self.now + 120)
                            sm.reconcile_leg1("query", self.now + 2, **args)
                        with ExecutionJournal(path) as journal:
                            sm, _ = ExecutionStateMachine.recover(journal, "pair", now_ts=self.now + 3)
                            self.assertTrue(sm.reconcile_leg1("query", self.now + 2, **args).replayed)
                            if hedge:
                                quote = replace(sm.leg2, confirmed_at=self.now + 3)
                                sm.enter_leg2_recalc("recalc", self.now + 3, leg2_quote=quote)
                                out = sm.evaluate_and_begin_leg2_submit("hedge", self.now + 3, leg2_quote=quote,
                                                                        storno_activated=True)
                                self.assertFalse(out.external_submit_allowed)
                            else:
                                sm.fail_leg2_prepare("reject", self.now + 3)
                            out = sm.begin_storno("cancel", self.now + 3, storno_activated=True,
                                                  ticket_deadline_at=self.now + 120)
                            self.assertFalse(out.external_submit_allowed)
                            self.assertEqual(sm.state, ExecutionState.MANUAL_INTERVENTION_REQUIRED)
                            self.assertIs(sm.runtime["leg1_storno_activated"], False)
                            self.assertEqual(len(journal.list_intents("pair")), 1)
                            journal.verify_execution_integrity("pair")

    def test_conditional_direct_fill_requires_activation_even_with_deadline(self):
        self.legs = [replace(self.legs[0], bookmaker="TipsportSK"), replace(self.legs[1], bookmaker="Synottip")]
        with ExecutionJournal(":memory:") as journal:
            sm = self._submit(journal)
            self._accept(sm, "confirm", ticket_storno_deadline_at=self.now + 45)
            sm.fail_leg2_prepare("reject", self.now + 2)
            self.assertFalse(sm.begin_storno("cancel", self.now + 3, storno_activated=True).external_submit_allowed)

    def test_ticket_query_can_only_shorten_protection_after_restart(self):
        self.legs = [replace(self.legs[0], bookmaker="TipsportSK"), replace(self.legs[1], bookmaker="Synottip")]
        for prepared, deadline, active, expected in ((8, 90, True, 8), (90, 8, True, 8),
                                                      (90, 90, True, 31), (90, 90, False, 31)):
            with self.subTest(prepared=prepared, deadline=deadline, active=active), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "query.db"
                with ExecutionJournal(path) as journal:
                    sm = ExecutionStateMachine.plan(journal, "plan", "pair", legs=self.legs, now_ts=self.now,
                                                    anchor_euros=10)
                    sm.begin_leg1_submit("submit", self.now, prepared_deadline_at=self.now + prepared)
                proof = Leg1ReceiptProof("TipsportSK", "lookup", self.now + 3, ticket_id="receipt",
                                         intent_id="pair:LEG1",
                                         fixture="f", market_id="m", selection_id="home", outcome="home",
                                         accepted_at=self.now + 1, storno_activated=active,
                                         ticket_storno_deadline_at=self.now + deadline)
                args = dict(outcome="confirmed", accepted_cents=1000, accepted_odds="2.10", accepted_at=self.now + 1,
                            storno_activated=True, ticket_storno_deadline_at=self.now + 120)
                with ExecutionJournal(path) as journal:
                    sm, _ = ExecutionStateMachine.recover(journal, "pair", now_ts=self.now + 2)
                    with self.assertRaises(ExecutionError):
                        sm.reconcile_leg1("query", self.now + 3, outcome="rejected", proof=proof)
                    for change in (dict(intent_id="other:LEG1"), dict(selection_id="away"), dict(accepted_at=self.now + 2),
                                   dict(observed_at=self.now), dict(observed_at=self.now + 4),
                                   dict(evidence_type="provider_rejection_receipt")):
                        with self.assertRaises(ExecutionError):
                            sm.reconcile_leg1("query", self.now + 3, proof=replace(proof, **change), **args)
                        self.assertEqual(sm.state, ExecutionState.LEG1_UNCERTAIN)
                    sm.reconcile_leg1("query", self.now + 3, proof=proof, **args)
                    sm.fail_leg2_prepare("reject", self.now + 4)
                with ExecutionJournal(path) as journal:
                    sm, _ = ExecutionStateMachine.recover(journal, "pair", now_ts=self.now + 5)
                    self.assertIs(sm.runtime["leg1_storno_activated"], active)
                    self.assertEqual(sm.runtime["leg1_storno_deadline_at"], self.now + expected)
                    with self.assertRaises(IdempotencyConflictError):
                        sm.reconcile_leg1("query", self.now + 3, proof=replace(proof, storno_activated=not active), **args)
                    out = sm.begin_storno("cancel", self.now + 5, storno_activated=True, ticket_deadline_at=self.now + 100)
                    self.assertIs(out.external_submit_allowed, active)
                    journal.verify_execution_integrity("pair")

    def test_prepared_estimate_cannot_extend_unreported_conditional_deadline(self):
        self.legs = [replace(self.legs[0], bookmaker="TipsportSK"), replace(self.legs[1], bookmaker="Synottip")]
        with ExecutionJournal(":memory:") as journal:
            sm = ExecutionStateMachine.plan(journal, "plan", "pair", legs=self.legs, now_ts=self.now, anchor_euros=10)
            sm.begin_leg1_submit("submit", self.now, prepared_deadline_at=self.now + 90)
            replay = sm.begin_leg1_submit("submit", self.now, prepared_deadline_at=int(self.now + 90))
            self.assertTrue(replay.replayed)
            self.assertFalse(replay.external_submit_allowed)
            with self.assertRaises(IdempotencyConflictError):
                sm.begin_leg1_submit("submit", self.now, prepared_deadline_at=self.now + 91)
            self._accept(sm, "confirm", storno_activated=True)
            sm.fail_leg2_prepare("reject", self.now + 2)
            self.assertFalse(sm.begin_storno("cancel", self.now + 31).external_submit_allowed)
            self.assertEqual(sm.runtime["leg1_storno_deadline_at"], self.now + 31)

    def test_clock_rollback_cannot_reopen_expired_query_protection(self):
        for hedge in (True, False):
            with self.subTest(hedge=hedge), ExecutionJournal(":memory:") as journal:
                sm = self._submit(journal, reconcile=True)
                proof = Leg1ReceiptProof("FortunaSK", "lookup", self.now + 8, ticket_id="receipt",
                                         intent_id="pair:LEG1", fixture="f", market_id="m", selection_id="home",
                                         outcome="home", accepted_at=self.now + 1, storno_activated=True,
                                         ticket_storno_deadline_at=self.now + 10)
                sm.reconcile_leg1("lookup", self.now + 11, outcome="confirmed", accepted_cents=1000,
                                  accepted_odds="2.10", accepted_at=self.now + 1, proof=proof)
                if hedge:
                    quote = replace(sm.leg2, confirmed_at=self.now + 9)
                    sm.enter_leg2_recalc("recalc", self.now + 9, leg2_quote=quote)
                    out = sm.evaluate_and_begin_leg2_submit("hedge", self.now + 9, leg2_quote=quote)
                    self.assertFalse(out.external_submit_allowed)
                else:
                    sm.fail_leg2_prepare("reject", self.now + 9)
                self.assertFalse(sm.begin_storno("cancel", self.now + 9).external_submit_allowed)
                self.assertEqual(len(journal.list_intents("pair")), 1)

    def test_pilot_rejects_nonfinal_input_before_mutating_either_half(self):
        from unittest.mock import patch
        from .tests_live_settlement import lab_plan, lab_semantics, reviewed
        legs = tuple(replace(l, outcome=s, semantics=lab_semantics()) for l, s in zip(self.legs, ("over", "under")))
        plan = lab_plan(legs, (1000, 1000))
        with ExecutionJournal(":memory:") as journal, reviewed(plan):
            sm = ExecutionStateMachine.plan(journal, "plan", "pair", legs=legs, now_ts=self.now,
                                            event={"pilot_plan": plan, "sport": "soccer"},
                                            pilot_stakes_cents=(1000, 1000), pilot_min_roi_bp=100)
            self.assertTrue(sm.begin_leg1_submit("submit", self.now).external_submit_allowed)
            self._accept(sm, "confirm", storno_activated=True)
            sm.fail_leg2_prepare("reject", self.now + 2)
            self.assertTrue(sm.begin_storno("cancel", self.now + 3).external_submit_allowed)
            cp = CancellationProof("receipt", sm.leg1.bookmaker, "proof", self.now + 4, "provider_storno_receipt")
            lr = LedgerRefundConfirmation("receipt", sm.leg1.bookmaker, "credit", 1000, self.now + 5,
                currency="EUR", source="ledger_credit", direction="credit", entry_type="storno_refund",
                schema="refund_credit/v1", provider_status="fixture_final", credit_finality=CreditFinality.FINAL,
                observed_at=self.now + 6)
            before = journal.connection.total_changes
            with self.assertRaises(StornoConfirmationError):
                sm.record_ledger_refund_confirmation("refund", self.now + 6, lr)
            with patch("surebet.execution.state_machine._FINAL_CREDIT_STATUSES",
                       frozenset({(sm.leg1.bookmaker, "ledger_credit", "fixture_final")})):
                for bad in (replace(lr, provider_status="pending"), replace(lr, provider_status="posted"),
                            replace(lr, credit_finality=CreditFinality.REVERSED), replace(lr, credit_finality="final"),
                            replace(lr, schema=None), replace(lr, direction="debit"), replace(lr, entry_type="bonus"),
                            replace(lr, confirmed_at=self.now+3), replace(lr, observed_at=self.now+7),
                            replace(lr, ledger_entry_id="proof"), replace(lr, metadata={"unknown": True}),
                            LedgerRefundConfirmation("receipt", sm.leg1.bookmaker, "credit", 1000, self.now + 5)):
                    with self.assertRaises(StornoConfirmationError):
                        sm.confirm_storno("refund", self.now + 6, cancellation_proof=cp, ledger_refund=bad)
                self.assertEqual(journal.connection.total_changes, before)
                self.assertIsNone(sm.runtime["cancellation_proof"])
                self.assertIsNone(sm.runtime["ledger_refund_confirmation"])
                sm.record_cancellation_proof("proof", self.now + 5, cp)
                with self.assertRaises(StornoConfirmationError):
                    sm.record_ledger_refund_confirmation("credit", self.now + 4, replace(
                        lr, observed_at=self.now + 4, confirmed_at=self.now + 4))
                sm.confirm_storno("refund", self.now + 6, ledger_refund=lr)
            # An exact, already committed v1 command replays even with no trusted statuses.
            self.assertTrue(sm.confirm_storno("refund", self.now + 6, ledger_refund=lr).replayed)
            with self.assertRaises(IdempotencyConflictError):
                sm.confirm_storno("refund", self.now + 6, ledger_refund=replace(lr, provider_status="posted"))
            journal.verify_execution_integrity("pair")

    def test_refund_commands_replay_both_stored_encodings_and_new_typed_proofs(self) -> None:
        for kind, action, slot in (
            ("RECORD_LEDGER_REFUND", "record_ledger_refund_confirmation", "refund"),
            ("STORNO_CONFIRM", "confirm_storno", "ledger_refund"),
            ("RECONCILE_STORNO", "reconcile_storno", "ledger_refund"),
        ):
            for encoding in ("historical", "double-null", "new", "explicit", "direction-only", "type-only"):
                with self.subTest(kind=kind, encoding=encoding):
                    self._check_refund_replay(kind, action, slot, encoding)

    def _check_refund_replay(self, kind, action, slot, encoding):
        # Feed the previous writers' exact dictionaries to the real journal at commit
        # time. All state, proof validation, intents and recovery use the public API.
        class SeedJournal(ExecutionJournal):
            def record_transition(self, *args, **kwargs):
                if kwargs["command_kind"] == kind and encoding != "new":
                    kwargs["payload"] = {**kwargs["payload"], slot: encoded}
                return super().record_transition(*args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "journal.sqlite3"
            with SeedJournal(path) as journal:
                sm = self._submit(journal)
                self._accept(sm, "confirm", storno_activated=True)
                sm.fail_leg2_prepare("reject", self.now + 2)
                self.assertTrue(sm.begin_storno("cancel", self.now + 3).external_submit_allowed)
                if kind == "RECONCILE_STORNO":
                    sm.mark_storno_uncertain("unknown", self.now + 4)
                base = dict(ticket_id="receipt", bookmaker=sm.leg1.bookmaker, ledger_entry_id="credit",
                            refunded_cents=sm.runtime["leg1_accepted_cents"], confirmed_at=self.now + 5,
                            currency="EUR", source="ledger_payment", metadata={"nested": {"direction": None}})
                nulls = dict(base, direction=None, entry_type=None)
                explicit = dict(base, direction="credit", entry_type="storno_refund")
                encoded = {
                    "historical": base, "double-null": nulls, "new": base, "explicit": explicit,
                    "direction-only": dict(nulls, direction="credit"),
                    "type-only": dict(nulls, entry_type="storno_refund"),
                }[encoding]
                # Construct past commands without sending a partial v1 proof as new input.
                args = {slot: LedgerRefundConfirmation(**base)}
                if slot == "ledger_refund":
                    args["cancellation_proof"] = CancellationProof("receipt", sm.leg1.bookmaker, "proof", self.now + 4)
                first = getattr(sm, action)("refund", self.now + 5, **args)
                self.assertFalse(first.replayed)
                journal.verify_execution_integrity("pair")

            with ExecutionJournal(path) as journal:
                sm, recovery = ExecutionStateMachine.recover(journal, "pair", now_ts=self.now + 6)
                self.assertEqual(recovery.recovered_from_inflight, slot == "refund")
                entries = journal.list_entries("pair")
                intents = journal.list_intents("pair")
                record = journal.get_execution("pair")
                row, = (e for e in entries if e.command_kind == kind)
                self.assertEqual(row.payload[slot], encoded)
                self.assertEqual(row.payload_sha256, payload_sha256(kind, "pair", row.payload))
                before = journal.connection.total_changes

                def check(payload):
                    return journal.check_idempotency("refund", kind, "pair", payload)

                def replay(payload):
                    return journal.replay_if_committed("refund", {kind}, "pair", payload)

                def duplicate(payload):
                    return journal.record_transition(
                        "refund", "pair", command_kind=kind, allowed_from={row.from_state},
                        to_state=row.to_state, event_type=row.event_type, payload=payload, recorded_at=row.recorded_at,
                    )

                def duplicate_with_kinds(payload):
                    return journal.record_transition(
                        "refund", "pair", command_kind="OTHER", expected_kinds={"OTHER", kind},
                        allowed_from={row.from_state}, to_state=row.to_state, event_type=row.event_type,
                        payload=payload, recorded_at=row.recorded_at,
                    )

                def public(payload):
                    return getattr(sm, action)("refund", self.now + 5, **{**args, slot: payload[slot]})

                typed = {**row.payload, slot: LedgerRefundConfirmation(**row.payload[slot])}
                for call in (check, replay, duplicate, duplicate_with_kinds, public):
                    with self.subTest(api=call.__name__):
                        out = call(typed)
                        self.assertTrue(out.replayed)
                        self.assertEqual((out.seq, out.state), (first.seq, first.state))
                        if call is public:
                            self.assertFalse(out.external_submit_allowed)
                            self.assertEqual(out.details, first.details)
                        else:
                            self.assertEqual(out.result, first.details)
                            self.assertTrue(call(row.payload).replayed)
                            missing_metadata = {k: v for k, v in encoded.items() if k != "metadata"}
                            for raw in (base, nulls, dict(base, direction=None), dict(base, entry_type=None), missing_metadata):
                                if raw != encoded:
                                    with self.assertRaises(IdempotencyConflictError):
                                        call({**row.payload, slot: raw})
                        for changed in (
                            nulls, explicit, dict(nulls, direction="credit"), dict(nulls, entry_type="storno_refund"),
                            dict(explicit, direction="debit"), dict(explicit, entry_type="bonus"),
                            dict(encoded, metadata={}), dict(encoded, source="ledger_credit"),
                            dict(encoded, ledger_entry_id="other"),
                        ):
                            if changed == {**nulls, **encoded}:
                                continue
                            with self.assertRaises(IdempotencyConflictError):
                                call({**row.payload, slot: LedgerRefundConfirmation(**changed)})
                self.assertEqual(journal.connection.total_changes, before)
                self.assertEqual(journal.list_entries("pair"), entries)
                self.assertEqual(journal.list_intents("pair"), intents)
                self.assertEqual(journal.get_execution("pair"), record)
                journal.verify_execution_integrity("pair")

    def test_only_exact_refund_dto_at_its_command_slot_uses_the_historical_digest(self) -> None:
        class DerivedRefund(LedgerRefundConfirmation):
            pass

        base = dict(ticket_id="receipt", bookmaker="FortunaSK", ledger_entry_id="credit", refunded_cents=1,
                    confirmed_at=self.now, currency="EUR", source="ledger_payment", metadata={})
        refund = LedgerRefundConfirmation(**base)
        nulls = dict(base, direction=None, entry_type=None)
        kind = "RECORD_LEDGER_REFUND"
        self.assertEqual(canonical_json(refund), canonical_json(dict(
            nulls, schema=None, credit_finality=None, provider_status=None, observed_at=None)))
        for command, slot, value in (
            ("OTHER", "refund", refund), (kind, "ledger_refund", refund), (kind, "refund", DerivedRefund(**base)),
            (kind, "refund", nulls), (kind, "refund", replace(refund, direction="")),
            (kind, "refund", replace(refund, entry_type="storno_refund")),
        ):
            with self.subTest(command=command, slot=slot, evidence=type(value).__name__):
                payload = {"action": "record_ledger_refund_confirmation", slot: value}
                raw = value if isinstance(value, dict) else asdict(value)
                if command == kind and slot == "refund" and type(value) is LedgerRefundConfirmation:
                    raw = {k: raw[k] for k in nulls}
                self.assertEqual(payload_sha256(command, "pair", payload),
                                 payload_sha256(command, "pair", {**payload, slot: raw}))
                self.assertNotEqual(payload_sha256(command, "pair", payload),
                                    payload_sha256(command, "pair", {**payload, slot: base}))
        typed = {"action": "record_ledger_refund_confirmation", "refund": refund}
        self.assertEqual(payload_sha256(kind, "pair", typed), payload_sha256(kind, "pair", {**typed, "refund": base}))

    def test_replay_checks_stored_payload_before_trusting_the_callers_digest(self) -> None:
        with ExecutionJournal(":memory:") as journal:
            sm = self._submit(journal)
            self._accept(sm, "confirm", storno_activated=True)
            sm.fail_leg2_prepare("reject", self.now + 2)
            sm.begin_storno("cancel", self.now + 3)
            refund = LedgerRefundConfirmation("receipt", sm.leg1.bookmaker, "credit",
                                              sm.runtime["leg1_accepted_cents"], self.now + 4)
            sm.record_ledger_refund_confirmation("refund", self.now + 4, refund)
            entries = journal.list_entries("pair")
            plan, row = entries[0], entries[-1]
            typed = {**row.payload, "refund": refund}
            before = journal.connection.total_changes

            def duplicate(kind, expected=None):
                return journal.record_transition(
                    row.command_id, "pair", command_kind=kind, expected_kinds=expected,
                    allowed_from={row.from_state}, to_state=row.to_state, event_type=row.event_type,
                    payload=typed, recorded_at=row.recorded_at,
                )

            routes = {
                "create": lambda: journal.create_execution(
                    plan.command_id, "pair", snapshot={}, runtime={}, payload=plan.payload, recorded_at=plan.recorded_at),
                "check": lambda: journal.check_idempotency(row.command_id, row.command_kind, "pair", row.payload),
                "replay": lambda: journal.replay_if_committed(row.command_id, {row.command_kind}, "pair", typed),
                "transaction": lambda: duplicate(row.command_kind),
                "multiple kinds": lambda: duplicate("OTHER", {"OTHER", row.command_kind}),
                "public": lambda: sm.record_ledger_refund_confirmation(row.command_id, self.now + 4, refund),
            }
            # Simulate damaged reads, including cases the SQLite constraints
            # prohibit inserting. The real append-only records remain untouched.
            def read_row(cursor, values):
                stored = sqlite3.Row(cursor, values)
                if "payload_json" not in stored.keys():
                    return stored
                data = dict(stored)
                if fault == "missing":
                    del data["payload_json"]
                elif fault == "bytes":
                    data["payload_json"] = data["payload_json"].encode()
                elif fault == "digest":
                    data["payload_sha256"] = None
                elif fault == "formatted":
                    data["payload_json"] = json.dumps(json.loads(data["payload_json"]), indent=2)
                elif fault == "duplicate":
                    data["payload_json"] = '{"action":"other",' + data["payload_json"][1:]
                else:
                    data["payload_json"] = replacement
                return data

            journal.connection.row_factory = read_row
            try:
                for fault, replacement in (
                    ("missing", None), ("null column", None), ("bytes", None), ("digest", None), ("duplicate", None),
                    ("malformed", '{"private-test-marker":'), ("changed", '{"private-test-marker":true}'),
                    ("nonfinite", '{"private-test-marker":1e999}'), ("array", "[]"), ("null", "null"),
                ):
                    for route, call in routes.items():
                        with self.subTest(fault=fault, route=route):
                            with self.assertRaises(JournalIntegrityError) as caught:
                                call()
                            self.assertNotIn("private-test-marker", str(caught.exception))
                            self.assertFalse(journal.connection.in_transaction)
                            self.assertEqual(journal.connection.total_changes, before)
                fault = "duplicate"
                with self.assertRaises(JournalIntegrityError):
                    journal.verify_execution_integrity("pair")
                fault = "formatted"
                for route, call in routes.items():
                    with self.subTest(formatted=route):
                        self.assertTrue(call().replayed)
            finally:
                journal.connection.row_factory = sqlite3.Row
            self.assertEqual(journal.list_entries("pair"), entries)
            journal.verify_execution_integrity("pair")
            for route, call in routes.items():
                with self.subTest(valid=route):
                    self.assertTrue(call().replayed)
            self.assertEqual(journal.connection.total_changes, before)

    def test_stored_command_must_be_an_object_even_when_its_digest_matches(self) -> None:
        with ExecutionJournal(":memory:") as journal:
            journal.create_execution("plan", "pair", snapshot={}, runtime={}, payload={}, recorded_at=self.now)
            for value in (None, False, 0, "private-test-marker", []):
                with self.subTest(value_type=type(value).__name__):
                    def read_row(cursor, values):
                        data = dict(sqlite3.Row(cursor, values))
                        data["payload_json"] = canonical_json(value)
                        data["payload_sha256"] = payload_sha256("PLAN", "pair", value)
                        return data

                    journal.connection.row_factory = read_row
                    with self.assertRaises(JournalIntegrityError):
                        journal.check_idempotency("plan", "PLAN", "pair", value)
            journal.connection.row_factory = sqlite3.Row
            journal.verify_execution_integrity("pair")

    def test_receipt_survives_early_rejection_reopen_and_conflicting_replay(self) -> None:
        for route in ("confirm", "cap", "confirmed", "capped"):
            for early in ("prepare", "recalc"):
                for active, duration in ((False, 50), (True, 3), (True, 50)):
                    with self.subTest(route=route, early=early, active=active, duration=duration), \
                            tempfile.TemporaryDirectory() as tmp:
                        path = Path(tmp) / "receipt.db"
                        evidence = dict(storno_activated=active, ticket_storno_deadline_at=self.now + duration)
                        with ExecutionJournal(path) as journal:
                            sm = self._submit(journal, reconcile=route in ("confirmed", "capped"))
                            fill = self._accept(sm, route, **evidence)
                            if early == "prepare":
                                sm.fail_leg2_prepare("reject", self.now + 2)
                            else:
                                sm.enter_leg2_recalc("reject", self.now + 2, storno_on_unavailable=True,
                                                     leg2_quote=replace(sm.leg2, status="closed"))
                            self.assertEqual(sm.state, ExecutionState.LEG2_REJECTED_STORNO_NEEDED)
                        with ExecutionJournal(path) as journal:
                            sm, _ = ExecutionStateMachine.recover(journal, "pair", now_ts=self.now + 3)
                            replay = self._accept(sm, route, **evidence)
                            self.assertTrue(replay.replayed)
                            self.assertFalse(replay.external_submit_allowed)
                            self.assertEqual(replay.seq, fill.seq)
                            same_time = dict(evidence, ticket_storno_deadline_at=int(self.now + duration))
                            self.assertTrue(self._accept(sm, route, **same_time).replayed)
                            for change in (dict(storno_activated=not active),
                                           dict(ticket_storno_deadline_at=self.now + 100)):
                                with self.assertRaises(IdempotencyConflictError):
                                    self._accept(sm, route, **(evidence | change))
                            out = sm.begin_storno("cancel", self.now + 3, storno_activated=True,
                                                  ticket_deadline_at=self.now + 100)
                            allowed = active and duration == 50
                            self.assertIs(out.external_submit_allowed, allowed)
                            self.assertEqual(out.state, ExecutionState.STORNO_SUBMITTING if allowed
                                             else ExecutionState.MANUAL_INTERVENTION_REQUIRED)
                            self.assertEqual(len(journal.list_intents("pair")), 2 if allowed else 1)
                            journal.verify_execution_integrity("pair")

    def test_acceptance_and_evidence_commit_together(self) -> None:
        class Crash(BaseException):
            pass

        for boundary in ("before_commit", "after_commit"):
            def crash(stage):
                if stage == boundary:
                    raise Crash

            with self.subTest(boundary=boundary), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "atomic.db"
                with ExecutionJournal(path) as journal:
                    sm = self._submit(journal)
                    with self.assertRaises(Crash):
                        self._accept(sm, "confirm", storno_activated=False,
                                     ticket_storno_deadline_at=self.now + 2, crash_hook=crash)
                with ExecutionJournal(path) as journal:
                    sm, _ = ExecutionStateMachine.recover(journal, "pair", now_ts=self.now + 2)
                    if boundary == "before_commit":
                        self.assertEqual(sm.state, ExecutionState.LEG1_UNCERTAIN)
                        self.assertIsNone(sm.runtime["leg1_accepted_at"])
                        self.assertIsNone(sm.runtime.get("leg1_storno_deadline_at"))
                        with self.assertRaises(UncertainOutcomeRetryForbiddenError):
                            sm.begin_leg1_submit("retry", self.now + 2)
                    else:
                        self.assertEqual(sm.state, ExecutionState.LEG1_CONFIRMED)
                        self.assertIs(sm.runtime["leg1_storno_activated"], False)
                        self.assertEqual(sm.runtime["leg1_storno_deadline_at"], self.now + 2)
                    self.assertEqual(len(journal.list_intents("pair")), 1)

    def test_earlier_plan_and_revoked_receipt_block_even_a_fresh_hedge(self) -> None:
        for active, limit in ((True, 3), (False, 50)):
            with self.subTest(active=active), tempfile.TemporaryDirectory() as tmp, \
                    ExecutionJournal(Path(tmp) / "hedge.db") as journal:
                self.legs[0] = replace(self.legs[0], ticket_storno_deadline_at=self.now + limit)
                sm = self._submit(journal)
                self._accept(sm, "confirm", storno_activated=active, ticket_storno_deadline_at=self.now + 100)
                self.assertEqual(sm.runtime["leg1_storno_deadline_at"], self.now + limit)
                quote = replace(sm.leg2, confirmed_at=self.now + 2)
                sm.enter_leg2_recalc("recalc", self.now + 2, leg2_quote=quote)
                out = sm.evaluate_and_begin_leg2_submit("hedge", self.now + 3, leg2_quote=quote,
                                                       storno_activated=True, ticket_storno_deadline_at=self.now + 100)
                self.assertEqual(out.state, ExecutionState.LEG2_REJECTED_STORNO_NEEDED)
                self.assertFalse(out.external_submit_allowed)
                self.assertEqual(len(journal.list_intents("pair")), 1)

    def test_malformed_evidence_cannot_commit_and_legacy_command_replays(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, ExecutionJournal(Path(tmp) / "legacy.db") as journal:
            sm = self._submit(journal)
            for evidence in (dict(storno_activated=1), dict(storno_activated="false"),
                             dict(ticket_storno_deadline_at=True), dict(ticket_storno_deadline_at=float("nan"))):
                with self.assertRaises(ValueError):
                    self._accept(sm, "confirm", **evidence)
                self.assertEqual(sm.state, ExecutionState.LEG1_SUBMITTING)
            self._accept(sm, "confirm")
            legacy = {"action": "confirm_leg1", "ticket_id": "receipt", "accepted_cents": 1000,
                      "accepted_odds": "2.10", "accepted_at": self.now + 1}
            self.assertIsNotNone(journal.replay_if_committed("fill", {"LEG1_CONFIRM"}, "pair", legacy))
            self.assertTrue(self._accept(sm, "confirm", storno_activated=None, ticket_storno_deadline_at=None).replayed)
            # A pre-upgrade record may contain a positive flag copied from preparation.
            journal.connection.execute(
                "UPDATE executions SET runtime_json=json_remove(runtime_json, '$.leg1_protection_source') "
                "WHERE execution_id='pair'")
            sm = ExecutionStateMachine(journal, "pair")
            sm.fail_leg2_prepare("reject", self.now + 2)
            self.assertFalse(sm.begin_storno("cancel", self.now + 3, storno_activated=True).external_submit_allowed)
            self.assertEqual(len(journal.list_intents("pair")), 1)

    def test_receipt_hints_cannot_replace_provider_proof_or_clear_uncertainty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, ExecutionJournal(Path(tmp) / "unknown.db") as journal:
            sm = self._submit(journal, reconcile=True)
            with self.assertRaises(ExecutionError):
                sm.reconcile_leg1("fill", self.now + 1, outcome="confirmed", accepted_at=self.now + 1,
                                  accepted_cents=1000, accepted_odds="2.10", storno_activated=True,
                                  ticket_storno_deadline_at=self.now + 60)
            self.assertEqual(sm.state, ExecutionState.LEG1_UNCERTAIN)
            self.assertIsNone(sm.runtime.get("leg1_storno_deadline_at"))
            with self.assertRaises(UncertainOutcomeRetryForbiddenError):
                sm.begin_storno("cancel", self.now + 2, storno_activated=True)
            self.assertEqual(len(journal.list_intents("pair")), 1)

    def test_skew_does_not_extend_provider_deadline_after_restart(self) -> None:
        from surebet.execution.pilot_engine import _resolve_leg1_storno_deadline

        raw = 10.00000000000007
        deadline = _resolve_leg1_storno_deadline("FortunaSK", raw, storno_activated=True)
        self.assertLessEqual(Decimal(str(deadline)), Decimal(str(raw)) + 600)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "skew.db"
            with ExecutionJournal(path) as journal:
                sm = self._submit(journal)
                raw = self.now - 5
                deadline = _resolve_leg1_storno_deadline("FortunaSK", raw, storno_activated=True)
                self.assertEqual(deadline, self.now + 595)
                fill = dict(ticket_id="receipt", accepted_cents=1000, accepted_odds="2.10",
                            storno_activated=True, ticket_storno_deadline_at=deadline)
                with self.assertRaises(ValueError):
                    sm.confirm_leg1("fill", self.now, accepted_at=raw, **fill)
                sm.confirm_leg1("fill", self.now, accepted_at=max(raw, self.now), **fill)
                sm.fail_leg2_prepare("reject", self.now + 1)
            with ExecutionJournal(path) as journal:
                sm, _ = ExecutionStateMachine.recover(journal, "pair", now_ts=self.now + 595)
                self.assertEqual(sm.runtime["leg1_accepted_at"], self.now)
                out = sm.begin_storno("cancel", self.now + 595, ticket_deadline_at=self.now + 900)
                self.assertEqual(out.state, ExecutionState.MANUAL_INTERVENTION_REQUIRED)
                self.assertFalse(out.external_submit_allowed)

    def test_bad_flags_neither_rank_as_protected_nor_authorize_the_reverse(self) -> None:
        for field in ("storno_activated", "storno_verified"):
            for value in ("false", 1, None):
                for mapping in (False, True):
                    with self.subTest(field=field, value=value, mapping=mapping), tempfile.TemporaryDirectory() as tmp, \
                            ExecutionJournal(Path(tmp) / "flags.db") as journal:
                        bad = replace(self.legs[0], **{field: value})
                        legs = (asdict(bad) if mapping else bad, self.legs[1])
                        sm = ExecutionStateMachine.plan(journal, "plan", "pair", legs=legs, now_ts=self.now)
                        self.assertEqual(sm.leg1.bookmaker, "Tipos")
                        self.assertIs(getattr(sm.leg2, field), False)
                        self.assertIs(sm.snapshot["leg_order_meta"][1]["is_verified_online_cancellable"], False)
                        out = sm.begin_leg1_submit("begin", self.now)
                        self.assertEqual(out.state, ExecutionState.ABORTED)
                        self.assertIn("invalid_storno_flags", sm.runtime["pre_submit_blocks"])
                        self.assertFalse(journal.list_intents("pair"))

    def test_missing_first_start_blocks_before_exposure_even_when_storno_optional(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, ExecutionJournal(Path(tmp) / "start.db") as journal:
            legs = (replace(self.legs[0], event_start_at=None), self.legs[1])
            sm = ExecutionStateMachine.plan(journal, "plan", "pair", legs=legs, now_ts=self.now,
                                            policy=ExecutionPolicy(require_online_cancellable_leg1=False))
            out = sm.begin_leg1_submit("begin", self.now)
            self.assertEqual(out.state, ExecutionState.ABORTED)
            self.assertIn("missing_event_start", sm.runtime["pre_submit_blocks"])
            self.assertFalse(journal.list_intents("pair"))

    def test_non_native_clock_does_not_pass_fresh_hedge_by_rounding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, ExecutionJournal(Path(tmp) / "clock.db") as journal:
            sm = self._submit(journal)
            self._accept(sm, "confirm")
            quote = replace(sm.leg2, confirmed_at=self.now + 2)
            sm.enter_leg2_recalc("recalc", self.now + 2, leg2_quote=quote)
            out = sm.evaluate_and_begin_leg2_submit("hedge", Decimal(self.now + 3), leg2_quote=quote)
            self.assertFalse(out.external_submit_allowed)
            self.assertIn("leg2_hedge_not_fresh", out.details["reasons"])

    def test_leg2_start_must_match_at_recalc_and_final_gate(self) -> None:
        for at_recalc in (True, False):
            for start in (None, True, self.now + 1, self.now + 2, self.now + 30, self.now + 7200,
                          float("inf"), float("nan"), self.now + 3600):
                with self.subTest(at_recalc=at_recalc, start=start), tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "start.db"
                    with ExecutionJournal(path) as journal:
                        sm = self._submit(journal)
                        self._accept(sm, "confirm", storno_activated=True)
                        fresh = replace(sm.leg2, confirmed_at=self.now + 2)
                        quote = replace(fresh, event_start_at=start)
                        if not at_recalc:
                            sm.enter_leg2_recalc("recalc", self.now + 2, leg2_quote=fresh)
                    with ExecutionJournal(path) as journal:
                        sm, _ = ExecutionStateMachine.recover(journal, "pair", now_ts=self.now + 2)
                        gate = sm.enter_leg2_recalc if at_recalc else sm.evaluate_and_begin_leg2_submit
                        valid = start == self.now + 3600
                        if isinstance(start, float) and not math.isfinite(start):
                            # Non-finite JSON cannot enter the command journal.
                            with self.assertRaises(ValueError):
                                gate("check", self.now + 2, leg2_quote=quote)
                        else:
                            out = gate("check", self.now + 2, leg2_quote=quote)
                            expected = ExecutionState.LEG2_RECALC if at_recalc else ExecutionState.LEG2_SUBMITTING
                            self.assertEqual(out.state, expected if valid else ExecutionState.LEG2_REJECTED_STORNO_NEEDED)
                            self.assertIs(out.external_submit_allowed, valid and not at_recalc)
                            replay = gate("check", self.now + 2, leg2_quote=quote)
                            self.assertTrue(replay.replayed)
                            self.assertFalse(replay.external_submit_allowed)
                        self.assertEqual(len(journal.list_intents("pair")), 2 if valid and not at_recalc else 1)

    def test_conditional_window_without_ticket_survives_reopen_and_late_override(self) -> None:
        for book in ("TipsportSK", "MonacoBetSK"):
            self.legs = [replace(self.legs[0], bookmaker=book), replace(self.legs[1], bookmaker="Synottip")]
            for hedge in (True, False):
                for elapsed in (29, 30, 31):
                    with self.subTest(book=book, hedge=hedge, elapsed=elapsed), tempfile.TemporaryDirectory() as tmp:
                        path = Path(tmp) / "window.db"
                        with ExecutionJournal(path) as journal:
                            sm = self._submit(journal)
                            self._accept(sm, "confirm", storno_activated=True)
                        now = self.now + 1 + elapsed
                        with ExecutionJournal(path) as journal:
                            sm, _ = ExecutionStateMachine.recover(journal, "pair", now_ts=now)
                            if hedge:
                                quote = replace(sm.leg2, confirmed_at=now)
                                sm.enter_leg2_recalc("recalc", now, leg2_quote=quote)
                                out = sm.evaluate_and_begin_leg2_submit(
                                    "hedge", now, leg2_quote=quote, ticket_storno_deadline_at=now + 90)
                            else:
                                sm.fail_leg2_prepare("reject", now)
                                out = sm.begin_storno("cancel", now, ticket_deadline_at=now + 90)
                            self.assertIs(out.external_submit_allowed, elapsed < 30)
                            self.assertEqual(sm.runtime["leg1_storno_deadline_at"], self.now + 31)
                            self.assertEqual(len(journal.list_intents("pair")), 2 if elapsed < 30 else 1)


class StateMachineAndJournalTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "exec_journal.sqlite3"
        self.now = _ts_bratislava(2026, 12, 15, 12, 0)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _legs(self, b1: str = "Stake", b2: str = "FortunaSK", p1: str = "2.10", p2: str = "2.10") -> list[LegQuote]:
        return [
            LegQuote(bookmaker=b1, price=p1, outcome="home", fixture="fx1", market_id="m1", selection_id="s1",
                     confirmed_at=self.now - 1.0, event_start_at=self.now + 3600.0),
            LegQuote(bookmaker=b2, price=p2, outcome="away", fixture="fx2", market_id="m2", selection_id="s2",
                     confirmed_at=self.now - 1.0, event_start_at=self.now + 3600.0),
        ]

    def test_happy_path_storno_ordering_and_wal_append_only(self) -> None:
        with ExecutionJournal(self.db_path) as journal:
            self.assertEqual(journal.journal_mode.lower(), "wal")
            # Default fail-closed policy blocks SR jurisdiction-blocked Stake pre-submit with 0 intents,
            # while storno ordering STILL places FortunaSK ahead of Stake in PLANNED!
            sm_stake = ExecutionStateMachine.plan(
                journal,
                "cmd-plan-stake",
                "exec-stake-blocked",
                legs=self._legs("Stake", "FortunaSK"),
                policy=ExecutionPolicy(),
                now_ts=self.now,
                anchor_euros=10,
            )
            self.assertEqual(sm_stake.leg1.bookmaker, "FortunaSK")
            self.assertEqual(sm_stake.leg2.bookmaker, "Stake")
            out_stake = sm_stake.begin_leg1_submit("cmd-l1-sub-stake", self.now)
            self.assertEqual(out_stake.state, ExecutionState.ABORTED)
            self.assertIn("jurisdiction_blocked", out_stake.details["blocks"])
            self.assertEqual(len(journal.list_intents("exec-stake-blocked")), 0)

            # Non-jurisdiction-blocked pair (Synottip rank 5 + FortunaSK rank 1): FortunaSK ALWAYS Leg 1!
            sm = ExecutionStateMachine.plan(
                journal,
                "cmd-plan",
                "exec-1",
                legs=self._legs("Synottip", "FortunaSK"),
                policy=ExecutionPolicy(),
                now_ts=self.now,
                anchor_euros=10,
            )
            self.assertEqual(sm.leg1.bookmaker, "FortunaSK")
            self.assertEqual(sm.leg2.bookmaker, "Synottip")
            self.assertEqual(sm.state, ExecutionState.PLANNED)

            out1 = sm.begin_leg1_submit("cmd-l1-sub", self.now)
            self.assertEqual(out1.state, ExecutionState.LEG1_SUBMITTING)
            self.assertTrue(out1.external_submit_allowed)

            # Append-only trigger check on journal_entries
            with self.assertRaises(sqlite3.DatabaseError):
                journal.connection.execute("UPDATE journal_entries SET event_type='TAMPER'")
            with self.assertRaises(sqlite3.DatabaseError):
                journal.connection.execute("DELETE FROM journal_entries")

            sm.confirm_leg1("cmd-l1-acc", self.now + 1, ticket_id="T1", accepted_cents=1000, accepted_odds="2.10", accepted_at=self.now + 1)
            self.assertEqual(sm.state, ExecutionState.LEG1_CONFIRMED)

            sm.enter_leg2_recalc("cmd-recalc", self.now + 2, leg2_quote=replace(sm.leg2, price="2.10", confirmed_at=self.now + 1.5))
            self.assertEqual(sm.state, ExecutionState.LEG2_RECALC)

            out2 = sm.evaluate_and_begin_leg2_submit("cmd-l2-sub", self.now + 2.5)
            self.assertEqual(out2.state, ExecutionState.LEG2_SUBMITTING)
            self.assertTrue(out2.external_submit_allowed)

            sm.confirm_leg2("cmd-l2-acc", self.now + 3, ticket_id="T2", accepted_cents=1000, accepted_odds="2.10", accepted_at=self.now + 3)
            self.assertEqual(sm.state, ExecutionState.HEDGED)
            self.assertTrue(sm.is_terminal)
            journal.verify_execution_integrity("exec-1")
            with self.assertRaises(InvalidStateTransitionError):
                sm.abort("cmd-abort-after", self.now + 4)

    def test_fraction_plan_and_fresh_quote_agree_after_capped_fill(self) -> None:
        below = Fraction(201, 100) - Fraction(1, 10**28)
        planned_net = math.floor(200 * below) - 400  # +1 cent
        capped_net = math.floor(100 * below) - 200  # break even
        first, second = self._legs("FortunaSK", "Synottip")
        text = "2.00" + "9" * 26
        for source, price, fresh in (
            ("plan", below, False),
            ("fresh", below, True),
            ("adapter", coerce_exact_odds(below), False),
            ("decimal", Decimal(text), False),
            ("text", text, False),
        ):
            with self.subTest(source=source), ExecutionJournal(":memory:") as journal:
                sm = ExecutionStateMachine.plan(
                    journal, "plan", "exec", legs=(first, replace(second, price=price)),
                    policy=ExecutionPolicy(per_arb_cap_cents=400), now_ts=self.now,
                )
                self.assertEqual((sm.runtime["planned_leg1_cents"], sm.runtime["planned_leg2_cents"]), (200, 200))
                self.assertEqual(sm.runtime["planned_worst_net_cents"], planned_net)
                sm.begin_leg1_submit("begin", self.now)
                sm.cap_leg1("cap", self.now + 1, ticket_id="T1", accepted_cents=100,
                            accepted_odds="2.10", accepted_at=self.now + 1)
                sm = ExecutionStateMachine(journal, "exec")
                quote = replace(second, price=below, confirmed_at=self.now + 1.5) if fresh else None
                result = sm.enter_leg2_recalc("recalc", self.now + 2, leg2_quote=quote,
                                              daily_turnover_remaining_cents=100)
                self.assertEqual(result.details["leg2_recalc_cents"], 100)
                self.assertEqual(result.details["worst_net_cents"], capped_net)
                self.assertEqual(Fraction(sm.leg2.price), below)
                self.assertEqual(Fraction(result.details["leg2_recalc_price"]), below)
                gate = sm.evaluate_and_begin_leg2_submit("gate", self.now + 2.5, daily_turnover_remaining_cents=100)
                self.assertEqual(gate.state, ExecutionState.LEG2_REJECTED_STORNO_NEEDED)
                self.assertFalse(gate.external_submit_allowed)
                self.assertIn("non_positive_worst_net", gate.details["reasons"])

    def test_plan_retains_rationals_outside_decimal_text_range(self) -> None:
        first, second = self._legs("FortunaSK", "Synottip")
        for price in (Fraction(201, 100) - Fraction(1, 10**101), Fraction(7, 3)):
            with self.subTest(price=price), ExecutionJournal(":memory:") as journal:
                sm = ExecutionStateMachine.plan(
                    journal, "plan", "exec", legs=(first, replace(second, price=price)), now_ts=self.now,
                )
                self.assertEqual(parse_price_fraction(sm.leg2.price), price)

    def test_leg1_capped_preserves_odd_cents_and_live_odds_movement_storno(self) -> None:
        with ExecutionJournal(self.db_path) as journal:
            # 1) LEG1_CAPPED preserves exact 413 cents -> LEG2_RECALC whole-euro Leg 2 -> HEDGED
            sm = ExecutionStateMachine.plan(
                journal, "c1", "exec-cap-ok",
                legs=self._legs("Synottip", "NikeSK", p1="2.20", p2="2.20"),
                policy=ExecutionPolicy(), now_ts=self.now, anchor_euros=10,
            )
            self.assertEqual(sm.leg1.bookmaker, "NikeSK")
            sm.begin_leg1_submit("c2", self.now)
            sm.cap_leg1("c3", self.now + 1, ticket_id="NIKE-1", accepted_cents=413, accepted_odds="2.20", accepted_at=self.now + 1)
            self.assertEqual(sm.state, ExecutionState.LEG1_CAPPED)
            self.assertEqual(sm.runtime["leg1_accepted_cents"], 413)

            r = sm.enter_leg2_recalc("c4", self.now + 2, leg2_quote=replace(sm.leg2, price="2.15", confirmed_at=self.now + 1.5))
            self.assertEqual(r.details["leg1_accepted_cents"], 413)
            self.assertEqual(r.details["leg2_recalc_cents"], 400)
            self.assertGreater(r.details["worst_net_cents"], 0)
            out = sm.evaluate_and_begin_leg2_submit("c5", self.now + 2.5)
            self.assertEqual(out.state, ExecutionState.LEG2_SUBMITTING)
            sm.confirm_leg2("c6", self.now + 3, ticket_id="SYN-2", accepted_cents=400, accepted_odds="2.15", accepted_at=self.now + 3)
            self.assertEqual(sm.state, ExecutionState.HEDGED)

            # 2) Live odds crash in LEG2_RECALC -> worst_net <= 0 -> LEG2_REJECTED_STORNO_NEEDED
            sm2 = ExecutionStateMachine.plan(
                journal, "d1", "exec-crash-odds",
                legs=self._legs("FortunaSK", "Tipos", p1="2.10", p2="2.10"),
                policy=ExecutionPolicy(), now_ts=self.now, anchor_euros=10,
            )
            sm2.begin_leg1_submit("d2", self.now)
            sm2.cap_leg1("d3", self.now + 1, ticket_id="FORT-1", accepted_cents=413, accepted_odds="2.00", accepted_at=self.now + 1)
            sm2.enter_leg2_recalc("d4", self.now + 2, leg2_quote=replace(sm2.leg2, price="1.90", confirmed_at=self.now + 1.5))
            out_rej = sm2.evaluate_and_begin_leg2_submit("d5", self.now + 2.5)
            self.assertEqual(out_rej.state, ExecutionState.LEG2_REJECTED_STORNO_NEEDED)
            self.assertFalse(out_rej.external_submit_allowed)

    def test_strict_refund_confirmation_contract_rejects_balance_delta_and_single_proof(self) -> None:
        with ExecutionJournal(self.db_path) as journal:
            sm = ExecutionStateMachine.plan(
                journal, "s1", "exec-storno",
                legs=self._legs("FortunaSK", "NikeSK", p1="2.10", p2="2.10"),
                policy=ExecutionPolicy(), now_ts=self.now, anchor_euros=10,
            )
            sm.begin_leg1_submit("s2", self.now)
            sm.cap_leg1("s3", self.now + 1, ticket_id="FORT-99", accepted_cents=413, accepted_odds="2.10", accepted_at=self.now + 1)
            sm.enter_leg2_recalc("s4", self.now + 2, leg2_quote=replace(sm.leg2, price="2.10", confirmed_at=self.now + 1.5))
            sm.evaluate_and_begin_leg2_submit("s5", self.now + 2.5)
            sm.reject_leg2("s6", self.now + 3, reason="odds_suspended")
            self.assertEqual(sm.state, ExecutionState.LEG2_REJECTED_STORNO_NEEDED)

            sm.begin_storno("s7", self.now + 4)
            self.assertEqual(sm.state, ExecutionState.STORNO_SUBMITTING)

            # Balance delta alone MUST fail!
            with self.assertRaises(BalanceDeltaInsufficientError):
                sm.confirm_storno("s8-bd", self.now + 5, balance_delta=BalanceDeltaObservation("FortunaSK", 413, self.now + 5))
            self.assertEqual(sm.state, ExecutionState.STORNO_SUBMITTING)

            with self.assertRaises(BalanceDeltaInsufficientError):
                CancellationProof("FORT-99", "FortunaSK", "c1", self.now + 5, evidence_type="balance_delta")
            with self.assertRaises(BalanceDeltaInsufficientError):
                LedgerRefundConfirmation("FORT-99", "FortunaSK", "l1", 413, self.now + 5, source="balance_delta")

            # CancellationProof alone MUST NOT reach STORNO_CONFIRMED!
            cancel = CancellationProof("FORT-99", "FortunaSK", "CANCEL-REF-1", self.now + 5)
            sm.record_cancellation_proof("s8-cp", self.now + 5, cancel)
            self.assertEqual(sm.state, ExecutionState.STORNO_SUBMITTING)
            with self.assertRaises(StornoConfirmationError):
                sm.confirm_storno("s9-only-cancel", self.now + 6)
            with self.assertRaises(BalanceDeltaInsufficientError):
                sm.confirm_storno("s9-cancel-plus-bd", self.now + 6, balance_delta=413)
            self.assertEqual(sm.state, ExecutionState.STORNO_SUBMITTING)

            # Mismatched refund cents MUST fail!
            bad_refund = LedgerRefundConfirmation("FORT-99", "FortunaSK", "LED-1", 400, self.now + 6)
            with self.assertRaises(StornoConfirmationError):
                sm.confirm_storno("s10-mismatch", self.now + 6, ledger_refund=bad_refund)

            # Exact dual proof -> STORNO_CONFIRMED!
            good_refund = LedgerRefundConfirmation("FORT-99", "FortunaSK", "LED-2", 413, self.now + 7)
            sm.confirm_storno("s11-ok", self.now + 7, ledger_refund=good_refund)
            self.assertEqual(sm.state, ExecutionState.STORNO_CONFIRMED)

    def test_storno_window_expiry_and_zero_retry_on_uncertain_and_idempotency(self) -> None:
        with ExecutionJournal(self.db_path) as journal:
            # Idempotency replay & conflict (Tipos rank 3 < TipsportSK rank 4 -> Tipos is Leg 1)
            sm = ExecutionStateMachine.plan(
                journal, "idem-plan", "exec-idem",
                legs=self._legs("Tipos", "TipsportSK"), policy=ExecutionPolicy(), now_ts=self.now, anchor_euros=10,
            )
            sm_replay = ExecutionStateMachine.plan(
                journal, "idem-plan", "exec-idem",
                legs=self._legs("Tipos", "TipsportSK"), policy=ExecutionPolicy(), now_ts=self.now, anchor_euros=10,
            )
            self.assertEqual(sm_replay.execution_id, sm.execution_id)
            with self.assertRaises(IdempotencyConflictError):
                ExecutionStateMachine.plan(
                    journal, "idem-plan", "exec-idem",
                    legs=self._legs("Tipos", "TipsportSK"), policy=ExecutionPolicy(), now_ts=self.now, anchor_euros=12,
                )

            out_l1 = sm.begin_leg1_submit("idem-l1", self.now)
            self.assertTrue(out_l1.external_submit_allowed)
            out_l1_rep = sm.begin_leg1_submit("idem-l1", self.now)
            self.assertTrue(out_l1_rep.replayed)
            self.assertFalse(out_l1_rep.external_submit_allowed)
            with self.assertRaises(IdempotencyConflictError):
                sm.begin_leg1_submit("idem-l1", self.now + 1)

            # LEG1_UNCERTAIN: zero retry allowed!
            sm.mark_leg1_uncertain("u1", self.now + 1)
            self.assertEqual(sm.state, ExecutionState.LEG1_UNCERTAIN)
            with self.assertRaises(UncertainOutcomeRetryForbiddenError):
                sm.begin_leg1_submit("retry-l1", self.now + 2)
            with self.assertRaises(UncertainOutcomeRetryForbiddenError):
                sm.retry_leg1("retry-l1-2")
            with self.assertRaises(ExecutionError):
                sm.reconcile_leg1("rec-no-proof", self.now + 2, outcome="confirmed", accepted_cents=1000, accepted_odds="2.10", accepted_at=self.now + 1)

            # Reconcile confirmed -> LEG1_CONFIRMED, then storno window expires after 60s on Tipos
            sm.reconcile_leg1(
                "rec-ok",
                self.now + 2,
                outcome="confirmed",
                proof=ProviderOutcomeProof("Tipos", "Q-1", self.now + 2, ticket_id="TIP-1"),
                accepted_cents=1000,
                accepted_odds="2.10",
                accepted_at=self.now + 1,
            )
            self.assertEqual(sm.state, ExecutionState.LEG1_CONFIRMED)
            sm.enter_leg2_recalc("rec-r2", self.now + 65, leg2_quote=replace(sm.leg2, price="2.10", confirmed_at=self.now + 64))
            # Storno window for Tipos (60s) already expired at self.now+65 -> LEG2_REJECTED_STORNO_NEEDED -> MANUAL
            out_exp = sm.evaluate_and_begin_leg2_submit("rec-b2", self.now + 65)
            self.assertEqual(out_exp.state, ExecutionState.LEG2_REJECTED_STORNO_NEEDED)
            out_man = sm.begin_storno("rec-st", self.now + 66)
            self.assertEqual(out_man.state, ExecutionState.MANUAL_INTERVENTION_REQUIRED)

    def test_crash_at_every_boundary_and_recovery(self) -> None:
        # 1) Crash BEFORE SQLite commit during begin_leg1_submit -> stays PLANNED, zero intent recorded.
        class SimulatedCrash(BaseException):
            pass

        with ExecutionJournal(self.db_path) as journal:
            sm = ExecutionStateMachine.plan(
                journal, "cr-p", "exec-crash-pre",
                legs=self._legs("FortunaSK", "NikeSK"), policy=ExecutionPolicy(), now_ts=self.now, anchor_euros=10,
            )

            def crash_before(stage: str) -> None:
                if stage == "before_commit":
                    raise SimulatedCrash("power loss")

            with self.assertRaises(SimulatedCrash):
                sm.begin_leg1_submit("cr-s1", self.now, crash_hook=crash_before)

        with ExecutionJournal(self.db_path) as journal2:
            sm2, rec = ExecutionStateMachine.recover(journal2, "exec-crash-pre")
            self.assertEqual(rec.state, ExecutionState.PLANNED)
            self.assertFalse(rec.recovered_from_inflight)
            self.assertEqual(len(rec.intents), 0)

            # 2) Crash AFTER intent commit (mid-LEG1_SUBMITTING) -> recovers to LEG1_UNCERTAIN, never auto-retried.
            def crash_after(stage: str) -> None:
                if stage == "after_commit":
                    raise SimulatedCrash("killed mid submit")

            with self.assertRaises(SimulatedCrash):
                sm2.begin_leg1_submit("cr-s1-ok", self.now, crash_hook=crash_after)

        with ExecutionJournal(self.db_path) as journal3:
            sm3, rec3 = ExecutionStateMachine.recover(journal3, "exec-crash-pre", now_ts=self.now + 5)
            self.assertEqual(rec3.state, ExecutionState.LEG1_UNCERTAIN)
            self.assertTrue(rec3.recovered_from_inflight)
            # Re-running recover_execution is idempotent
            sm3_again, rec3_again = ExecutionStateMachine.recover(journal3, "exec-crash-pre", now_ts=self.now + 6)
            self.assertEqual(rec3_again.state, ExecutionState.LEG1_UNCERTAIN)
            self.assertFalse(rec3_again.recovered_from_inflight)
            # Original command_id replay returns replayed=True & external_submit_allowed=False; new command_id is forbidden
            rep = sm3_again.begin_leg1_submit("cr-s1-ok", self.now)
            self.assertTrue(rep.replayed)
            self.assertFalse(rep.external_submit_allowed)
            with self.assertRaises(UncertainOutcomeRetryForbiddenError):
                sm3_again.begin_leg1_submit("cr-s1-retry", self.now + 7)

            # Reconcile LEG1 -> LEG1_CAPPED -> crash in LEG2_SUBMITTING -> LEG2_UNCERTAIN -> reconcile rejected -> crash in STORNO_SUBMITTING -> STORNO_UNCERTAIN -> reconcile STORNO_CONFIRMED
            sm3_again.reconcile_leg1(
                "cr-rec1", self.now + 8, outcome="capped",
                proof=Leg1ReceiptProof("FortunaSK", "Q-F1", self.now + 8, ticket_id="FORT-C1",
                                       intent_id="exec-crash-pre:LEG1",
                                       fixture="fx1", market_id="m1", selection_id="s1", outcome="home",
                                       accepted_at=self.now + 2, storno_activated=True,
                                       ticket_storno_deadline_at=self.now + 60),
                accepted_cents=413, accepted_odds="2.10", accepted_at=self.now + 2,
            )
            sm3_again.enter_leg2_recalc("cr-r2", self.now + 9, leg2_quote=replace(sm3_again.leg2, price="2.10", confirmed_at=self.now + 8))
            with self.assertRaises(SimulatedCrash):
                sm3_again.evaluate_and_begin_leg2_submit("cr-s2", self.now + 9, crash_hook=crash_after)

        with ExecutionJournal(self.db_path) as journal4:
            sm4, rec4 = ExecutionStateMachine.recover(journal4, "exec-crash-pre", now_ts=self.now + 10)
            self.assertEqual(rec4.state, ExecutionState.LEG2_UNCERTAIN)
            with self.assertRaises(UncertainOutcomeRetryForbiddenError):
                sm4.evaluate_and_begin_leg2_submit("cr-s2-retry", self.now + 11)
            sm4.reconcile_leg2("cr-rec2", self.now + 11, outcome="rejected",
                proof=SubmissionProof("NikeSK", "Q-N1", self.now + 11, intent_id="exec-crash-pre:LEG2",
                    evidence_type="provider_rejection_receipt", fixture="fx2", market_id="m2",
                    selection_id="s2", outcome="away"))
            self.assertEqual(sm4.state, ExecutionState.LEG2_REJECTED_STORNO_NEEDED)
            with self.assertRaises(SimulatedCrash):
                sm4.begin_storno("cr-st", self.now + 12, crash_hook=crash_after)

        with ExecutionJournal(self.db_path) as journal5:
            sm5, rec5 = ExecutionStateMachine.recover(journal5, "exec-crash-pre", now_ts=self.now + 13)
            self.assertEqual(rec5.state, ExecutionState.STORNO_UNCERTAIN)
            with self.assertRaises(UncertainOutcomeRetryForbiddenError):
                sm5.begin_storno("cr-st-retry", self.now + 14)
            with self.assertRaises(BalanceDeltaInsufficientError):
                sm5.reconcile_storno("cr-bd", self.now + 14, balance_delta=413)
            sm5.reconcile_storno(
                "cr-rec-st",
                self.now + 15,
                cancellation_proof=CancellationProof("FORT-C1", "FortunaSK", "C-1", self.now + 13),
                ledger_refund=LedgerRefundConfirmation("FORT-C1", "FortunaSK", "L-1", 413, self.now + 15),
            )
            self.assertEqual(sm5.state, ExecutionState.STORNO_CONFIRMED)
            journal5.verify_execution_integrity("exec-crash-pre")
            self.assertEqual([i.phase for i in journal5.list_intents("exec-crash-pre")], ["LEG1", "LEG2", "STORNO"])

    def test_additional_edge_cases_and_fixture_direction(self) -> None:
        import surebet.execution as ex

        self.assertIs(ex.ExecutionStateMachine, ExecutionStateMachine)
        # 1) Fixture-only link across rotated event_ids blocks opposite direction on same bookmaker
        exp_rot = OpenExposure("op-rot", "FortunaSK", EventIdentity(event_id="rot-old"), outcome="away", fixture="fx1", semantics={"family": "winner", "way": 3})
        res_rot = evaluate_policy(
            ExecutionPolicy(),
            self._legs("FortunaSK", "NikeSK"),
            self.now,
            stakes_cents=(1000, 1000),
            event=EventIdentity(event_id="rot-new"),
            open_exposures=[exp_rot],
            settlement_completed="verified",
            identity_verified=True,
        )
        self.assertIn("same_direction_opposite", res_rot.block_codes)

        with ExecutionJournal(self.db_path) as journal:
            # 2) Pre-submit daily_ticket_limit=1 blocks 2-leg arb (requires 2 slots) -> ABORTED
            sm_lim = ExecutionStateMachine.plan(
                journal, "el1", "exec-lim",
                legs=self._legs("FortunaSK", "NikeSK"),
                policy=ExecutionPolicy(daily_ticket_limit=1),
                now_ts=self.now, anchor_euros=10,
            )
            out_ab = sm_lim.begin_leg1_submit("el2", self.now)
            self.assertEqual(out_ab.state, ExecutionState.ABORTED)
            self.assertEqual(len(journal.list_intents("exec-lim")), 0)

            # 3) Crash before plan commit -> nothing persisted
            class PrePlanCrash(BaseException):
                pass

            with self.assertRaises(PrePlanCrash):
                ExecutionStateMachine.plan(
                    journal, "ep1", "exec-not-created",
                    legs=self._legs("FortunaSK", "NikeSK"),
                    policy=ExecutionPolicy(), now_ts=self.now,
                    crash_hook=lambda stg: (_ for _ in ()).throw(PrePlanCrash()) if stg == "before_commit" else None,
                )
            with self.assertRaises(ex.ExecutionNotFoundError):
                journal.get_execution("exec-not-created")

            # 4) LEG1_CAPPED over total cap + LEG2_RECALC daily_turnover_remaining_cents + LedgerRefund-first rejection
            sm = ExecutionStateMachine.plan(
                journal, "ec1", "exec-edge",
                legs=self._legs("FortunaSK", "NikeSK", p1="2.20", p2="2.20"),
                policy=ExecutionPolicy(per_arb_cap_cents=2500, per_leg_cap_cents=1500),
                now_ts=self.now, anchor_euros=10, detected_at=self.now - 5.0,
            )
            sm.begin_leg1_submit("ec2", self.now)
            sm.cap_leg1("ec3", self.now + 1, ticket_id="F-E1", accepted_cents=413, accepted_odds="2.20", accepted_at=self.now + 1)

            # daily_turnover_remaining_cents=350 -> leg2 bounded to 3 EUR (300 cents)
            r_rem = sm.enter_leg2_recalc(
                "ec4",
                self.now + 2,
                leg2_quote=replace(sm.leg2, price="2.20", confirmed_at=self.now + 1.5),
                daily_turnover_remaining_cents=350,
            )
            self.assertEqual(r_rem.details["leg2_recalc_cents"], 300)

            # High ROI jump (>= 20%) with pre-detection confirmation -> LEG2_REJECTED_STORNO_NEEDED
            out_hi = sm.evaluate_and_begin_leg2_submit(
                "ec5",
                self.now + 2.5,
                leg2_quote=replace(sm.leg2, price="3.20", confirmed_at=self.now - 5.0),
                detected_at=self.now - 5.0,
            )
            self.assertEqual(out_hi.state, ExecutionState.LEG2_REJECTED_STORNO_NEEDED)

            sm.begin_storno("ec6", self.now + 3.0)
            # Ticket / bookmaker mismatch checks
            with self.assertRaises(StornoConfirmationError):
                sm.record_cancellation_proof("ec-bad1", self.now + 3.5, CancellationProof("WRONG-TID", "FortunaSK", "CR1", self.now + 3.5))
            with self.assertRaises(StornoConfirmationError):
                sm.record_ledger_refund_confirmation("ec-bad2", self.now + 3.5, LedgerRefundConfirmation("F-E1", "NikeSK", "LR1", 413, self.now + 3.5))

            # LedgerRefundConfirmation alone MUST NOT reach STORNO_CONFIRMED!
            sm.record_ledger_refund_confirmation(
                "ec7",
                self.now + 4.0,
                LedgerRefundConfirmation("F-E1", "FortunaSK", "LR-OK", 413, self.now + 4.0),
            )
            self.assertEqual(sm.state, ExecutionState.STORNO_SUBMITTING)
            with self.assertRaises(StornoConfirmationError):
                sm.confirm_storno("ec8-no-cp", self.now + 4.1)
            sm.confirm_storno(
                "ec9-ok",
                self.now + 4.5,
                cancellation_proof=CancellationProof("F-E1", "FortunaSK", "CR-OK", self.now + 4.5),
            )
            self.assertEqual(sm.state, ExecutionState.STORNO_CONFIRMED)

    def test_p1_3_package_is_live_execution_requested_matches_adapter(self) -> None:
        import surebet.execution as ex
        from surebet.execution import adapter as adapter_mod

        self.assertIs(ex.is_live_execution_requested, adapter_mod.is_live_execution_requested)
        for env, expected in (
            ({}, False),
            ({"PHASE_B_LIVE_EXECUTION": "0"}, False),
            ({"PHASE_B_LIVE_EXECUTION": "false"}, False),
            ({"PHASE_B_LIVE_EXECUTION": "1"}, True),
            ({"PHASE_B_LIVE_EXECUTION": "true"}, True),
            ({"PHASE_B_LIVE_EXECUTION": "yes"}, True),
        ):
            self.assertEqual(ex.is_live_execution_requested(env), expected)
            self.assertEqual(adapter_mod.is_live_execution_requested(env), expected)

        for invalid in ("maybe", "live", "2", "enabled"):
            with self.assertRaises(ex.LiveExecutionDisabledError):
                ex.is_live_execution_requested({"PHASE_B_LIVE_EXECUTION": invalid})
            with self.assertRaises(adapter_mod.LiveExecutionDisabledError):
                adapter_mod.is_live_execution_requested({"PHASE_B_LIVE_EXECUTION": invalid})

    def test_hardened_leg2_caps_prepare_failure_dual_proof_and_journal_invariants(self) -> None:
        # 1) Offline-only Phase B guard.
        assert_offline_only({})
        assert_offline_only({"PHASE_B_LIVE_EXECUTION": "0"})
        assert_offline_only({"PHASE_B_LIVE_EXECUTION": "false"})
        self.assertFalse(is_live_execution_requested({"PHASE_B_LIVE_EXECUTION": "0"}))
        for live_val in ("1", "true", "yes", "live"):
            self.assertTrue(is_live_execution_requested({"PHASE_B_LIVE_EXECUTION": live_val}))
            with self.assertRaises(LiveExecutionForbiddenError):
                assert_offline_only({"PHASE_B_LIVE_EXECUTION": live_val})

        with ExecutionJournal(self.db_path) as journal:
            # 2) Stake x SYNOTtip aborted pre-submit with policy_blocked_pair and 0 intents!
            sm_pair = ExecutionStateMachine.plan(
                journal, "sp1", "exec-stake-syn",
                legs=self._legs("Stake", "SYNOT tip"),
                policy=ExecutionPolicy(), now_ts=self.now, anchor_euros=10,
            )
            out_pair = sm_pair.begin_leg1_submit("sp2", self.now)
            self.assertEqual(out_pair.state, ExecutionState.ABORTED)
            self.assertIn("policy_blocked_pair", out_pair.details["blocks"])
            self.assertEqual(len(journal.list_intents("exec-stake-syn")), 0)

            # 3) Finding #4: daily_turnover_remaining_cents=600 with accepted leg1=1000c does NOT falsely trigger over_cap_fixed!
            sm_cap = ExecutionStateMachine.plan(
                journal, "f4-1", "exec-f4-rem",
                legs=self._legs("FortunaSK", "NikeSK", p1="1.80", p2="3.20"),
                policy=ExecutionPolicy(per_leg_cap_cents=1500, per_arb_cap_cents=2500),
                now_ts=self.now, anchor_euros=10,
            )
            sm_cap.begin_leg1_submit("f4-2", self.now)
            sm_cap.confirm_leg1("f4-3", self.now + 1, ticket_id="F4-T1", accepted_cents=1000, accepted_odds="1.80", accepted_at=self.now + 1)
            sm_cap.enter_leg2_recalc(
                "f4-4", self.now + 2,
                leg2_quote=replace(sm_cap.leg2, price="3.20", confirmed_at=self.now + 1.5),
                daily_turnover_remaining_cents=600,
            )
            out_f4 = sm_cap.evaluate_and_begin_leg2_submit(
                "f4-5", self.now + 2.5, daily_turnover_remaining_cents=600, active_holds=(),
            )
            self.assertEqual(out_f4.state, ExecutionState.LEG2_SUBMITTING, out_f4.details)
            self.assertEqual(out_f4.details["stake_cents"], 600)
            sm_cap.confirm_leg2("f4-6", self.now + 3, ticket_id="F4-T2", accepted_cents=600, accepted_odds="3.20", accepted_at=self.now + 3)
            self.assertEqual(sm_cap.state, ExecutionState.HEDGED)

            # 4) Cross-midnight hedge with daily_turnover_cap_cents < per_arb_cap_cents succeeds!
            t_d1 = _ts_bratislava(2026, 12, 14, 23, 59, 30)
            t_d2 = _ts_bratislava(2026, 12, 15, 0, 0, 10)
            sm_mid2 = ExecutionStateMachine.plan(
                journal, "m2-1", "exec-midnight-2",
                legs=[
                    LegQuote("FortunaSK", "2.10", outcome="home", fixture="fx1", market_id="m1", selection_id="s1",
                             confirmed_at=t_d1 - 1, event_start_at=t_d1 + 3600),
                    LegQuote("NikeSK", "2.10", outcome="away", fixture="fx2", market_id="m2", selection_id="s2",
                             confirmed_at=t_d1 - 1, event_start_at=t_d1 + 3600),
                ],
                policy=ExecutionPolicy(
                    per_leg_cap_cents=1500, per_arb_cap_cents=3000, daily_turnover_cap_cents=2500,
                    active_hours_start="22:00", active_hours_end="05:00",
                ),
                now_ts=t_d1, anchor_euros=12,
            )
            sm_mid2.begin_leg1_submit("m2-2", t_d1, active_holds=())
            sm_mid2.confirm_leg1("m2-3", t_d1 + 1, ticket_id="M2-1", accepted_cents=1200, accepted_odds="2.10", accepted_at=t_d1 + 1)
            sm_mid2.enter_leg2_recalc("m2-4", t_d2, leg2_quote=replace(sm_mid2.leg2, confirmed_at=t_d2 - 1))
            out_m2 = sm_mid2.evaluate_and_begin_leg2_submit("m2-5", t_d2 + 1, active_holds=())
            self.assertEqual(out_m2.state, ExecutionState.LEG2_SUBMITTING, out_m2.details)
            sm_mid2.confirm_leg2("m2-6", t_d2 + 2, ticket_id="M2-2", accepted_cents=1200, accepted_odds="2.10", accepted_at=t_d2 + 2)
            self.assertEqual(sm_mid2.state, ExecutionState.HEDGED)

            # Same-day Leg 1 auto-accounting in evaluate_and_begin_leg2_submit (Finding #14).
            sm_sd = ExecutionStateMachine.plan(
                journal, "sd1", "exec-same-day-auto",
                legs=self._legs("FortunaSK", "NikeSK"),
                policy=ExecutionPolicy(daily_ticket_limit=2), now_ts=self.now, anchor_euros=10,
            )
            sm_sd.begin_leg1_submit("sd2", self.now, active_holds=())
            sm_sd.confirm_leg1("sd3", self.now + 1, ticket_id="SD-1", accepted_cents=1000, accepted_odds="2.10", accepted_at=self.now + 1)
            sm_sd.enter_leg2_recalc("sd4", self.now + 2, leg2_quote=replace(sm_sd.leg2, price="2.10", confirmed_at=self.now + 1.5))
            out_sd = sm_sd.evaluate_and_begin_leg2_submit(
                "sd5", self.now + 2.5,
                accepted_tickets=[AcceptedTicketRecord("other-op", self.now - 30, 1000, "EUR")],
                active_holds=(),
            )
            self.assertEqual(out_sd.state, ExecutionState.LEG2_REJECTED_STORNO_NEEDED)
            self.assertIn("policy_daily_limit", out_sd.details["reasons"])

            # enter_leg2_recalc(..., storno_on_unavailable=True) handles suspended/invalid Leg 2 cleanly (Finding #6).
            sm_unav = ExecutionStateMachine.plan(
                journal, "un1", "exec-unav-l2",
                legs=self._legs("FortunaSK", "NikeSK"), policy=ExecutionPolicy(), now_ts=self.now, anchor_euros=10,
            )
            sm_unav.begin_leg1_submit("un2", self.now, active_holds=())
            sm_unav.confirm_leg1("un3", self.now + 1, ticket_id="UN-1", accepted_cents=1000, accepted_odds="2.10", accepted_at=self.now + 1)
            out_unav = sm_unav.enter_leg2_recalc(
                "un4", self.now + 2,
                leg2_quote=replace(sm_unav.leg2, price="1.00", status="suspended", confirmed_at=self.now + 1.5),
                storno_on_unavailable=True,
            )
            self.assertEqual(out_unav.state, ExecutionState.LEG2_REJECTED_STORNO_NEEDED)

            # 5) Finding #6: Leg 2 prepare failure routes cleanly to LEG2_REJECTED_STORNO_NEEDED -> STORNO_CONFIRMED.
            sm_pf = ExecutionStateMachine.plan(
                journal, "pf1", "exec-prep-fail",
                legs=self._legs("FortunaSK", "NikeSK"), policy=ExecutionPolicy(), now_ts=self.now, anchor_euros=10,
            )
            sm_pf.begin_leg1_submit("pf2", self.now, active_holds=())
            sm_pf.confirm_leg1("pf3", self.now + 1, ticket_id="PF-1", accepted_cents=1000, accepted_odds="2.10", accepted_at=self.now + 1)
            out_pf = sm_pf.fail_leg2_prepare("pf4", self.now + 2, reason="leg2_market_suspended")
            self.assertEqual(out_pf.state, ExecutionState.LEG2_REJECTED_STORNO_NEEDED)
            sm_pf.begin_storno("pf5", self.now + 3)

            # Finding #5: strict allowlists, balance_change rejection, independence check, no silent overwrite.
            with self.assertRaises(BalanceDeltaInsufficientError):
                CancellationProof("PF-1", "FortunaSK", "CR", self.now + 4, evidence_type="balance_change")
            with self.assertRaises(BalanceDeltaInsufficientError):
                LedgerRefundConfirmation("PF-1", "FortunaSK", "LR", 1000, self.now + 4, source="wallet_delta")
            with self.assertRaises(StornoConfirmationError):
                CancellationProof("PF-1", "FortunaSK", "CR", self.now + 4, evidence_type="heuristic")
            with self.assertRaises(StornoConfirmationError):
                LedgerRefundConfirmation("PF-1", "FortunaSK", "LR", 1000, self.now + 4, source="provider_cancellation_receipt")
            with self.assertRaises(ExecutionError):
                ProviderOutcomeProof("FortunaSK", "PR", self.now + 4, evidence_type="guess")
            with self.assertRaises(StornoConfirmationError):
                sm_pf.confirm_storno(
                    "pf-same-ref", self.now + 4,
                    cancellation_proof=CancellationProof("PF-1", "FortunaSK", "SAME-ID", self.now + 4),
                    ledger_refund=LedgerRefundConfirmation("PF-1", "FortunaSK", "same-id", 1000, self.now + 4),
                )
            cp_pf = CancellationProof("PF-1", "FortunaSK", "CP-PF-1", self.now + 4)
            sm_pf.record_cancellation_proof("pf6", self.now + 4, cp_pf)
            with self.assertRaises(StornoConfirmationError):
                sm_pf.record_cancellation_proof(
                    "pf6-conflict", self.now + 4.5,
                    CancellationProof("PF-1", "FortunaSK", "CP-PF-DIFFERENT", self.now + 4.5),
                )
            # Stale handle check: move to STORNO_UNCERTAIN via second handle; stale handle cannot loop back to STORNO_SUBMITTING!
            # Also verify duplicate cancellation_ref == ledger_entry_id is rejected BEFORE commit (never self-wedges!).
            with self.assertRaises(StornoConfirmationError):
                sm_pf.record_ledger_refund_confirmation(
                    "pf6-dup-ref", self.now + 4.6,
                    LedgerRefundConfirmation("PF-1", "FortunaSK", " cp-pf-1 ", 1000, self.now + 4.6),
                )
            self.assertIsNone(sm_pf.runtime["ledger_refund_confirmation"])

            stale_handle = ExecutionStateMachine(journal, "exec-prep-fail")
            sm_pf.mark_storno_uncertain("pf7", self.now + 5)
            stale_handle.record_ledger_refund_confirmation(
                "pf8", self.now + 6, LedgerRefundConfirmation("PF-1", "FortunaSK", "LR-PF-1", 1000, self.now + 6)
            )
            self.assertEqual(stale_handle.state, ExecutionState.STORNO_UNCERTAIN)
            sm_pf.reconcile_storno("pf9", self.now + 7)
            self.assertEqual(sm_pf.state, ExecutionState.STORNO_CONFIRMED)
            journal.verify_execution_integrity("exec-prep-fail")

            # Symmetric non-wedging check: record_ledger_refund_confirmation first, then duplicate cancellation_ref rejected cleanly!
            sm_pf2 = ExecutionStateMachine.plan(
                journal, "pf2-1", "exec-prep-fail-2",
                legs=self._legs("FortunaSK", "NikeSK"), policy=ExecutionPolicy(), now_ts=self.now, anchor_euros=10,
            )
            sm_pf2.begin_leg1_submit("pf2-2", self.now, active_holds=())
            sm_pf2.confirm_leg1("pf2-3", self.now + 1, ticket_id="PF2-1", accepted_cents=1000, accepted_odds="2.10", accepted_at=self.now + 1)
            sm_pf2.fail_leg2_prepare("pf2-4", self.now + 2, reason="leg2_suspended")
            sm_pf2.begin_storno("pf2-5", self.now + 3)
            sm_pf2.record_ledger_refund_confirmation(
                "pf2-6", self.now + 4, LedgerRefundConfirmation("PF2-1", "FortunaSK", "LED-SYM-1", 1000, self.now + 4)
            )
            with self.assertRaises(StornoConfirmationError):
                sm_pf2.record_cancellation_proof(
                    "pf2-6-dup", self.now + 4.5, CancellationProof("PF2-1", "FortunaSK", " led-sym-1 ", self.now + 4.5)
                )
            self.assertIsNone(sm_pf2.runtime["cancellation_proof"])
            sm_pf2.record_cancellation_proof(
                "pf2-7", self.now + 5, CancellationProof("PF2-1", "FortunaSK", "CP-SYM-REAL", self.now + 5)
            )
            sm_pf2.confirm_storno("pf2-8", self.now + 6)
            self.assertEqual(sm_pf2.state, ExecutionState.STORNO_CONFIRMED)
            journal.verify_execution_integrity("exec-prep-fail-2")

            # 6) Finding #9 & #10: Wrong-state raises InvalidStateTransitionError (not TypeError); reject_leg1(auto_abort=True) crash-resumes.
            sm_ws = ExecutionStateMachine.plan(
                journal, "ws1", "exec-wrong-state",
                legs=self._legs("FortunaSK", "NikeSK"), policy=ExecutionPolicy(), now_ts=self.now, anchor_euros=10,
            )
            with self.assertRaises(InvalidStateTransitionError):
                sm_ws.confirm_leg2("ws-c2", self.now + 1, ticket_id="T", accepted_cents=1000, accepted_odds="2.10", accepted_at=self.now + 1)
            with self.assertRaises(InvalidStateTransitionError):
                sm_ws.reconcile_leg2("ws-r2", self.now + 1, outcome="confirmed", proof=ProviderOutcomeProof("NikeSK", "P", self.now + 1, ticket_id="T"), accepted_cents=1000, accepted_odds="2.10", accepted_at=self.now + 1)
            with self.assertRaises(InvalidStateTransitionError):
                sm_ws.confirm_leg1("ws-c1", self.now + 1, ticket_id="T", accepted_cents=1000, accepted_odds="2.10", accepted_at=self.now + 1)

            sm_ws.begin_leg1_submit("ws2", self.now, active_holds=())

            class AbortCrash(BaseException):
                pass

            with self.assertRaises(AbortCrash):
                sm_ws.reject_leg1(
                    "ws3-rej", self.now + 1, reason="declined", auto_abort=True,
                    crash_hook=lambda stg: (_ for _ in ()).throw(AbortCrash()) if stg == "before_commit" else None,
                )
            self.assertEqual(sm_ws.refresh().state, ExecutionState.LEG1_REJECTED)
            # Replay finishes abort atomically -> ABORTED; subsequent replay returns ABORTED with replayed=True!
            out_fin = sm_ws.reject_leg1("ws3-rej", self.now + 1, reason="declined", auto_abort=True)
            self.assertEqual(out_fin.state, ExecutionState.ABORTED)
            out_rep = sm_ws.reject_leg1("ws3-rej", self.now + 1, reason="declined", auto_abort=True)
            self.assertEqual(out_rep.state, ExecutionState.ABORTED)
            self.assertTrue(out_rep.replayed)

            # 7) Finding #1 & #12: Concurrent active holds via journal + recover_all_inflight + delete triggers.
            sm_h1 = ExecutionStateMachine.plan(
                journal, "h1-p", "exec-hold-1",
                legs=self._legs("FortunaSK", "NikeSK"),
                policy=ExecutionPolicy(daily_ticket_limit=2), now_ts=self.now, anchor_euros=10,
            )
            sm_h1.begin_leg1_submit("h1-s", self.now, active_holds=())
            self.assertEqual(len(active_holds_from_journal(journal, exclude_execution_id="exec-hold-2")), 2)

            sm_h2 = ExecutionStateMachine.plan(
                journal, "h2-p", "exec-hold-2",
                legs=self._legs("FortunaSK", "NikeSK"),
                policy=ExecutionPolicy(daily_ticket_limit=2), now_ts=self.now, anchor_euros=10,
            )
            out_h2 = sm_h2.begin_leg1_submit("h2-s", self.now)  # auto-queries active_holds_from_journal!
            self.assertEqual(out_h2.state, ExecutionState.ABORTED)
            self.assertIn("policy_daily_limit", out_h2.details["blocks"])

            # recover_all_inflight recovers exec-hold-1 from LEG1_SUBMITTING -> LEG1_UNCERTAIN.
            recovered = recover_all_inflight(journal, now_ts=self.now + 10)
            self.assertEqual([r.execution_id for r in recovered], ["exec-hold-1"])
            self.assertEqual(recovered[0].state, ExecutionState.LEG1_UNCERTAIN)
            self.assertEqual(recover_all_inflight(journal, now_ts=self.now + 11), ())

            # reconcile_leg1 rejects accepted_at < leg1_submitted_at (Finding #9).
            with self.assertRaises(ValueError):
                sm_h1.reconcile_leg1(
                    "h1-bad-ts", self.now + 12, outcome="confirmed",
                    proof=ProviderOutcomeProof("FortunaSK", "PR-H1", self.now + 12, ticket_id="H1-T1"),
                    accepted_cents=1000, accepted_odds="2.10", accepted_at=self.now - 5.0,
                )

            # verify_execution_integrity catches tampered version AND disallowed STORNO_CONFIRMED evidence/source/currency!
            journal.connection.execute("UPDATE executions SET version = version + 5 WHERE execution_id = 'exec-prep-fail'")
            with self.assertRaises(JournalIntegrityError):
                journal.verify_execution_integrity("exec-prep-fail")
            journal.connection.execute("UPDATE executions SET version = version - 5 WHERE execution_id = 'exec-prep-fail'")
            journal.verify_execution_integrity("exec-prep-fail")

            import json as _json

            orig_rt = journal.connection.execute(
                "SELECT runtime_json FROM executions WHERE execution_id = 'exec-prep-fail'"
            ).fetchone()[0]
            for mutate_fn in (
                lambda d: d["cancellation_proof"].__setitem__("evidence_type", "balance_delta"),
                lambda d: d["ledger_refund_confirmation"].__setitem__("source", "balance_delta"),
                lambda d: d["ledger_refund_confirmation"].__setitem__("currency", "USD"),
            ):
                bad_rt = _json.loads(orig_rt)
                mutate_fn(bad_rt)
                journal.connection.execute(
                    "UPDATE executions SET runtime_json = ? WHERE execution_id = 'exec-prep-fail'",
                    (_json.dumps(bad_rt),),
                )
                with self.assertRaises(JournalIntegrityError):
                    journal.verify_execution_integrity("exec-prep-fail")
            journal.connection.execute(
                "UPDATE executions SET runtime_json = ? WHERE execution_id = 'exec-prep-fail'",
                (orig_rt,),
            )
            journal.verify_execution_integrity("exec-prep-fail")

            # Delete triggers on intents & executions.
            with self.assertRaises(sqlite3.DatabaseError):
                journal.connection.execute("DELETE FROM intents")
            with self.assertRaises(sqlite3.DatabaseError):
                journal.connection.execute("DELETE FROM executions")


if __name__ == "__main__":
    unittest.main()
