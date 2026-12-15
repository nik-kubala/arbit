"""Exhaustive deterministic unit tests for surebet.execution (100% offline, stdlib only)."""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from surebet.execution.calculator import (
    best_counterpart,
    caps_whole,
    clamp_whole,
    fit_fixed,
    fit_suggested,
    format_eur,
    implied_roi_pct,
    parse_cents,
    parse_price,
    scenario_nets_cents,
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
    StornoConfirmationError,
    TERMINAL_STATES,
    UncertainOutcomeRetryForbiddenError,
    recover_execution,
)
from surebet.execution.policy import (
    AcceptedTicketRecord,
    BRATISLAVA_TZ,
    EventIdentity,
    ExecutionPolicy,
    LegQuote,
    OpenExposure,
    PolicyConfigError,
    bratislava_day_bounds,
    evaluate_policy,
    extract_direction,
    is_within_active_hours,
    same_event,
)
from surebet.execution.state_machine import (
    ALLOWED_TRANSITIONS,
    BalanceDeltaObservation,
    CancellationProof,
    ExecutionStateMachine,
    LedgerRefundConfirmation,
    ProviderOutcomeProof,
)
from surebet.execution.storno import (
    CANONICAL_BOOKMAKERS,
    STORNO_MATRIX,
    VERIFIED_ONLINE_CANCELLABLE,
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


class CalculatorTests(unittest.TestCase):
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
        res = evaluate_policy(pol, self._pair(late), late, stakes_cents=(500, 500), accepted_tickets=tix)
        self.assertFalse(res.allowed)
        self.assertIn("policy_daily_limit", res.block_codes)  # 2 used + 2 needed = 4 > 3
        res_cont = evaluate_policy(
            pol,
            self._pair(late),
            late,
            stakes_cents=(500, 500),
            accepted_leg_indices=frozenset({0}),
            accepted_tickets=tix,
        )
        self.assertTrue(res_cont.allowed)  # 2 used + 1 remaining = 3 <= 3, 2000 + 500 <= 3000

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
        res = evaluate_policy(pol, self._pair(t_day2), t_day2, stakes_cents=(500, 500), accepted_tickets=ext)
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
        )
        self.assertTrue(res_self.allowed, res_self.blocks)

        # Non-EUR turnover does not count toward EUR daily_turnover_cap_cents.
        usd_tix = [AcceptedTicketRecord("usd-op", _ts_bratislava(2026, 12, 15, 10, 0), 999_999, "USD")]
        now_noon = _ts_bratislava(2026, 12, 15, 12, 0)
        pol_day = ExecutionPolicy(daily_ticket_limit=10, daily_turnover_cap_cents=3000)
        res_usd = evaluate_policy(pol_day, self._pair(now_noon), now_noon, stakes_cents=(1000, 1000), accepted_tickets=usd_tix)
        self.assertTrue(res_usd.allowed, res_usd.blocks)

    def test_direction_exposure_and_freshness_and_settlement(self) -> None:
        now = _ts_bratislava(2026, 12, 15, 12, 0)
        pol = ExecutionPolicy()
        ev = EventIdentity(event_id="ev1", sport="soccer", home="A", away="B", start=int(now) + 3600)

        # Same direction on FortunaSK allowed; opposite direction blocked; incomparable requires review.
        exp_home = OpenExposure("op-old", "FortunaSK", ev, outcome="home", semantics={"family": "handicap", "way": 2, "line": -1})
        res_same = evaluate_policy(pol, self._pair(now), now, stakes_cents=(1000, 1000), event=ev, open_exposures=[exp_home])
        self.assertTrue(res_same.allowed)

        exp_away = OpenExposure("op-old2", "FortunaSK", ev, outcome="away", semantics={"family": "winner", "way": 3})
        res_opp = evaluate_policy(pol, self._pair(now), now, stakes_cents=(1000, 1000), event=ev, open_exposures=[exp_away])
        self.assertFalse(res_opp.allowed)
        self.assertIn("same_direction_opposite", res_opp.block_codes)

        self.assertEqual(extract_direction({"family": "double_chance"}, "12"), "unknown")
        totals_pair = (
            LegQuote("FortunaSK", "2.10", outcome="Over 2.5", confirmed_at=now - 2, semantics={"family": "totals", "way": 2}),
            LegQuote("NikeSK", "2.10", outcome="Under 2.5", confirmed_at=now - 2, semantics={"family": "totals", "way": 2}),
        )
        res_inc = evaluate_policy(pol, totals_pair, now, stakes_cents=(1000, 1000), event=ev, open_exposures=[exp_home])
        self.assertTrue(res_inc.allowed)
        self.assertTrue(res_inc.requires_review)
        self.assertIn("same_direction_unknown", res_inc.warning_codes)

        pol_strict_rev = ExecutionPolicy(require_review_approval_for_incomparable=True)
        res_inc_blk = evaluate_policy(pol_strict_rev, totals_pair, now, stakes_cents=(1000, 1000), event=ev, open_exposures=[exp_home])
        self.assertFalse(res_inc_blk.allowed)
        self.assertTrue(
            evaluate_policy(pol_strict_rev, totals_pair, now, stakes_cents=(1000, 1000), event=ev, open_exposures=[exp_home], review_approved=True).allowed
        )

        # Freshness <= 30s normal, <= 15s + post-detection reconfirmation for ROI >= 20%.
        self.assertTrue(evaluate_policy(pol, self._pair(now, age1=30.0), now, stakes_cents=(1000, 1000)).allowed)
        self.assertIn("freshness_stale", evaluate_policy(pol, self._pair(now, age1=30.1), now, stakes_cents=(1000, 1000)).block_codes)

        rich = self._pair(now, p1="2.50", p2="2.50", age1=2.0, age2=2.0)  # 25% ROI
        r_no_reconf = evaluate_policy(pol, rich, now, stakes_cents=(1000, 1000), detected_at=now - 2.0)
        self.assertIn("freshness_reconfirmation_required", r_no_reconf.block_codes)
        r_ok = evaluate_policy(pol, rich, now, stakes_cents=(1000, 1000), detected_at=now - 5.0)
        self.assertTrue(r_ok.allowed, r_ok.blocks)
        rich_old = self._pair(now, p1="2.50", p2="2.50", age1=16.0, age2=2.0)
        self.assertIn(
            "freshness_stale_high_roi",
            evaluate_policy(pol, rich_old, now, stakes_cents=(1000, 1000), detected_at=now - 20.0).block_codes,
        )

        # Settlement completed gate.
        self.assertIn(
            "settlement_completed_unverified",
            evaluate_policy(pol, self._pair(now), now, stakes_cents=(1000, 1000), settlement_completed="unverified").block_codes,
        )
        self.assertIn(
            "settlement_completed_incompatible",
            evaluate_policy(pol, self._pair(now), now, stakes_cents=(1000, 1000), settlement_completed="incompatible").block_codes,
        )
        self.assertTrue(same_event({"legs": [{"bookmaker": "fortuna", "fixture": "fx1"}]}, {"legs": [{"bookmaker": "FortunaSK", "fixture": "fx1"}]}))


class StateMachineAndJournalTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "exec_journal.sqlite3"
        self.now = _ts_bratislava(2026, 12, 15, 12, 0)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _legs(self, b1: str = "Stake", b2: str = "FortunaSK", p1: str = "2.10", p2: str = "2.10") -> list[LegQuote]:
        return [
            LegQuote(bookmaker=b1, price=p1, outcome="home", fixture="fx1", confirmed_at=self.now - 1.0, event_start_at=self.now + 3600.0),
            LegQuote(bookmaker=b2, price=p2, outcome="away", fixture="fx2", confirmed_at=self.now - 1.0, event_start_at=self.now + 3600.0),
        ]

    def test_happy_path_storno_ordering_and_wal_append_only(self) -> None:
        with ExecutionJournal(self.db_path) as journal:
            self.assertEqual(journal.journal_mode.lower(), "wal")
            sm = ExecutionStateMachine.plan(
                journal,
                "cmd-plan",
                "exec-1",
                legs=self._legs("Stake", "FortunaSK"),
                policy=ExecutionPolicy(),
                now_ts=self.now,
                anchor_euros=10,
            )
            # Invariant: FortunaSK (rank 1) selected as Leg 1, NEVER Stake (rank 6)!
            self.assertEqual(sm.leg1.bookmaker, "FortunaSK")
            self.assertEqual(sm.leg2.bookmaker, "Stake")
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

            sm.enter_leg2_recalc("cmd-recalc", self.now + 2, leg2_quote=LegQuote("Stake", "2.10", confirmed_at=self.now + 1.5, event_start_at=self.now + 3600))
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

            r = sm.enter_leg2_recalc("c4", self.now + 2, leg2_quote=LegQuote("Synottip", "2.15", confirmed_at=self.now + 1.5, event_start_at=self.now + 3600))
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
            sm2.enter_leg2_recalc("d4", self.now + 2, leg2_quote=LegQuote("Tipos", "1.90", confirmed_at=self.now + 1.5, event_start_at=self.now + 3600))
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
            sm.enter_leg2_recalc("s4", self.now + 2, leg2_quote=LegQuote("NikeSK", "2.10", confirmed_at=self.now + 1.5, event_start_at=self.now + 3600))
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
            sm.enter_leg2_recalc("rec-r2", self.now + 65, leg2_quote=LegQuote("TipsportSK", "2.10", confirmed_at=self.now + 64, event_start_at=self.now + 3600))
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
                proof=ProviderOutcomeProof("FortunaSK", "Q-F1", self.now + 8, ticket_id="FORT-C1"),
                accepted_cents=413, accepted_odds="2.10", accepted_at=self.now + 2,
            )
            sm3_again.enter_leg2_recalc("cr-r2", self.now + 9, leg2_quote=LegQuote("NikeSK", "2.10", confirmed_at=self.now + 8, event_start_at=self.now + 3600))
            with self.assertRaises(SimulatedCrash):
                sm3_again.evaluate_and_begin_leg2_submit("cr-s2", self.now + 9, crash_hook=crash_after)

        with ExecutionJournal(self.db_path) as journal4:
            sm4, rec4 = ExecutionStateMachine.recover(journal4, "exec-crash-pre", now_ts=self.now + 10)
            self.assertEqual(rec4.state, ExecutionState.LEG2_UNCERTAIN)
            with self.assertRaises(UncertainOutcomeRetryForbiddenError):
                sm4.evaluate_and_begin_leg2_submit("cr-s2-retry", self.now + 11)
            sm4.reconcile_leg2("cr-rec2", self.now + 11, outcome="rejected", proof=ProviderOutcomeProof("NikeSK", "Q-N1", self.now + 11))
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
                leg2_quote=LegQuote("NikeSK", "2.20", confirmed_at=self.now + 1.5, event_start_at=self.now + 3600),
                daily_turnover_remaining_cents=350,
            )
            self.assertEqual(r_rem.details["leg2_recalc_cents"], 300)

            # High ROI jump (>= 20%) with pre-detection confirmation -> LEG2_REJECTED_STORNO_NEEDED
            out_hi = sm.evaluate_and_begin_leg2_submit(
                "ec5",
                self.now + 2.5,
                leg2_quote=LegQuote("NikeSK", "3.20", confirmed_at=self.now - 5.0, event_start_at=self.now + 3600),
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


if __name__ == "__main__":
    unittest.main()
