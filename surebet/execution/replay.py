"""Deterministic Offline Replay Driver for Phase B Execution State Machine + Adapter.

Orchestrates ``ExecutionStateMachine`` + ``ExecutionJournal`` (SQLite WAL) +
``BookmakerExecutionAdapter`` strictly offline, enforcing the fail-closed
``PHASE_B_LIVE_EXECUTION`` safety gate and master ``KillSwitch``, supporting
deterministic mid-execution crash-and-restart recovery at every adapter and
journal boundary, and verifying all financial/state/idempotency invariants.

Pure Python stdlib only, 100% offline. ZERO live bookmaker submission capability.
"""
from __future__ import annotations

import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Any

from .adapter import (
    ALLOWED_CANCELLATION_EVIDENCE_TYPES,
    ALLOWED_LEDGER_REFUND_SOURCES,
    BookmakerExecutionAdapter,
    CancelStatus,
    CancelTicketRequest,
    CancelTicketResult,
    DualProofCancellationEvidence,
    KillSwitch,
    KillSwitchEngagedError,
    LegRole,
    PrepareLegRequest,
    PrepareLegResult,
    PrepareStatus,
    SubmitLegRequest,
    SubmitStatus,
    TicketStatus,
    TicketStatusRequest,
    TicketStatusResult,
    assert_phase_b_offline_safety,
    coerce_exact_odds,
)
from .calculator import (
    actual_roi_pct,
    caps_whole,
    fit_fixed,
    parse_price,
    worst_net_cents,
)
from .journal import (
    ALLOWED_TRANSITIONS,
    BalanceDeltaInsufficientError,
    ExecutionError,
    ExecutionJournal,
    ExecutionNotFoundError,
    ExecutionState,
    JournalEntry,
    RecoveredExecution,
    StornoConfirmationError,
    TERMINAL_STATES,
    UNCERTAIN_STATES,
    recover_all_inflight,
)
from .mock_adapter import AdapterSimulatedCrash, DeterministicMockAdapter
from .policy import (
    AcceptedTicketRecord,
    ActiveHoldRecord,
    EventIdentity,
    ExecutionPolicy,
    LegQuote,
    OpenExposure,
    evaluate_policy,
)
from .state_machine import (
    ExecutionStateMachine,
    _conditional_deadline,
    _format_exact_price,
    _parse_stored_price,
    active_holds_from_journal,
)
from .storno import VERIFIED_ONLINE_CANCELLABLE, canonical_bookmaker


def _consistent_query(result: TicketStatusResult, leg: LegQuote, queried_at: float) -> bool:
    proof = result.provider_proof
    return (result.bookmaker == canonical_bookmaker(leg.bookmaker)
            and result.observed_at >= queried_at
            and (proof is None or (proof.observed_at == result.observed_at
                                    and proof.ticket_id == result.ticket_id)))


def _receipt_deadline(leg: LegQuote, prepared: float | None, submitted: float | None,
                      accepted_at: float | None) -> float | None:
    """Preparation can shorten, but never extend, the plan/receipt window."""
    if submitted is None and accepted_at is not None:
        submitted = _conditional_deadline(leg.bookmaker, accepted_at)
    return min((t for t in (leg.ticket_storno_deadline_at, prepared, submitted) if t is not None), default=None)


class JournalSimulatedCrash(BaseException):
    """Simulated hard process crash at a SQLite WAL journal commit boundary."""

    def __init__(self, point: str, stage: str) -> None:
        self.point = point
        self.stage = stage
        super().__init__(f"Simulated journal crash at {point}:{stage}")


@dataclass(frozen=True)
class ReplayConfig:
    """Configuration for deterministic offline replay runs."""

    min_roi_pct: Decimal | None = None
    max_status_polls: int = 5
    poll_interval_sec: float = 1.0
    restart_delay_sec: float = 0.25
    abort_on_unprofitable_prepare_cap: bool = False
    kill_switch_blocks_new_entries_only: bool = False
    verify_invariants: bool = True
    max_loop_steps: int = 64

    def __post_init__(self) -> None:
        if self.min_roi_pct is not None:
            if isinstance(self.min_roi_pct, (float, bool)):
                raise TypeError("min_roi_pct must be Decimal or None (no raw float)")
            if not isinstance(self.min_roi_pct, Decimal) or not self.min_roi_pct.is_finite():
                raise ValueError(f"Invalid min_roi_pct: {self.min_roi_pct!r}")
        if isinstance(self.max_status_polls, bool) or not isinstance(self.max_status_polls, int) or self.max_status_polls < 0:
            raise ValueError("max_status_polls must be a non-negative int")
        if self.max_loop_steps <= 0:
            raise ValueError("max_loop_steps must be positive")


@dataclass(frozen=True)
class ReplayScenario:
    """Complete deterministic input specification for a single 2-leg execution replay."""

    execution_id: str
    legs: tuple[LegQuote, LegQuote]
    now_ts: float
    policy: ExecutionPolicy = field(default_factory=ExecutionPolicy)
    anchor_euros: int | None = None
    event: EventIdentity | Mapping[str, Any] | None = None
    accepted_tickets: tuple[AcceptedTicketRecord, ...] = ()
    active_holds: tuple[ActiveHoldRecord, ...] | None = None
    open_exposures: tuple[OpenExposure, ...] = ()
    detected_at: float | None = None
    roi_pct: float | None = None
    settlement_completed: str | None = "verified"
    settlement_status: str | None = None
    identity_verified: bool = True
    is_live: bool = False
    review_approved: bool = False
    kill_switch_active: bool = False
    daily_turnover_remaining_cents: int | None = None
    journal_crash_point: tuple[str, str] | None = None  # e.g. ("begin_leg1", "after_commit")


@dataclass(frozen=True)
class ScenarioRunResult:
    """Detailed outcome and invariant telemetry for a single replayed execution."""

    execution_id: str
    final_state: ExecutionState
    states_visited: tuple[ExecutionState, ...]
    transitions_count: int
    crash_recoveries: int
    crash_boundaries_hit: tuple[str, ...]
    submit_calls_by_intent: Mapping[str, int]
    cancel_calls_by_intent: Mapping[str, int]
    status_polls: int
    dual_proof_traps_rejected: int
    balance_delta_only_rejections: int
    uncertain_states_entered: int
    leg1_bookmaker: str
    leg2_bookmaker: str
    leg1_accepted_cents: int | None
    leg2_accepted_cents: int | None
    refunded_cents: int | None
    final_worst_net_cents: int | None
    net_unhedged_exposure_cents: int
    terminal_reason: str | None
    invariant_violations: tuple[str, ...]

    @property
    def invariants_ok(self) -> bool:
        return len(self.invariant_violations) == 0


@dataclass(frozen=True)
class BatchReplaySummary:
    """Aggregated telemetry across a batch of replayed scenarios."""

    total_scenarios: int
    terminal_counts: Mapping[ExecutionState, int]
    states_seen: frozenset[ExecutionState]
    total_crash_recoveries: int
    total_status_polls: int
    total_dual_proof_traps_rejected: int
    total_balance_delta_only_rejections: int
    total_uncertain_entries: int
    total_invariant_violations: int
    violations_by_execution: Mapping[str, tuple[str, ...]]


class _SimClock:
    """Monotonic deterministic clock for offline replay."""

    def __init__(self, start_ts: float) -> None:
        self._now = float(start_ts)

    @property
    def now(self) -> float:
        return self._now

    def advance_to(self, ts: float) -> float:
        if float(ts) > self._now:
            self._now = float(ts)
        return self._now

    def advance_by(self, delta: float) -> float:
        if float(delta) > 0.0:
            self._now += float(delta)
        return self._now


def _coerce_decimal_roi(val: Decimal | None) -> Decimal | None:
    return val


def _audit_accepted_odds(value: Any, entries: Sequence[JournalEntry], *states: ExecutionState) -> Fraction | None:
    """Only the verified fill for this leg can attest a journal-only rational price."""
    if not isinstance(value, str) or "/" not in value:
        return _parse_stored_price(value)
    # Bound both integer conversions even if Python's digit limit is disabled.
    limit = sys.int_info.str_digits_check_threshold
    if len(value) > 2 * limit + 1 or any(len(part) > limit for part in value.split("/", 1)):
        return None
    if not any(e.to_state in states and isinstance(e.payload, Mapping) and e.payload.get("accepted_odds") == value
               for e in entries):
        return None
    price = _parse_stored_price(value)
    # The recovery reader tolerates spellings (e.g. -7/-3) the writer never emits.
    return price if price is not None and _format_exact_price(price) == value else None


def verify_run_invariants(
    journal: ExecutionJournal,
    execution_id: str,
    adapter: BookmakerExecutionAdapter,
    *,
    original_legs: Sequence[LegQuote],
    result_final_state: ExecutionState,
) -> tuple[str, ...]:
    """Verify all mandatory Phase B execution, state-machine, dual-proof, and cent-conservation invariants."""
    violations: list[str] = []

    try:
        journal.verify_execution_integrity(execution_id)
    except Exception as exc:
        violations.append(f"journal_integrity:{exc}")
        return tuple(violations)

    rec = journal.get_execution(execution_id)
    entries = journal.list_entries(execution_id)
    rt = rec.runtime

    if rec.state != result_final_state:
        violations.append(f"state_mismatch:{rec.state.value}!={result_final_state.value}")

    if rec.state not in TERMINAL_STATES:
        violations.append(f"non_terminal_final_state:{rec.state.value}")

    # 1. Transition legality across the entire append-only journal.
    for idx, entry in enumerate(entries):
        if idx == 0:
            if entry.from_state is not None or entry.to_state != ExecutionState.PLANNED:
                violations.append(f"bad_initial_entry:{entry.from_state}->{entry.to_state.value}")
            continue
        assert entry.from_state is not None
        if entry.from_state == entry.to_state:
            # Same-state transitions are only permitted for recording partial storno proofs.
            if entry.command_kind not in ("RECORD_CANCELLATION_PROOF", "RECORD_LEDGER_REFUND"):
                violations.append(f"illegal_self_transition:{entry.from_state.value}:{entry.command_kind}")
            continue
        allowed = ALLOWED_TRANSITIONS.get(entry.from_state, frozenset())
        if entry.to_state not in allowed:
            violations.append(f"illegal_transition:{entry.from_state.value}->{entry.to_state.value}")

    # 2. Strict no-retry on *_UNCERTAIN / zero double-submit & zero double-cancel at adapter boundary.
    if isinstance(adapter, DeterministicMockAdapter):
        for intent_id, count in adapter.submit_attempts_by_intent.items():
            if intent_id.startswith(f"{execution_id}:") and count > 1:
                violations.append(f"double_submit_intent:{intent_id}:count={count}")
        for intent_id, count in adapter.cancel_attempts_by_intent.items():
            if intent_id.startswith(f"{execution_id}:") and count > 1:
                violations.append(f"double_cancel_intent:{intent_id}:count={count}")

    # 3. R16 storno-first leg ordering invariant.
    has_verified = any(
        canonical_bookmaker(lg.bookmaker) in VERIFIED_ONLINE_CANCELLABLE
        and lg.storno_verified
        and lg.storno_activated
        and not lg.is_live
        for lg in original_legs
    )
    if has_verified:
        leg1_bm = canonical_bookmaker(str(rt.get("leg1_bookmaker", "")))
        if leg1_bm not in VERIFIED_ONLINE_CANCELLABLE:
            violations.append(f"storno_ordering_violated:leg1={leg1_bm}")

    # 4. Dual-proof refund invariant on STORNO_CONFIRMED.
    leg1_cents = rt.get("leg1_accepted_cents")
    leg2_cents = rt.get("leg2_accepted_cents")
    cancel_proof = rt.get("cancellation_proof")
    ledger_refund = rt.get("ledger_refund_confirmation")

    if rec.state == ExecutionState.STORNO_CONFIRMED:
        if not isinstance(cancel_proof, Mapping) or not isinstance(ledger_refund, Mapping):
            violations.append("storno_confirmed_missing_dual_proof")
        else:
            if cancel_proof.get("ticket_id") != rt.get("leg1_ticket_id"):
                violations.append("storno_confirmed_cancel_ticket_mismatch")
            if ledger_refund.get("ticket_id") != rt.get("leg1_ticket_id"):
                violations.append("storno_confirmed_ledger_ticket_mismatch")
            if canonical_bookmaker(str(cancel_proof.get("bookmaker", ""))) != rt.get("leg1_bookmaker"):
                violations.append("storno_confirmed_cancel_book_mismatch")
            if canonical_bookmaker(str(ledger_refund.get("bookmaker", ""))) != rt.get("leg1_bookmaker"):
                violations.append("storno_confirmed_ledger_book_mismatch")
            if ledger_refund.get("refunded_cents") != leg1_cents:
                violations.append(
                    f"storno_confirmed_refund_cents_mismatch:{ledger_refund.get('refunded_cents')}!={leg1_cents}"
                )
            if ledger_refund.get("currency") != "EUR":
                violations.append(f"storno_confirmed_non_eur_currency:{ledger_refund.get('currency')}")
            cancel_ev_type = str(cancel_proof.get("evidence_type", "")).strip().lower()
            if cancel_ev_type not in ALLOWED_CANCELLATION_EVIDENCE_TYPES:
                violations.append(f"storno_confirmed_disallowed_cancel_evidence:{cancel_ev_type}")
            ledger_src = str(ledger_refund.get("source", "")).strip().lower()
            if ledger_src not in ALLOWED_LEDGER_REFUND_SOURCES:
                violations.append(f"storno_confirmed_disallowed_ledger_source:{ledger_src}")
            if str(cancel_proof.get("cancellation_ref", "")).strip().casefold() == str(ledger_refund.get("ledger_entry_id", "")).strip().casefold():
                violations.append("storno_confirmed_recycled_proof_ref")
        if leg2_cents is not None:
            violations.append(f"storno_confirmed_unexpected_leg2:{leg2_cents}")

    # 5. Exact integer-cent conservation invariants per terminal state.
    if rec.state == ExecutionState.ABORTED:
        if leg1_cents is not None or leg2_cents is not None:
            violations.append(f"aborted_nonzero_fills:leg1={leg1_cents},leg2={leg2_cents}")
    elif rec.state == ExecutionState.HEDGED:
        if not isinstance(leg1_cents, int) or leg1_cents <= 0:
            violations.append(f"hedged_invalid_leg1_cents:{leg1_cents}")
        if not isinstance(leg2_cents, int) or leg2_cents <= 0:
            violations.append(f"hedged_invalid_leg2_cents:{leg2_cents}")
        else:
            if leg2_cents % 100 != 0:
                violations.append(f"hedged_non_whole_euro_leg2:{leg2_cents}")
            recalc2 = rt.get("leg2_recalc_cents")
            if recalc2 is not None and leg2_cents != recalc2:
                violations.append(f"hedged_leg2_cents_mismatch:{leg2_cents}!={recalc2}")
            l1_odds = _audit_accepted_odds(rt.get("leg1_accepted_odds"), entries,
                                           ExecutionState.LEG1_CONFIRMED, ExecutionState.LEG1_CAPPED)
            l2_odds = _audit_accepted_odds(rt.get("leg2_accepted_odds"), entries, ExecutionState.HEDGED)
            w = worst_net_cents(leg1_cents, l1_odds, leg2_cents, l2_odds)
            if w is None or w <= 0:
                violations.append(f"hedged_non_positive_worst_net:{w}")
            pol = ExecutionPolicy(**rec.snapshot["policy"])
            if pol.per_leg_cap_cents is not None and pol.per_leg_cap_cents > 0 and leg2_cents > pol.per_leg_cap_cents:
                violations.append("hedged_over_leg2_policy_cap")
            if pol.per_arb_cap_cents is not None and pol.per_arb_cap_cents > 0 and (leg1_cents + leg2_cents) > pol.per_arb_cap_cents:
                violations.append("hedged_over_arb_policy_cap")

    return tuple(violations)


class OfflineReplayDriver:
    """Orchestrates ``ExecutionStateMachine``, ``ExecutionJournal``, and ``BookmakerExecutionAdapter`` offline."""

    def __init__(
        self,
        adapter: BookmakerExecutionAdapter,
        *,
        config: ReplayConfig | None = None,
        kill_switch: KillSwitch | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.adapter = adapter
        self.config = config or ReplayConfig()
        self.kill_switch = kill_switch if kill_switch is not None else KillSwitch()
        self.env = env

    def _assert_safe(self, *, allow_engaged_kill_switch: bool = False) -> None:
        assert_phase_b_offline_safety(
            self.adapter,
            env=self.env,
            kill_switch=self.kill_switch,
            check_kill_switch=not allow_engaged_kill_switch,
        )

    def recover_all_in_journal(
        self,
        db_path: str | Path,
        *,
        now_ts: float | None = None,
    ) -> tuple[RecoveredExecution, ...]:
        """Recover all in-flight ``*_SUBMITTING`` executions in ``db_path`` to ``*_UNCERTAIN``."""
        self._assert_safe(allow_engaged_kill_switch=self.config.kill_switch_blocks_new_entries_only)
        with ExecutionJournal(db_path) as journal:
            return recover_all_inflight(journal, now_ts=now_ts)

    def _make_journal_crash_hook(
        self,
        point: str,
        target: tuple[str, str] | None,
        fired_flag: list[bool],
        crash_boundaries: list[str],
    ) -> Callable[[str], None] | None:
        if target is None or fired_flag[0] or target[0] != point:
            return None
        target_stage = target[1]

        def _hook(stage: str) -> None:
            if not fired_flag[0] and stage == target_stage:
                fired_flag[0] = True
                crash_boundaries.append(f"journal:{point}:{stage}")
                raise JournalSimulatedCrash(point, stage)

        return _hook

    def run_scenario(
        self,
        db_path: str | Path,
        scenario: ReplayScenario,
    ) -> ScenarioRunResult:
        """Execute a complete 2-leg scenario with crash-and-restart recovery until a terminal state."""
        allow_graceful_ks = self.config.kill_switch_blocks_new_entries_only
        self._assert_safe(allow_engaged_kill_switch=allow_graceful_ks)
        clock = _SimClock(scenario.now_ts)
        exec_id = scenario.execution_id

        crash_recoveries = 0
        crash_boundaries: list[str] = []
        journal_crash_fired = [False]
        status_polls = 0
        dual_proof_traps_rejected = 0
        balance_delta_only_rejections = 0
        uncertain_entries = 0
        states_visited: list[ExecutionState] = []

        # Transient per-attempt state that is lost on crash (and safely reconstructed/defaulted on restart).
        leg1_prepare_res: PrepareLegResult | None = None
        leg2_prepare_res: PrepareLegResult | None = None
        # Keep observed restrictions across simulated adapter faults until the fill commits.
        leg1_prepare_deadline_at: float | None = None
        leg1_storno_activated: bool | None = None
        leg1_ticket_deadline_at: float | None = None
        cmd_counter = 0

        def next_cmd(tag: str) -> str:
            nonlocal cmd_counter
            cmd_counter += 1
            return f"{exec_id}:c{cmd_counter:04d}:{tag}"

        def record_state(st: ExecutionState) -> None:
            if not states_visited or states_visited[-1] != st:
                states_visited.append(st)

        journal: ExecutionJournal | None = ExecutionJournal(db_path)
        sm: ExecutionStateMachine | None = None
        planned = False

        try:
            for _step in range(self.config.max_loop_steps):
                self._assert_safe(allow_engaged_kill_switch=allow_graceful_ks)
                try:
                    if journal is None:
                        journal = ExecutionJournal(db_path)

                    if sm is None:
                        if not planned:
                            hook = self._make_journal_crash_hook(
                                "plan",
                                scenario.journal_crash_point,
                                journal_crash_fired,
                                crash_boundaries,
                            )
                            sm = ExecutionStateMachine.plan(
                                journal,
                                next_cmd("plan"),
                                exec_id,
                                legs=scenario.legs,
                                policy=scenario.policy,
                                now_ts=clock.now,
                                anchor_euros=scenario.anchor_euros,
                                event=scenario.event,
                                detected_at=scenario.detected_at,
                                roi_pct=scenario.roi_pct,
                                settlement_completed=scenario.settlement_completed,
                                settlement_status=scenario.settlement_status,
                                identity_verified=scenario.identity_verified,
                                is_live=scenario.is_live,
                                crash_hook=hook,
                            )
                            planned = True
                            record_state(sm.state)
                        else:
                            sm = ExecutionStateMachine(journal, exec_id)
                            record_state(sm.state)

                    state = sm.state
                    record_state(state)
                    if state in TERMINAL_STATES:
                        break

                    if state == ExecutionState.PLANNED:
                        l1 = sm.leg1
                        l2 = sm.leg2
                        planned_s1 = int(sm.runtime["planned_leg1_cents"])
                        planned_s2 = int(sm.runtime["planned_leg2_cents"])
                        exp_odds1 = coerce_exact_odds(l1.price, "leg1.price")
                        exp_odds2 = coerce_exact_odds(l2.price, "leg2.price")

                        # Pre-flight policy gate BEFORE calling adapter.prepare_leg so policy-blocked
                        # executions (e.g. Stake x Synottip, outside hours, daily limit, active holds,
                        # incompatible settlement, opposite exposure, kill_switch) abort cleanly with ZERO adapter calls.
                        ks_tripped, _ = self.kill_switch.is_engaged(env=self.env)
                        eff_ks_active = bool(scenario.kill_switch_active or (allow_graceful_ks and ks_tripped))
                        pre_eval, pre_w = sm.evaluate_pre_submit(
                            clock.now,
                            accepted_tickets=scenario.accepted_tickets,
                            active_holds=scenario.active_holds,
                            open_exposures=scenario.open_exposures,
                            detected_at=scenario.detected_at,
                            roi_pct=scenario.roi_pct,
                            review_approved=scenario.review_approved,
                            kill_switch_active=eff_ks_active,
                        )
                        if not pre_eval.allowed or pre_w is None or pre_w <= 0:
                            sm.begin_leg1_submit(
                                next_cmd("begin_leg1_policy_block"),
                                clock.now,
                                accepted_tickets=scenario.accepted_tickets,
                                active_holds=scenario.active_holds,
                                open_exposures=scenario.open_exposures,
                                detected_at=scenario.detected_at,
                                roi_pct=scenario.roi_pct,
                                review_approved=scenario.review_approved,
                                kill_switch_active=eff_ks_active,
                                crash_hook=self._make_journal_crash_hook(
                                    "begin_leg1",
                                    scenario.journal_crash_point,
                                    journal_crash_fired,
                                    crash_boundaries,
                                ),
                            )
                            record_state(sm.state)
                            continue

                        self._assert_safe(allow_engaged_kill_switch=allow_graceful_ks)
                        leg1_prepare_res = self.adapter.prepare_leg(
                            PrepareLegRequest(
                                execution_id=exec_id,
                                command_id=next_cmd("prep_leg1"),
                                leg_role=LegRole.LEG1,
                                bookmaker=l1.bookmaker,
                                requested_stake_cents=planned_s1,
                                expected_odds=exp_odds1,
                                requested_at=clock.now,
                                outcome=l1.outcome,
                                fixture=l1.fixture,
                                market_id=l1.market_id,
                                selection_id=l1.selection_id,
                                event_start_at=l1.event_start_at,
                            )
                        )
                        clock.advance_to(leg1_prepare_res.observed_at)

                        if leg1_prepare_res.status in (PrepareStatus.REJECTED, PrepareStatus.UNCERTAIN):
                            sm.abort(
                                next_cmd("abort_prep_leg1"),
                                clock.now,
                                reason=leg1_prepare_res.reason or f"leg1_prepare_{leg1_prepare_res.status.value.lower()}",
                                crash_hook=self._make_journal_crash_hook(
                                    "abort",
                                    scenario.journal_crash_point,
                                    journal_crash_fired,
                                    crash_boundaries,
                                ),
                            )
                            record_state(sm.state)
                            continue

                        assert leg1_prepare_res.live_odds is not None
                        eff_l1_odds = leg1_prepare_res.live_odds

                        # Check prepare cap profitability if configured or zero cap.
                        if leg1_prepare_res.status == PrepareStatus.CAPPED:
                            max_cap = leg1_prepare_res.max_stake_cents or 0
                            if max_cap <= 0:
                                sm.abort(next_cmd("abort_leg1_zero_cap"), clock.now, reason="leg1_prepare_zero_cap")
                                record_state(sm.state)
                                continue
                            if self.config.abort_on_unprofitable_prepare_cap and max_cap < planned_s1:
                                cap_spec = caps_whole(sm.policy)
                                fs1, fs2 = fit_fixed(0, max_cap, (eff_l1_odds, exp_odds2), cap_spec)
                                fw = worst_net_cents(fs1, eff_l1_odds, fs2, exp_odds2)
                                froi = actual_roi_pct(fs1, eff_l1_odds, fs2, exp_odds2)
                                if fw is None or fw <= 0 or (
                                    self.config.min_roi_pct is not None
                                    and (froi is None or froi < self.config.min_roi_pct)
                                ):
                                    sm.abort(
                                        next_cmd("abort_leg1_cap_unprofitable"),
                                        clock.now,
                                        reason="leg1_prepare_cap_unprofitable",
                                    )
                                    record_state(sm.state)
                                    continue

                        # Exact Decimal worst-net & min-ROI check after Leg 1 live odds refresh.
                        w_pre = worst_net_cents(planned_s1, eff_l1_odds, planned_s2, exp_odds2)
                        roi_pre = actual_roi_pct(planned_s1, eff_l1_odds, planned_s2, exp_odds2)
                        if w_pre is None or w_pre <= 0:
                            sm.abort(
                                next_cmd("abort_leg1_odds_nonpositive"),
                                clock.now,
                                reason="leg1_prepare_odds_shift_non_positive",
                            )
                            record_state(sm.state)
                            continue
                        if self.config.min_roi_pct is not None and (
                            roi_pre is None or roi_pre < self.config.min_roi_pct
                        ):
                            sm.abort(
                                next_cmd("abort_leg1_min_roi"),
                                clock.now,
                                reason="leg1_below_min_roi_threshold",
                            )
                            record_state(sm.state)
                            continue

                        # Re-evaluate full R16 policy against refreshed Leg 1 quote (live odds,
                        # freshness/post-detection reconfirm on >=20% ROI jump, storno_available=False).
                        ks_tripped, _ = self.kill_switch.is_engaged(env=self.env)
                        eff_ks_active = bool(scenario.kill_switch_active or (allow_graceful_ks and ks_tripped))
                        refreshed_l1_conf = leg1_prepare_res.metadata.get(
                            "confirmed_at_override", leg1_prepare_res.observed_at
                        )
                        refreshed_l1 = LegQuote(
                            bookmaker=l1.bookmaker,
                            price=str(eff_l1_odds),
                            outcome=l1.outcome,
                            fixture=l1.fixture,
                            market_id=l1.market_id,
                            selection_id=l1.selection_id,
                            confirmed_at=refreshed_l1_conf,
                            status="open" if leg1_prepare_res.selection_open else "suspended",
                            currency=l1.currency,
                            semantics=l1.semantics,
                            event_start_at=l1.event_start_at,
                            is_live=l1.is_live,
                            storno_verified=l1.storno_verified,
                            storno_activated=(
                                l1.storno_activated
                                if leg1_prepare_res.storno_available is None
                                else leg1_prepare_res.storno_available
                            ),
                            ticket_storno_deadline_at=(
                                leg1_prepare_res.ticket_storno_deadline_at
                                if leg1_prepare_res.ticket_storno_deadline_at is not None
                                else l1.ticket_storno_deadline_at
                            ),
                        )
                        eff_holds = (
                            active_holds_from_journal(journal, exclude_execution_id=exec_id)
                            if scenario.active_holds is None
                            else scenario.active_holds
                        )
                        eff_detected = (
                            sm.snapshot["detected_at"] if scenario.detected_at is None else scenario.detected_at
                        )
                        eff_roi_raw = sm.snapshot["roi_pct"] if scenario.roi_pct is None else scenario.roi_pct
                        if isinstance(eff_roi_raw, str):
                            if "/" in eff_roi_raw:
                                num_s, den_s = eff_roi_raw.split("/", 1)
                                eff_roi_val: Any = Fraction(int(num_s), int(den_s))
                            else:
                                eff_roi_val = Decimal(eff_roi_raw)
                        else:
                            eff_roi_val = eff_roi_raw
                        post_prep_eval = evaluate_policy(
                            sm.policy,
                            (refreshed_l1, l2),
                            clock.now,
                            stakes_cents=(planned_s1, planned_s2),
                            accepted_leg_indices=frozenset(),
                            current_op_id=exec_id,
                            event=sm.snapshot["event"],
                            accepted_tickets=scenario.accepted_tickets,
                            active_holds=eff_holds,
                            open_exposures=scenario.open_exposures,
                            detected_at=eff_detected,
                            roi_pct=eff_roi_val,
                            settlement_completed=sm.snapshot["settlement_completed"],
                            settlement_status=sm.snapshot["settlement_status"],
                            identity_verified=bool(sm.snapshot["identity_verified"]),
                            is_live=bool(sm.snapshot["is_live"]),
                            review_approved=scenario.review_approved,
                            kill_switch_active=eff_ks_active,
                        )
                        if not post_prep_eval.allowed:
                            sm.abort(
                                next_cmd("abort_leg1_post_prepare_policy"),
                                clock.now,
                                reason=",".join(post_prep_eval.block_codes),
                                details={"blocks": list(post_prep_eval.block_codes)},
                            )
                            record_state(sm.state)
                            continue

                        out_b1 = sm.begin_leg1_submit(
                            next_cmd("begin_leg1"),
                            clock.now,
                            prepared_deadline_at=leg1_prepare_res.ticket_storno_deadline_at,
                            accepted_tickets=scenario.accepted_tickets,
                            active_holds=scenario.active_holds,
                            open_exposures=scenario.open_exposures,
                            detected_at=scenario.detected_at,
                            roi_pct=scenario.roi_pct,
                            review_approved=scenario.review_approved,
                            kill_switch_active=eff_ks_active,
                            crash_hook=self._make_journal_crash_hook(
                                "begin_leg1",
                                scenario.journal_crash_point,
                                journal_crash_fired,
                                crash_boundaries,
                            ),
                        )
                        record_state(sm.state)
                        if not out_b1.external_submit_allowed:
                            continue

                        # Submit Leg 1 once, bound to durable pre-submit intent_id.
                        leg1_prepare_deadline_at = leg1_prepare_res.ticket_storno_deadline_at
                        leg1_storno_activated = leg1_prepare_res.storno_available
                        intent_id = str(out_b1.details.get("intent_id") or f"{exec_id}:LEG1")
                        self._assert_safe(allow_engaged_kill_switch=allow_graceful_ks)
                        sub1 = self.adapter.submit_leg(
                            SubmitLegRequest(
                                execution_id=exec_id,
                                intent_id=intent_id,
                                command_id=next_cmd("submit_leg1"),
                                leg_role=LegRole.LEG1,
                                bookmaker=l1.bookmaker,
                                stake_cents=planned_s1,
                                expected_odds=eff_l1_odds,
                                submitted_at=clock.now,
                                outcome=l1.outcome,
                                fixture=l1.fixture,
                                market_id=l1.market_id,
                                selection_id=l1.selection_id,
                                prepare_token=leg1_prepare_res.prepare_token,
                            )
                        )
                        clock.advance_to(sub1.observed_at)
                        if leg1_storno_activated is not False:
                            leg1_storno_activated = sub1.storno_activated
                        leg1_ticket_deadline_at = sub1.ticket_storno_deadline_at
                        if sub1.status in (SubmitStatus.ACCEPTED, SubmitStatus.CAPPED):
                            leg1_ticket_deadline_at = _receipt_deadline(
                                l1, leg1_prepare_deadline_at, leg1_ticket_deadline_at, sub1.accepted_at)

                        if sub1.status == SubmitStatus.ACCEPTED:
                            assert sub1.ticket_id and sub1.accepted_cents and sub1.accepted_odds and sub1.accepted_at is not None
                            sm.confirm_leg1(
                                next_cmd("confirm_leg1"),
                                clock.now,
                                ticket_id=sub1.ticket_id,
                                accepted_cents=sub1.accepted_cents,
                                accepted_odds=sub1.accepted_odds,
                                accepted_at=sub1.accepted_at,
                                storno_activated=leg1_storno_activated,
                                ticket_storno_deadline_at=leg1_ticket_deadline_at,
                                crash_hook=self._make_journal_crash_hook(
                                    "confirm_leg1",
                                    scenario.journal_crash_point,
                                    journal_crash_fired,
                                    crash_boundaries,
                                ),
                            )
                        elif sub1.status == SubmitStatus.CAPPED:
                            assert sub1.ticket_id and sub1.accepted_cents and sub1.accepted_odds and sub1.accepted_at is not None
                            sm.cap_leg1(
                                next_cmd("cap_leg1"),
                                clock.now,
                                ticket_id=sub1.ticket_id,
                                accepted_cents=sub1.accepted_cents,
                                accepted_odds=sub1.accepted_odds,
                                accepted_at=sub1.accepted_at,
                                storno_activated=leg1_storno_activated,
                                ticket_storno_deadline_at=leg1_ticket_deadline_at,
                                crash_hook=self._make_journal_crash_hook(
                                    "cap_leg1",
                                    scenario.journal_crash_point,
                                    journal_crash_fired,
                                    crash_boundaries,
                                ),
                            )
                        elif sub1.status == SubmitStatus.REJECTED:
                            sm.reject_leg1(
                                next_cmd("reject_leg1"),
                                clock.now,
                                reason=sub1.reason or "provider_rejected",
                                auto_abort=True,
                                crash_hook=self._make_journal_crash_hook(
                                    "reject_leg1",
                                    scenario.journal_crash_point,
                                    journal_crash_fired,
                                    crash_boundaries,
                                ),
                            )
                        else:
                            sm.mark_leg1_uncertain(
                                next_cmd("uncertain_leg1"),
                                clock.now,
                                reason=sub1.reason or "submit_timeout",
                                crash_hook=self._make_journal_crash_hook(
                                    "mark_leg1_uncertain",
                                    scenario.journal_crash_point,
                                    journal_crash_fired,
                                    crash_boundaries,
                                ),
                            )
                            uncertain_entries += 1
                        record_state(sm.state)
                        continue

                    if state == ExecutionState.LEG1_REJECTED:
                        sm.abort(
                            next_cmd("abort_after_leg1_reject"),
                            clock.now,
                            reason=str(sm.runtime.get("leg1_reject_reason") or "leg1_rejected"),
                        )
                        record_state(sm.state)
                        continue

                    if state == ExecutionState.LEG1_UNCERTAIN:
                        uncertain_entries = max(uncertain_entries, 1)
                        reconciled = False
                        planned_s1 = int(sm.runtime["planned_leg1_cents"])
                        for _poll in range(self.config.max_status_polls + 1):
                            self._assert_safe(allow_engaged_kill_switch=allow_graceful_ks)
                            qres = self.adapter.query_ticket_status(
                                TicketStatusRequest(
                                    execution_id=exec_id,
                                    intent_id=f"{exec_id}:LEG1",
                                    bookmaker=sm.leg1.bookmaker,
                                    queried_at=clock.now,
                                    leg_role=LegRole.LEG1,
                                    expected_stake_cents=planned_s1,
                                )
                            )
                            status_polls += 1
                            if not _consistent_query(qres, sm.leg1, clock.now):
                                sm.reconcile_leg1(next_cmd("query_mismatch"), clock.now, outcome="manual",
                                                  reason="leg1_query_mismatch")
                                reconciled = True
                                break
                            clock.advance_to(qres.observed_at)

                            if qres.status == TicketStatus.PENDING:
                                clock.advance_by(self.config.poll_interval_sec)
                                continue

                            if qres.status in (TicketStatus.CONFIRMED, TicketStatus.CAPPED):
                                if qres.provider_proof is None or qres.accepted_cents is None:
                                    sm.reconcile_leg1(
                                        next_cmd("reconcile_leg1_missing_proof"),
                                        clock.now,
                                        outcome="manual",
                                        reason="leg1_reconcile_missing_provider_proof",
                                    )
                                    reconciled = True
                                    break
                                rec_outcome = "confirmed" if qres.accepted_cents == planned_s1 else "capped"
                                try:
                                    leg1_ticket_deadline_at = _receipt_deadline(
                                        sm.leg1, leg1_prepare_deadline_at, leg1_ticket_deadline_at, qres.accepted_at)
                                    sm.reconcile_leg1(
                                        next_cmd(f"reconcile_leg1_{rec_outcome}"),
                                        clock.now,
                                        outcome=rec_outcome,
                                        proof=qres.provider_proof,
                                        ticket_id=qres.ticket_id,
                                        accepted_cents=qres.accepted_cents,
                                        accepted_odds=qres.accepted_odds,
                                        accepted_at=qres.accepted_at,
                                        storno_activated=leg1_storno_activated,
                                        ticket_storno_deadline_at=leg1_ticket_deadline_at,
                                        reason=qres.reason,
                                    )
                                except (ExecutionError, ValueError) as exc:
                                    sm.reconcile_leg1(
                                        next_cmd("reconcile_leg1_proof_err"),
                                        clock.now,
                                        outcome="manual",
                                        reason=f"leg1_reconcile_invalid_proof:{exc}",
                                    )
                                reconciled = True
                                break

                            if qres.status == TicketStatus.REJECTED:
                                if qres.provider_proof is None:
                                    sm.reconcile_leg1(
                                        next_cmd("reconcile_leg1_rej_noproof"),
                                        clock.now,
                                        outcome="manual",
                                        reason="leg1_reject_missing_provider_proof",
                                    )
                                else:
                                    try:
                                        sm.reconcile_leg1(
                                            next_cmd("reconcile_leg1_rejected"),
                                            clock.now,
                                            outcome="rejected",
                                            proof=qres.provider_proof,
                                            ticket_id=qres.ticket_id, accepted_at=qres.accepted_at,
                                            accepted_cents=qres.accepted_cents, accepted_odds=qres.accepted_odds,
                                            reason=qres.reason or "reconciled_rejected",
                                        )
                                    except (ExecutionError, ValueError) as exc:
                                        sm.reconcile_leg1(
                                            next_cmd("reconcile_leg1_rej_err"),
                                            clock.now,
                                            outcome="manual",
                                            reason=f"leg1_reconcile_invalid_proof:{exc}",
                                        )
                                reconciled = True
                                break

                            # UNKNOWN
                            sm.reconcile_leg1(
                                next_cmd("reconcile_leg1_unknown"),
                                clock.now,
                                outcome="manual",
                                reason=qres.reason or "leg1_status_unknown",
                            )
                            reconciled = True
                            break

                        if not reconciled:
                            sm.reconcile_leg1(
                                next_cmd("reconcile_leg1_poll_exhausted"),
                                clock.now,
                                outcome="manual",
                                reason="leg1_status_polls_exhausted",
                            )
                        record_state(sm.state)
                        continue

                    if state in (ExecutionState.LEG1_CONFIRMED, ExecutionState.LEG1_CAPPED):
                        l2 = sm.leg2
                        leg1_cents = int(sm.runtime["leg1_accepted_cents"])
                        leg1_odds = coerce_exact_odds(sm.runtime["leg1_accepted_odds"], "leg1_accepted_odds")
                        base_odds2 = coerce_exact_odds(l2.price, "leg2.price")
                        est_s1, est_s2 = fit_fixed(0, leg1_cents, (leg1_odds, base_odds2), caps_whole(sm.policy))
                        req_s2 = est_s2 if est_s2 > 0 else max(100, int(sm.runtime["planned_leg2_cents"]))

                        self._assert_safe(allow_engaged_kill_switch=allow_graceful_ks)
                        leg2_prepare_res = self.adapter.prepare_leg(
                            PrepareLegRequest(
                                execution_id=exec_id,
                                command_id=next_cmd("prep_leg2"),
                                leg_role=LegRole.LEG2,
                                bookmaker=l2.bookmaker,
                                requested_stake_cents=req_s2,
                                expected_odds=base_odds2,
                                requested_at=clock.now,
                                outcome=l2.outcome,
                                fixture=l2.fixture,
                                market_id=l2.market_id,
                                selection_id=l2.selection_id,
                                event_start_at=l2.event_start_at,
                            )
                        )
                        clock.advance_to(leg2_prepare_res.observed_at)

                        if leg2_prepare_res.status in (PrepareStatus.REJECTED, PrepareStatus.UNCERTAIN):
                            sm.fail_leg2_prepare(
                                next_cmd("fail_leg2_prepare"),
                                clock.now,
                                reason=leg2_prepare_res.reason or f"leg2_prepare_{leg2_prepare_res.status.value.lower()}",
                                crash_hook=self._make_journal_crash_hook(
                                    "enter_leg2_recalc",
                                    scenario.journal_crash_point,
                                    journal_crash_fired,
                                    crash_boundaries,
                                ),
                            )
                            record_state(sm.state)
                            continue
                        else:
                            assert leg2_prepare_res.live_odds is not None
                            l2_status = "open"
                            eff_rem = scenario.daily_turnover_remaining_cents
                            if leg2_prepare_res.max_stake_cents is not None:
                                if leg2_prepare_res.max_stake_cents < 100:
                                    l2_status = "capped_below_1eur"
                                else:
                                    cap_rem = (leg2_prepare_res.max_stake_cents // 100) * 100
                                    eff_rem = cap_rem if eff_rem is None else min(eff_rem, cap_rem)
                            fresh_l2_conf_at = leg2_prepare_res.metadata.get(
                                "confirmed_at_override", leg2_prepare_res.observed_at
                            )
                            fresh_l2 = LegQuote(
                                bookmaker=l2.bookmaker,
                                price=str(leg2_prepare_res.live_odds),
                                outcome=l2.outcome,
                                fixture=l2.fixture,
                                market_id=l2.market_id,
                                selection_id=l2.selection_id,
                                confirmed_at=fresh_l2_conf_at,
                                status=l2_status,
                                currency=l2.currency,
                                semantics=l2.semantics,
                                event_start_at=l2.event_start_at,
                                is_live=l2.is_live,
                                storno_verified=l2.storno_verified,
                                storno_activated=l2.storno_activated,
                                ticket_storno_deadline_at=l2.ticket_storno_deadline_at,
                            )
                            sm.enter_leg2_recalc(
                                next_cmd("enter_leg2_recalc"),
                                clock.now,
                                leg2_quote=fresh_l2,
                                daily_turnover_remaining_cents=eff_rem,
                                storno_on_unavailable=True,
                                crash_hook=self._make_journal_crash_hook(
                                    "enter_leg2_recalc",
                                    scenario.journal_crash_point,
                                    journal_crash_fired,
                                    crash_boundaries,
                                ),
                            )
                            record_state(sm.state)
                            continue

                    if state == ExecutionState.LEG2_RECALC:
                        rt = sm.runtime
                        leg1_cents = int(rt["leg1_accepted_cents"])
                        leg1_odds = coerce_exact_odds(rt["leg1_accepted_odds"], "leg1_accepted_odds")
                        recalc_q_dict = rt.get("leg2_recalc_quote")
                        recalc_l2 = (
                            LegQuote(
                                bookmaker=str(recalc_q_dict["bookmaker"]),
                                price=recalc_q_dict["price"],
                                outcome=str(recalc_q_dict.get("outcome", "")),
                                fixture=str(recalc_q_dict.get("fixture", "")),
                                market_id=str(recalc_q_dict.get("market_id", "")),
                                selection_id=str(recalc_q_dict.get("selection_id", "")),
                                confirmed_at=recalc_q_dict.get("confirmed_at"),
                                status=str(recalc_q_dict.get("status", "open")),
                                currency=str(recalc_q_dict.get("currency", "EUR")),
                                semantics=recalc_q_dict.get("semantics"),
                                event_start_at=recalc_q_dict.get("event_start_at"),
                                is_live=bool(recalc_q_dict.get("is_live", False)),
                                storno_verified=bool(recalc_q_dict.get("storno_verified", True)),
                                storno_activated=bool(recalc_q_dict.get("storno_activated", True)),
                                ticket_storno_deadline_at=recalc_q_dict.get("ticket_storno_deadline_at"),
                            )
                            if isinstance(recalc_q_dict, Mapping)
                            else sm.leg2
                        )

                        # Enforce exact Decimal min_roi_pct on recalculated Leg 2 terms before submitting.
                        eff_rem = scenario.daily_turnover_remaining_cents
                        if leg2_prepare_res is not None:
                            if leg2_prepare_res.max_stake_cents is not None:
                                if leg2_prepare_res.max_stake_cents >= 100:
                                    cap_rem = (leg2_prepare_res.max_stake_cents // 100) * 100
                                    eff_rem = cap_rem if eff_rem is None else min(eff_rem, cap_rem)
                                else:
                                    eff_rem = 0
                        else:
                            # Resumed in LEG2_RECALC after crash/restart: preserve persisted durable Leg 2 cap bound.
                            persisted_s2 = rt.get("leg2_recalc_cents")
                            if (
                                isinstance(persisted_s2, int)
                                and not isinstance(persisted_s2, bool)
                                and persisted_s2 >= 0
                            ):
                                eff_rem = persisted_s2 if eff_rem is None else min(eff_rem, persisted_s2)

                        recalc_s2 = int(rt.get("leg2_recalc_cents") or 0)
                        d_l2 = parse_price(recalc_l2.price)
                        if (
                            self.config.min_roi_pct is not None
                            and recalc_l2.status == "open"
                            and d_l2 is not None
                            and recalc_s2 > 0
                        ):
                            roi2 = actual_roi_pct(leg1_cents, leg1_odds, recalc_s2, d_l2)
                            if roi2 is None or roi2 < self.config.min_roi_pct:
                                recalc_l2 = LegQuote(
                                    bookmaker=recalc_l2.bookmaker,
                                    price=str(d_l2),
                                    outcome=recalc_l2.outcome,
                                    fixture=recalc_l2.fixture,
                                    market_id=recalc_l2.market_id,
                                    selection_id=recalc_l2.selection_id,
                                    confirmed_at=recalc_l2.confirmed_at,
                                    status="below_min_roi",
                                    currency=recalc_l2.currency,
                                    semantics=recalc_l2.semantics,
                                    event_start_at=recalc_l2.event_start_at,
                                    is_live=recalc_l2.is_live,
                                    storno_verified=recalc_l2.storno_verified,
                                    storno_activated=recalc_l2.storno_activated,
                                    ticket_storno_deadline_at=recalc_l2.ticket_storno_deadline_at,
                                )

                        out_b2 = sm.evaluate_and_begin_leg2_submit(
                            next_cmd("begin_leg2"),
                            clock.now,
                            leg2_quote=recalc_l2,
                            accepted_tickets=scenario.accepted_tickets,
                            active_holds=scenario.active_holds,
                            open_exposures=scenario.open_exposures,
                            detected_at=scenario.detected_at,
                            review_approved=scenario.review_approved,
                            daily_turnover_remaining_cents=eff_rem,
                            storno_activated=leg1_storno_activated,
                            ticket_storno_deadline_at=leg1_ticket_deadline_at,
                            crash_hook=self._make_journal_crash_hook(
                                "begin_leg2",
                                scenario.journal_crash_point,
                                journal_crash_fired,
                                crash_boundaries,
                            ),
                        )
                        record_state(sm.state)
                        if not out_b2.external_submit_allowed:
                            continue

                        intent_id = str(out_b2.details.get("intent_id") or f"{exec_id}:LEG2")
                        s2_to_submit = int(out_b2.details["stake_cents"])
                        odds2_to_submit = coerce_exact_odds(out_b2.details["price"], "leg2_price")
                        self._assert_safe(allow_engaged_kill_switch=allow_graceful_ks)
                        sub2 = self.adapter.submit_leg(
                            SubmitLegRequest(
                                execution_id=exec_id,
                                intent_id=intent_id,
                                command_id=next_cmd("submit_leg2"),
                                leg_role=LegRole.LEG2,
                                bookmaker=sm.leg2.bookmaker,
                                stake_cents=s2_to_submit,
                                expected_odds=odds2_to_submit,
                                submitted_at=clock.now,
                                outcome=sm.leg2.outcome,
                                fixture=sm.leg2.fixture,
                                market_id=sm.leg2.market_id,
                                selection_id=sm.leg2.selection_id,
                                prepare_token=leg2_prepare_res.prepare_token if leg2_prepare_res else None,
                            )
                        )
                        clock.advance_to(sub2.observed_at)

                        if sub2.status in (SubmitStatus.ACCEPTED, SubmitStatus.CAPPED):
                            assert sub2.ticket_id and sub2.accepted_cents and sub2.accepted_odds and sub2.accepted_at is not None
                            sm.confirm_leg2(
                                next_cmd("confirm_leg2"),
                                clock.now,
                                ticket_id=sub2.ticket_id,
                                accepted_cents=sub2.accepted_cents,
                                accepted_odds=sub2.accepted_odds,
                                accepted_at=sub2.accepted_at,
                                crash_hook=self._make_journal_crash_hook(
                                    "confirm_leg2",
                                    scenario.journal_crash_point,
                                    journal_crash_fired,
                                    crash_boundaries,
                                ),
                            )
                        elif sub2.status == SubmitStatus.REJECTED:
                            sm.reject_leg2(
                                next_cmd("reject_leg2"),
                                clock.now,
                                reason=sub2.reason or "provider_rejected",
                                crash_hook=self._make_journal_crash_hook(
                                    "reject_leg2",
                                    scenario.journal_crash_point,
                                    journal_crash_fired,
                                    crash_boundaries,
                                ),
                            )
                        else:
                            sm.mark_leg2_uncertain(
                                next_cmd("uncertain_leg2"),
                                clock.now,
                                reason=sub2.reason or "submit_timeout",
                                crash_hook=self._make_journal_crash_hook(
                                    "mark_leg2_uncertain",
                                    scenario.journal_crash_point,
                                    journal_crash_fired,
                                    crash_boundaries,
                                ),
                            )
                            uncertain_entries += 1
                        record_state(sm.state)
                        continue

                    if state == ExecutionState.LEG2_UNCERTAIN:
                        uncertain_entries = max(uncertain_entries, 1)
                        reconciled = False
                        planned_s2 = int(sm.runtime["leg2_recalc_cents"])
                        for _poll in range(self.config.max_status_polls + 1):
                            self._assert_safe(allow_engaged_kill_switch=allow_graceful_ks)
                            qres = self.adapter.query_ticket_status(
                                TicketStatusRequest(
                                    execution_id=exec_id,
                                    intent_id=f"{exec_id}:LEG2",
                                    bookmaker=sm.leg2.bookmaker,
                                    queried_at=clock.now,
                                    leg_role=LegRole.LEG2,
                                    expected_stake_cents=planned_s2,
                                )
                            )
                            status_polls += 1
                            if not _consistent_query(qres, sm.leg2, clock.now):
                                sm.reconcile_leg2(next_cmd("query_mismatch"), clock.now, outcome="manual",
                                                  reason="leg2_query_mismatch")
                                reconciled = True
                                break
                            clock.advance_to(qres.observed_at)

                            if qres.status == TicketStatus.PENDING:
                                clock.advance_by(self.config.poll_interval_sec)
                                continue

                            if qres.status in (TicketStatus.CONFIRMED, TicketStatus.CAPPED):
                                if qres.provider_proof is None or qres.accepted_cents is None:
                                    sm.reconcile_leg2(
                                        next_cmd("reconcile_leg2_missing_proof"),
                                        clock.now,
                                        outcome="manual",
                                        reason="leg2_reconcile_missing_provider_proof",
                                    )
                                else:
                                    try:
                                        sm.reconcile_leg2(
                                            next_cmd("reconcile_leg2_confirmed"),
                                            clock.now,
                                            outcome="confirmed",
                                            proof=qres.provider_proof,
                                            ticket_id=qres.ticket_id,
                                            accepted_cents=qres.accepted_cents,
                                            accepted_odds=qres.accepted_odds,
                                            accepted_at=qres.accepted_at,
                                            reason=qres.reason,
                                        )
                                    except (ExecutionError, ValueError) as exc:
                                        sm.reconcile_leg2(
                                            next_cmd("reconcile_leg2_err"),
                                            clock.now,
                                            outcome="manual",
                                            reason=f"leg2_reconcile_invalid_proof:{exc}",
                                        )
                                reconciled = True
                                break

                            if qres.status == TicketStatus.REJECTED:
                                if qres.provider_proof is None:
                                    sm.reconcile_leg2(
                                        next_cmd("reconcile_leg2_rej_noproof"),
                                        clock.now,
                                        outcome="manual",
                                        reason="leg2_reject_missing_provider_proof",
                                    )
                                else:
                                    try:
                                        sm.reconcile_leg2(
                                            next_cmd("reconcile_leg2_rejected"),
                                            clock.now,
                                            outcome="rejected",
                                            proof=qres.provider_proof,
                                            ticket_id=qres.ticket_id, accepted_at=qres.accepted_at,
                                            accepted_cents=qres.accepted_cents, accepted_odds=qres.accepted_odds,
                                            reason=qres.reason or "reconciled_rejected",
                                        )
                                    except (ExecutionError, ValueError) as exc:
                                        sm.reconcile_leg2(
                                            next_cmd("reconcile_leg2_rej_err"),
                                            clock.now,
                                            outcome="manual",
                                            reason=f"leg2_reconcile_invalid_proof:{exc}",
                                        )
                                reconciled = True
                                break

                            sm.reconcile_leg2(
                                next_cmd("reconcile_leg2_unknown"),
                                clock.now,
                                outcome="manual",
                                reason=qres.reason or "leg2_status_unknown",
                            )
                            reconciled = True
                            break

                        if not reconciled:
                            sm.reconcile_leg2(
                                next_cmd("reconcile_leg2_poll_exhausted"),
                                clock.now,
                                outcome="manual",
                                reason="leg2_status_polls_exhausted",
                            )
                        record_state(sm.state)
                        continue

                    if state == ExecutionState.LEG2_REJECTED_STORNO_NEEDED:
                        out_st = sm.begin_storno(
                            next_cmd("begin_storno"),
                            clock.now,
                            storno_activated=leg1_storno_activated,
                            ticket_deadline_at=leg1_ticket_deadline_at,
                            safety_margin_sec=sm.policy.storno_safety_margin_sec,
                            crash_hook=self._make_journal_crash_hook(
                                "begin_storno",
                                scenario.journal_crash_point,
                                journal_crash_fired,
                                crash_boundaries,
                            ),
                        )
                        record_state(sm.state)
                        if not out_st.external_submit_allowed:
                            continue

                        rt = sm.runtime
                        intent_id = str(out_st.details.get("intent_id") or f"{exec_id}:STORNO")
                        self._assert_safe(allow_engaged_kill_switch=allow_graceful_ks)
                        cres: CancelTicketResult = self.adapter.cancel_ticket(
                            CancelTicketRequest(
                                execution_id=exec_id,
                                intent_id=intent_id,
                                command_id=next_cmd("cancel_leg1"),
                                bookmaker=sm.leg1.bookmaker,
                                ticket_id=str(rt["leg1_ticket_id"]),
                                expected_refund_cents=int(rt["leg1_accepted_cents"]),
                                accepted_at=float(rt["leg1_accepted_at"]),
                                requested_at=clock.now,
                                event_start_at=sm.leg1.event_start_at,
                                ticket_storno_deadline_at=out_st.details["ticket_storno_deadline_at"],
                            )
                        )
                        clock.advance_to(cres.observed_at)

                        if cres.status in (
                            CancelStatus.REJECTED_WINDOW_EXPIRED,
                            CancelStatus.REJECTED_UNAVAILABLE,
                            CancelStatus.REJECTED,
                        ):
                            sm.escalate_to_manual(
                                next_cmd("escalate_cancel_rejected"),
                                clock.now,
                                reason=cres.reason or cres.status.value.lower(),
                            )
                        elif cres.status == CancelStatus.UNCERTAIN:
                            sm.mark_storno_uncertain(
                                next_cmd("uncertain_storno"),
                                clock.now,
                                reason=cres.reason or "storno_timeout",
                            )
                            uncertain_entries += 1
                        else:
                            # CancelStatus.CANCELLED — enforce dual-proof refund confirmation strictly!
                            ev = cres.evidence
                            if ev.has_cancellation_proof and ev.has_ledger_refund:
                                try:
                                    ev.validate_complete(
                                        ticket_id=str(rt["leg1_ticket_id"]),
                                        bookmaker=sm.leg1.bookmaker,
                                        expected_refund_cents=int(rt["leg1_accepted_cents"]),
                                        accepted_at=float(rt["leg1_accepted_at"]),
                                    )
                                    sm.confirm_storno(
                                        next_cmd("confirm_storno"),
                                        clock.now,
                                        cancellation_proof=ev.cancellation_proof,
                                        ledger_refund=ev.ledger_refund,
                                        balance_delta=ev.balance_delta,
                                        crash_hook=self._make_journal_crash_hook(
                                            "confirm_storno",
                                            scenario.journal_crash_point,
                                            journal_crash_fired,
                                            crash_boundaries,
                                        ),
                                    )
                                except BalanceDeltaInsufficientError as exc:
                                    dual_proof_traps_rejected += 1
                                    balance_delta_only_rejections += 1
                                    sm.escalate_to_manual(
                                        next_cmd("escalate_storno_bal_delta"),
                                        clock.now,
                                        reason=f"balance_delta_insufficient:{exc}",
                                    )
                                except StornoConfirmationError as exc:
                                    dual_proof_traps_rejected += 1
                                    sm.escalate_to_manual(
                                        next_cmd("escalate_storno_bad_proof"),
                                        clock.now,
                                        reason=f"storno_dual_proof_rejected:{exc}",
                                    )
                            elif ev.has_cancellation_proof and not ev.has_ledger_refund:
                                # Durably record CancellationProof, verify single proof cannot confirm, then poll for independent ledger credit.
                                try:
                                    assert ev.cancellation_proof is not None
                                    sm.record_cancellation_proof(
                                        next_cmd("record_cancel_proof"),
                                        clock.now,
                                        ev.cancellation_proof,
                                    )
                                except StornoConfirmationError as exc:
                                    dual_proof_traps_rejected += 1
                                    sm.escalate_to_manual(
                                        next_cmd("escalate_invalid_cancel_proof"),
                                        clock.now,
                                        reason=f"invalid_cancel_proof:{exc}",
                                    )
                                    record_state(sm.state)
                                    continue

                                try:
                                    sm.confirm_storno(
                                        next_cmd("probe_single_cancel_proof"),
                                        clock.now,
                                        balance_delta=ev.balance_delta,
                                    )
                                except BalanceDeltaInsufficientError:
                                    balance_delta_only_rejections += 1
                                    dual_proof_traps_rejected += 1
                                except StornoConfirmationError:
                                    dual_proof_traps_rejected += 1

                                sm.mark_storno_uncertain(
                                    next_cmd("storno_await_ledger"),
                                    clock.now,
                                    reason="awaiting_independent_ledger_refund",
                                )
                                uncertain_entries += 1
                            elif ev.has_ledger_refund and not ev.has_cancellation_proof:
                                try:
                                    assert ev.ledger_refund is not None
                                    sm.record_ledger_refund_confirmation(
                                        next_cmd("record_ledger_only"),
                                        clock.now,
                                        ev.ledger_refund,
                                    )
                                except StornoConfirmationError:
                                    pass
                                try:
                                    sm.confirm_storno(
                                        next_cmd("probe_ledger_only"),
                                        clock.now,
                                        balance_delta=ev.balance_delta,
                                    )
                                except BalanceDeltaInsufficientError:
                                    balance_delta_only_rejections += 1
                                    dual_proof_traps_rejected += 1
                                except StornoConfirmationError:
                                    dual_proof_traps_rejected += 1
                                sm.escalate_to_manual(
                                    next_cmd("escalate_missing_cancel_proof"),
                                    clock.now,
                                    reason="missing_explicit_ticket_cancellation_proof",
                                )
                            else:
                                # Balance delta only OR empty evidence — MUST fail confirmation and escalate!
                                try:
                                    sm.confirm_storno(
                                        next_cmd("probe_bal_delta_only"),
                                        clock.now,
                                        balance_delta=ev.balance_delta,
                                    )
                                except BalanceDeltaInsufficientError:
                                    balance_delta_only_rejections += 1
                                    dual_proof_traps_rejected += 1
                                except StornoConfirmationError:
                                    dual_proof_traps_rejected += 1
                                sm.escalate_to_manual(
                                    next_cmd("escalate_no_dual_proof"),
                                    clock.now,
                                    reason="balance_delta_only_insufficient"
                                    if ev.has_balance_delta_only
                                    else "missing_dual_storno_proof",
                                )
                        record_state(sm.state)
                        continue

                    if state == ExecutionState.STORNO_UNCERTAIN:
                        uncertain_entries = max(uncertain_entries, 1)
                        reconciled = False
                        rt = sm.runtime
                        for _poll in range(self.config.max_status_polls + 1):
                            self._assert_safe(allow_engaged_kill_switch=allow_graceful_ks)
                            qres = self.adapter.query_ticket_status(
                                TicketStatusRequest(
                                    execution_id=exec_id,
                                    intent_id=f"{exec_id}:STORNO",
                                    bookmaker=sm.leg1.bookmaker,
                                    queried_at=clock.now,
                                    ticket_id=str(rt["leg1_ticket_id"]),
                                    expected_stake_cents=int(rt["leg1_accepted_cents"]),
                                    for_cancellation=True,
                                )
                            )
                            status_polls += 1
                            clock.advance_to(qres.observed_at)

                            if qres.status == TicketStatus.PENDING:
                                # Record any newly arrived partial cancellation proof durably while waiting.
                                dp = qres.dual_proof
                                if dp is not None and dp.cancellation_proof is not None and rt.get("cancellation_proof") is None:
                                    try:
                                        sm.record_cancellation_proof(
                                            next_cmd("record_cancel_proof_poll"),
                                            clock.now,
                                            dp.cancellation_proof,
                                        )
                                        rt = sm.runtime
                                    except StornoConfirmationError:
                                        pass
                                clock.advance_by(self.config.poll_interval_sec)
                                continue

                            if qres.status == TicketStatus.CANCELLED:
                                dp = qres.dual_proof or DualProofCancellationEvidence()
                                try:
                                    if dp.has_cancellation_proof and dp.has_ledger_refund:
                                        dp.validate_complete(
                                            ticket_id=str(rt["leg1_ticket_id"]),
                                            bookmaker=sm.leg1.bookmaker,
                                            expected_refund_cents=int(rt["leg1_accepted_cents"]),
                                            accepted_at=float(rt["leg1_accepted_at"]),
                                        )
                                    elif dp.has_ledger_refund and isinstance(rt.get("cancellation_proof"), Mapping):
                                        stored_cp = rt["cancellation_proof"]
                                        assert dp.ledger_refund is not None
                                        if str(stored_cp.get("cancellation_ref", "")).strip().casefold() == dp.ledger_refund.ledger_entry_id.strip().casefold():
                                            raise StornoConfirmationError(
                                                "LedgerRefundConfirmation.ledger_entry_id matches stored cancellation_ref"
                                            )
                                    sm.reconcile_storno(
                                        next_cmd("reconcile_storno_confirm"),
                                        clock.now,
                                        cancellation_proof=dp.cancellation_proof,
                                        ledger_refund=dp.ledger_refund,
                                        balance_delta=dp.balance_delta,
                                    )
                                except BalanceDeltaInsufficientError as exc:
                                    balance_delta_only_rejections += 1
                                    dual_proof_traps_rejected += 1
                                    sm.reconcile_storno(
                                        next_cmd("reconcile_storno_bal_esc"),
                                        clock.now,
                                        escalate_reason=f"balance_delta_insufficient:{exc}",
                                    )
                                except StornoConfirmationError as exc:
                                    dual_proof_traps_rejected += 1
                                    sm.reconcile_storno(
                                        next_cmd("reconcile_storno_proof_esc"),
                                        clock.now,
                                        escalate_reason=f"storno_dual_proof_rejected:{exc}",
                                    )
                                reconciled = True
                                break

                            sm.reconcile_storno(
                                next_cmd("reconcile_storno_unknown"),
                                clock.now,
                                escalate_reason=qres.reason or "storno_status_unknown",
                            )
                            reconciled = True
                            break

                        if not reconciled:
                            sm.reconcile_storno(
                                next_cmd("reconcile_storno_exhausted"),
                                clock.now,
                                escalate_reason="storno_status_polls_exhausted",
                            )
                        record_state(sm.state)
                        continue

                    # Any unexpected intermediate state (e.g. *_SUBMITTING if resumed without recover):
                    sm.escalate_to_manual(
                        next_cmd("escalate_unexpected"),
                        clock.now,
                        reason=f"unexpected_state_{state.value.lower()}",
                    )
                    record_state(sm.state)
                    break

                except (AdapterSimulatedCrash, JournalSimulatedCrash) as crash:
                    crash_recoveries += 1
                    if isinstance(crash, AdapterSimulatedCrash):
                        crash_boundaries.append(f"adapter:{crash.boundary.value}")
                    if journal is not None:
                        journal.close()
                        journal = None
                    sm = None
                    leg1_prepare_res = None
                    leg2_prepare_res = None
                    clock.advance_by(self.config.restart_delay_sec)

                    # Reopen SQLite WAL journal and perform safe crash recovery.
                    journal = ExecutionJournal(db_path)
                    try:
                        sm, recovered = ExecutionStateMachine.recover(journal, exec_id, now_ts=clock.now)
                        planned = True
                        record_state(sm.state)
                        if recovered.recovered_from_inflight and sm.state in UNCERTAIN_STATES:
                            uncertain_entries += 1
                    except ExecutionNotFoundError:
                        # Crash occurred before initial PLAN committed; retry plan cleanly.
                        planned = False
                        sm = None

            if journal is None or sm is None or sm.state not in TERMINAL_STATES:
                cur_state = sm.state.value if sm is not None else "UNPLANNED"
                raise ExecutionError(
                    f"Replay loop exhausted max_loop_steps={self.config.max_loop_steps} "
                    f"for {exec_id!r} (state={cur_state})"
                )
            rec = journal.get_execution(exec_id)
            entries = journal.list_entries(exec_id)
            rt = rec.runtime

            violations: tuple[str, ...] = ()
            if self.config.verify_invariants:
                violations = verify_run_invariants(
                    journal,
                    exec_id,
                    self.adapter,
                    original_legs=scenario.legs,
                    result_final_state=rec.state,
                )

            l1_c = rt.get("leg1_accepted_cents")
            l2_c = rt.get("leg2_accepted_cents")
            ref_obj = rt.get("ledger_refund_confirmation")
            refunded_c = (
                int(ref_obj["refunded_cents"])
                if rec.state == ExecutionState.STORNO_CONFIRMED and isinstance(ref_obj, Mapping)
                else None
            )

            if rec.state in (ExecutionState.HEDGED, ExecutionState.ABORTED):
                unhedged_c = 0
            elif rec.state == ExecutionState.STORNO_CONFIRMED:
                unhedged_c = (int(l1_c or 0) - int(refunded_c or 0))
            else:
                unhedged_c = int(l1_c or 0) + int(l2_c or 0)

            sub_counts = (
                {k: v for k, v in self.adapter.submit_attempts_by_intent.items() if k.startswith(f"{exec_id}:")}
                if isinstance(self.adapter, DeterministicMockAdapter)
                else {}
            )
            can_counts = (
                {k: v for k, v in self.adapter.cancel_attempts_by_intent.items() if k.startswith(f"{exec_id}:")}
                if isinstance(self.adapter, DeterministicMockAdapter)
                else {}
            )

            return ScenarioRunResult(
                execution_id=exec_id,
                final_state=rec.state,
                states_visited=tuple(states_visited),
                transitions_count=len(entries),
                crash_recoveries=crash_recoveries,
                crash_boundaries_hit=tuple(crash_boundaries),
                submit_calls_by_intent=sub_counts,
                cancel_calls_by_intent=can_counts,
                status_polls=status_polls,
                dual_proof_traps_rejected=dual_proof_traps_rejected,
                balance_delta_only_rejections=balance_delta_only_rejections,
                uncertain_states_entered=uncertain_entries,
                leg1_bookmaker=str(rt.get("leg1_bookmaker", "")),
                leg2_bookmaker=str(rt.get("leg2_bookmaker", "")),
                leg1_accepted_cents=int(l1_c) if l1_c is not None else None,
                leg2_accepted_cents=int(l2_c) if l2_c is not None else None,
                refunded_cents=refunded_c,
                final_worst_net_cents=(
                    int(rt["final_worst_net_cents"])
                    if rt.get("final_worst_net_cents") is not None
                    else None
                ),
                net_unhedged_exposure_cents=unhedged_c,
                terminal_reason=rt.get("terminal_reason"),
                invariant_violations=violations,
            )
        finally:
            if journal is not None:
                journal.close()

    def run_batch(
        self,
        db_paths: Sequence[str | Path],
        scenarios: Sequence[ReplayScenario],
    ) -> tuple[BatchReplaySummary, tuple[ScenarioRunResult, ...]]:
        """Run a batch of scenarios across one or more SQLite WAL files and aggregate telemetry."""
        if not db_paths:
            raise ValueError("db_paths must be non-empty")
        results: list[ScenarioRunResult] = []
        term_counts: dict[ExecutionState, int] = {s: 0 for s in TERMINAL_STATES}
        states_seen: set[ExecutionState] = set()
        total_crashes = 0
        total_polls = 0
        total_traps = 0
        total_bal_traps = 0
        total_uncertain = 0
        violations_by_exec: dict[str, tuple[str, ...]] = {}

        for idx, sc in enumerate(scenarios):
            db_p = db_paths[idx % len(db_paths)]
            res = self.run_scenario(db_p, sc)
            results.append(res)
            term_counts[res.final_state] = term_counts.get(res.final_state, 0) + 1
            states_seen.update(res.states_visited)
            total_crashes += res.crash_recoveries
            total_polls += res.status_polls
            total_traps += res.dual_proof_traps_rejected
            total_bal_traps += res.balance_delta_only_rejections
            total_uncertain += res.uncertain_states_entered
            if res.invariant_violations:
                violations_by_exec[res.execution_id] = res.invariant_violations

        summary = BatchReplaySummary(
            total_scenarios=len(results),
            terminal_counts=term_counts,
            states_seen=frozenset(states_seen),
            total_crash_recoveries=total_crashes,
            total_status_polls=total_polls,
            total_dual_proof_traps_rejected=total_traps,
            total_balance_delta_only_rejections=total_bal_traps,
            total_uncertain_entries=total_uncertain,
            total_invariant_violations=sum(len(v) for v in violations_by_exec.values()),
            violations_by_execution=violations_by_exec,
        )
        return summary, tuple(results)


__all__ = [
    "BatchReplaySummary",
    "JournalSimulatedCrash",
    "OfflineReplayDriver",
    "ReplayConfig",
    "ReplayScenario",
    "ScenarioRunResult",
    "verify_run_invariants",
]
