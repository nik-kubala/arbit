"""Offline 2-leg execution state machine enforcing R16 safety invariants.

Deterministic states, storno-first leg ordering, exact fixed-cent Leg 2
recalculation, zero automatic retry on ``*_UNCERTAIN``, dual-proof storno
confirmation (``CancellationProof`` + ``LedgerRefundConfirmation``), and
crash-safe SQLite WAL recovery. Pure Python stdlib only, 100% offline.
"""
from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

from .calculator import (
    CapSpec,
    caps_whole,
    fit_fixed,
    fit_suggested,
    is_over_cap_fixed,
    parse_price,
    worst_net_cents,
)
from .journal import (
    BalanceDeltaInsufficientError,
    ExecutionError,
    ExecutionJournal,
    ExecutionRecord,
    ExecutionState,
    IntentSpec,
    InvalidStateTransitionError,
    JournalCommitResult,
    RecoveredExecution,
    StornoConfirmationError,
    TERMINAL_STATES,
    UNCERTAIN_STATES,
    UncertainOutcomeRetryForbiddenError,
    recover_execution,
)
from .policy import (
    AcceptedTicketRecord,
    EventIdentity,
    ExecutionPolicy,
    LegQuote,
    OpenExposure,
    PolicyEvaluation,
    evaluate_policy,
)
from .storno import OrderedLeg, canonical_bookmaker, evaluate_storno_window, select_leg_order

ALLOWED_TRANSITIONS: dict[ExecutionState, frozenset[ExecutionState]] = {
    ExecutionState.PLANNED: frozenset({ExecutionState.LEG1_SUBMITTING, ExecutionState.ABORTED}),
    ExecutionState.LEG1_SUBMITTING: frozenset(
        {
            ExecutionState.LEG1_CONFIRMED,
            ExecutionState.LEG1_CAPPED,
            ExecutionState.LEG1_REJECTED,
            ExecutionState.LEG1_UNCERTAIN,
        }
    ),
    ExecutionState.LEG1_CONFIRMED: frozenset({ExecutionState.LEG2_RECALC}),
    ExecutionState.LEG1_CAPPED: frozenset({ExecutionState.LEG2_RECALC}),
    ExecutionState.LEG1_REJECTED: frozenset({ExecutionState.ABORTED}),
    ExecutionState.LEG1_UNCERTAIN: frozenset(
        {
            ExecutionState.LEG1_CONFIRMED,
            ExecutionState.LEG1_CAPPED,
            ExecutionState.LEG1_REJECTED,
            ExecutionState.MANUAL_INTERVENTION_REQUIRED,
        }
    ),
    ExecutionState.LEG2_RECALC: frozenset(
        {ExecutionState.LEG2_SUBMITTING, ExecutionState.LEG2_REJECTED_STORNO_NEEDED}
    ),
    ExecutionState.LEG2_SUBMITTING: frozenset(
        {
            ExecutionState.HEDGED,
            ExecutionState.LEG2_UNCERTAIN,
            ExecutionState.LEG2_REJECTED_STORNO_NEEDED,
            ExecutionState.MANUAL_INTERVENTION_REQUIRED,
        }
    ),
    ExecutionState.LEG2_UNCERTAIN: frozenset(
        {
            ExecutionState.HEDGED,
            ExecutionState.LEG2_REJECTED_STORNO_NEEDED,
            ExecutionState.MANUAL_INTERVENTION_REQUIRED,
        }
    ),
    ExecutionState.LEG2_REJECTED_STORNO_NEEDED: frozenset(
        {ExecutionState.STORNO_SUBMITTING, ExecutionState.MANUAL_INTERVENTION_REQUIRED}
    ),
    ExecutionState.STORNO_SUBMITTING: frozenset(
        {
            ExecutionState.STORNO_CONFIRMED,
            ExecutionState.STORNO_UNCERTAIN,
            ExecutionState.MANUAL_INTERVENTION_REQUIRED,
        }
    ),
    ExecutionState.STORNO_UNCERTAIN: frozenset(
        {ExecutionState.STORNO_CONFIRMED, ExecutionState.MANUAL_INTERVENTION_REQUIRED}
    ),
    ExecutionState.HEDGED: frozenset(),
    ExecutionState.STORNO_CONFIRMED: frozenset(),
    ExecutionState.ABORTED: frozenset(),
    ExecutionState.MANUAL_INTERVENTION_REQUIRED: frozenset(),
}

_DISALLOWED_PROOF_EVIDENCE = frozenset({"balance_delta", "operator_attestation", "helper_observation"})


def _is_finite_num(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
    )


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


@dataclass(frozen=True)
class CancellationProof:
    """Explicit provider-level proof that the Leg 1 ticket was cancelled."""

    ticket_id: str
    bookmaker: str
    cancellation_ref: str
    cancelled_at: float
    evidence_type: str = "provider_cancellation_receipt"
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.ticket_id, str) or not self.ticket_id.strip():
            raise StornoConfirmationError("CancellationProof.ticket_id must be non-empty")
        if not isinstance(self.bookmaker, str) or not self.bookmaker.strip():
            raise StornoConfirmationError("CancellationProof.bookmaker must be non-empty")
        if not isinstance(self.cancellation_ref, str) or not self.cancellation_ref.strip():
            raise StornoConfirmationError("CancellationProof.cancellation_ref must be non-empty")
        if not isinstance(self.evidence_type, str) or not self.evidence_type.strip():
            raise StornoConfirmationError("CancellationProof.evidence_type must be non-empty")
        if self.evidence_type.strip().lower() == "balance_delta":
            raise BalanceDeltaInsufficientError("Balance delta cannot serve as CancellationProof")
        if self.evidence_type.strip().lower() in _DISALLOWED_PROOF_EVIDENCE:
            raise StornoConfirmationError(f"Weak evidence_type {self.evidence_type!r} cannot prove cancellation")
        if not _is_finite_num(self.cancelled_at):
            raise StornoConfirmationError("CancellationProof.cancelled_at must be a finite timestamp")


@dataclass(frozen=True)
class LedgerRefundConfirmation:
    """Explicit accounting ledger entry confirming refunded cents == leg1_accepted_cents."""

    ticket_id: str
    bookmaker: str
    ledger_entry_id: str
    refunded_cents: int
    confirmed_at: float
    currency: str = "EUR"
    source: str = "ledger_payment"
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.ticket_id, str) or not self.ticket_id.strip():
            raise StornoConfirmationError("LedgerRefundConfirmation.ticket_id must be non-empty")
        if not isinstance(self.bookmaker, str) or not self.bookmaker.strip():
            raise StornoConfirmationError("LedgerRefundConfirmation.bookmaker must be non-empty")
        if not isinstance(self.ledger_entry_id, str) or not self.ledger_entry_id.strip():
            raise StornoConfirmationError("LedgerRefundConfirmation.ledger_entry_id must be non-empty")
        if not _is_strict_int(self.refunded_cents) or self.refunded_cents <= 0:
            raise StornoConfirmationError("LedgerRefundConfirmation.refunded_cents must be positive int")
        if self.currency != "EUR":
            raise StornoConfirmationError("LedgerRefundConfirmation.currency must be 'EUR'")
        if not isinstance(self.source, str) or not self.source.strip():
            raise StornoConfirmationError("LedgerRefundConfirmation.source must be non-empty")
        if self.source.strip().lower() == "balance_delta":
            raise BalanceDeltaInsufficientError("Balance delta cannot serve as LedgerRefundConfirmation")
        if self.source.strip().lower() in _DISALLOWED_PROOF_EVIDENCE:
            raise StornoConfirmationError(f"Weak source {self.source!r} cannot confirm ledger refund")
        if not _is_finite_num(self.confirmed_at):
            raise StornoConfirmationError("LedgerRefundConfirmation.confirmed_at must be a finite timestamp")


@dataclass(frozen=True)
class BalanceDeltaObservation:
    """Account balance delta signal alone — explicitly insufficient to confirm storno."""

    bookmaker: str
    delta_cents: int
    observed_at: float
    ticket_id: str | None = None


@dataclass(frozen=True)
class ProviderOutcomeProof:
    """Definitive provider evidence used to reconcile an ``*_UNCERTAIN`` state."""

    bookmaker: str
    proof_ref: str
    observed_at: float
    ticket_id: str | None = None
    evidence_type: str = "provider_ticket_query"
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.bookmaker, str) or not self.bookmaker.strip():
            raise ExecutionError("ProviderOutcomeProof.bookmaker must be non-empty")
        if not isinstance(self.proof_ref, str) or not self.proof_ref.strip():
            raise ExecutionError("ProviderOutcomeProof.proof_ref must be non-empty")
        if not _is_finite_num(self.observed_at):
            raise ExecutionError("ProviderOutcomeProof.observed_at must be finite")
        et = self.evidence_type.strip().lower()
        if et == "balance_delta":
            raise BalanceDeltaInsufficientError("Balance delta alone cannot reconcile uncertain submit outcome")
        if et in _DISALLOWED_PROOF_EVIDENCE:
            raise ExecutionError(f"Weak evidence_type {self.evidence_type!r} cannot reconcile uncertain state")


@dataclass(frozen=True)
class TransitionOutcome:
    """Return value from state machine operations, including replay flag and submit allowance."""

    execution_id: str
    state: ExecutionState
    seq: int
    replayed: bool
    external_submit_allowed: bool = False
    details: dict[str, Any] = field(default_factory=dict)


def _coerce_leg_quote(leg: LegQuote | Mapping[str, Any]) -> LegQuote:
    if isinstance(leg, LegQuote):
        return leg
    if not isinstance(leg, Mapping):
        raise TypeError(f"Expected LegQuote or Mapping, got {type(leg).__name__}")
    return LegQuote(
        bookmaker=str(leg["bookmaker"]),
        price=leg["price"],
        outcome=str(leg.get("outcome", "")),
        fixture=str(leg.get("fixture", "")),
        market_id=str(leg.get("market_id", "")),
        selection_id=str(leg.get("selection_id", "")),
        confirmed_at=leg.get("confirmed_at"),
        status=str(leg.get("status", "open")),
        currency=str(leg.get("currency", "EUR")),
        semantics=leg.get("semantics"),
        event_start_at=leg.get("event_start_at"),
        is_live=bool(leg.get("is_live", False)),
        storno_verified=bool(leg.get("storno_verified", True)),
        storno_activated=bool(leg.get("storno_activated", True)),
        ticket_storno_deadline_at=leg.get("ticket_storno_deadline_at"),
    )


def _leg_to_dict(leg: LegQuote) -> dict[str, Any]:
    d = asdict(leg)
    d["price"] = str(parse_price(leg.price) if parse_price(leg.price) is not None else leg.price)
    if leg.semantics is not None:
        d["semantics"] = dict(leg.semantics)
    return d


def _coerce_policy(policy: ExecutionPolicy | Mapping[str, Any] | None) -> ExecutionPolicy:
    if policy is None:
        return ExecutionPolicy()
    if isinstance(policy, ExecutionPolicy):
        return policy
    if isinstance(policy, Mapping):
        if "leg_limit" in policy and "two_only" in policy:
            return ExecutionPolicy.from_r16_dict(policy)
        return ExecutionPolicy(**dict(policy))
    raise TypeError(f"Expected ExecutionPolicy or Mapping, got {type(policy).__name__}")


def _event_to_dict(event: EventIdentity | Mapping[str, Any] | None) -> dict[str, Any] | None:
    if event is None:
        return None
    if isinstance(event, EventIdentity):
        return {
            "event_id": event.event_id,
            "canonical_id": event.canonical_id,
            "sport": event.sport,
            "home": event.home,
            "away": event.away,
            "start": event.start,
            "legs": [dict(l) for l in event.legs],
        }
    if isinstance(event, Mapping):
        return {
            "event_id": event.get("event_id", ""),
            "canonical_id": event.get("canonical_id", ""),
            "sport": event.get("sport", ""),
            "home": event.get("home", ""),
            "away": event.get("away", ""),
            "start": event.get("start"),
            "legs": [dict(l) for l in (event.get("legs") or ())],
        }
    raise TypeError("Invalid event specification")


def _select_initial_anchor_euros(price1: Any, price2: Any, cap: CapSpec, explicit_anchor: int | None) -> int:
    if explicit_anchor is not None:
        if not _is_strict_int(explicit_anchor) or explicit_anchor < 0:
            raise ValueError("anchor_euros must be a non-negative integer")
        return explicit_anchor
    max_anchor = 15
    if cap.leg_cap_euros is not None:
        max_anchor = min(max_anchor, cap.leg_cap_euros)
    if cap.total_cap_euros is not None:
        max_anchor = min(max_anchor, max(0, cap.total_cap_euros - 1))
    if max_anchor < 1:
        return 0
    for cand in range(max_anchor, 0, -1):
        s1, s2 = fit_suggested(0, cand, (price1, price2), cap)
        w = worst_net_cents(s1, price1, s2, price2)
        if w is not None and w > 0:
            return cand
    return max_anchor


def _cap_for_leg2(policy: ExecutionPolicy, daily_turnover_remaining_cents: int | None) -> CapSpec:
    base = caps_whole(policy)
    if daily_turnover_remaining_cents is None:
        return base
    if not _is_strict_int(daily_turnover_remaining_cents) or daily_turnover_remaining_cents < 0:
        raise ValueError("daily_turnover_remaining_cents must be a non-negative integer")
    rem_euros = daily_turnover_remaining_cents // 100
    new_leg_cap = rem_euros if base.leg_cap_euros is None else min(base.leg_cap_euros, rem_euros)
    return CapSpec(
        leg_cap_euros=new_leg_cap,
        total_cap_cents=base.total_cap_cents,
        total_cap_euros=base.total_cap_euros,
    )


class ExecutionStateMachine:
    """Crash-safe, deterministic 2-leg execution state machine backed by ``ExecutionJournal``."""

    def __init__(self, journal: ExecutionJournal, execution_id: str) -> None:
        self.journal = journal
        self.execution_id = execution_id
        self._record: ExecutionRecord = journal.get_execution(execution_id)

    def refresh(self) -> ExecutionRecord:
        self._record = self.journal.get_execution(self.execution_id)
        return self._record

    @property
    def record(self) -> ExecutionRecord:
        return self._record

    @property
    def state(self) -> ExecutionState:
        return self._record.state

    @property
    def snapshot(self) -> dict[str, Any]:
        return self._record.snapshot

    @property
    def runtime(self) -> dict[str, Any]:
        return self._record.runtime

    @property
    def policy(self) -> ExecutionPolicy:
        return ExecutionPolicy(**self._record.snapshot["policy"])

    @property
    def ordered_legs(self) -> tuple[LegQuote, LegQuote]:
        legs = self._record.snapshot["ordered_legs"]
        return (_coerce_leg_quote(legs[0]), _coerce_leg_quote(legs[1]))

    @property
    def leg1(self) -> LegQuote:
        return self.ordered_legs[0]

    @property
    def leg2(self) -> LegQuote:
        return self.ordered_legs[1]

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    @classmethod
    def plan(
        cls,
        journal: ExecutionJournal,
        command_id: str,
        execution_id: str,
        *,
        legs: Sequence[LegQuote | Mapping[str, Any]],
        policy: ExecutionPolicy | Mapping[str, Any] | None = None,
        now_ts: float,
        anchor_euros: int | None = None,
        event: EventIdentity | Mapping[str, Any] | None = None,
        detected_at: float | None = None,
        roi_pct: float | None = None,
        settlement_completed: str | None = "verified",
        settlement_status: str | None = None,
        identity_verified: bool = True,
        is_live: bool = False,
        crash_hook: Callable[[str], None] | None = None,
    ) -> ExecutionStateMachine:
        """Create a PLANNED execution with deterministic R16 storno leg ordering."""
        if isinstance(legs, (str, bytes)) or len(legs) != 2:
            raise ValueError("ExecutionStateMachine requires exactly 2 legs")
        if not _is_finite_num(now_ts):
            raise ValueError(f"Invalid now_ts: {now_ts!r}")
        if detected_at is not None and not _is_finite_num(detected_at):
            raise ValueError(f"Invalid detected_at: {detected_at!r}")

        pol = _coerce_policy(policy)
        coerced_legs = [_coerce_leg_quote(l) for l in legs]
        for idx, lg in enumerate(coerced_legs):
            if parse_price(lg.price) is None:
                raise ValueError(f"Invalid price on leg[{idx}]: {lg.price!r}")

        ordered: tuple[OrderedLeg, ...] = select_leg_order(coerced_legs)
        leg1_q = ordered[0].leg
        leg2_q = ordered[1].leg

        cap = caps_whole(pol)
        anchor = _select_initial_anchor_euros(leg1_q.price, leg2_q.price, cap, anchor_euros)
        s1_cents, s2_cents = fit_suggested(0, anchor, (leg1_q.price, leg2_q.price), cap)
        w_cents = worst_net_cents(s1_cents, leg1_q.price, s2_cents, leg2_q.price)

        leg1_dict = _leg_to_dict(leg1_q)
        leg2_dict = _leg_to_dict(leg2_q)
        ev_dict = _event_to_dict(event)

        snapshot = {
            "execution_id": execution_id,
            "policy": asdict(pol),
            "ordered_legs": [leg1_dict, leg2_dict],
            "leg_order_meta": [
                {
                    "order": ol.order,
                    "original_index": ol.original_index,
                    "bookmaker": ol.bookmaker,
                    "canonical_bookmaker": ol.canonical_bookmaker,
                    "rank": ol.rule.rank,
                    "effective_rank": ol.effective_rank,
                    "is_verified_online_cancellable": ol.is_verified_online_cancellable,
                    "instruction": ol.instruction,
                }
                for ol in ordered
            ],
            "event": ev_dict,
            "detected_at": float(detected_at) if detected_at is not None else None,
            "roi_pct": float(roi_pct) if roi_pct is not None else None,
            "settlement_completed": settlement_completed,
            "settlement_status": settlement_status,
            "identity_verified": bool(identity_verified),
            "is_live": bool(is_live),
            "planned_leg1_cents": s1_cents,
            "planned_leg2_cents": s2_cents,
            "planned_worst_net_cents": w_cents,
        }
        runtime = {
            "planned_leg1_cents": s1_cents,
            "planned_leg2_cents": s2_cents,
            "planned_worst_net_cents": w_cents,
            "leg1_bookmaker": ordered[0].canonical_bookmaker,
            "leg2_bookmaker": ordered[1].canonical_bookmaker,
            "leg1_submitted_at": None,
            "leg1_accepted_cents": None,
            "leg1_accepted_odds": None,
            "leg1_accepted_at": None,
            "leg1_ticket_id": None,
            "leg2_recalc_cents": None,
            "leg2_recalc_price": None,
            "leg2_recalc_confirmed_at": None,
            "leg2_recalc_worst_net_cents": None,
            "leg2_submitted_at": None,
            "leg2_accepted_cents": None,
            "leg2_accepted_odds": None,
            "leg2_accepted_at": None,
            "leg2_ticket_id": None,
            "storno_submitted_at": None,
            "cancellation_proof": None,
            "ledger_refund_confirmation": None,
            "terminal_reason": None,
        }
        payload = {
            "action": "plan",
            "execution_id": execution_id,
            "ordered_legs": [leg1_dict, leg2_dict],
            "policy": snapshot["policy"],
            "planned_leg1_cents": s1_cents,
            "planned_leg2_cents": s2_cents,
            "detected_at": snapshot["detected_at"],
            "roi_pct": snapshot["roi_pct"],
            "settlement_completed": settlement_completed,
            "settlement_status": settlement_status,
            "identity_verified": bool(identity_verified),
            "is_live": bool(is_live),
            "event": ev_dict,
        }
        journal.create_execution(
            command_id,
            execution_id,
            initial_state=ExecutionState.PLANNED,
            snapshot=snapshot,
            runtime=runtime,
            payload=payload,
            recorded_at=now_ts,
            crash_hook=crash_hook,
        )
        return cls(journal, execution_id)

    @classmethod
    def recover(
        cls,
        journal: ExecutionJournal,
        execution_id: str,
        *,
        now_ts: float | None = None,
    ) -> tuple[ExecutionStateMachine, RecoveredExecution]:
        """Recover execution state from SQLite journal (converting in-flight submits to *_UNCERTAIN)."""
        rec = recover_execution(journal, execution_id, now_ts=now_ts)
        return cls(journal, execution_id), rec

    def _assert_not_uncertain_for_submit(self) -> None:
        if self.state in UNCERTAIN_STATES:
            raise UncertainOutcomeRetryForbiddenError(
                f"Execution {self.execution_id!r} is in {self.state.value}; "
                "automatic retry/resubmit is forbidden — use reconcile_* or manual intervention"
            )

    def evaluate_pre_submit(
        self,
        now_ts: float,
        *,
        accepted_tickets: Sequence[AcceptedTicketRecord] = (),
        open_exposures: Sequence[OpenExposure] = (),
        detected_at: float | None = None,
        roi_pct: float | None = None,
        review_approved: bool = False,
    ) -> tuple[PolicyEvaluation, int | None]:
        """Evaluate R16 policy, freshness, settlement, and worst_net > 0 before Leg 1 submit."""
        snap = self.snapshot
        rt = self.runtime
        pol = self.policy
        l1, l2 = self.ordered_legs
        s1 = int(rt["planned_leg1_cents"])
        s2 = int(rt["planned_leg2_cents"])
        eff_detected = snap["detected_at"] if detected_at is None else detected_at
        eff_roi = snap["roi_pct"] if roi_pct is None else roi_pct
        eval_res = evaluate_policy(
            pol,
            (l1, l2),
            now_ts,
            stakes_cents=(s1, s2),
            accepted_leg_indices=frozenset(),
            current_op_id=self.execution_id,
            event=snap["event"],
            accepted_tickets=accepted_tickets,
            open_exposures=open_exposures,
            detected_at=eff_detected,
            roi_pct=eff_roi,
            settlement_completed=snap["settlement_completed"],
            settlement_status=snap["settlement_status"],
            identity_verified=bool(snap["identity_verified"]),
            is_live=bool(snap["is_live"]),
            review_approved=review_approved,
        )
        w = worst_net_cents(s1, l1.price, s2, l2.price)
        return eval_res, w

    def abort(
        self,
        command_id: str,
        now_ts: float,
        *,
        reason: str = "aborted",
        details: Mapping[str, Any] | None = None,
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Transition PLANNED or LEG1_REJECTED cleanly to terminal ABORTED."""
        payload = {"action": "abort", "reason": reason, "details": dict(details or {})}
        replay = self.journal.replay_if_committed(command_id, {"ABORT"}, self.execution_id, payload)
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        def _upd(rt: dict[str, Any]) -> dict[str, Any]:
            rt["terminal_reason"] = reason
            return rt

        res = self.journal.record_transition(
            command_id,
            self.execution_id,
            command_kind="ABORT",
            allowed_from={ExecutionState.PLANNED, ExecutionState.LEG1_REJECTED},
            to_state=ExecutionState.ABORTED,
            event_type="EXECUTION_ABORTED",
            payload=payload,
            runtime_updater=_upd,
            result_builder=lambda st, rt: {"state": st.value, "reason": reason},
            recorded_at=now_ts,
            crash_hook=crash_hook,
        )
        self.refresh()
        return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)

    def begin_leg1_submit(
        self,
        command_id: str,
        now_ts: float,
        *,
        accepted_tickets: Sequence[AcceptedTicketRecord] = (),
        open_exposures: Sequence[OpenExposure] = (),
        detected_at: float | None = None,
        roi_pct: float | None = None,
        review_approved: bool = False,
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Gate pre-submit invariants and persist durable LEG1 intent BEFORE external submit."""
        rt = self.runtime
        req_payload = {
            "action": "begin_leg1_submit",
            "now_ts": float(now_ts),
            "leg1_bookmaker": rt["leg1_bookmaker"],
            "planned_leg1_cents": int(rt["planned_leg1_cents"]),
            "planned_leg2_cents": int(rt["planned_leg2_cents"]),
            "detected_at": detected_at,
            "roi_pct": roi_pct,
            "review_approved": bool(review_approved),
        }
        replay = self.journal.replay_if_committed(
            command_id,
            {"LEG1_PRE_SUBMIT_INTENT", "PRE_SUBMIT_ABORT"},
            self.execution_id,
            req_payload,
        )
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        self._assert_not_uncertain_for_submit()
        if self.state != ExecutionState.PLANNED:
            raise InvalidStateTransitionError(
                f"Cannot begin_leg1_submit from state {self.state.value}"
            )

        eval_res, w = self.evaluate_pre_submit(
            now_ts,
            accepted_tickets=accepted_tickets,
            open_exposures=open_exposures,
            detected_at=detected_at,
            roi_pct=roi_pct,
            review_approved=review_approved,
        )
        if not eval_res.allowed or w is None or w <= 0:
            reasons = list(eval_res.block_codes)
            if w is None or w <= 0:
                reasons.append("non_positive_worst_net")

            def _upd_abort(r: dict[str, Any]) -> dict[str, Any]:
                r["terminal_reason"] = ",".join(reasons)
                r["pre_submit_blocks"] = reasons
                return r

            res = self.journal.record_transition(
                command_id,
                self.execution_id,
                command_kind="PRE_SUBMIT_ABORT",
                allowed_from={ExecutionState.PLANNED},
                to_state=ExecutionState.ABORTED,
                event_type="PRE_SUBMIT_REJECTED",
                payload=req_payload,
                runtime_updater=_upd_abort,
                result_builder=lambda st, r: {"state": st.value, "blocks": reasons, "worst_net_cents": w},
                recorded_at=now_ts,
                crash_hook=crash_hook,
            )
            self.refresh()
            return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)

        l1 = self.leg1
        intent = IntentSpec(
            intent_id=f"{self.execution_id}:LEG1",
            phase="LEG1",
            bookmaker=rt["leg1_bookmaker"],
            stake_cents=int(rt["planned_leg1_cents"]),
            price=str(parse_price(l1.price)),
        )

        def _upd_sub(r: dict[str, Any]) -> dict[str, Any]:
            r["leg1_submitted_at"] = float(now_ts)
            return r

        res = self.journal.record_transition(
            command_id,
            self.execution_id,
            command_kind="LEG1_PRE_SUBMIT_INTENT",
            allowed_from={ExecutionState.PLANNED},
            to_state=ExecutionState.LEG1_SUBMITTING,
            event_type="LEG1_INTENT_RECORDED",
            payload=req_payload,
            runtime_updater=_upd_sub,
            intent_spec=intent,
            result_builder=lambda st, r: {
                "state": st.value,
                "intent_id": intent.intent_id,
                "stake_cents": intent.stake_cents,
                "bookmaker": intent.bookmaker,
            },
            recorded_at=now_ts,
            crash_hook=crash_hook,
        )
        self.refresh()
        return TransitionOutcome(self.execution_id, res.state, res.seq, False, True, res.result)

    def retry_leg1(self, *args: Any, **kwargs: Any) -> TransitionOutcome:
        """Explicitly forbidden retry entrypoint on LEG1_UNCERTAIN."""
        self._assert_not_uncertain_for_submit()
        raise InvalidStateTransitionError(f"Retry not allowed in state {self.state.value}")

    def retry_leg2(self, *args: Any, **kwargs: Any) -> TransitionOutcome:
        """Explicitly forbidden retry entrypoint on LEG2_UNCERTAIN."""
        self._assert_not_uncertain_for_submit()
        raise InvalidStateTransitionError(f"Retry not allowed in state {self.state.value}")

    def retry_storno(self, *args: Any, **kwargs: Any) -> TransitionOutcome:
        """Explicitly forbidden retry entrypoint on STORNO_UNCERTAIN."""
        self._assert_not_uncertain_for_submit()
        raise InvalidStateTransitionError(f"Retry not allowed in state {self.state.value}")

    def confirm_leg1(
        self,
        command_id: str,
        now_ts: float,
        *,
        ticket_id: str,
        accepted_cents: int,
        accepted_odds: Any,
        accepted_at: float,
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Record full Leg 1 acceptance: LEG1_SUBMITTING -> LEG1_CONFIRMED."""
        d_odds = parse_price(accepted_odds)
        if not isinstance(ticket_id, str) or not ticket_id.strip():
            raise ValueError("ticket_id must be non-empty")
        if not _is_strict_int(accepted_cents) or accepted_cents <= 0:
            raise ValueError("accepted_cents must be a positive integer")
        if d_odds is None:
            raise ValueError(f"Invalid accepted_odds: {accepted_odds!r}")
        if not _is_finite_num(accepted_at):
            raise ValueError("accepted_at must be finite")

        payload = {
            "action": "confirm_leg1",
            "ticket_id": ticket_id.strip(),
            "accepted_cents": accepted_cents,
            "accepted_odds": str(d_odds),
            "accepted_at": float(accepted_at),
        }
        replay = self.journal.replay_if_committed(command_id, {"LEG1_CONFIRM"}, self.execution_id, payload)
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        planned = int(self.runtime["planned_leg1_cents"])
        if accepted_cents < planned:
            raise ValueError("Use cap_leg1 when accepted_cents < planned_leg1_cents")
        if accepted_cents != planned:
            raise ValueError("accepted_cents cannot exceed planned_leg1_cents")
        sub_at = self.runtime.get("leg1_submitted_at")
        if sub_at is not None and float(accepted_at) < float(sub_at):
            raise ValueError("accepted_at cannot precede leg1_submitted_at")

        def _upd(r: dict[str, Any]) -> dict[str, Any]:
            r["leg1_ticket_id"] = ticket_id.strip()
            r["leg1_accepted_cents"] = accepted_cents
            r["leg1_accepted_odds"] = str(d_odds)
            r["leg1_accepted_at"] = float(accepted_at)
            return r

        res = self.journal.record_transition(
            command_id,
            self.execution_id,
            command_kind="LEG1_CONFIRM",
            allowed_from={ExecutionState.LEG1_SUBMITTING},
            to_state=ExecutionState.LEG1_CONFIRMED,
            event_type="LEG1_CONFIRMED",
            payload=payload,
            runtime_updater=_upd,
            intent_status_update=("LEG1", "CONFIRMED"),
            result_builder=lambda st, r: {
                "state": st.value,
                "ticket_id": r["leg1_ticket_id"],
                "accepted_cents": r["leg1_accepted_cents"],
                "accepted_odds": r["leg1_accepted_odds"],
            },
            recorded_at=now_ts,
            crash_hook=crash_hook,
        )
        self.refresh()
        return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)

    def cap_leg1(
        self,
        command_id: str,
        now_ts: float,
        *,
        ticket_id: str,
        accepted_cents: int,
        accepted_odds: Any,
        accepted_at: float,
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Record partial/capped Leg 1 acceptance, preserving exact reduced cents."""
        d_odds = parse_price(accepted_odds)
        if not isinstance(ticket_id, str) or not ticket_id.strip():
            raise ValueError("ticket_id must be non-empty")
        if not _is_strict_int(accepted_cents) or accepted_cents <= 0:
            raise ValueError("accepted_cents must be a positive integer")
        if d_odds is None:
            raise ValueError(f"Invalid accepted_odds: {accepted_odds!r}")
        if not _is_finite_num(accepted_at):
            raise ValueError("accepted_at must be finite")

        payload = {
            "action": "cap_leg1",
            "ticket_id": ticket_id.strip(),
            "accepted_cents": accepted_cents,
            "accepted_odds": str(d_odds),
            "accepted_at": float(accepted_at),
        }
        replay = self.journal.replay_if_committed(command_id, {"LEG1_CAP"}, self.execution_id, payload)
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        planned = int(self.runtime["planned_leg1_cents"])
        if accepted_cents >= planned:
            raise ValueError("cap_leg1 requires 0 < accepted_cents < planned_leg1_cents")
        sub_at = self.runtime.get("leg1_submitted_at")
        if sub_at is not None and float(accepted_at) < float(sub_at):
            raise ValueError("accepted_at cannot precede leg1_submitted_at")

        def _upd(r: dict[str, Any]) -> dict[str, Any]:
            r["leg1_ticket_id"] = ticket_id.strip()
            r["leg1_accepted_cents"] = accepted_cents
            r["leg1_accepted_odds"] = str(d_odds)
            r["leg1_accepted_at"] = float(accepted_at)
            return r

        res = self.journal.record_transition(
            command_id,
            self.execution_id,
            command_kind="LEG1_CAP",
            allowed_from={ExecutionState.LEG1_SUBMITTING},
            to_state=ExecutionState.LEG1_CAPPED,
            event_type="LEG1_CAPPED",
            payload=payload,
            runtime_updater=_upd,
            intent_status_update=("LEG1", "CAPPED"),
            result_builder=lambda st, r: {
                "state": st.value,
                "ticket_id": r["leg1_ticket_id"],
                "accepted_cents": r["leg1_accepted_cents"],
                "accepted_odds": r["leg1_accepted_odds"],
            },
            recorded_at=now_ts,
            crash_hook=crash_hook,
        )
        self.refresh()
        return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)

    def reject_leg1(
        self,
        command_id: str,
        now_ts: float,
        *,
        reason: str = "provider_rejected",
        auto_abort: bool = False,
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Record clean Leg 1 rejection: LEG1_SUBMITTING -> LEG1_REJECTED (optionally -> ABORTED)."""
        payload = {"action": "reject_leg1", "reason": reason, "auto_abort": bool(auto_abort)}
        replay = self.journal.replay_if_committed(command_id, {"LEG1_REJECT"}, self.execution_id, payload)
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        def _upd(r: dict[str, Any]) -> dict[str, Any]:
            r["leg1_reject_reason"] = reason
            return r

        res = self.journal.record_transition(
            command_id,
            self.execution_id,
            command_kind="LEG1_REJECT",
            allowed_from={ExecutionState.LEG1_SUBMITTING},
            to_state=ExecutionState.LEG1_REJECTED,
            event_type="LEG1_REJECTED",
            payload=payload,
            runtime_updater=_upd,
            intent_status_update=("LEG1", "REJECTED"),
            result_builder=lambda st, r: {"state": st.value, "reason": reason},
            recorded_at=now_ts,
            crash_hook=None if auto_abort else crash_hook,
        )
        self.refresh()
        if auto_abort:
            return self.abort(f"{command_id}:abort", now_ts, reason=reason, crash_hook=crash_hook)
        return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)

    def mark_leg1_uncertain(
        self,
        command_id: str,
        now_ts: float,
        *,
        reason: str = "timeout",
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Record uncertain Leg 1 outcome: LEG1_SUBMITTING -> LEG1_UNCERTAIN."""
        payload = {"action": "mark_leg1_uncertain", "reason": reason}
        replay = self.journal.replay_if_committed(command_id, {"LEG1_UNCERTAIN"}, self.execution_id, payload)
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        def _upd(r: dict[str, Any]) -> dict[str, Any]:
            r["uncertain_phase"] = "LEG1"
            r["uncertain_reason"] = reason
            return r

        res = self.journal.record_transition(
            command_id,
            self.execution_id,
            command_kind="LEG1_UNCERTAIN",
            allowed_from={ExecutionState.LEG1_SUBMITTING},
            to_state=ExecutionState.LEG1_UNCERTAIN,
            event_type="LEG1_UNCERTAIN",
            payload=payload,
            runtime_updater=_upd,
            intent_status_update=("LEG1", "UNCERTAIN"),
            result_builder=lambda st, r: {"state": st.value, "reason": reason},
            recorded_at=now_ts,
            crash_hook=crash_hook,
        )
        self.refresh()
        return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)

    def reconcile_leg1(
        self,
        command_id: str,
        now_ts: float,
        *,
        outcome: str,
        proof: ProviderOutcomeProof | None = None,
        accepted_cents: int | None = None,
        accepted_odds: Any = None,
        accepted_at: float | None = None,
        reason: str = "",
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Explicitly reconcile LEG1_UNCERTAIN with definitive provider proof or escalate."""
        if outcome not in ("confirmed", "capped", "rejected", "manual"):
            raise ValueError(f"Invalid reconcile_leg1 outcome: {outcome!r}")
        payload = {
            "action": "reconcile_leg1",
            "outcome": outcome,
            "proof": proof,
            "accepted_cents": accepted_cents,
            "accepted_odds": str(parse_price(accepted_odds)) if accepted_odds is not None and parse_price(accepted_odds) is not None else accepted_odds,
            "accepted_at": accepted_at,
            "reason": reason,
        }
        replay = self.journal.replay_if_committed(command_id, {"RECONCILE_LEG1"}, self.execution_id, payload)
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        if outcome == "manual":
            def _upd_man(r: dict[str, Any]) -> dict[str, Any]:
                r["terminal_reason"] = reason or "leg1_uncertain_escalated"
                return r

            res = self.journal.record_transition(
                command_id,
                self.execution_id,
                command_kind="RECONCILE_LEG1",
                allowed_from={ExecutionState.LEG1_UNCERTAIN},
                to_state=ExecutionState.MANUAL_INTERVENTION_REQUIRED,
                event_type="LEG1_ESCALATED_MANUAL",
                payload=payload,
                runtime_updater=_upd_man,
                intent_status_update=("LEG1", "MANUAL"),
                recorded_at=now_ts,
                crash_hook=crash_hook,
            )
            self.refresh()
            return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)

        if not isinstance(proof, ProviderOutcomeProof):
            raise ExecutionError("reconcile_leg1 requires definitive ProviderOutcomeProof")
        if canonical_bookmaker(proof.bookmaker) != self.runtime["leg1_bookmaker"]:
            raise ExecutionError("ProviderOutcomeProof.bookmaker does not match Leg 1")

        if outcome == "rejected":
            def _upd_rej(r: dict[str, Any]) -> dict[str, Any]:
                r["leg1_reject_reason"] = reason or "reconciled_rejected"
                return r

            res = self.journal.record_transition(
                command_id,
                self.execution_id,
                command_kind="RECONCILE_LEG1",
                allowed_from={ExecutionState.LEG1_UNCERTAIN},
                to_state=ExecutionState.LEG1_REJECTED,
                event_type="LEG1_RECONCILED_REJECTED",
                payload=payload,
                runtime_updater=_upd_rej,
                intent_status_update=("LEG1", "RECONCILED"),
                recorded_at=now_ts,
                crash_hook=crash_hook,
            )
            self.refresh()
            return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)

        if not proof.ticket_id or not proof.ticket_id.strip():
            raise ExecutionError("ProviderOutcomeProof.ticket_id required for confirmed/capped Leg 1")
        d_odds = parse_price(accepted_odds)
        if d_odds is None or not _is_strict_int(accepted_cents) or accepted_cents <= 0 or not _is_finite_num(accepted_at):
            raise ValueError("reconcile_leg1 confirmed/capped requires valid accepted_cents, accepted_odds, accepted_at")
        planned = int(self.runtime["planned_leg1_cents"])
        if outcome == "confirmed" and accepted_cents != planned:
            raise ValueError("confirmed reconcile requires accepted_cents == planned_leg1_cents")
        if outcome == "capped" and not (0 < accepted_cents < planned):
            raise ValueError("capped reconcile requires 0 < accepted_cents < planned_leg1_cents")
        to_st = ExecutionState.LEG1_CONFIRMED if outcome == "confirmed" else ExecutionState.LEG1_CAPPED

        def _upd_acc(r: dict[str, Any]) -> dict[str, Any]:
            r["leg1_ticket_id"] = proof.ticket_id.strip() if proof.ticket_id else None
            r["leg1_accepted_cents"] = accepted_cents
            r["leg1_accepted_odds"] = str(d_odds)
            r["leg1_accepted_at"] = float(accepted_at)
            return r

        res = self.journal.record_transition(
            command_id,
            self.execution_id,
            command_kind="RECONCILE_LEG1",
            allowed_from={ExecutionState.LEG1_UNCERTAIN},
            to_state=to_st,
            event_type=f"LEG1_RECONCILED_{outcome.upper()}",
            payload=payload,
            runtime_updater=_upd_acc,
            intent_status_update=("LEG1", "RECONCILED"),
            recorded_at=now_ts,
            crash_hook=crash_hook,
        )
        self.refresh()
        return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)

    def enter_leg2_recalc(
        self,
        command_id: str,
        now_ts: float,
        *,
        leg2_quote: LegQuote | Mapping[str, Any] | None = None,
        daily_turnover_remaining_cents: int | None = None,
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Transition LEG1_CONFIRMED/LEG1_CAPPED -> LEG2_RECALC using exact fixed Leg 1 cents."""
        l2_q = _coerce_leg_quote(leg2_quote) if leg2_quote is not None else self.leg2
        if canonical_bookmaker(l2_q.bookmaker) != self.runtime["leg2_bookmaker"]:
            raise ValueError("leg2_quote bookmaker does not match planned Leg 2 bookmaker")
        d_l2 = parse_price(l2_q.price)
        if d_l2 is None:
            raise ValueError(f"Invalid leg2 price: {l2_q.price!r}")

        payload = {
            "action": "enter_leg2_recalc",
            "leg2_quote": _leg_to_dict(l2_q),
            "daily_turnover_remaining_cents": daily_turnover_remaining_cents,
        }
        replay = self.journal.replay_if_committed(command_id, {"LEG2_RECALC"}, self.execution_id, payload)
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        rt = self.runtime
        leg1_cents = rt.get("leg1_accepted_cents")
        leg1_odds = rt.get("leg1_accepted_odds")
        if not _is_strict_int(leg1_cents) or leg1_cents <= 0 or parse_price(leg1_odds) is None:
            raise InvalidStateTransitionError("Leg 1 accepted cents/odds missing before LEG2_RECALC")

        cap = _cap_for_leg2(self.policy, daily_turnover_remaining_cents)
        s1, s2 = fit_fixed(0, leg1_cents, (leg1_odds, d_l2), cap)
        w = worst_net_cents(s1, leg1_odds, s2, d_l2)

        def _upd(r: dict[str, Any]) -> dict[str, Any]:
            assert s1 == leg1_cents
            r["leg2_recalc_cents"] = s2
            r["leg2_recalc_price"] = str(d_l2)
            r["leg2_recalc_confirmed_at"] = l2_q.confirmed_at
            r["leg2_recalc_worst_net_cents"] = w
            r["leg2_recalc_quote"] = _leg_to_dict(l2_q)
            return r

        res = self.journal.record_transition(
            command_id,
            self.execution_id,
            command_kind="LEG2_RECALC",
            allowed_from={ExecutionState.LEG1_CONFIRMED, ExecutionState.LEG1_CAPPED},
            to_state=ExecutionState.LEG2_RECALC,
            event_type="LEG2_RECALCULATED",
            payload=payload,
            runtime_updater=_upd,
            result_builder=lambda st, r: {
                "state": st.value,
                "leg1_accepted_cents": leg1_cents,
                "leg2_recalc_cents": s2,
                "leg2_recalc_price": str(d_l2),
                "worst_net_cents": w,
            },
            recorded_at=now_ts,
            crash_hook=crash_hook,
        )
        self.refresh()
        return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)

    def evaluate_and_begin_leg2_submit(
        self,
        command_id: str,
        now_ts: float,
        *,
        leg2_quote: LegQuote | Mapping[str, Any] | None = None,
        accepted_tickets: Sequence[AcceptedTicketRecord] = (),
        open_exposures: Sequence[OpenExposure] = (),
        detected_at: float | None = None,
        roi_pct: float | None = None,
        review_approved: bool = False,
        daily_turnover_remaining_cents: int | None = None,
        storno_activated: bool | None = None,
        ticket_storno_deadline_at: float | None = None,
        storno_safety_margin_sec: float | None = None,
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Gate LEG2_RECALC -> LEG2_SUBMITTING vs LEG2_REJECTED_STORNO_NEEDED.

        Advances to ``LEG2_SUBMITTING`` ONLY if ``worst_net_cents > 0``, within
        caps/freshness/policy, and within Leg 1's active storno window.
        """
        rt = self.runtime
        snap = self.snapshot
        pol = self.policy

        l2_q: LegQuote
        if leg2_quote is not None:
            l2_q = _coerce_leg_quote(leg2_quote)
        elif rt.get("leg2_recalc_quote") is not None:
            l2_q = _coerce_leg_quote(rt["leg2_recalc_quote"])
        else:
            l2_q = self.leg2

        if canonical_bookmaker(l2_q.bookmaker) != rt["leg2_bookmaker"]:
            raise ValueError("leg2_quote bookmaker does not match Leg 2")

        req_payload = {
            "action": "begin_leg2_submit",
            "now_ts": float(now_ts),
            "leg2_quote": _leg_to_dict(l2_q),
            "detected_at": detected_at,
            "roi_pct": roi_pct,
            "review_approved": bool(review_approved),
            "daily_turnover_remaining_cents": daily_turnover_remaining_cents,
        }
        replay = self.journal.replay_if_committed(
            command_id,
            {"LEG2_PRE_SUBMIT_INTENT", "LEG2_RECALC_REJECT"},
            self.execution_id,
            req_payload,
        )
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        self._assert_not_uncertain_for_submit()
        if self.state != ExecutionState.LEG2_RECALC:
            raise InvalidStateTransitionError(
                f"Cannot evaluate_and_begin_leg2_submit from state {self.state.value}"
            )

        leg1_cents = int(rt["leg1_accepted_cents"])
        leg1_odds = rt["leg1_accepted_odds"]
        leg1_accepted_at = float(rt["leg1_accepted_at"])
        l1 = LegQuote(
            bookmaker=self.leg1.bookmaker,
            price=leg1_odds,
            outcome=self.leg1.outcome,
            fixture=self.leg1.fixture,
            market_id=self.leg1.market_id,
            selection_id=self.leg1.selection_id,
            confirmed_at=leg1_accepted_at,
            status="open",
            currency="EUR",
            semantics=self.leg1.semantics,
            event_start_at=self.leg1.event_start_at,
            is_live=self.leg1.is_live,
            storno_verified=self.leg1.storno_verified,
            storno_activated=self.leg1.storno_activated if storno_activated is None else storno_activated,
            ticket_storno_deadline_at=(
                self.leg1.ticket_storno_deadline_at
                if ticket_storno_deadline_at is None
                else ticket_storno_deadline_at
            ),
        )

        cap = _cap_for_leg2(pol, daily_turnover_remaining_cents)
        d_l2 = parse_price(l2_q.price)
        reasons: list[str] = []
        s2 = 0
        w: int | None = None

        if d_l2 is None:
            reasons.append("invalid_leg2_price")
        else:
            s1, s2 = fit_fixed(0, leg1_cents, (leg1_odds, d_l2), cap)
            w = worst_net_cents(s1, leg1_odds, s2, d_l2)
            if s2 <= 0 or s2 % 100 != 0:
                reasons.append("no_valid_whole_euro_leg2")
            if is_over_cap_fixed((s1, s2), cap):
                reasons.append("over_cap_fixed")
            if w is None or w <= 0:
                reasons.append("non_positive_worst_net")

            eff_detected = snap["detected_at"] if detected_at is None else detected_at
            # When evaluating fresh Leg 2 odds, re-compute ROI from (leg1_odds, d_l2) unless explicitly overridden.
            eff_roi = roi_pct
            eval_res = evaluate_policy(
                pol,
                (l1, l2_q),
                now_ts,
                stakes_cents=(s1, max(1, s2)),
                accepted_leg_indices=frozenset({0}),
                current_op_id=self.execution_id,
                event=snap["event"],
                accepted_tickets=accepted_tickets,
                open_exposures=open_exposures,
                detected_at=eff_detected,
                roi_pct=eff_roi,
                settlement_completed=snap["settlement_completed"],
                settlement_status=snap["settlement_status"],
                identity_verified=bool(snap["identity_verified"]),
                is_live=bool(snap["is_live"]),
                review_approved=review_approved,
            )
            reasons.extend(eval_res.block_codes)

        if pol.enforce_storno_window_before_leg2:
            margin = pol.storno_safety_margin_sec if storno_safety_margin_sec is None else storno_safety_margin_sec
            sw = evaluate_storno_window(
                l1.bookmaker,
                leg1_accepted_at,
                now_ts,
                event_start_at=l1.event_start_at,
                is_live=bool(snap["is_live"]) or l1.is_live,
                storno_activated=l1.storno_activated,
                ticket_deadline_at=l1.ticket_storno_deadline_at,
                safety_margin_sec=margin,
            )
            if not sw.eligible:
                reasons.append(sw.reason or "storno_window_unavailable")

        if reasons:
            def _upd_rej(r: dict[str, Any]) -> dict[str, Any]:
                r["leg2_recalc_cents"] = s2
                r["leg2_recalc_price"] = str(d_l2) if d_l2 is not None else str(l2_q.price)
                r["leg2_recalc_worst_net_cents"] = w
                r["leg2_reject_reasons"] = list(dict.fromkeys(reasons))
                return r

            uniq = list(dict.fromkeys(reasons))
            res = self.journal.record_transition(
                command_id,
                self.execution_id,
                command_kind="LEG2_RECALC_REJECT",
                allowed_from={ExecutionState.LEG2_RECALC},
                to_state=ExecutionState.LEG2_REJECTED_STORNO_NEEDED,
                event_type="LEG2_RECALC_REJECTED_STORNO_NEEDED",
                payload=req_payload,
                runtime_updater=_upd_rej,
                result_builder=lambda st, r: {"state": st.value, "reasons": uniq, "worst_net_cents": w},
                recorded_at=now_ts,
                crash_hook=crash_hook,
            )
            self.refresh()
            return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)

        intent = IntentSpec(
            intent_id=f"{self.execution_id}:LEG2",
            phase="LEG2",
            bookmaker=rt["leg2_bookmaker"],
            stake_cents=s2,
            price=str(d_l2),
        )

        def _upd_sub(r: dict[str, Any]) -> dict[str, Any]:
            r["leg2_recalc_cents"] = s2
            r["leg2_recalc_price"] = str(d_l2)
            r["leg2_recalc_confirmed_at"] = l2_q.confirmed_at
            r["leg2_recalc_worst_net_cents"] = w
            r["leg2_submitted_at"] = float(now_ts)
            return r

        res = self.journal.record_transition(
            command_id,
            self.execution_id,
            command_kind="LEG2_PRE_SUBMIT_INTENT",
            allowed_from={ExecutionState.LEG2_RECALC},
            to_state=ExecutionState.LEG2_SUBMITTING,
            event_type="LEG2_INTENT_RECORDED",
            payload=req_payload,
            runtime_updater=_upd_sub,
            intent_spec=intent,
            result_builder=lambda st, r: {
                "state": st.value,
                "intent_id": intent.intent_id,
                "stake_cents": s2,
                "price": str(d_l2),
                "worst_net_cents": w,
            },
            recorded_at=now_ts,
            crash_hook=crash_hook,
        )
        self.refresh()
        return TransitionOutcome(self.execution_id, res.state, res.seq, False, True, res.result)

    begin_leg2_submit = evaluate_and_begin_leg2_submit

    def confirm_leg2(
        self,
        command_id: str,
        now_ts: float,
        *,
        ticket_id: str,
        accepted_cents: int,
        accepted_odds: Any,
        accepted_at: float,
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Record Leg 2 acceptance -> HEDGED (or MANUAL_INTERVENTION_REQUIRED if partial/non-positive)."""
        d_odds = parse_price(accepted_odds)
        if not isinstance(ticket_id, str) or not ticket_id.strip():
            raise ValueError("ticket_id must be non-empty")
        if not _is_strict_int(accepted_cents) or accepted_cents <= 0:
            raise ValueError("accepted_cents must be positive integer")
        if d_odds is None:
            raise ValueError(f"Invalid accepted_odds: {accepted_odds!r}")
        if not _is_finite_num(accepted_at):
            raise ValueError("accepted_at must be finite")

        payload = {
            "action": "confirm_leg2",
            "ticket_id": ticket_id.strip(),
            "accepted_cents": accepted_cents,
            "accepted_odds": str(d_odds),
            "accepted_at": float(accepted_at),
        }
        replay = self.journal.replay_if_committed(command_id, {"LEG2_CONFIRM"}, self.execution_id, payload)
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        rt = self.runtime
        sub_at = rt.get("leg2_submitted_at")
        if sub_at is not None and float(accepted_at) < float(sub_at):
            raise ValueError("accepted_at cannot precede leg2_submitted_at")
        leg1_cents = int(rt["leg1_accepted_cents"])
        leg1_odds = rt["leg1_accepted_odds"]
        w = worst_net_cents(leg1_cents, leg1_odds, accepted_cents, d_odds)
        planned2 = int(rt["leg2_recalc_cents"])
        cap = caps_whole(self.policy)
        hedged_ok = (
            accepted_cents == planned2
            and not is_over_cap_fixed((leg1_cents, accepted_cents), cap)
            and w is not None
            and w > 0
        )
        to_st = ExecutionState.HEDGED if hedged_ok else ExecutionState.MANUAL_INTERVENTION_REQUIRED

        def _upd(r: dict[str, Any]) -> dict[str, Any]:
            r["leg2_ticket_id"] = ticket_id.strip()
            r["leg2_accepted_cents"] = accepted_cents
            r["leg2_accepted_odds"] = str(d_odds)
            r["leg2_accepted_at"] = float(accepted_at)
            r["final_worst_net_cents"] = w
            if not hedged_ok:
                r["terminal_reason"] = "leg2_partial_or_negative_worst_net"
            return r

        res = self.journal.record_transition(
            command_id,
            self.execution_id,
            command_kind="LEG2_CONFIRM",
            allowed_from={ExecutionState.LEG2_SUBMITTING},
            to_state=to_st,
            event_type="HEDGED" if hedged_ok else "LEG2_TERMS_UNHEDGED_MANUAL",
            payload=payload,
            runtime_updater=_upd,
            intent_status_update=("LEG2", "CONFIRMED" if hedged_ok else "MANUAL"),
            result_builder=lambda st, r: {
                "state": st.value,
                "ticket_id": r["leg2_ticket_id"],
                "accepted_cents": accepted_cents,
                "worst_net_cents": w,
            },
            recorded_at=now_ts,
            crash_hook=crash_hook,
        )
        self.refresh()
        return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)

    def reject_leg2(
        self,
        command_id: str,
        now_ts: float,
        *,
        reason: str = "provider_rejected",
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Record clean Leg 2 rejection -> LEG2_REJECTED_STORNO_NEEDED."""
        payload = {"action": "reject_leg2", "reason": reason}
        replay = self.journal.replay_if_committed(command_id, {"LEG2_REJECT"}, self.execution_id, payload)
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        def _upd(r: dict[str, Any]) -> dict[str, Any]:
            r["leg2_reject_reasons"] = [reason]
            return r

        res = self.journal.record_transition(
            command_id,
            self.execution_id,
            command_kind="LEG2_REJECT",
            allowed_from={ExecutionState.LEG2_SUBMITTING},
            to_state=ExecutionState.LEG2_REJECTED_STORNO_NEEDED,
            event_type="LEG2_REJECTED_STORNO_NEEDED",
            payload=payload,
            runtime_updater=_upd,
            intent_status_update=("LEG2", "REJECTED"),
            result_builder=lambda st, r: {"state": st.value, "reason": reason},
            recorded_at=now_ts,
            crash_hook=crash_hook,
        )
        self.refresh()
        return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)

    def mark_leg2_uncertain(
        self,
        command_id: str,
        now_ts: float,
        *,
        reason: str = "timeout",
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Record uncertain Leg 2 outcome: LEG2_SUBMITTING -> LEG2_UNCERTAIN."""
        payload = {"action": "mark_leg2_uncertain", "reason": reason}
        replay = self.journal.replay_if_committed(command_id, {"LEG2_UNCERTAIN"}, self.execution_id, payload)
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        def _upd(r: dict[str, Any]) -> dict[str, Any]:
            r["uncertain_phase"] = "LEG2"
            r["uncertain_reason"] = reason
            return r

        res = self.journal.record_transition(
            command_id,
            self.execution_id,
            command_kind="LEG2_UNCERTAIN",
            allowed_from={ExecutionState.LEG2_SUBMITTING},
            to_state=ExecutionState.LEG2_UNCERTAIN,
            event_type="LEG2_UNCERTAIN",
            payload=payload,
            runtime_updater=_upd,
            intent_status_update=("LEG2", "UNCERTAIN"),
            result_builder=lambda st, r: {"state": st.value, "reason": reason},
            recorded_at=now_ts,
            crash_hook=crash_hook,
        )
        self.refresh()
        return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)

    def reconcile_leg2(
        self,
        command_id: str,
        now_ts: float,
        *,
        outcome: str,
        proof: ProviderOutcomeProof | None = None,
        accepted_cents: int | None = None,
        accepted_odds: Any = None,
        accepted_at: float | None = None,
        reason: str = "",
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Reconcile LEG2_UNCERTAIN with definitive provider proof or escalate to manual."""
        if outcome not in ("confirmed", "rejected", "manual"):
            raise ValueError(f"Invalid reconcile_leg2 outcome: {outcome!r}")
        payload = {
            "action": "reconcile_leg2",
            "outcome": outcome,
            "proof": proof,
            "accepted_cents": accepted_cents,
            "accepted_odds": str(parse_price(accepted_odds)) if accepted_odds is not None and parse_price(accepted_odds) is not None else accepted_odds,
            "accepted_at": accepted_at,
            "reason": reason,
        }
        replay = self.journal.replay_if_committed(command_id, {"RECONCILE_LEG2"}, self.execution_id, payload)
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        if outcome == "manual":
            def _upd_man(r: dict[str, Any]) -> dict[str, Any]:
                r["terminal_reason"] = reason or "leg2_uncertain_escalated"
                return r

            res = self.journal.record_transition(
                command_id,
                self.execution_id,
                command_kind="RECONCILE_LEG2",
                allowed_from={ExecutionState.LEG2_UNCERTAIN},
                to_state=ExecutionState.MANUAL_INTERVENTION_REQUIRED,
                event_type="LEG2_ESCALATED_MANUAL",
                payload=payload,
                runtime_updater=_upd_man,
                intent_status_update=("LEG2", "MANUAL"),
                recorded_at=now_ts,
                crash_hook=crash_hook,
            )
            self.refresh()
            return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)

        if not isinstance(proof, ProviderOutcomeProof):
            raise ExecutionError("reconcile_leg2 requires definitive ProviderOutcomeProof")
        if canonical_bookmaker(proof.bookmaker) != self.runtime["leg2_bookmaker"]:
            raise ExecutionError("ProviderOutcomeProof.bookmaker does not match Leg 2")

        if outcome == "rejected":
            def _upd_rej(r: dict[str, Any]) -> dict[str, Any]:
                r["leg2_reject_reasons"] = [reason or "reconciled_rejected"]
                return r

            res = self.journal.record_transition(
                command_id,
                self.execution_id,
                command_kind="RECONCILE_LEG2",
                allowed_from={ExecutionState.LEG2_UNCERTAIN},
                to_state=ExecutionState.LEG2_REJECTED_STORNO_NEEDED,
                event_type="LEG2_RECONCILED_REJECTED",
                payload=payload,
                runtime_updater=_upd_rej,
                intent_status_update=("LEG2", "RECONCILED"),
                recorded_at=now_ts,
                crash_hook=crash_hook,
            )
            self.refresh()
            return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)

        if not proof.ticket_id or not proof.ticket_id.strip():
            raise ExecutionError("ProviderOutcomeProof.ticket_id required for confirmed Leg 2")
        d_odds = parse_price(accepted_odds)
        if d_odds is None or not _is_strict_int(accepted_cents) or accepted_cents <= 0 or not _is_finite_num(accepted_at):
            raise ValueError("reconcile_leg2 confirmed requires valid accepted_cents, accepted_odds, accepted_at")

        rt = self.runtime
        leg1_cents = int(rt["leg1_accepted_cents"])
        leg1_odds = rt["leg1_accepted_odds"]
        w = worst_net_cents(leg1_cents, leg1_odds, accepted_cents, d_odds)
        planned2 = int(rt["leg2_recalc_cents"])
        cap = caps_whole(self.policy)
        hedged_ok = (
            accepted_cents == planned2
            and not is_over_cap_fixed((leg1_cents, accepted_cents), cap)
            and w is not None
            and w > 0
        )
        to_st = ExecutionState.HEDGED if hedged_ok else ExecutionState.MANUAL_INTERVENTION_REQUIRED

        def _upd_acc(r: dict[str, Any]) -> dict[str, Any]:
            r["leg2_ticket_id"] = proof.ticket_id.strip() if proof.ticket_id else None
            r["leg2_accepted_cents"] = accepted_cents
            r["leg2_accepted_odds"] = str(d_odds)
            r["leg2_accepted_at"] = float(accepted_at)
            r["final_worst_net_cents"] = w
            if not hedged_ok:
                r["terminal_reason"] = "leg2_reconciled_terms_unhedged"
            return r

        res = self.journal.record_transition(
            command_id,
            self.execution_id,
            command_kind="RECONCILE_LEG2",
            allowed_from={ExecutionState.LEG2_UNCERTAIN},
            to_state=to_st,
            event_type="LEG2_RECONCILED_HEDGED" if hedged_ok else "LEG2_RECONCILED_MANUAL",
            payload=payload,
            runtime_updater=_upd_acc,
            intent_status_update=("LEG2", "RECONCILED" if hedged_ok else "MANUAL"),
            recorded_at=now_ts,
            crash_hook=crash_hook,
        )
        self.refresh()
        return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)

    def begin_storno(
        self,
        command_id: str,
        now_ts: float,
        *,
        storno_activated: bool | None = None,
        ticket_deadline_at: float | None = None,
        safety_margin_sec: float = 0.0,
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Transition LEG2_REJECTED_STORNO_NEEDED -> STORNO_SUBMITTING or MANUAL_INTERVENTION_REQUIRED."""
        if not _is_finite_num(now_ts):
            raise ValueError("now_ts must be finite")
        rt = self.runtime
        snap = self.snapshot
        l1 = self.leg1
        req_payload = {
            "action": "begin_storno",
            "now_ts": float(now_ts),
            "leg1_ticket_id": rt.get("leg1_ticket_id"),
            "leg1_bookmaker": rt.get("leg1_bookmaker"),
            "storno_activated": storno_activated,
            "ticket_deadline_at": ticket_deadline_at,
            "safety_margin_sec": float(safety_margin_sec),
        }
        replay = self.journal.replay_if_committed(
            command_id,
            {"STORNO_PRE_SUBMIT_INTENT", "STORNO_ESCALATE_MANUAL"},
            self.execution_id,
            req_payload,
        )
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        self._assert_not_uncertain_for_submit()
        if self.state != ExecutionState.LEG2_REJECTED_STORNO_NEEDED:
            raise InvalidStateTransitionError(
                f"Cannot begin_storno from state {self.state.value}"
            )

        leg1_accepted_at = rt.get("leg1_accepted_at")
        leg1_cents = rt.get("leg1_accepted_cents")
        leg1_ticket_id = rt.get("leg1_ticket_id")
        if leg1_accepted_at is None or leg1_cents is None or not leg1_ticket_id:
            raise InvalidStateTransitionError("Leg 1 acceptance details required before storno")

        sw = evaluate_storno_window(
            l1.bookmaker,
            float(leg1_accepted_at),
            float(now_ts),
            event_start_at=l1.event_start_at,
            is_live=bool(snap["is_live"]) or l1.is_live,
            storno_activated=l1.storno_activated if storno_activated is None else storno_activated,
            ticket_deadline_at=l1.ticket_storno_deadline_at if ticket_deadline_at is None else ticket_deadline_at,
            safety_margin_sec=safety_margin_sec,
        )
        if not sw.eligible or not l1.storno_verified:
            reason = sw.reason or "storno_unverified"

            def _upd_man(r: dict[str, Any]) -> dict[str, Any]:
                r["terminal_reason"] = reason
                return r

            res = self.journal.record_transition(
                command_id,
                self.execution_id,
                command_kind="STORNO_ESCALATE_MANUAL",
                allowed_from={ExecutionState.LEG2_REJECTED_STORNO_NEEDED},
                to_state=ExecutionState.MANUAL_INTERVENTION_REQUIRED,
                event_type="STORNO_UNAVAILABLE_MANUAL",
                payload=req_payload,
                runtime_updater=_upd_man,
                result_builder=lambda st, r: {"state": st.value, "reason": reason},
                recorded_at=now_ts,
                crash_hook=crash_hook,
            )
            self.refresh()
            return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)

        intent = IntentSpec(
            intent_id=f"{self.execution_id}:STORNO",
            phase="STORNO",
            bookmaker=rt["leg1_bookmaker"],
            stake_cents=int(leg1_cents),
            price=rt.get("leg1_accepted_odds"),
        )

        def _upd_sub(r: dict[str, Any]) -> dict[str, Any]:
            r["storno_submitted_at"] = float(now_ts)
            return r

        res = self.journal.record_transition(
            command_id,
            self.execution_id,
            command_kind="STORNO_PRE_SUBMIT_INTENT",
            allowed_from={ExecutionState.LEG2_REJECTED_STORNO_NEEDED},
            to_state=ExecutionState.STORNO_SUBMITTING,
            event_type="STORNO_INTENT_RECORDED",
            payload=req_payload,
            runtime_updater=_upd_sub,
            intent_spec=intent,
            result_builder=lambda st, r: {
                "state": st.value,
                "intent_id": intent.intent_id,
                "ticket_id": leg1_ticket_id,
                "refund_expected_cents": int(leg1_cents),
            },
            recorded_at=now_ts,
            crash_hook=crash_hook,
        )
        self.refresh()
        return TransitionOutcome(self.execution_id, res.state, res.seq, False, True, res.result)

    def _validate_cancellation_proof(self, proof: CancellationProof) -> dict[str, Any]:
        rt = self.runtime
        if proof.ticket_id.strip() != rt.get("leg1_ticket_id"):
            raise StornoConfirmationError(
                f"CancellationProof ticket_id {proof.ticket_id!r} != leg1_ticket_id {rt.get('leg1_ticket_id')!r}"
            )
        if canonical_bookmaker(proof.bookmaker) != rt.get("leg1_bookmaker"):
            raise StornoConfirmationError(
                f"CancellationProof bookmaker {proof.bookmaker!r} != leg1_bookmaker {rt.get('leg1_bookmaker')!r}"
            )
        leg1_acc = rt.get("leg1_accepted_at")
        if leg1_acc is not None and float(proof.cancelled_at) < float(leg1_acc):
            raise StornoConfirmationError("CancellationProof.cancelled_at cannot precede leg1_accepted_at")
        return {
            "ticket_id": proof.ticket_id.strip(),
            "bookmaker": canonical_bookmaker(proof.bookmaker),
            "cancellation_ref": proof.cancellation_ref.strip(),
            "cancelled_at": float(proof.cancelled_at),
            "evidence_type": proof.evidence_type.strip(),
            "metadata": dict(proof.metadata),
        }

    def _validate_ledger_refund(self, refund: LedgerRefundConfirmation) -> dict[str, Any]:
        rt = self.runtime
        if refund.ticket_id.strip() != rt.get("leg1_ticket_id"):
            raise StornoConfirmationError(
                f"LedgerRefundConfirmation ticket_id {refund.ticket_id!r} != leg1_ticket_id {rt.get('leg1_ticket_id')!r}"
            )
        if canonical_bookmaker(refund.bookmaker) != rt.get("leg1_bookmaker"):
            raise StornoConfirmationError(
                f"LedgerRefundConfirmation bookmaker {refund.bookmaker!r} != leg1_bookmaker {rt.get('leg1_bookmaker')!r}"
            )
        expected_cents = int(rt["leg1_accepted_cents"])
        if refund.refunded_cents != expected_cents:
            raise StornoConfirmationError(
                f"LedgerRefundConfirmation.refunded_cents {refund.refunded_cents} != leg1_accepted_cents {expected_cents}"
            )
        leg1_acc = rt.get("leg1_accepted_at")
        if leg1_acc is not None and float(refund.confirmed_at) < float(leg1_acc):
            raise StornoConfirmationError("LedgerRefundConfirmation.confirmed_at cannot precede leg1_accepted_at")
        return {
            "ticket_id": refund.ticket_id.strip(),
            "bookmaker": canonical_bookmaker(refund.bookmaker),
            "ledger_entry_id": refund.ledger_entry_id.strip(),
            "refunded_cents": refund.refunded_cents,
            "confirmed_at": float(refund.confirmed_at),
            "currency": refund.currency,
            "source": refund.source.strip(),
            "metadata": dict(refund.metadata),
        }

    def record_cancellation_proof(
        self,
        command_id: str,
        now_ts: float,
        proof: CancellationProof,
        *,
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Durably record CancellationProof without yet reaching STORNO_CONFIRMED."""
        if not isinstance(proof, CancellationProof):
            raise StornoConfirmationError("Expected CancellationProof instance")
        payload = {"action": "record_cancellation_proof", "proof": proof}
        replay = self.journal.replay_if_committed(command_id, {"RECORD_CANCELLATION_PROOF"}, self.execution_id, payload)
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        if self.state not in {ExecutionState.STORNO_SUBMITTING, ExecutionState.STORNO_UNCERTAIN}:
            raise InvalidStateTransitionError(
                f"Cannot record_cancellation_proof in state {self.state.value}"
            )
        proof_dict = self._validate_cancellation_proof(proof)

        def _upd(r: dict[str, Any]) -> dict[str, Any]:
            r["cancellation_proof"] = proof_dict
            return r

        res = self.journal.record_transition(
            command_id,
            self.execution_id,
            command_kind="RECORD_CANCELLATION_PROOF",
            allowed_from={ExecutionState.STORNO_SUBMITTING, ExecutionState.STORNO_UNCERTAIN},
            to_state=self.state,
            event_type="CANCELLATION_PROOF_RECORDED",
            payload=payload,
            runtime_updater=_upd,
            result_builder=lambda st, r: {"state": st.value, "cancellation_proof_recorded": True},
            recorded_at=now_ts,
            crash_hook=crash_hook,
        )
        self.refresh()
        return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)

    def record_ledger_refund_confirmation(
        self,
        command_id: str,
        now_ts: float,
        refund: LedgerRefundConfirmation,
        *,
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Durably record LedgerRefundConfirmation without yet reaching STORNO_CONFIRMED."""
        if not isinstance(refund, LedgerRefundConfirmation):
            raise StornoConfirmationError("Expected LedgerRefundConfirmation instance")
        payload = {"action": "record_ledger_refund_confirmation", "refund": refund}
        replay = self.journal.replay_if_committed(command_id, {"RECORD_LEDGER_REFUND"}, self.execution_id, payload)
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        if self.state not in {ExecutionState.STORNO_SUBMITTING, ExecutionState.STORNO_UNCERTAIN}:
            raise InvalidStateTransitionError(
                f"Cannot record_ledger_refund_confirmation in state {self.state.value}"
            )
        refund_dict = self._validate_ledger_refund(refund)

        def _upd(r: dict[str, Any]) -> dict[str, Any]:
            r["ledger_refund_confirmation"] = refund_dict
            return r

        res = self.journal.record_transition(
            command_id,
            self.execution_id,
            command_kind="RECORD_LEDGER_REFUND",
            allowed_from={ExecutionState.STORNO_SUBMITTING, ExecutionState.STORNO_UNCERTAIN},
            to_state=self.state,
            event_type="LEDGER_REFUND_CONFIRMATION_RECORDED",
            payload=payload,
            runtime_updater=_upd,
            result_builder=lambda st, r: {"state": st.value, "ledger_refund_recorded": True},
            recorded_at=now_ts,
            crash_hook=crash_hook,
        )
        self.refresh()
        return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)

    def _resolve_dual_storno_proofs(
        self,
        cancellation_proof: CancellationProof | None,
        ledger_refund: LedgerRefundConfirmation | None,
        balance_delta: BalanceDeltaObservation | int | None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        rt = self.runtime
        has_cancel = cancellation_proof is not None or rt.get("cancellation_proof") is not None
        has_ledger = ledger_refund is not None or rt.get("ledger_refund_confirmation") is not None

        if balance_delta is not None and not (has_cancel and has_ledger):
            raise BalanceDeltaInsufficientError(
                "Balance delta alone cannot confirm storno; both CancellationProof and LedgerRefundConfirmation are required"
            )
        if not has_cancel and not has_ledger:
            raise StornoConfirmationError(
                "Both CancellationProof and LedgerRefundConfirmation are required to reach STORNO_CONFIRMED"
            )
        if not has_cancel:
            raise StornoConfirmationError("Missing CancellationProof; cannot confirm storno from ledger refund alone")
        if not has_ledger:
            raise StornoConfirmationError("Missing LedgerRefundConfirmation; cannot confirm storno from cancellation proof alone")

        if cancellation_proof is not None:
            if not isinstance(cancellation_proof, CancellationProof):
                raise StornoConfirmationError("cancellation_proof must be a CancellationProof")
            cancel_dict = self._validate_cancellation_proof(cancellation_proof)
        else:
            cancel_dict = dict(rt["cancellation_proof"])

        if ledger_refund is not None:
            if not isinstance(ledger_refund, LedgerRefundConfirmation):
                raise StornoConfirmationError("ledger_refund must be a LedgerRefundConfirmation")
            refund_dict = self._validate_ledger_refund(ledger_refund)
        else:
            refund_dict = dict(rt["ledger_refund_confirmation"])
            if int(refund_dict["refunded_cents"]) != int(rt["leg1_accepted_cents"]):
                raise StornoConfirmationError("Stored ledger refund cents mismatch")

        return cancel_dict, refund_dict

    def confirm_storno(
        self,
        command_id: str,
        now_ts: float,
        *,
        cancellation_proof: CancellationProof | None = None,
        ledger_refund: LedgerRefundConfirmation | None = None,
        balance_delta: BalanceDeltaObservation | int | None = None,
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Confirm storno ONLY when BOTH CancellationProof and LedgerRefundConfirmation are valid."""
        payload = {
            "action": "confirm_storno",
            "cancellation_proof": cancellation_proof,
            "ledger_refund": ledger_refund,
            "balance_delta": balance_delta,
        }
        replay = self.journal.replay_if_committed(command_id, {"STORNO_CONFIRM"}, self.execution_id, payload)
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        if self.state != ExecutionState.STORNO_SUBMITTING:
            raise InvalidStateTransitionError(
                f"Cannot confirm_storno in state {self.state.value}"
            )

        cancel_dict, refund_dict = self._resolve_dual_storno_proofs(
            cancellation_proof, ledger_refund, balance_delta
        )

        def _upd(r: dict[str, Any]) -> dict[str, Any]:
            r["cancellation_proof"] = cancel_dict
            r["ledger_refund_confirmation"] = refund_dict
            r["terminal_reason"] = "storno_confirmed"
            return r

        res = self.journal.record_transition(
            command_id,
            self.execution_id,
            command_kind="STORNO_CONFIRM",
            allowed_from={ExecutionState.STORNO_SUBMITTING},
            to_state=ExecutionState.STORNO_CONFIRMED,
            event_type="STORNO_CONFIRMED",
            payload=payload,
            runtime_updater=_upd,
            intent_status_update=("STORNO", "CONFIRMED"),
            result_builder=lambda st, r: {
                "state": st.value,
                "ticket_id": cancel_dict["ticket_id"],
                "refunded_cents": refund_dict["refunded_cents"],
                "cancellation_ref": cancel_dict["cancellation_ref"],
                "ledger_entry_id": refund_dict["ledger_entry_id"],
            },
            recorded_at=now_ts,
            crash_hook=crash_hook,
        )
        self.refresh()
        return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)

    def mark_storno_uncertain(
        self,
        command_id: str,
        now_ts: float,
        *,
        reason: str = "timeout",
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Record uncertain storno submit outcome: STORNO_SUBMITTING -> STORNO_UNCERTAIN."""
        payload = {"action": "mark_storno_uncertain", "reason": reason}
        replay = self.journal.replay_if_committed(command_id, {"STORNO_UNCERTAIN"}, self.execution_id, payload)
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        def _upd(r: dict[str, Any]) -> dict[str, Any]:
            r["uncertain_phase"] = "STORNO"
            r["uncertain_reason"] = reason
            return r

        res = self.journal.record_transition(
            command_id,
            self.execution_id,
            command_kind="STORNO_UNCERTAIN",
            allowed_from={ExecutionState.STORNO_SUBMITTING},
            to_state=ExecutionState.STORNO_UNCERTAIN,
            event_type="STORNO_UNCERTAIN",
            payload=payload,
            runtime_updater=_upd,
            intent_status_update=("STORNO", "UNCERTAIN"),
            result_builder=lambda st, r: {"state": st.value, "reason": reason},
            recorded_at=now_ts,
            crash_hook=crash_hook,
        )
        self.refresh()
        return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)

    def reconcile_storno(
        self,
        command_id: str,
        now_ts: float,
        *,
        cancellation_proof: CancellationProof | None = None,
        ledger_refund: LedgerRefundConfirmation | None = None,
        balance_delta: BalanceDeltaObservation | int | None = None,
        escalate_reason: str | None = None,
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Reconcile STORNO_UNCERTAIN -> STORNO_CONFIRMED (dual proofs) or MANUAL_INTERVENTION_REQUIRED."""
        payload = {
            "action": "reconcile_storno",
            "cancellation_proof": cancellation_proof,
            "ledger_refund": ledger_refund,
            "balance_delta": balance_delta,
            "escalate_reason": escalate_reason,
        }
        replay = self.journal.replay_if_committed(command_id, {"RECONCILE_STORNO"}, self.execution_id, payload)
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        if self.state != ExecutionState.STORNO_UNCERTAIN:
            raise InvalidStateTransitionError(
                f"Cannot reconcile_storno in state {self.state.value}"
            )

        if escalate_reason is not None and escalate_reason.strip():
            def _upd_esc(r: dict[str, Any]) -> dict[str, Any]:
                r["terminal_reason"] = escalate_reason.strip()
                return r

            res = self.journal.record_transition(
                command_id,
                self.execution_id,
                command_kind="RECONCILE_STORNO",
                allowed_from={ExecutionState.STORNO_UNCERTAIN},
                to_state=ExecutionState.MANUAL_INTERVENTION_REQUIRED,
                event_type="STORNO_ESCALATED_MANUAL",
                payload=payload,
                runtime_updater=_upd_esc,
                intent_status_update=("STORNO", "MANUAL"),
                recorded_at=now_ts,
                crash_hook=crash_hook,
            )
            self.refresh()
            return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)

        cancel_dict, refund_dict = self._resolve_dual_storno_proofs(
            cancellation_proof, ledger_refund, balance_delta
        )

        def _upd(r: dict[str, Any]) -> dict[str, Any]:
            r["cancellation_proof"] = cancel_dict
            r["ledger_refund_confirmation"] = refund_dict
            r["terminal_reason"] = "storno_reconciled_confirmed"
            return r

        res = self.journal.record_transition(
            command_id,
            self.execution_id,
            command_kind="RECONCILE_STORNO",
            allowed_from={ExecutionState.STORNO_UNCERTAIN},
            to_state=ExecutionState.STORNO_CONFIRMED,
            event_type="STORNO_RECONCILED_CONFIRMED",
            payload=payload,
            runtime_updater=_upd,
            intent_status_update=("STORNO", "RECONCILED"),
            recorded_at=now_ts,
            crash_hook=crash_hook,
        )
        self.refresh()
        return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)

    def escalate_to_manual(
        self,
        command_id: str,
        now_ts: float,
        *,
        reason: str = "manual_intervention_required",
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Escalate an unresolved/failed execution cleanly to MANUAL_INTERVENTION_REQUIRED."""
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("reason must be non-empty")
        payload = {"action": "escalate_to_manual", "reason": reason.strip()}
        replay = self.journal.replay_if_committed(command_id, {"ESCALATE_MANUAL"}, self.execution_id, payload)
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        allowed = {
            ExecutionState.LEG1_UNCERTAIN,
            ExecutionState.LEG2_SUBMITTING,
            ExecutionState.LEG2_UNCERTAIN,
            ExecutionState.LEG2_REJECTED_STORNO_NEEDED,
            ExecutionState.STORNO_SUBMITTING,
            ExecutionState.STORNO_UNCERTAIN,
        }
        if self.state not in allowed:
            raise InvalidStateTransitionError(
                f"Cannot escalate_to_manual from state {self.state.value}"
            )

        phase_map = {
            ExecutionState.LEG1_UNCERTAIN: "LEG1",
            ExecutionState.LEG2_SUBMITTING: "LEG2",
            ExecutionState.LEG2_UNCERTAIN: "LEG2",
            ExecutionState.STORNO_SUBMITTING: "STORNO",
            ExecutionState.STORNO_UNCERTAIN: "STORNO",
        }
        phase = phase_map.get(self.state)

        def _upd(r: dict[str, Any]) -> dict[str, Any]:
            r["terminal_reason"] = reason.strip()
            return r

        res = self.journal.record_transition(
            command_id,
            self.execution_id,
            command_kind="ESCALATE_MANUAL",
            allowed_from=allowed,
            to_state=ExecutionState.MANUAL_INTERVENTION_REQUIRED,
            event_type="MANUAL_INTERVENTION_REQUIRED",
            payload=payload,
            runtime_updater=_upd,
            intent_status_update=(phase, "MANUAL") if phase else None,
            result_builder=lambda st, r: {"state": st.value, "reason": reason.strip()},
            recorded_at=now_ts,
            crash_hook=crash_hook,
        )
        self.refresh()
        return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)
