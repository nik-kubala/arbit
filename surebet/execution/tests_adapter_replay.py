"""Unit, fault-injection, crash-boundary, and >= 2,000-scenario randomized property suite
for ``surebet.execution.{adapter,mock_adapter,replay}``.

100% offline, pure Python stdlib ``unittest``. Zero network/HTTP/CDP calls.
"""
from __future__ import annotations

import random
import sys
import tempfile
import unittest
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timezone
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from surebet.execution.adapter import (
    BookmakerExecutionAdapter,
    CancelStatus,
    CancelTicketRequest,
    CancelTicketResult,
    DualProofCancellationEvidence,
    ExecutionMode,
    KillSwitch,
    KillSwitchEngagedError,
    LegRole,
    LiveExecutionDisabledError,
    PHASE_B_KILL_SWITCH_ENV,
    PHASE_B_LIVE_EXECUTION_ENV,
    PrepareLegRequest,
    PrepareLegResult,
    PrepareStatus,
    SubmitLegRequest,
    SubmitLegResult,
    SubmitStatus,
    TicketStatus,
    TicketStatusRequest,
    TicketStatusResult,
    assert_live_execution_forbidden,
    assert_phase_b_offline_safety,
    cents_to_decimal_eur,
    coerce_exact_odds,
    is_live_execution_requested,
    odds_to_fraction,
)
from surebet.execution.calculator import fit_fixed, worst_net_cents
from surebet.execution.journal import (
    BalanceDeltaInsufficientError,
    ExecutionError,
    ExecutionJournal,
    ExecutionState,
    LiveExecutionForbiddenError,
    StornoConfirmationError,
    TERMINAL_STATES,
)
from surebet.execution.mock_adapter import (
    AdapterBoundary,
    AdapterCrashRule,
    BookmakerCapDropRule,
    CancelFaultSpec,
    DeterministicMockAdapter,
    ExecutionFaultPlan,
    LegFaultSpec,
    RefundProofMode,
)
from surebet.execution.policy import (
    AcceptedTicketRecord,
    ActiveHoldRecord,
    BRATISLAVA_TZ,
    EventIdentity,
    ExecutionPolicy,
    LegQuote,
    OpenExposure,
)
from surebet.execution.replay import (
    OfflineReplayDriver,
    ReplayConfig,
    ReplayScenario,
    verify_run_invariants,
)
from surebet.execution.state_machine import (
    BalanceDeltaObservation,
    CancellationProof,
    ExecutionStateMachine,
    LedgerRefundConfirmation,
    active_holds_from_journal,
)
from surebet.execution.storno import VERIFIED_ONLINE_CANCELLABLE, canonical_bookmaker

SEED = 20261215
NUM_RANDOMIZED_SCENARIOS = 2300


def _daytime_ts(hour: int = 12, minute: int = 0) -> float:
    return datetime(2026, 12, 15, hour, minute, tzinfo=BRATISLAVA_TZ).timestamp()


def _make_pair_scenario(
    exec_id: str,
    *,
    book1: str = "FortunaSK",
    book2: str = "NikeSK",
    price1: str = "2.12",
    price2: str = "2.12",
    now_ts: float | None = None,
    policy: ExecutionPolicy | None = None,
    anchor_euros: int | None = None,
    detected_at: float | None = None,
    event_start_offset_sec: float = 7200.0,
    leg1_storno_activated: bool = True,
    leg1_ticket_deadline_offset: float | None = None,
    journal_crash_point: tuple[str, str] | None = None,
    daily_turnover_remaining_cents: int | None = None,
) -> ReplayScenario:
    ts = _daytime_ts() if now_ts is None else now_ts
    det = ts - 3.0 if detected_at is None else detected_at
    ev = EventIdentity(
        event_id=f"ev-{exec_id}",
        sport="soccer",
        home="Slovan",
        away="Trnava",
        start=int(ts + event_start_offset_sec),
    )
    l1 = LegQuote(
        bookmaker=book1,
        price=price1,
        outcome="home",
        fixture=f"fx-{exec_id}-1",
        market_id="m1",
        selection_id="s1",
        confirmed_at=ts - 1.0,
        semantics={"family": "winner", "way": 3},
        event_start_at=ts + event_start_offset_sec,
        storno_activated=leg1_storno_activated,
        ticket_storno_deadline_at=(
            ts + leg1_ticket_deadline_offset if leg1_ticket_deadline_offset is not None else None
        ),
    )
    l2 = LegQuote(
        bookmaker=book2,
        price=price2,
        outcome="away",
        fixture=f"fx-{exec_id}-2",
        market_id="m2",
        selection_id="s2",
        confirmed_at=ts - 1.0,
        semantics={"family": "winner", "way": 3},
        event_start_at=ts + event_start_offset_sec,
    )
    return ReplayScenario(
        execution_id=exec_id,
        legs=(l1, l2),
        now_ts=ts,
        policy=policy or ExecutionPolicy(),
        anchor_euros=anchor_euros,
        event=ev,
        detected_at=det,
        daily_turnover_remaining_cents=daily_turnover_remaining_cents,
        journal_crash_point=journal_crash_point,
    )


class _FakeLiveAdapter:
    adapter_name = "forbidden_live"
    execution_mode = ExecutionMode.LIVE
    is_offline_mock = False

    def prepare_leg(self, request: PrepareLegRequest) -> PrepareLegResult:  # pragma: no cover
        raise AssertionError("must never be called")

    def submit_leg(self, request: SubmitLegRequest) -> SubmitLegResult:  # pragma: no cover
        raise AssertionError("must never be called")

    def query_ticket_status(self, request: TicketStatusRequest) -> TicketStatusResult:  # pragma: no cover
        raise AssertionError("must never be called")

    def cancel_ticket(self, request: CancelTicketRequest) -> CancelTicketResult:  # pragma: no cover
        raise AssertionError("must never be called")


class _FakeNonMockAdapter(_FakeLiveAdapter):
    adapter_name = "non_mock_dry_run"
    execution_mode = ExecutionMode.OFFLINE_DRY_RUN
    is_offline_mock = False


class _IncompleteAdapter:
    adapter_name = "incomplete"
    execution_mode = ExecutionMode.OFFLINE_DRY_RUN
    is_offline_mock = True

    def prepare_leg(self, request: PrepareLegRequest) -> PrepareLegResult:  # pragma: no cover
        raise AssertionError("missing other 3 methods")


class AdapterContractAndSafetyTests(unittest.TestCase):
    def test_protocol_compliance_and_rejection(self) -> None:
        mock = DeterministicMockAdapter(seed=1)
        self.assertIsInstance(mock, BookmakerExecutionAdapter)
        self.assertEqual(mock.execution_mode, ExecutionMode.OFFLINE_DRY_RUN)
        self.assertTrue(mock.is_offline_mock)
        self.assertNotIsInstance(_IncompleteAdapter(), BookmakerExecutionAdapter)

        with self.assertRaises(LiveExecutionDisabledError):
            assert_phase_b_offline_safety(_IncompleteAdapter(), env={})
        with self.assertRaises(LiveExecutionDisabledError):
            assert_phase_b_offline_safety(_FakeLiveAdapter(), env={})
        with self.assertRaises(LiveExecutionDisabledError):
            assert_phase_b_offline_safety(_FakeNonMockAdapter(), env={})

    def test_phase_b_live_execution_fail_closed_gate(self) -> None:
        import surebet.execution as ex

        self.assertIs(ex.is_live_execution_requested, is_live_execution_requested)
        for fn in (is_live_execution_requested, ex.is_live_execution_requested):
            self.assertFalse(fn({}))
            self.assertFalse(fn({PHASE_B_LIVE_EXECUTION_ENV: "0"}))
            self.assertFalse(fn({PHASE_B_LIVE_EXECUTION_ENV: "false"}))
            self.assertTrue(fn({PHASE_B_LIVE_EXECUTION_ENV: "1"}))
            self.assertTrue(fn({PHASE_B_LIVE_EXECUTION_ENV: "true"}))
            self.assertTrue(fn({PHASE_B_LIVE_EXECUTION_ENV: "yes"}))
            with self.assertRaises(LiveExecutionDisabledError):
                fn({PHASE_B_LIVE_EXECUTION_ENV: "maybe"})

        # Direct live execution attempts ALWAYS fail closed even if env var is set to 1.
        self.assertTrue(issubclass(LiveExecutionDisabledError, LiveExecutionForbiddenError))
        with self.assertRaises(LiveExecutionDisabledError):
            assert_live_execution_forbidden(env={})
        with self.assertRaises(LiveExecutionForbiddenError):
            assert_live_execution_forbidden(env={PHASE_B_LIVE_EXECUTION_ENV: "1"})

        # Offline mock adapter fails closed if PHASE_B_LIVE_EXECUTION=1 is set in env.
        mock = DeterministicMockAdapter(seed=2, env={PHASE_B_LIVE_EXECUTION_ENV: "1"})
        with self.assertRaises(LiveExecutionDisabledError):
            assert_phase_b_offline_safety(mock, env={PHASE_B_LIVE_EXECUTION_ENV: "1"})
        with self.assertRaises(LiveExecutionDisabledError):
            mock.prepare_leg(
                PrepareLegRequest(
                    execution_id="ex-live-gate",
                    command_id="c1",
                    leg_role=LegRole.LEG1,
                    bookmaker="FortunaSK",
                    requested_stake_cents=1000,
                    expected_odds=Decimal("2.10"),
                    requested_at=_daytime_ts(),
                )
            )
        self.assertEqual(len(mock.calls), 0)

    def test_kill_switch_fail_closed_modes(self) -> None:
        mock = DeterministicMockAdapter(seed=3)
        sc = _make_pair_scenario("ks-test")

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "ks.sqlite3"
            # 1. Explicit flag
            drv_flag = OfflineReplayDriver(mock, kill_switch=KillSwitch(engaged=True), env={})
            with self.assertRaises(KillSwitchEngagedError):
                drv_flag.run_scenario(db, sc)
            self.assertEqual(len(mock.calls), 0)

            # 2. Environment variable (truthy & invalid fail-closed)
            drv_env = OfflineReplayDriver(mock, env={PHASE_B_KILL_SWITCH_ENV: "1"})
            with self.assertRaises(KillSwitchEngagedError):
                drv_env.run_scenario(db, sc)
            drv_bad_env = OfflineReplayDriver(mock, env={PHASE_B_KILL_SWITCH_ENV: "corrupt"})
            with self.assertRaises(KillSwitchEngagedError):
                drv_bad_env.run_scenario(db, sc)

            # 3. Sentinel file existence
            sentinel = Path(tmp) / "KILL_SWITCH"
            sentinel.write_text("STOP", encoding="utf-8")
            drv_file = OfflineReplayDriver(mock, kill_switch=KillSwitch(sentinel_file=sentinel), env={})
            with self.assertRaises(KillSwitchEngagedError):
                drv_file.run_scenario(db, sc)

            # 4. Callback error -> fail closed!
            def _boom() -> bool:
                raise RuntimeError("sensor unavailable")

            drv_cb = OfflineReplayDriver(mock, kill_switch=KillSwitch(check_fn=_boom), env={})
            with self.assertRaises(KillSwitchEngagedError):
                drv_cb.run_scenario(db, sc)

            self.assertEqual(len(mock.calls), 0)
            self.assertEqual(mock.submit_attempts_by_intent, {})

    def test_exact_numeric_math_zero_float_drift_and_immutability(self) -> None:
        self.assertEqual(coerce_exact_odds(Decimal("2.13")), Decimal("2.13"))
        self.assertEqual(coerce_exact_odds(Fraction(213, 100)), Decimal("2.13"))
        self.assertEqual(odds_to_fraction(Decimal("2.13")), Fraction(213, 100))
        self.assertEqual(cents_to_decimal_eur(413), Decimal("4.13"))

        with self.assertRaises(TypeError):
            coerce_exact_odds(2.13)  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            coerce_exact_odds(True)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            coerce_exact_odds(Fraction(4, 3))  # repeating decimal
        with self.assertRaises(ValueError):
            coerce_exact_odds(Decimal("1.00"))

        with self.assertRaises(TypeError):
            PrepareLegRequest(
                execution_id="e1",
                command_id="c1",
                leg_role=LegRole.LEG1,
                bookmaker="FortunaSK",
                requested_stake_cents=True,  # type: ignore[arg-type]
                expected_odds=Decimal("2.10"),
                requested_at=_daytime_ts(),
            )
        with self.assertRaises(ValueError):
            PrepareLegRequest(
                execution_id="e1",
                command_id="c1",
                leg_role=LegRole.LEG1,
                bookmaker="FortunaSK",
                requested_stake_cents=1000,
                expected_odds=Decimal("2.10"),
                requested_at=10**400,  # overflow guard
            )

        req = PrepareLegRequest(
            execution_id="e1",
            command_id="c1",
            leg_role=LegRole.LEG1,
            bookmaker="fortuna",
            requested_stake_cents=413,
            expected_odds=Decimal("2.10"),
            requested_at=_daytime_ts(),
            metadata={"k": "v"},
        )
        self.assertEqual(req.bookmaker, "FortunaSK")
        self.assertEqual(req.requested_stake_eur, Decimal("4.13"))
        with self.assertRaises(FrozenInstanceError):
            req.requested_stake_cents = 500  # type: ignore[misc]
        with self.assertRaises(TypeError):
            req.metadata["k"] = "mutated"  # type: ignore[index]

    def test_dual_proof_cancellation_evidence_validation(self) -> None:
        ts = _daytime_ts()
        cp = CancellationProof("tkt-1", "FortunaSK", "cref-1", ts + 5.0)
        lr = LedgerRefundConfirmation("tkt-1", "FortunaSK", "ledg-1", 1000, ts + 6.0)
        bd = BalanceDeltaObservation("FortunaSK", 1000, ts + 6.0, ticket_id="tkt-1")

        valid = DualProofCancellationEvidence(cp, lr, bd)
        self.assertTrue(valid.is_complete_for(ticket_id="tkt-1", bookmaker="FortunaSK", expected_refund_cents=1000, accepted_at=ts))

        # Balance delta alone MUST raise BalanceDeltaInsufficientError
        with self.assertRaises(BalanceDeltaInsufficientError):
            DualProofCancellationEvidence(None, None, bd).validate_complete(
                ticket_id="tkt-1", bookmaker="FortunaSK", expected_refund_cents=1000
            )
        # Ticket proof without ledger MUST fail (even with balance delta)
        with self.assertRaises(BalanceDeltaInsufficientError):
            DualProofCancellationEvidence(cp, None, bd).validate_complete(
                ticket_id="tkt-1", bookmaker="FortunaSK", expected_refund_cents=1000
            )
        with self.assertRaises(StornoConfirmationError):
            DualProofCancellationEvidence(cp, None, None).validate_complete(
                ticket_id="tkt-1", bookmaker="FortunaSK", expected_refund_cents=1000
            )
        # Ledger without ticket proof MUST fail
        with self.assertRaises(StornoConfirmationError):
            DualProofCancellationEvidence(None, lr, None).validate_complete(
                ticket_id="tkt-1", bookmaker="FortunaSK", expected_refund_cents=1000
            )
        # Recycled ref (case-insensitive cancellation_ref == ledger_entry_id) MUST fail independence check
        lr_same_ref = LedgerRefundConfirmation("tkt-1", "FortunaSK", "CREF-1", 1000, ts + 6.0)
        with self.assertRaises(StornoConfirmationError):
            DualProofCancellationEvidence(cp, lr_same_ref).validate_complete(
                ticket_id="tkt-1", bookmaker="FortunaSK", expected_refund_cents=1000
            )
        # Disallowed balance-change alias evidence_type & source MUST fail fail-closed
        with self.assertRaises(BalanceDeltaInsufficientError):
            CancellationProof("tkt-1", "FortunaSK", "cref-2", ts + 5.0, evidence_type="balance_change")
        with self.assertRaises(BalanceDeltaInsufficientError):
            LedgerRefundConfirmation("tkt-1", "FortunaSK", "ledg-2", 1000, ts + 6.0, source="wallet_delta")
        with self.assertRaises(StornoConfirmationError):
            CancellationProof("tkt-1", "FortunaSK", "cref-3", ts + 5.0, evidence_type="heuristic_guess")


class FaultModeReplayTests(unittest.TestCase):
    def _run_one(
        self,
        sc: ReplayScenario,
        plan: ExecutionFaultPlan,
        *,
        config: ReplayConfig | None = None,
        cap_drop_rules: tuple[BookmakerCapDropRule, ...] = (),
        seed: int = 101,
    ) -> tuple[Any, DeterministicMockAdapter]:
        adapter = DeterministicMockAdapter(
            seed=seed,
            plans_by_execution={sc.execution_id: plan},
            cap_drop_rules=cap_drop_rules,
            env={},
        )
        driver = OfflineReplayDriver(adapter, config=config, env={})
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / f"{sc.execution_id}.sqlite3"
            res = driver.run_scenario(db, sc)
        self.assertEqual(res.invariant_violations, (), f"Violations: {res.invariant_violations}")
        return res, adapter

    def test_happy_path_and_storno_first_reordering(self) -> None:
        # Supply Synottip first and FortunaSK second -> must reorder Leg 1 to FortunaSK!
        sc = _make_pair_scenario("happy-reorder", book1="Synottip", book2="FortunaSK")
        res, adapter = self._run_one(sc, ExecutionFaultPlan())
        self.assertEqual(res.final_state, ExecutionState.HEDGED)
        self.assertEqual(res.leg1_bookmaker, "FortunaSK")
        self.assertEqual(res.leg2_bookmaker, "Synottip")
        self.assertGreater(res.final_worst_net_cents or 0, 0)
        self.assertEqual(res.net_unhedged_exposure_cents, 0)
        self.assertEqual(adapter.submit_attempts_by_intent, {"happy-reorder:LEG1": 1, "happy-reorder:LEG2": 1})

    def test_capped_stake_20_eur_to_4_eur_exact_whole_euro(self) -> None:
        pol = ExecutionPolicy(per_arb_cap_cents=5000, per_leg_cap_cents=2500)
        sc = _make_pair_scenario("cap-20-to-4", book1="Tipos", book2="FortunaSK", price1="2.10", price2="2.10", policy=pol, anchor_euros=20)
        plan = ExecutionFaultPlan(
            leg1=LegFaultSpec(submit_outcome="capped", submit_cap_cents=400),
        )
        res, _ = self._run_one(sc, plan)
        self.assertIn(ExecutionState.LEG1_CAPPED, res.states_visited)
        self.assertEqual(res.final_state, ExecutionState.HEDGED)
        self.assertEqual(res.leg1_accepted_cents, 400)
        self.assertEqual(res.leg2_accepted_cents, 400)
        self.assertEqual(res.final_worst_net_cents, 40)

    def test_capped_stake_20_eur_to_413_cents_preserves_exact_cents(self) -> None:
        pol = ExecutionPolicy(per_arb_cap_cents=5000, per_leg_cap_cents=2500)
        sc = _make_pair_scenario("cap-20-to-413", book1="Tipos", book2="FortunaSK", price1="2.10", price2="2.10", policy=pol, anchor_euros=20)
        plan = ExecutionFaultPlan(
            leg1=LegFaultSpec(submit_outcome="capped", submit_cap_cents=413),
        )
        res, _ = self._run_one(sc, plan)
        self.assertIn(ExecutionState.LEG1_CAPPED, res.states_visited)
        self.assertEqual(res.final_state, ExecutionState.HEDGED)
        self.assertEqual(res.leg1_accepted_cents, 413)
        expected_s1, expected_s2 = fit_fixed(0, 413, (Decimal("2.10"), Decimal("2.10")))
        self.assertEqual(expected_s1, 413)
        self.assertEqual(res.leg2_accepted_cents, expected_s2)
        self.assertEqual(res.leg2_accepted_cents % 100, 0)
        self.assertEqual(res.final_worst_net_cents, worst_net_cents(413, Decimal("2.10"), expected_s2, Decimal("2.10")))
        self.assertGreater(res.final_worst_net_cents or 0, 0)

    def test_capped_413_with_bug07_negative_drift_triggers_exact_413_storno(self) -> None:
        # 4.13 EUR @ 2.00 vs Leg 2 drifted to 1.90 -> worst_net = -53c <= 0 -> storno refund == 413c!
        pol = ExecutionPolicy(per_arb_cap_cents=5000, per_leg_cap_cents=2500)
        sc = _make_pair_scenario("cap-413-storno", book1="FortunaSK", book2="NikeSK", price1="2.00", price2="2.10", policy=pol, anchor_euros=20)
        plan = ExecutionFaultPlan(
            leg1=LegFaultSpec(submit_outcome="capped", submit_cap_cents=413, submit_odds_override=Decimal("2.00")),
            leg2=LegFaultSpec(prepare_outcome="odds_shifted", prepare_odds_override=Decimal("1.90")),
        )
        res, _ = self._run_one(sc, plan)
        self.assertEqual(res.final_state, ExecutionState.STORNO_CONFIRMED)
        self.assertEqual(res.leg1_accepted_cents, 413)
        self.assertEqual(res.refunded_cents, 413)
        self.assertEqual(res.net_unhedged_exposure_cents, 0)

    def test_dynamic_bookmaker_cap_drop_after_n_tickets(self) -> None:
        # Tipos drops 20 EUR -> 4.13 EUR after 2 accepted tickets!
        pol = ExecutionPolicy(per_arb_cap_cents=5000, per_leg_cap_cents=2500, daily_ticket_limit=20)
        adapter = DeterministicMockAdapter(
            seed=77,
            cap_drop_rules=(BookmakerCapDropRule("Tipos", after_accepted=2, new_cap_cents=413),),
            env={},
        )
        driver = OfflineReplayDriver(adapter, env={})
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "cap_drop.sqlite3"
            results = []
            for i in range(3):
                sc = _make_pair_scenario(
                    f"tipos-drop-{i}",
                    book1="Tipos",
                    book2="Synottip",
                    price1="2.12",
                    price2="2.12",
                    policy=pol,
                    anchor_euros=20,
                    now_ts=_daytime_ts() + i * 30.0,
                )
                results.append(driver.run_scenario(db, sc))
        self.assertEqual(results[0].leg1_accepted_cents, 2000)
        self.assertEqual(results[1].leg1_accepted_cents, 2000)
        self.assertEqual(results[2].leg1_accepted_cents, 413)
        self.assertIn(ExecutionState.LEG1_CAPPED, results[2].states_visited)
        self.assertEqual(results[2].final_state, ExecutionState.HEDGED)

    def test_leg2_surprise_cap_escalates_manual(self) -> None:
        sc = _make_pair_scenario("leg2-cap-manual")
        plan = ExecutionFaultPlan(
            leg2=LegFaultSpec(submit_outcome="capped", submit_cap_cents=400),
        )
        res, _ = self._run_one(sc, plan)
        self.assertEqual(res.final_state, ExecutionState.MANUAL_INTERVENTION_REQUIRED)

    def test_odds_shifts_favorable_unfavorable_min_roi_and_high_roi_reconfirm(self) -> None:
        # 1. Favorable Leg 2 shift increases worst_net
        sc_fav = _make_pair_scenario("odds-fav", price1="2.10", price2="2.10")
        res_fav, _ = self._run_one(
            sc_fav,
            ExecutionFaultPlan(leg2=LegFaultSpec(prepare_outcome="odds_shifted", prepare_odds_override=Decimal("2.30"))),
        )
        self.assertEqual(res_fav.final_state, ExecutionState.HEDGED)
        self.assertGreater(res_fav.final_worst_net_cents or 0, 100)

        # 2. Unfavorable Leg 1 shift crosses min_roi_pct -> ABORTED before submit (0 submits)
        sc_l1_roi = _make_pair_scenario("odds-l1-minroi", price1="2.15", price2="2.15", anchor_euros=12)
        res_l1_roi, ad_l1 = self._run_one(
            sc_l1_roi,
            ExecutionFaultPlan(leg1=LegFaultSpec(prepare_outcome="odds_shifted", prepare_odds_override=Decimal("2.02"))),
            config=ReplayConfig(min_roi_pct=Decimal("5.0")),
        )
        self.assertEqual(res_l1_roi.final_state, ExecutionState.ABORTED)
        self.assertEqual(ad_l1.submit_attempts_by_intent, {})

        # 3. Unfavorable Leg 2 shift stays worst_net > 0 but crosses min_roi_pct -> storno!
        sc_l2_roi = _make_pair_scenario("odds-l2-minroi", price1="2.15", price2="2.15", anchor_euros=12)
        res_l2_roi, _ = self._run_one(
            sc_l2_roi,
            ExecutionFaultPlan(leg2=LegFaultSpec(prepare_outcome="odds_shifted", prepare_odds_override=Decimal("2.02"))),
            config=ReplayConfig(min_roi_pct=Decimal("5.0")),
        )
        self.assertEqual(res_l2_roi.final_state, ExecutionState.STORNO_CONFIRMED)

        # 4. Exact BUG-07 cliff odds (1.999999995 -> non-positive) -> storno!
        sc_cliff = _make_pair_scenario("odds-cliff", price1="2.00", price2="2.10")
        res_cliff, _ = self._run_one(
            sc_cliff,
            ExecutionFaultPlan(leg2=LegFaultSpec(prepare_outcome="odds_shifted", prepare_odds_override=Decimal("1.999999995"))),
        )
        self.assertEqual(res_cliff.final_state, ExecutionState.STORNO_CONFIRMED)

        # 5. Favorable Leg 2 drift pushing ROI >= 20% with stale confirmed_at <= detected_at -> storno!
        ts = _daytime_ts()
        sc_high = _make_pair_scenario("odds-high-roi-stale", price1="2.10", price2="2.10", now_ts=ts, detected_at=ts - 2.0)
        res_high, _ = self._run_one(
            sc_high,
            ExecutionFaultPlan(
                leg2=LegFaultSpec(
                    prepare_outcome="odds_shifted",
                    prepare_odds_override=Decimal("3.20"),
                    prepare_confirmed_at_override=ts - 3.0,  # <= detected_at!
                )
            ),
        )
        self.assertEqual(res_high.final_state, ExecutionState.STORNO_CONFIRMED)

    def test_timeouts_uncertain_delayed_acceptance_and_strict_no_retry(self) -> None:
        # 1. Leg 1 timeout -> LEG1_UNCERTAIN -> 2 PENDING polls -> delayed CONFIRMED -> HEDGED
        sc1 = _make_pair_scenario("timeout-l1-delay-ok")
        res1, ad1 = self._run_one(
            sc1,
            ExecutionFaultPlan(
                leg1=LegFaultSpec(
                    submit_outcome="uncertain",
                    uncertain_underlying="confirmed",
                    delayed_accept_polls=2,
                )
            ),
        )
        self.assertIn(ExecutionState.LEG1_UNCERTAIN, res1.states_visited)
        self.assertEqual(res1.final_state, ExecutionState.HEDGED)
        self.assertEqual(res1.status_polls, 3)
        self.assertEqual(ad1.submit_attempts_by_intent["timeout-l1-delay-ok:LEG1"], 1)

        # 2. Leg 1 timeout -> delayed CAPPED (413c) -> HEDGED
        pol = ExecutionPolicy(per_arb_cap_cents=5000, per_leg_cap_cents=2500)
        sc2 = _make_pair_scenario("timeout-l1-delay-cap", policy=pol, anchor_euros=20)
        res2, ad2 = self._run_one(
            sc2,
            ExecutionFaultPlan(
                leg1=LegFaultSpec(
                    submit_outcome="uncertain",
                    uncertain_underlying="capped",
                    submit_cap_cents=413,
                    delayed_accept_polls=1,
                )
            ),
        )
        self.assertIn(ExecutionState.LEG1_UNCERTAIN, res2.states_visited)
        self.assertIn(ExecutionState.LEG1_CAPPED, res2.states_visited)
        self.assertEqual(res2.leg1_accepted_cents, 413)
        self.assertEqual(res2.final_state, ExecutionState.HEDGED)
        self.assertEqual(ad2.submit_attempts_by_intent["timeout-l1-delay-cap:LEG1"], 1)

        # 3. Leg 1 timeout -> delayed REJECTED -> ABORTED
        sc3 = _make_pair_scenario("timeout-l1-delay-rej")
        res3, ad3 = self._run_one(
            sc3,
            ExecutionFaultPlan(
                leg1=LegFaultSpec(
                    submit_outcome="uncertain",
                    uncertain_underlying="rejected",
                    delayed_accept_polls=1,
                )
            ),
        )
        self.assertEqual(res3.final_state, ExecutionState.ABORTED)
        self.assertEqual(ad3.submit_attempts_by_intent["timeout-l1-delay-rej:LEG1"], 1)

        # 4. Leg 1 timeout -> polls exhausted (still PENDING) -> MANUAL_INTERVENTION_REQUIRED
        sc4 = _make_pair_scenario("timeout-l1-exhaust")
        res4, ad4 = self._run_one(
            sc4,
            ExecutionFaultPlan(
                leg1=LegFaultSpec(
                    submit_outcome="uncertain",
                    uncertain_underlying="confirmed",
                    delayed_accept_polls=10,
                )
            ),
            config=ReplayConfig(max_status_polls=2),
        )
        self.assertEqual(res4.final_state, ExecutionState.MANUAL_INTERVENTION_REQUIRED)
        self.assertEqual(ad4.submit_attempts_by_intent["timeout-l1-exhaust:LEG1"], 1)

        # 5. Leg 2 timeout -> delayed REJECTED -> storno -> STORNO_CONFIRMED
        sc5 = _make_pair_scenario("timeout-l2-rej-storno")
        res5, ad5 = self._run_one(
            sc5,
            ExecutionFaultPlan(
                leg2=LegFaultSpec(
                    submit_outcome="uncertain",
                    uncertain_underlying="rejected",
                    delayed_accept_polls=2,
                )
            ),
        )
        self.assertIn(ExecutionState.LEG2_UNCERTAIN, res5.states_visited)
        self.assertEqual(res5.final_state, ExecutionState.STORNO_CONFIRMED)
        self.assertEqual(ad5.submit_attempts_by_intent["timeout-l2-rej-storno:LEG2"], 1)

    def test_query_envelope_must_agree_with_the_proof_before_reconciliation(self):
        class MixedAnswer(DeterministicMockAdapter):
            def query_ticket_status(self, request):
                result = super().query_ticket_status(request)
                if mutation == "book":
                    return replace(result, bookmaker="Tipos")
                if mutation == "time":
                    return replace(result, observed_at=result.observed_at + 1)
                if mutation == "ticket":
                    return replace(result, ticket_id="foreign")
                return replace(result, provider_proof=replace(result.provider_proof, intent_id="other"))

        for phase, status in (("leg1", "rejected"), ("leg2", "rejected"), ("leg2", "confirmed")):
            for mutation in ("book", "time", "ticket", "intent"):
                with self.subTest(phase=phase, status=status, mutation=mutation), tempfile.TemporaryDirectory() as tmp:
                    sc = _make_pair_scenario("mixed-answer")
                    plan = ExecutionFaultPlan(**{phase: LegFaultSpec(submit_outcome="uncertain", uncertain_underlying=status)})
                    adapter = MixedAnswer(plans_by_execution={sc.execution_id: plan}, env={})
                    result = OfflineReplayDriver(adapter, env={}).run_scenario(Path(tmp) / "query.db", sc)
                    self.assertEqual(result.final_state, ExecutionState.MANUAL_INTERVENTION_REQUIRED)
                    self.assertFalse(adapter.cancel_attempts_by_intent)
                    self.assertEqual(sum(adapter.submit_attempts_by_intent.values()), 1 if phase == "leg1" else 2)

    def test_early_rejection_uses_durable_plan_prepare_and_submit_evidence(self) -> None:
        ts = _daytime_ts()

        class PreparedAdapter(DeterministicMockAdapter):
            prepare_deadline: float | None = None

            def prepare_leg(self, request: PrepareLegRequest) -> PrepareLegResult:
                result = super().prepare_leg(request)
                if request.leg_role == LegRole.LEG1:
                    return replace(result, ticket_storno_deadline_at=self.prepare_deadline)
                return result

        # plan, prepare, receipt offsets; activation, submit route, effective offset, cancellation intent
        cases = (
            (None, 2, None, None, "accepted", 2, False),
            (None, 2, 60, True, "capped", 2, False),
            (None, 2, None, None, "confirmed", 2, False),
            (None, 2, None, None, "reconciled_cap", 2, False),
            (None, 2, None, None, "lost_response", 2, False),
            (2, 60, 90, True, "accepted", 2, False),
            (90, 60, 2, True, "accepted", 2, False),
            (None, None, None, False, "accepted", None, False),
            (None, None, None, None, "accepted", None, True),
            (None, 60, None, None, "accepted", 60, True),
            (None, 60, None, None, "conditional", 30, False),
            (90, 60, None, True, "conditional", 30, False),
            (None, None, None, True, "conditional", 30, False),
        )
        for plan, prepare, receipt, active, route, effective, allowed in cases:
            with self.subTest(route=route, plan=plan, prepare=prepare, receipt=receipt, active=active), \
                    tempfile.TemporaryDirectory() as tmp:
                reconcile = route in ("confirmed", "reconciled_cap")
                capped = route in ("capped", "reconciled_cap")
                lost = route == "lost_response"
                conditional = route == "conditional"
                scenario = _make_pair_scenario(
                    "early", now_ts=ts, anchor_euros=10, leg1_ticket_deadline_offset=plan,
                    book1="TipsportSK" if conditional else "FortunaSK", book2="Synottip",
                    journal_crash_point=None if reconcile or lost else (
                        "cap_leg1" if capped else "confirm_leg1", "after_commit"),
                )
                faults = ExecutionFaultPlan(
                    leg1=LegFaultSpec(
                        prepare_storno_available=True if active is not None else None,
                        submit_outcome="uncertain" if reconcile else ("capped" if capped else "accepted"),
                        uncertain_underlying="capped" if capped else "confirmed",
                        submit_cap_cents=999 if capped else None,
                        storno_activated=active, ticket_storno_deadline_offset_sec=receipt,
                    ),
                    leg2=LegFaultSpec(prepare_outcome="rejected", prepare_latency_sec=31 if conditional else 4),
                    crash_rules=(AdapterCrashRule(AdapterBoundary.AFTER_SUBMIT_LEG, leg_role=LegRole.LEG1),)
                    if lost else (),
                )
                adapter = PreparedAdapter(seed=101, plans_by_execution={"early": faults}, env={})
                adapter.prepare_deadline = None if prepare is None else ts + prepare
                path = Path(tmp) / "early.db"
                result = OfflineReplayDriver(adapter, env={}).run_scenario(path, scenario)
                self.assertEqual(result.invariant_violations, ())
                self.assertEqual(result.crash_recoveries, int(not reconcile))
                self.assertIn(ExecutionState.LEG1_CAPPED if capped else ExecutionState.LEG1_CONFIRMED,
                              result.states_visited)
                self.assertEqual(result.final_state, ExecutionState.STORNO_CONFIRMED if allowed
                                 else ExecutionState.MANUAL_INTERVENTION_REQUIRED)
                with ExecutionJournal(path) as journal:
                    rt = ExecutionStateMachine(journal, "early").runtime
                    self.assertEqual(rt["leg1_storno_deadline_at"], None if effective is None else ts + effective)
                    self.assertIs(rt["leg1_storno_activated"], active is True if conditional else active is not False)
                    self.assertEqual(len(journal.list_intents("early")), 2 if allowed else 1)
                    journal.verify_execution_integrity("early")

    def test_recovered_cancel_uses_the_journal_limit_during_adapter_latency(self):
        for book, ticket, latency, allowed in (
            ("FortunaSK", 5, 1, True), ("FortunaSK", 5, 6, False),
            ("Tipos", 120, 61, False), ("TipsportSK", 120, 31, False),
        ):
            with self.subTest(book=book, latency=latency):
                scenario = _make_pair_scenario("lost", book1=book, book2="Synottip",
                                               leg1_ticket_deadline_offset=120)
                plan = ExecutionFaultPlan(
                    leg1=LegFaultSpec(storno_activated=True, ticket_storno_deadline_offset_sec=ticket),
                    leg2=LegFaultSpec(prepare_outcome="rejected"),
                    cancel=CancelFaultSpec(cancel_latency_sec=latency),
                    crash_rules=(AdapterCrashRule(AdapterBoundary.AFTER_SUBMIT_LEG, leg_role=LegRole.LEG1),),
                )
                result, adapter = self._run_one(scenario, plan)
                self.assertEqual(result.crash_recoveries, 1)
                self.assertEqual(adapter.submit_attempts_by_intent, {"lost:LEG1": 1})
                self.assertEqual(adapter.cancel_attempts_by_intent, {"lost:STORNO": 1})
                self.assertEqual(result.final_state, ExecutionState.STORNO_CONFIRMED if allowed
                                 else ExecutionState.MANUAL_INTERVENTION_REQUIRED)

    def test_storno_window_expiry_and_conditional_revocation(self) -> None:
        # 1. Tipos 60s window expires during cancel latency -> MANUAL_INTERVENTION_REQUIRED
        sc1 = _make_pair_scenario("storno-exp-tipos", book1="Tipos", book2="Synottip")
        res1, _ = self._run_one(
            sc1,
            ExecutionFaultPlan(
                leg2=LegFaultSpec(submit_outcome="rejected"),
                cancel=CancelFaultSpec(cancel_latency_sec=65.0),
            ),
        )
        self.assertEqual(res1.final_state, ExecutionState.MANUAL_INTERVENTION_REQUIRED)

        # 2. Force window expired explicitly on cancel_ticket
        sc2 = _make_pair_scenario("storno-exp-force")
        res2, _ = self._run_one(
            sc2,
            ExecutionFaultPlan(
                leg2=LegFaultSpec(submit_outcome="rejected"),
                cancel=CancelFaultSpec(cancel_outcome="window_expired", force_window_expired=True),
            ),
        )
        self.assertEqual(res2.final_state, ExecutionState.MANUAL_INTERVENTION_REQUIRED)

        # 3. TipsportSK conditional storno revoked AFTER prepare (on submit acceptance) -> MANUAL_INTERVENTION_REQUIRED
        sc3 = _make_pair_scenario("storno-cond-revoked", book1="TipsportSK", book2="Synottip")
        res3, _ = self._run_one(
            sc3,
            ExecutionFaultPlan(
                leg1=LegFaultSpec(prepare_storno_available=True, storno_activated=False),
                leg2=LegFaultSpec(submit_outcome="rejected"),
            ),
        )
        self.assertEqual(res3.final_state, ExecutionState.MANUAL_INTERVENTION_REQUIRED)

        # 4. Reaction latency cliff: high-profit (>=10% ROI) Leg 2 quote stale > 15s -> triggers storno!
        ts = _daytime_ts()
        sc4 = _make_pair_scenario("latency-cliff-15s", book1="FortunaSK", book2="NikeSK", price1="2.26", price2="2.26", now_ts=ts, detected_at=ts - 2.0)
        res4, _ = self._run_one(
            sc4,
            ExecutionFaultPlan(
                leg2=LegFaultSpec(
                    prepare_outcome="ready",
                    prepare_latency_sec=18.0,
                    prepare_confirmed_at_override=ts - 1.0,  # 19s old > 15s high-profit limit!
                )
            ),
        )
        self.assertEqual(res4.final_state, ExecutionState.STORNO_CONFIRMED)

        # 5. Default fail-closed policy blocks SR jurisdiction-blocked Stake pre-submit with 0 adapter calls,
        #    while storno-first ordering ALWAYS places verified online-cancellable book as Leg 1
        #    (verified both on Synottip under default policy and on Stake with explicit opt-out).
        for online_book in ("FortunaSK", "NikeSK", "Tipos"):
            sc_blk = _make_pair_scenario(f"order-stake-blk-{online_book.lower()}", book1="Stake", book2=online_book)
            res_blk, ad_blk = self._run_one(
                sc_blk,
                ExecutionFaultPlan(leg2=LegFaultSpec(submit_outcome="rejected")),
            )
            self.assertEqual(res_blk.leg1_bookmaker, online_book)
            self.assertEqual(res_blk.leg2_bookmaker, "Stake")
            self.assertEqual(res_blk.final_state, ExecutionState.ABORTED)
            self.assertEqual(ad_blk.submit_attempts_by_intent, {})
            self.assertEqual(res_blk.net_unhedged_exposure_cents, 0)

            sc_syn = _make_pair_scenario(f"order-synottip-{online_book.lower()}", book1="Synottip", book2=online_book)
            res_syn, _ = self._run_one(
                sc_syn,
                ExecutionFaultPlan(leg2=LegFaultSpec(submit_outcome="rejected")),
            )
            self.assertEqual(res_syn.leg1_bookmaker, online_book)
            self.assertEqual(res_syn.leg2_bookmaker, "Synottip")
            self.assertEqual(res_syn.final_state, ExecutionState.STORNO_CONFIRMED)
            self.assertEqual(res_syn.net_unhedged_exposure_cents, 0)

            sc_ord = _make_pair_scenario(
                f"order-stake-{online_book.lower()}",
                book1="Stake",
                book2=online_book,
                policy=ExecutionPolicy(block_jurisdiction_blocked=False),
            )
            res_ord, _ = self._run_one(
                sc_ord,
                ExecutionFaultPlan(leg2=LegFaultSpec(submit_outcome="rejected")),
            )
            self.assertEqual(res_ord.leg1_bookmaker, online_book)
            self.assertEqual(res_ord.leg2_bookmaker, "Stake")
            self.assertEqual(res_ord.final_state, ExecutionState.STORNO_CONFIRMED)
            self.assertEqual(res_ord.net_unhedged_exposure_cents, 0)

    def test_pre_submit_and_submit_rejections(self) -> None:
        sc1 = _make_pair_scenario("prep-rej-l1")
        res1, ad1 = self._run_one(sc1, ExecutionFaultPlan(leg1=LegFaultSpec(prepare_outcome="rejected")))
        self.assertEqual(res1.final_state, ExecutionState.ABORTED)
        self.assertEqual(ad1.submit_attempts_by_intent, {})

        sc2 = _make_pair_scenario("sub-rej-l1")
        res2, _ = self._run_one(sc2, ExecutionFaultPlan(leg1=LegFaultSpec(submit_outcome="rejected")))
        self.assertEqual(res2.final_state, ExecutionState.ABORTED)

        sc3 = _make_pair_scenario("prep-rej-l2")
        res3, ad3 = self._run_one(sc3, ExecutionFaultPlan(leg2=LegFaultSpec(prepare_outcome="rejected")))
        self.assertEqual(res3.final_state, ExecutionState.STORNO_CONFIRMED)
        self.assertNotIn("prep-rej-l2:LEG2", ad3.submit_attempts_by_intent)

        sc4 = _make_pair_scenario("sub-rej-l2")
        res4, _ = self._run_one(sc4, ExecutionFaultPlan(leg2=LegFaultSpec(submit_outcome="rejected")))
        self.assertEqual(res4.final_state, ExecutionState.STORNO_CONFIRMED)

    def test_adversarial_refund_proof_traps_and_split_arrival(self) -> None:
        trap_modes = [
            RefundProofMode.BALANCE_DELTA_ONLY,
            RefundProofMode.TICKET_PROOF_WITHOUT_LEDGER,
            RefundProofMode.LEDGER_WITHOUT_TICKET_PROOF,
            RefundProofMode.WRONG_REFUND_AMOUNT,
            RefundProofMode.MISMATCHED_TICKET_ID,
            RefundProofMode.MISMATCHED_BOOKMAKER,
            RefundProofMode.RECYCLED_PROOF_REF,
            RefundProofMode.UNCERTAIN_THEN_BALANCE_DELTA_ONLY,
            RefundProofMode.UNCERTAIN_THEN_TICKET_ONLY,
            RefundProofMode.UNCERTAIN_THEN_UNKNOWN,
        ]
        for mode in trap_modes:
            with self.subTest(mode=mode.value):
                sc = _make_pair_scenario(f"trap-{mode.value.lower()}")
                plan = ExecutionFaultPlan(
                    leg2=LegFaultSpec(submit_outcome="rejected"),
                    cancel=CancelFaultSpec(refund_proof_mode=mode),
                )
                res, ad = self._run_one(sc, plan)
                self.assertEqual(
                    res.final_state,
                    ExecutionState.MANUAL_INTERVENTION_REQUIRED,
                    f"Trap {mode.value} must NEVER reach STORNO_CONFIRMED!",
                )
                self.assertIsNone(res.refunded_cents)
                if mode != RefundProofMode.UNCERTAIN_THEN_UNKNOWN:
                    self.assertGreaterEqual(res.dual_proof_traps_rejected, 1)
                if mode in (RefundProofMode.BALANCE_DELTA_ONLY, RefundProofMode.UNCERTAIN_THEN_BALANCE_DELTA_ONLY):
                    self.assertGreaterEqual(res.balance_delta_only_rejections, 1)
                self.assertEqual(ad.cancel_attempts_by_intent[f"{sc.execution_id}:STORNO"], 1)

        # Positive split-arrival case: CancellationProof arrives on cancel_ticket, independent
        # LedgerRefundConfirmation arrives 2 polls later -> ONLY THEN reaches STORNO_CONFIRMED!
        sc_split = _make_pair_scenario("split-valid")
        res_split, ad_split = self._run_one(
            sc_split,
            ExecutionFaultPlan(
                leg2=LegFaultSpec(submit_outcome="rejected"),
                cancel=CancelFaultSpec(
                    refund_proof_mode=RefundProofMode.SPLIT_ARRIVAL_VALID,
                    delayed_cancel_polls=2,
                ),
            ),
        )
        self.assertIn(ExecutionState.STORNO_UNCERTAIN, res_split.states_visited)
        self.assertEqual(res_split.final_state, ExecutionState.STORNO_CONFIRMED)
        self.assertEqual(res_split.refunded_cents, res_split.leg1_accepted_cents)
        self.assertEqual(res_split.net_unhedged_exposure_cents, 0)
        self.assertEqual(ad_split.cancel_attempts_by_intent["split-valid:STORNO"], 1)

        # Positive uncertain-then-dual-proof case
        sc_unc = _make_pair_scenario("unc-storno-valid")
        res_unc, ad_unc = self._run_one(
            sc_unc,
            ExecutionFaultPlan(
                leg2=LegFaultSpec(submit_outcome="rejected"),
                cancel=CancelFaultSpec(
                    refund_proof_mode=RefundProofMode.UNCERTAIN_THEN_DUAL_PROOF,
                    delayed_cancel_polls=1,
                ),
            ),
        )
        self.assertIn(ExecutionState.STORNO_UNCERTAIN, res_unc.states_visited)
        self.assertEqual(res_unc.final_state, ExecutionState.STORNO_CONFIRMED)
        self.assertEqual(ad_unc.cancel_attempts_by_intent["unc-storno-valid:STORNO"], 1)

    def test_crash_injection_at_every_adapter_and_journal_boundary(self) -> None:
        # Exhaustively test EVERY AdapterBoundary across LEG1, LEG2, and STORNO!
        cases: list[tuple[str, ExecutionFaultPlan, ExecutionState]] = [
            (
                "crash-before-prep-l1",
                ExecutionFaultPlan(crash_rules=(AdapterCrashRule(AdapterBoundary.BEFORE_PREPARE_LEG, leg_role=LegRole.LEG1),)),
                ExecutionState.HEDGED,
            ),
            (
                "crash-after-prep-l1",
                ExecutionFaultPlan(crash_rules=(AdapterCrashRule(AdapterBoundary.AFTER_PREPARE_LEG, leg_role=LegRole.LEG1),)),
                ExecutionState.HEDGED,
            ),
            (
                "crash-before-sub-l1",
                ExecutionFaultPlan(crash_rules=(AdapterCrashRule(AdapterBoundary.BEFORE_SUBMIT_LEG, leg_role=LegRole.LEG1),)),
                ExecutionState.MANUAL_INTERVENTION_REQUIRED,  # absent record cannot prove rejection
            ),
            (
                "crash-after-sub-l1",
                ExecutionFaultPlan(crash_rules=(AdapterCrashRule(AdapterBoundary.AFTER_SUBMIT_LEG, leg_role=LegRole.LEG1),)),
                ExecutionState.HEDGED,  # reached provider -> reconciled confirmed -> hedged
            ),
            (
                "crash-before-prep-l2",
                ExecutionFaultPlan(crash_rules=(AdapterCrashRule(AdapterBoundary.BEFORE_PREPARE_LEG, leg_role=LegRole.LEG2),)),
                ExecutionState.HEDGED,
            ),
            (
                "crash-after-prep-l2",
                ExecutionFaultPlan(crash_rules=(AdapterCrashRule(AdapterBoundary.AFTER_PREPARE_LEG, leg_role=LegRole.LEG2),)),
                ExecutionState.HEDGED,
            ),
            (
                "crash-before-sub-l2",
                ExecutionFaultPlan(crash_rules=(AdapterCrashRule(AdapterBoundary.BEFORE_SUBMIT_LEG, leg_role=LegRole.LEG2),)),
                ExecutionState.MANUAL_INTERVENTION_REQUIRED,  # no bound rejection, no cancellation
            ),
            (
                "crash-after-sub-l2",
                ExecutionFaultPlan(crash_rules=(AdapterCrashRule(AdapterBoundary.AFTER_SUBMIT_LEG, leg_role=LegRole.LEG2),)),
                ExecutionState.HEDGED,  # L2 placed -> reconciled confirmed -> hedged
            ),
            (
                "crash-before-query-l1",
                ExecutionFaultPlan(
                    leg1=LegFaultSpec(submit_outcome="uncertain", uncertain_underlying="confirmed"),
                    crash_rules=(AdapterCrashRule(AdapterBoundary.BEFORE_QUERY_TICKET_STATUS, leg_role=LegRole.LEG1),),
                ),
                ExecutionState.HEDGED,
            ),
            (
                "crash-after-query-l1",
                ExecutionFaultPlan(
                    leg1=LegFaultSpec(submit_outcome="uncertain", uncertain_underlying="confirmed"),
                    crash_rules=(AdapterCrashRule(AdapterBoundary.AFTER_QUERY_TICKET_STATUS, leg_role=LegRole.LEG1),),
                ),
                ExecutionState.HEDGED,
            ),
            (
                "crash-before-cancel",
                ExecutionFaultPlan(
                    leg2=LegFaultSpec(submit_outcome="rejected"),
                    crash_rules=(AdapterCrashRule(AdapterBoundary.BEFORE_CANCEL_TICKET),),
                ),
                ExecutionState.MANUAL_INTERVENTION_REQUIRED,  # cancel never reached provider, never retried
            ),
            (
                "crash-after-cancel",
                ExecutionFaultPlan(
                    leg2=LegFaultSpec(submit_outcome="rejected"),
                    crash_rules=(AdapterCrashRule(AdapterBoundary.AFTER_CANCEL_TICKET),),
                ),
                ExecutionState.STORNO_CONFIRMED,  # cancel succeeded remotely -> reconciled via query
            ),
        ]
        for exec_id, plan, expected_state in cases:
            with self.subTest(case=exec_id):
                sc = _make_pair_scenario(exec_id)
                res, ad = self._run_one(sc, plan)
                self.assertEqual(res.final_state, expected_state)
                self.assertGreaterEqual(res.crash_recoveries, 1)
                if exec_id.startswith("crash-before-sub-"):
                    self.assertFalse(ad.cancel_attempts_by_intent)
                    self.assertNotIn(ExecutionState.STORNO_SUBMITTING, res.states_visited)
                for cnt in ad.submit_attempts_by_intent.values():
                    self.assertLessEqual(cnt, 1)
                for cnt in ad.cancel_attempts_by_intent.values():
                    self.assertLessEqual(cnt, 1)

        # Journal commit boundaries (before_commit & after_commit)
        journal_cases: list[tuple[str, tuple[str, str], ExecutionFaultPlan, ExecutionState]] = [
            ("jcrash-plan-before", ("plan", "before_commit"), ExecutionFaultPlan(), ExecutionState.HEDGED),
            ("jcrash-plan-after", ("plan", "after_commit"), ExecutionFaultPlan(), ExecutionState.HEDGED),
            ("jcrash-b1-before", ("begin_leg1", "before_commit"), ExecutionFaultPlan(), ExecutionState.HEDGED),
            ("jcrash-b1-after", ("begin_leg1", "after_commit"), ExecutionFaultPlan(), ExecutionState.MANUAL_INTERVENTION_REQUIRED),
            ("jcrash-recalc-after", ("enter_leg2_recalc", "after_commit"), ExecutionFaultPlan(), ExecutionState.HEDGED),
            ("jcrash-b2-after", ("begin_leg2", "after_commit"), ExecutionFaultPlan(), ExecutionState.MANUAL_INTERVENTION_REQUIRED),
            (
                "jcrash-storno-after",
                ("begin_storno", "after_commit"),
                ExecutionFaultPlan(leg2=LegFaultSpec(submit_outcome="rejected")),
                ExecutionState.MANUAL_INTERVENTION_REQUIRED,
            ),
        ]
        for exec_id, jpoint, plan, expected_state in journal_cases:
            with self.subTest(journal_case=exec_id):
                sc = _make_pair_scenario(exec_id, journal_crash_point=jpoint)
                res, ad = self._run_one(sc, plan)
                self.assertEqual(res.final_state, expected_state)
                self.assertGreaterEqual(res.crash_recoveries, 1)
                if exec_id in ("jcrash-b1-after", "jcrash-b2-after"):
                    self.assertFalse(ad.cancel_attempts_by_intent)
                    self.assertEqual(sum(ad.submit_attempts_by_intent.values()), int(exec_id == "jcrash-b2-after"))

    def test_stake_synottip_pair_block_zero_adapter_calls(self) -> None:
        # Stake x Synottip (either order + Unicode/space aliases) MUST abort pre-submit with 0 adapter calls!
        for idx, (b1, b2) in enumerate(
            [
                ("Stake", "Synottip"),
                ("Synottip", "Stake"),
                ("stake", "SYNOT tip"),
            ]
        ):
            sc = _make_pair_scenario(f"pair-block-{idx}", book1=b1, book2=b2)
            res, ad = self._run_one(sc, ExecutionFaultPlan())
            self.assertEqual(res.final_state, ExecutionState.ABORTED)
            self.assertEqual(len(ad.calls), 0)
            self.assertEqual(ad.submit_attempts_by_intent, {})
            self.assertIn("policy_blocked_pair", str(res.terminal_reason or ""))

    def test_active_holds_bug16_blocks_concurrent_daily_limit(self) -> None:
        # Execution 1 sits in-flight (LEG1_SUBMITTING) holding 2 ticket slots against daily_ticket_limit=2.
        # Execution 2 running via OfflineReplayDriver on the same WAL DB MUST abort with 0 adapter calls!
        pol = ExecutionPolicy(daily_ticket_limit=2, per_arb_cap_cents=2500, per_leg_cap_cents=1500)
        ts = _daytime_ts()
        sc1 = _make_pair_scenario("hold-inflight-1", now_ts=ts, policy=pol)
        sc2 = _make_pair_scenario("hold-blocked-2", now_ts=ts + 1.0, policy=pol)

        adapter = DeterministicMockAdapter(seed=404, env={})
        driver = OfflineReplayDriver(adapter, env={})

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "holds.sqlite3"
            with ExecutionJournal(db) as journal:
                sm1 = ExecutionStateMachine.plan(
                    journal,
                    "hold-1:plan",
                    sc1.execution_id,
                    legs=sc1.legs,
                    policy=pol,
                    now_ts=ts,
                    event=sc1.event,
                    detected_at=sc1.detected_at,
                )
                out1 = sm1.begin_leg1_submit("hold-1:b1", ts)
                self.assertEqual(out1.state, ExecutionState.LEG1_SUBMITTING)
                holds = active_holds_from_journal(journal, exclude_execution_id=sc2.execution_id)
                self.assertEqual(sum(h.ticket_count for h in holds), 2)

            # Driver auto-queries journal active holds when scenario.active_holds is None!
            res2 = driver.run_scenario(db, sc2)
            self.assertEqual(res2.final_state, ExecutionState.ABORTED)
            self.assertEqual(len(adapter.calls), 0)
            self.assertIn("policy_daily_limit", str(res2.terminal_reason or ""))

            # Also verify explicit ActiveHoldRecord injection works independently.
            sc3 = ReplayScenario(
                execution_id="hold-explicit-3",
                legs=sc2.legs,
                now_ts=ts + 2.0,
                policy=pol,
                event=sc2.event,
                detected_at=sc2.detected_at,
                active_holds=(ActiveHoldRecord(op_id="other-op", stake_cents=2000, ticket_count=2),),
            )
            res3 = driver.run_scenario(Path(tmp) / "holds_explicit.sqlite3", sc3)
            self.assertEqual(res3.final_state, ExecutionState.ABORTED)
            self.assertEqual(len(adapter.calls), 0)

    def test_fail_leg2_prepare_clean_storno_and_recover_all_inflight(self) -> None:
        # 1. Verify fail_leg2_prepare routes LEG1_CONFIRMED directly to LEG2_REJECTED_STORNO_NEEDED -> STORNO_CONFIRMED.
        sc_prep = _make_pair_scenario("fail-l2-prep")
        res_prep, ad_prep = self._run_one(
            sc_prep,
            ExecutionFaultPlan(leg2=LegFaultSpec(prepare_outcome="uncertain", prepare_reason="bookmaker_timeout")),
        )
        self.assertEqual(res_prep.final_state, ExecutionState.STORNO_CONFIRMED)
        self.assertNotIn(ExecutionState.LEG2_RECALC, res_prep.states_visited)
        self.assertIn(ExecutionState.LEG2_REJECTED_STORNO_NEEDED, res_prep.states_visited)
        self.assertNotIn("fail-l2-prep:LEG2", ad_prep.submit_attempts_by_intent)

        # 2. Verify recover_all_in_journal converts multiple concurrent crashed *_SUBMITTING executions -> *_UNCERTAIN.
        ts = _daytime_ts()
        pol = ExecutionPolicy(daily_ticket_limit=20)
        adapter = DeterministicMockAdapter(seed=505, env={})
        driver = OfflineReplayDriver(adapter, env={})
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "recover_all.sqlite3"
            with ExecutionJournal(db) as journal:
                for i in range(2):
                    sc_i = _make_pair_scenario(f"inflight-{i}", now_ts=ts + i, policy=pol)
                    sm_i = ExecutionStateMachine.plan(
                        journal,
                        f"inflight-{i}:plan",
                        sc_i.execution_id,
                        legs=sc_i.legs,
                        policy=pol,
                        now_ts=ts + i,
                        event=sc_i.event,
                        detected_at=sc_i.detected_at,
                    )
                    out_i = sm_i.begin_leg1_submit(f"inflight-{i}:b1", ts + i)
                    self.assertEqual(out_i.state, ExecutionState.LEG1_SUBMITTING)

            recovered = driver.recover_all_in_journal(db, now_ts=ts + 5.0)
            self.assertEqual(len(recovered), 2)
            for rec in recovered:
                self.assertEqual(rec.state, ExecutionState.LEG1_UNCERTAIN)
                self.assertTrue(rec.recovered_from_inflight)

    def test_kill_switch_blocks_new_entry_while_allowing_open_leg1_hedge_or_storno(self) -> None:
        # 1. With kill_switch_blocks_new_entries_only=True & KillSwitch(engaged=True),
        #    new PLANNED execution aborts cleanly (0 adapter calls, ABORTED).
        sc_new = _make_pair_scenario("ks-new-entry")
        ad_new = DeterministicMockAdapter(seed=601, env={})
        drv_new = OfflineReplayDriver(
            ad_new,
            config=ReplayConfig(kill_switch_blocks_new_entries_only=True),
            kill_switch=KillSwitch(engaged=True),
            env={},
        )
        with tempfile.TemporaryDirectory() as tmp:
            res_new = drv_new.run_scenario(Path(tmp) / "ks_new.sqlite3", sc_new)
        self.assertEqual(res_new.final_state, ExecutionState.ABORTED)
        self.assertEqual(len(ad_new.calls), 0)
        self.assertIn("policy_kill_switch", str(res_new.terminal_reason or ""))

        # 2. If kill-switch engages AFTER Leg 1 is already placed, the open Leg 1 execution
        #    is still allowed to safely finish Leg 2 hedge (or storno) without stranding Leg 1!
        ks_state = {"engaged": False}

        def _toggle_after_leg1(_boundary: Any, payload: Any) -> None:
            if _boundary == AdapterBoundary.AFTER_SUBMIT_LEG and getattr(payload, "status", None) == SubmitStatus.ACCEPTED:
                ks_state["engaged"] = True

        sc_open = _make_pair_scenario("ks-open-leg1")
        ad_open = DeterministicMockAdapter(seed=602, crash_hook=_toggle_after_leg1, env={})
        drv_open = OfflineReplayDriver(
            ad_open,
            config=ReplayConfig(kill_switch_blocks_new_entries_only=True),
            kill_switch=KillSwitch(check_fn=lambda: ks_state["engaged"]),
            env={},
        )
        with tempfile.TemporaryDirectory() as tmp:
            res_open = drv_open.run_scenario(Path(tmp) / "ks_open.sqlite3", sc_open)
        self.assertTrue(ks_state["engaged"])
        self.assertEqual(res_open.final_state, ExecutionState.HEDGED)
        self.assertEqual(res_open.invariant_violations, ())

    def test_post_prepare_leg1_policy_gate_blocks_storno_false_and_stale_high_roi(self) -> None:
        # Regression #1a: prepare_leg(LEG1) reporting storno_available=False MUST abort pre-submit (0 submits)
        sc_a = _make_pair_scenario("p1-storno-false", book1="TipsportSK", book2="Synottip")
        res_a, ad_a = self._run_one(
            sc_a,
            ExecutionFaultPlan(leg1=LegFaultSpec(storno_activated=False)),
        )
        self.assertEqual(res_a.final_state, ExecutionState.ABORTED)
        self.assertEqual(ad_a.submit_attempts_by_intent, {})
        self.assertIn("leg1_not_online_cancellable", str(res_a.terminal_reason or ""))

        # Regression #1b: prepare_leg(LEG1) odds shift pushing ROI >= 20% with stale confirmed_at <= detected_at
        # MUST abort pre-submit (0 submits) instead of slipping through on stale snapshot quote!
        ts = _daytime_ts()
        sc_b = _make_pair_scenario(
            "p1-high-roi-stale",
            book1="FortunaSK",
            book2="NikeSK",
            price1="2.12",
            price2="2.12",
            now_ts=ts,
            detected_at=ts - 2.0,
        )
        res_b, ad_b = self._run_one(
            sc_b,
            ExecutionFaultPlan(
                leg1=LegFaultSpec(
                    prepare_outcome="odds_shifted",
                    prepare_odds_override=Decimal("3.50"),
                    prepare_confirmed_at_override=ts - 5.0,
                )
            ),
        )
        self.assertEqual(res_b.final_state, ExecutionState.ABORTED)
        self.assertEqual(ad_b.submit_attempts_by_intent, {})
        self.assertIn("freshness_reconfirmation_required", str(res_b.terminal_reason or ""))

    def test_leg2_prepare_cap_preserved_across_begin_leg2_before_commit_crash(self) -> None:
        # Regression #2: crash at ("begin_leg2", "before_commit") clears transient leg2_prepare_res;
        # resumed LEG2_RECALC MUST preserve the persisted 500c cap bound and NEVER widen to 600c!
        sc = _make_pair_scenario(
            "l2-cap-crash-preserve",
            book1="FortunaSK",
            book2="NikeSK",
            price1="1.80",
            price2="3.20",
            anchor_euros=10,
            journal_crash_point=("begin_leg2", "before_commit"),
        )
        plan = ExecutionFaultPlan(
            leg2=LegFaultSpec(prepare_outcome="capped", prepare_max_stake_cents=500),
        )
        res, ad = self._run_one(sc, plan)
        self.assertGreaterEqual(res.crash_recoveries, 1)
        self.assertEqual(res.final_state, ExecutionState.HEDGED)
        self.assertEqual(res.leg1_accepted_cents, 1000)
        self.assertEqual(res.leg2_accepted_cents, 500)
        self.assertEqual(ad.submit_attempts_by_intent["l2-cap-crash-preserve:LEG2"], 1)

    def test_kill_switch_env_var_with_blocks_new_entries_only(self) -> None:
        # Regression #3: PHASE_B_KILL_SWITCH=1 with kill_switch_blocks_new_entries_only=True
        # aborts new entries gracefully (policy_kill_switch) without raising KillSwitchEngagedError,
        # while PHASE_B_LIVE_EXECUTION=1 STILL fails closed with LiveExecutionDisabledError.
        sc = _make_pair_scenario("ks-env-graceful")
        ad = DeterministicMockAdapter(seed=701, env={})
        drv = OfflineReplayDriver(
            ad,
            config=ReplayConfig(kill_switch_blocks_new_entries_only=True),
            env={PHASE_B_KILL_SWITCH_ENV: "1"},
        )
        with tempfile.TemporaryDirectory() as tmp:
            res = drv.run_scenario(Path(tmp) / "ks_env.sqlite3", sc)
            self.assertEqual(res.final_state, ExecutionState.ABORTED)
            self.assertEqual(len(ad.calls), 0)
            self.assertIn("policy_kill_switch", str(res.terminal_reason or ""))

            # Even with kill_switch_blocks_new_entries_only=True, PHASE_B_LIVE_EXECUTION=1 MUST fail closed!
            drv_live = OfflineReplayDriver(
                ad,
                config=ReplayConfig(kill_switch_blocks_new_entries_only=True),
                env={PHASE_B_KILL_SWITCH_ENV: "1", PHASE_B_LIVE_EXECUTION_ENV: "1"},
            )
            with self.assertRaises(LiveExecutionDisabledError):
                drv_live.run_scenario(Path(tmp) / "ks_env_live.sqlite3", sc)

            # Dynamic PHASE_B_KILL_SWITCH="1" mid-flight still lets open Leg 1 complete hedge!
            dyn_env: dict[str, str] = {}

            def _set_env_after_l1(boundary: Any, payload: Any) -> None:
                if boundary == AdapterBoundary.AFTER_SUBMIT_LEG and getattr(payload, "status", None) == SubmitStatus.ACCEPTED:
                    dyn_env[PHASE_B_KILL_SWITCH_ENV] = "1"

            sc_open = _make_pair_scenario("ks-env-open-l1")
            ad_open = DeterministicMockAdapter(seed=702, crash_hook=_set_env_after_l1, env={})
            drv_open = OfflineReplayDriver(
                ad_open,
                config=ReplayConfig(kill_switch_blocks_new_entries_only=True),
                env=dyn_env,
            )
            res_open = drv_open.run_scenario(Path(tmp) / "ks_env_open.sqlite3", sc_open)
            self.assertEqual(dyn_env.get(PHASE_B_KILL_SWITCH_ENV), "1")
            self.assertEqual(res_open.final_state, ExecutionState.HEDGED)

    def test_verify_run_invariants_allowlists_and_max_loop_steps_error(self) -> None:
        # Regression #4a: max_loop_steps exhaustion raises ExecutionError (never bare AssertionError)
        sc_loop = _make_pair_scenario("loop-exhaust", journal_crash_point=("plan", "before_commit"))
        ad_loop = DeterministicMockAdapter(seed=801, env={})
        drv_loop = OfflineReplayDriver(ad_loop, config=ReplayConfig(max_loop_steps=1), env={})
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ExecutionError) as ctx:
                drv_loop.run_scenario(Path(tmp) / "loop.sqlite3", sc_loop)
            self.assertIn("max_loop_steps", str(ctx.exception))

        # Regression #4b: tampered STORNO_CONFIRMED evidence_type/source/currency caught by verify_run_invariants
        import json as _json

        sc_st = _make_pair_scenario("inv-allowlist")
        ad_st = DeterministicMockAdapter(
            seed=802,
            plans_by_execution={"inv-allowlist": ExecutionFaultPlan(leg2=LegFaultSpec(submit_outcome="rejected"))},
            env={},
        )
        drv_st = OfflineReplayDriver(ad_st, env={})
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "inv.sqlite3"
            res = drv_st.run_scenario(db, sc_st)
            self.assertEqual(res.final_state, ExecutionState.STORNO_CONFIRMED)
            with ExecutionJournal(db) as journal:
                rec = journal.get_execution("inv-allowlist")
                tampered_rt = dict(rec.runtime)
                tampered_rt["cancellation_proof"] = dict(tampered_rt["cancellation_proof"])
                tampered_rt["cancellation_proof"]["evidence_type"] = "heuristic_guess"
                journal.connection.execute(
                    "UPDATE executions SET runtime_json = ? WHERE execution_id = ?",
                    (_json.dumps(tampered_rt), "inv-allowlist"),
                )
                viols = verify_run_invariants(
                    journal,
                    "inv-allowlist",
                    ad_st,
                    original_legs=sc_st.legs,
                    result_final_state=ExecutionState.STORNO_CONFIRMED,
                )
                self.assertTrue(len(viols) >= 1)


class HedgedAuditTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sc = _make_pair_scenario("audit", price1="2.15", price2="2.15", anchor_euros=2,
                                      policy=ExecutionPolicy(per_arb_cap_cents=400))
        self.adapter = DeterministicMockAdapter(env={})

    def _begin_second(self, journal: ExecutionJournal, first: Fraction | str) -> ExecutionStateMachine:
        sc = self.sc
        t = sc.now_ts
        sm = ExecutionStateMachine.plan(journal, "plan", sc.execution_id, legs=sc.legs, policy=sc.policy,
                                        now_ts=t, anchor_euros=sc.anchor_euros, event=sc.event, detected_at=sc.detected_at)
        sm.begin_leg1_submit("begin1", t)
        sm.confirm_leg1("fill1", t, ticket_id="T1", accepted_cents=200, accepted_odds=first, accepted_at=t)
        sm.enter_leg2_recalc("recalc", t + 1, leg2_quote=replace(sm.leg2, confirmed_at=t + 1))
        self.assertTrue(sm.evaluate_and_begin_leg2_submit("begin2", t + 2).external_submit_allowed)
        return sm

    def _audit(self, journal: ExecutionJournal) -> tuple[str, ...]:
        return verify_run_invariants(journal, self.sc.execution_id, self.adapter, original_legs=self.sc.legs,
                                     result_final_state=ExecutionState.HEDGED)

    def test_exact_accepted_odds_on_either_leg_survive_recovery(self) -> None:
        t = self.sc.now_ts
        for price in (Fraction(43, 20) + Fraction(1, 10**100),
                      Fraction(43, 20) + Fraction(1, 10**101), Fraction(7, 3)):
            for leg in (1, 2):
                with self.subTest(price=price, leg=leg), tempfile.TemporaryDirectory() as tmp:
                    db = Path(tmp) / "audit.sqlite3"
                    with ExecutionJournal(db) as journal:
                        sm = self._begin_second(journal, price if leg == 1 else "2.15")
                        sm.confirm_leg2("fill2", t + 2, ticket_id="T2", accepted_cents=200,
                                        accepted_odds=price if leg == 2 else "2.15", accepted_at=t + 2)
                        self.assertEqual(sm.state, ExecutionState.HEDGED)
                        self.assertEqual(sm.runtime["final_worst_net_cents"], 30)
                        self.assertEqual(Fraction(sm.runtime[f"leg{leg}_accepted_odds"]), price)
                        with self.subTest(stage="confirmed"):
                            self.assertEqual(self._audit(journal), ())
                    with ExecutionJournal(db) as journal:
                        recovered, _ = ExecutionStateMachine.recover(journal, self.sc.execution_id, now_ts=t + 3)
                        self.assertEqual(recovered.state, ExecutionState.HEDGED)
                        with self.subTest(stage="recovered"):
                            self.assertEqual(self._audit(journal), ())

    def test_recompute_nonpositive_net_and_reject_invalid_journal_ratios(self) -> None:
        # A real confirm would send nonpositive fills to manual intervention. Feed the
        # auditor an inconsistent HEDGED record with an optimistic cached result.
        tiny = Fraction(1, 10**101)
        cases = [(str(2 + tiny), "0"), (str(2 - tiny), "-1"), ("7/3", None)]
        for raw in ("7/0", "7//3", "7/3/1", "-7/3", "-7/-3", "7/-3", "1/1", "1/3",
                    "07/3", "7/03", "14/6", "+7/3", "7 /3", "٧/٣", "7_0/3", "43/20",
                    "1" + "0" * 640 + "/3", "1" + "0" * 10000 + "/3", "2e999999999"):
            cases.append((raw, "None"))
        for i, (raw, expected) in enumerate(cases):
            with self.subTest(case=i), ExecutionJournal(":memory:") as journal:
                sm = self._begin_second(journal, "2.15")
                journal.record_transition(
                    "fill2", sm.execution_id, command_kind="LEG2_CONFIRM", event_type="HEDGED",
                    allowed_from={ExecutionState.LEG2_SUBMITTING}, to_state=ExecutionState.HEDGED,
                    payload={"accepted_odds": raw, "accepted_cents": 200}, recorded_at=self.sc.now_ts + 2,
                    intent_status_update=("LEG2", "CONFIRMED"),
                    runtime_updater=lambda rt: dict(rt, leg2_accepted_cents=200, leg2_accepted_odds=raw,
                                                    final_worst_net_cents=30),
                )
                want = () if expected is None else (f"hedged_non_positive_worst_net:{expected}",)
                self.assertEqual(self._audit(journal), want)

    def test_runtime_ratio_must_match_the_correct_receipt(self) -> None:
        with ExecutionJournal(":memory:") as journal:
            sm = self._begin_second(journal, "2.15")
            sm.confirm_leg2("fill2", self.sc.now_ts + 2, ticket_id="T2", accepted_cents=200,
                            accepted_odds=Fraction(7, 3), accepted_at=self.sc.now_ts + 2)
            journal.connection.execute(
                "UPDATE executions SET runtime_json = json_set(runtime_json, '$.leg1_accepted_odds', '7/3') "
                "WHERE execution_id = ?", (sm.execution_id,),
            )
            self.assertEqual(self._audit(journal), ("hedged_non_positive_worst_net:None",))


class RandomizedFaultInjectionSuiteTests(unittest.TestCase):
    def _build_randomized_batch(
        self,
        num_scenarios: int,
        seed: int,
    ) -> tuple[list[ReplayScenario], dict[str, ExecutionFaultPlan]]:
        rng = random.Random(seed)
        all_books = [
            "FortunaSK",
            "NikeSK",
            "Tipos",
            "TipsportSK",
            "MonacoBetSK",
            "Synottip",
            "Stake",
            "UnverifiedBook",
        ]
        anchor_times = [
            datetime(2026, 12, 15, 12, 0, tzinfo=BRATISLAVA_TZ).timestamp(),
            datetime(2026, 12, 15, 8, 0, tzinfo=BRATISLAVA_TZ).timestamp(),
            datetime(2026, 12, 14, 23, 55, tzinfo=BRATISLAVA_TZ).timestamp(),
            datetime(2026, 3, 29, 0, 58, tzinfo=timezone.utc).timestamp(),  # DST spring-forward
            datetime(2026, 10, 25, 0, 30, tzinfo=timezone.utc).timestamp(),  # DST fall-back fold=0
            datetime(2026, 10, 25, 1, 30, tzinfo=timezone.utc).timestamp(),  # DST fall-back fold=1
        ]
        all_adapter_boundaries = list(AdapterBoundary)
        all_refund_modes = list(RefundProofMode)

        scenarios: list[ReplayScenario] = []
        plans: dict[str, ExecutionFaultPlan] = {}

        for idx in range(num_scenarios):
            exec_id = f"rfz-{idx:04d}"
            b1, b2 = rng.sample(all_books, 2)
            base_now = rng.choice(anchor_times) + rng.uniform(0.0, 120.0)
            detected_at = base_now - rng.uniform(1.5, 10.0)

            # Odds regimes covering non-arb, normal, 10-20%, >=20%, and BUG-07 cliffs.
            odds_bucket = idx % 7
            if odds_bucket == 0:
                p1, p2 = "1.94", "1.96"  # non-arb
            elif odds_bucket == 1:
                p1 = f"{rng.uniform(2.55, 3.05):.2f}"
                p2 = f"{rng.uniform(2.55, 3.05):.2f}"  # >= 20% ROI
            elif odds_bucket == 2:
                p1 = f"{rng.uniform(2.24, 2.38):.2f}"
                p2 = f"{rng.uniform(2.24, 2.38):.2f}"  # 10..20% ROI
            elif odds_bucket == 3:
                p1, p2 = "2.01", "2.009999995"  # cliff region
            else:
                p1 = f"{rng.uniform(2.08, 2.20):.2f}"
                p2 = f"{rng.uniform(2.08, 2.20):.2f}"

            # Confirmation ages
            age_roll = rng.random()
            if age_roll < 0.08:
                conf1 = base_now - rng.uniform(17.0, 35.0)
                conf2 = base_now - rng.uniform(1.0, 6.0)
            elif age_roll < 0.14:
                conf1 = detected_at - 1.0
                conf2 = detected_at - 0.5
            else:
                conf1 = base_now - rng.uniform(0.2, 4.0)
                conf2 = base_now - rng.uniform(0.2, 4.0)

            # Active hours
            is_night = (idx % 6) in (2, 3, 4, 5)
            if is_night and rng.random() < 0.70:
                start_hm, end_hm = "22:00", "05:00"
            elif rng.random() < 0.15:
                start_hm, end_hm = "08:00", "22:00"
            else:
                start_hm, end_hm = "00:00", "23:59"

            pol = ExecutionPolicy(
                daily_ticket_limit=rng.choice([2, 4, 8]),
                daily_turnover_cap_cents=rng.choice([0, 3000, 6000]),
                per_arb_cap_cents=rng.choice([2500, 4000, 5000]),
                per_leg_cap_cents=rng.choice([1500, 2000, 2500]),
                active_hours_start=start_hm,
                active_hours_end=end_hm,
                spacing_sec=rng.choice([0, 300]),
                two_leg_only=True,
            )

            ev = EventIdentity(
                event_id=f"ev-{exec_id}",
                sport="soccer",
                home="HomeFC",
                away="AwayFC",
                start=int(base_now + 7200),
            )
            l_a = LegQuote(
                bookmaker=b1,
                price=p1,
                outcome="home",
                fixture=f"fx-{exec_id}-a",
                market_id="winner", selection_id="home",
                confirmed_at=conf1,
                semantics={"family": "winner", "way": 3},
                event_start_at=base_now + 7200.0,
            )
            l_b = LegQuote(
                bookmaker=b2,
                price=p2,
                outcome="away",
                fixture=f"fx-{exec_id}-b",
                market_id="winner", selection_id="away",
                confirmed_at=conf2,
                semantics={"family": "winner", "way": 3},
                event_start_at=base_now + 7200.0,
            )

            acc_tickets: tuple[AcceptedTicketRecord, ...] = ()
            if rng.random() < 0.12:
                acc_tickets = (
                    AcceptedTicketRecord(
                        op_id=f"ext-{idx}",
                        accepted_at=base_now - rng.uniform(60.0, 1200.0),
                        stake_cents=rng.choice([1000, 2000]),
                        currency="EUR",
                    ),
                )
            open_exp: tuple[OpenExposure, ...] = ()
            if rng.random() < 0.08:
                open_exp = (
                    OpenExposure(
                        op_id=f"open-{idx}",
                        bookmaker=b1,
                        event=ev,
                        outcome=rng.choice(["home", "away"]),
                        semantics={"family": "winner", "way": 3},
                    ),
                )

            # Build Leg 1 fault spec
            l1_prep = rng.choices(
                ["ready", "odds_shifted", "capped", "rejected", "uncertain"],
                weights=[68, 12, 10, 6, 4],
            )[0]
            l1_sub = rng.choices(
                ["accepted", "capped", "rejected", "uncertain"],
                weights=[54, 18, 10, 18],
            )[0]
            l1_cap = rng.choice([400, 413, 513, 613, 813, 1013])
            l1_unc_under = rng.choices(
                ["confirmed", "capped", "rejected", "unknown"],
                weights=[45, 25, 20, 10],
            )[0]
            l1_spec = LegFaultSpec(
                prepare_outcome=l1_prep,
                prepare_odds_delta=rng.choice([Decimal("-0.12"), Decimal("0.04"), Decimal("0.08")]) if l1_prep == "odds_shifted" else None,
                prepare_max_stake_cents=l1_cap if l1_prep == "capped" else None,
                prepare_latency_sec=rng.uniform(0.1, 1.5),
                submit_outcome=l1_sub,
                submit_cap_cents=l1_cap if (l1_sub == "capped" or l1_unc_under == "capped") else None,
                submit_latency_sec=rng.uniform(0.1, 1.5),
                uncertain_underlying=l1_unc_under,
                delayed_accept_polls=rng.choice([0, 1, 2]) if l1_sub == "uncertain" else 0,
                reconcile_missing_proof=(l1_sub == "uncertain" and rng.random() < 0.08),
            )

            # Build Leg 2 fault spec
            l2_prep = rng.choices(
                ["ready", "odds_shifted", "capped", "rejected", "uncertain"],
                weights=[52, 24, 10, 10, 4],
            )[0]
            l2_sub = rng.choices(
                ["accepted", "capped", "rejected", "uncertain"],
                weights=[44, 10, 28, 18],
            )[0]
            l2_unc_under = rng.choices(
                ["confirmed", "rejected", "unknown"],
                weights=[45, 40, 15],
            )[0]
            l2_spec = LegFaultSpec(
                prepare_outcome=l2_prep,
                prepare_odds_delta=rng.choice([Decimal("-0.25"), Decimal("-0.10"), Decimal("0.05"), Decimal("0.15")]) if l2_prep == "odds_shifted" else None,
                prepare_max_stake_cents=rng.choice([300, 413, 800, 1200]) if l2_prep == "capped" else None,
                prepare_latency_sec=rng.uniform(0.1, 2.0),
                submit_outcome=l2_sub,
                submit_cap_cents=rng.choice([300, 400, 413]) if l2_sub == "capped" else None,
                submit_latency_sec=rng.uniform(0.1, 2.0),
                uncertain_underlying=l2_unc_under,
                delayed_accept_polls=rng.choice([0, 1, 2]) if l2_sub == "uncertain" else 0,
            )

            # Build Cancel fault spec (normal dual proof, window expiry, uncertain, adversarial traps)
            c_roll = rng.random()
            if c_roll < 0.45:
                c_spec = CancelFaultSpec(
                    cancel_outcome="cancelled",
                    refund_proof_mode=RefundProofMode.VALID_DUAL_PROOF,
                    cancel_latency_sec=rng.uniform(0.1, 2.0),
                )
            elif c_roll < 0.57:
                c_spec = CancelFaultSpec(
                    cancel_outcome="window_expired",
                    force_window_expired=True,
                )
            elif c_roll < 0.65:
                c_spec = CancelFaultSpec(
                    cancel_outcome="cancelled",
                    refund_proof_mode=RefundProofMode.SPLIT_ARRIVAL_VALID,
                    delayed_cancel_polls=rng.choice([1, 2]),
                )
            elif c_roll < 0.75:
                c_spec = CancelFaultSpec(
                    cancel_outcome="uncertain",
                    refund_proof_mode=RefundProofMode.UNCERTAIN_THEN_DUAL_PROOF,
                    delayed_cancel_polls=rng.choice([0, 1, 2]),
                )
            else:
                trap_mode = rng.choice(
                    [
                        m
                        for m in all_refund_modes
                        if m not in (
                            RefundProofMode.VALID_DUAL_PROOF,
                            RefundProofMode.SPLIT_ARRIVAL_VALID,
                            RefundProofMode.UNCERTAIN_THEN_DUAL_PROOF,
                        )
                    ]
                )
                c_spec = CancelFaultSpec(
                    cancel_outcome="cancelled",
                    refund_proof_mode=trap_mode,
                    delayed_cancel_polls=rng.choice([0, 1]),
                )

            # Crash injection (adapter boundary OR journal boundary OR none)
            crash_rules: tuple[AdapterCrashRule, ...] = ()
            j_crash: tuple[str, str] | None = None
            crash_roll = rng.random()
            if crash_roll < 0.48:
                bnd = rng.choice(all_adapter_boundaries)
                role = (
                    None
                    if bnd in (AdapterBoundary.BEFORE_CANCEL_TICKET, AdapterBoundary.AFTER_CANCEL_TICKET)
                    else rng.choice([LegRole.LEG1, LegRole.LEG2])
                )
                crash_rules = (AdapterCrashRule(bnd, execution_id=exec_id, leg_role=role),)
            elif crash_roll < 0.64:
                j_crash = rng.choice(
                    [
                        ("plan", "before_commit"),
                        ("plan", "after_commit"),
                        ("begin_leg1", "before_commit"),
                        ("begin_leg1", "after_commit"),
                        ("enter_leg2_recalc", "after_commit"),
                        ("begin_leg2", "before_commit"),
                        ("begin_leg2", "after_commit"),
                        ("begin_storno", "after_commit"),
                    ]
                )

            plans[exec_id] = ExecutionFaultPlan(
                leg1=l1_spec,
                leg2=l2_spec,
                cancel=c_spec,
                crash_rules=crash_rules,
            )
            scenarios.append(
                ReplayScenario(
                    execution_id=exec_id,
                    legs=(l_a, l_b),
                    now_ts=base_now,
                    policy=pol,
                    event=ev,
                    accepted_tickets=acc_tickets,
                    open_exposures=open_exp,
                    detected_at=detected_at,
                    settlement_completed=rng.choices(["verified", "unverified", "incompatible"], weights=[90, 5, 5])[0],
                    journal_crash_point=j_crash,
                )
            )
        return scenarios, plans

    def test_2100_randomized_fault_injection_and_crash_scenarios(self) -> None:
        scenarios, plans = self._build_randomized_batch(NUM_RANDOMIZED_SCENARIOS, SEED)
        adapter = DeterministicMockAdapter(
            seed=SEED,
            plans_by_execution=plans,
            cap_drop_rules=(BookmakerCapDropRule("Tipos", after_accepted=25, new_cap_cents=413),),
            env={},
        )
        driver = OfflineReplayDriver(
            adapter,
            config=ReplayConfig(max_status_polls=4, poll_interval_sec=0.5, restart_delay_sec=0.2),
            env={},
        )

        with tempfile.TemporaryDirectory() as tmp:
            db_paths = [Path(tmp) / f"wal_{k:02d}.sqlite3" for k in range(28)]
            summary, results = driver.run_batch(db_paths, scenarios)

        self.assertEqual(summary.total_scenarios, NUM_RANDOMIZED_SCENARIOS)
        self.assertGreaterEqual(summary.total_scenarios, 2000)
        self.assertEqual(
            summary.total_invariant_violations,
            0,
            f"Invariant violations detected: {list(summary.violations_by_execution.items())[:10]}",
        )

        # Non-vacuous coverage assertions across all terminal states, crash boundaries, and traps!
        for term_state in TERMINAL_STATES:
            self.assertGreaterEqual(
                summary.terminal_counts[term_state],
                100,
                f"Expected >= 100 scenarios reaching {term_state.value}, got {summary.terminal_counts[term_state]}",
            )

        expected_states = {
            ExecutionState.PLANNED,
            ExecutionState.LEG1_SUBMITTING,
            ExecutionState.LEG1_CONFIRMED,
            ExecutionState.LEG1_CAPPED,
            ExecutionState.LEG1_REJECTED,
            ExecutionState.LEG1_UNCERTAIN,
            ExecutionState.LEG2_RECALC,
            ExecutionState.LEG2_SUBMITTING,
            ExecutionState.LEG2_UNCERTAIN,
            ExecutionState.LEG2_REJECTED_STORNO_NEEDED,
            ExecutionState.STORNO_SUBMITTING,
            ExecutionState.STORNO_UNCERTAIN,
            ExecutionState.HEDGED,
            ExecutionState.STORNO_CONFIRMED,
            ExecutionState.ABORTED,
            ExecutionState.MANUAL_INTERVENTION_REQUIRED,
        }
        self.assertEqual(summary.states_seen, expected_states)
        self.assertGreaterEqual(summary.total_crash_recoveries, 400)
        self.assertGreaterEqual(summary.total_dual_proof_traps_rejected, 50)
        self.assertGreaterEqual(summary.total_balance_delta_only_rejections, 20)
        self.assertGreaterEqual(summary.total_status_polls, 300)
        self.assertGreaterEqual(summary.total_uncertain_entries, 300)

        # Strict global zero-double-submit & zero-double-cancel assertion at the mock adapter boundary!
        for intent_id, count in adapter.submit_attempts_by_intent.items():
            self.assertEqual(count, 1, f"Duplicate submit detected for {intent_id}: count={count}")
        for intent_id, count in adapter.cancel_attempts_by_intent.items():
            self.assertEqual(count, 1, f"Duplicate cancel detected for {intent_id}: count={count}")

        # Verify exact integer cent conservation & SR jurisdiction-block invariant across all scenarios
        stake_aborted_count = 0
        for res in results:
            if "Stake" in (res.leg1_bookmaker, res.leg2_bookmaker):
                self.assertEqual(res.final_state, ExecutionState.ABORTED)
                self.assertIsNone(res.leg1_accepted_cents)
                self.assertIsNone(res.leg2_accepted_cents)
                stake_aborted_count += 1
            if res.final_state == ExecutionState.STORNO_CONFIRMED:
                self.assertEqual(res.refunded_cents, res.leg1_accepted_cents)
                self.assertEqual(res.net_unhedged_exposure_cents, 0)
            elif res.final_state == ExecutionState.ABORTED:
                self.assertIsNone(res.leg1_accepted_cents)
                self.assertIsNone(res.leg2_accepted_cents)
                self.assertEqual(res.net_unhedged_exposure_cents, 0)
            elif res.final_state == ExecutionState.HEDGED:
                self.assertGreater(res.final_worst_net_cents or 0, 0)
                self.assertEqual(res.net_unhedged_exposure_cents, 0)
        self.assertGreater(stake_aborted_count, 200)

    def test_deterministic_seeded_replay_reproducibility(self) -> None:
        def _run_seed(seed: int) -> list[tuple[str, str, int | None, int | None, int | None]]:
            scenarios, plans = self._build_randomized_batch(40, seed)
            adapter = DeterministicMockAdapter(seed=seed, plans_by_execution=plans, env={})
            driver = OfflineReplayDriver(adapter, env={})
            with tempfile.TemporaryDirectory() as tmp:
                _, results = driver.run_batch([Path(tmp) / "det.sqlite3"], scenarios)
            return [
                (r.execution_id, r.final_state.value, r.leg1_accepted_cents, r.leg2_accepted_cents, r.refunded_cents)
                for r in results
            ]

        run_a = _run_seed(999111)
        run_b = _run_seed(999111)
        self.assertEqual(run_a, run_b)


if __name__ == "__main__":
    unittest.main(verbosity=2)
