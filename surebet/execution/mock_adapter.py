"""Deterministic, seeded Offline Mock Adapter implementing ``BookmakerExecutionAdapter``.

Zero network I/O, pure Python stdlib only. Simulates all realistic bookmaker
execution fault modes with exact integer-cent and ``Decimal`` math:
- Whole-euro and fractional-cent capped stakes (e.g. 20 EUR -> 4 EUR / 4.13 EUR),
  plus per-bookmaker dynamic cap drops after N accepted tickets.
- Favorable and unfavorable live odds shifts (including min-ROI crossings).
- Timeouts / network drops -> ``UNCERTAIN`` (with strict intent call counting).
- Delayed acceptance (``PENDING`` across K status polls, then definitive proof).
- Storno window expiry, phone-only / jurisdiction blocks, and event-started checks.
- Pre-submit and submit bookmaker rejections.
- Adversarial refund proof traps (balance delta alone, ticket proof without ledger
  credit, ledger credit without ticket proof, wrong refund amount, mismatched IDs).
- Deterministic crash-injection hooks at every adapter boundary (before/after
  ``prepare_leg``, ``submit_leg``, ``query_ticket_status``, ``cancel_ticket``).
"""
from __future__ import annotations

import random
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal
from enum import Enum
from typing import Any

from .adapter import (
    BookmakerExecutionAdapter,
    CancelStatus,
    CancelTicketRequest,
    CancelTicketResult,
    DualProofCancellationEvidence,
    ExecutionMode,
    LegRole,
    PrepareLegRequest,
    PrepareLegResult,
    PrepareStatus,
    SubmitLegRequest,
    SubmitLegResult,
    SubmitStatus,
    TicketStatus,
    TicketStatusRequest,
    TicketStatusResult,
    assert_phase_b_offline_safety,
    coerce_exact_odds,
)
from .state_machine import (
    BalanceDeltaObservation,
    CancellationProof,
    LedgerRefundConfirmation,
    Leg1ReceiptProof,
    SubmissionProof,
    ProviderOutcomeProof,
)
from .storno import canonical_bookmaker, evaluate_storno_window, get_storno_rule


class AdapterBoundary(str, Enum):
    """Exact adapter invocation boundaries where deterministic crashes can be injected."""

    BEFORE_PREPARE_LEG = "before_prepare_leg"
    AFTER_PREPARE_LEG = "after_prepare_leg"
    BEFORE_SUBMIT_LEG = "before_submit_leg"
    AFTER_SUBMIT_LEG = "after_submit_leg"
    BEFORE_QUERY_TICKET_STATUS = "before_query_ticket_status"
    AFTER_QUERY_TICKET_STATUS = "after_query_ticket_status"
    BEFORE_CANCEL_TICKET = "before_cancel_ticket"
    AFTER_CANCEL_TICKET = "after_cancel_ticket"


class AdapterSimulatedCrash(BaseException):
    """Simulated hard process crash at an adapter boundary (BaseException so broad catches cannot swallow it)."""

    def __init__(self, boundary: AdapterBoundary, context: str = "") -> None:
        self.boundary = boundary
        self.context = context
        super().__init__(f"Simulated crash at {boundary.value}" + (f" ({context})" if context else ""))


class RefundProofMode(str, Enum):
    """Explicit refund evidence mode for normal storno and adversarial proof traps."""

    VALID_DUAL_PROOF = "VALID_DUAL_PROOF"
    BALANCE_DELTA_ONLY = "BALANCE_DELTA_ONLY"
    TICKET_PROOF_WITHOUT_LEDGER = "TICKET_PROOF_WITHOUT_LEDGER"
    LEDGER_WITHOUT_TICKET_PROOF = "LEDGER_WITHOUT_TICKET_PROOF"
    WRONG_REFUND_AMOUNT = "WRONG_REFUND_AMOUNT"
    MISMATCHED_TICKET_ID = "MISMATCHED_TICKET_ID"
    MISMATCHED_BOOKMAKER = "MISMATCHED_BOOKMAKER"
    RECYCLED_PROOF_REF = "RECYCLED_PROOF_REF"
    SPLIT_ARRIVAL_VALID = "SPLIT_ARRIVAL_VALID"
    UNCERTAIN_THEN_DUAL_PROOF = "UNCERTAIN_THEN_DUAL_PROOF"
    UNCERTAIN_THEN_BALANCE_DELTA_ONLY = "UNCERTAIN_THEN_BALANCE_DELTA_ONLY"
    UNCERTAIN_THEN_TICKET_ONLY = "UNCERTAIN_THEN_TICKET_ONLY"
    UNCERTAIN_THEN_UNKNOWN = "UNCERTAIN_THEN_UNKNOWN"


@dataclass(frozen=True)
class AdapterCrashRule:
    """Deterministic one-shot crash rule firing on a specific boundary & matching call count."""

    boundary: AdapterBoundary
    execution_id: str | None = None
    leg_role: LegRole | None = None
    on_call_index: int = 1


@dataclass(frozen=True)
class BookmakerCapDropRule:
    """Simulates bookmaker stake limiting after ``after_accepted`` tickets (e.g. Tipos 20 EUR -> 4.13 EUR)."""

    bookmaker: str
    after_accepted: int
    new_cap_cents: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "bookmaker", canonical_bookmaker(self.bookmaker))
        if isinstance(self.after_accepted, bool) or not isinstance(self.after_accepted, int) or self.after_accepted < 0:
            raise ValueError("after_accepted must be non-negative int")
        if isinstance(self.new_cap_cents, bool) or not isinstance(self.new_cap_cents, int) or self.new_cap_cents <= 0:
            raise ValueError("new_cap_cents must be positive int")


@dataclass(frozen=True)
class LegFaultSpec:
    """Deterministic fault specification for a single leg (LEG1 or LEG2)."""

    # prepare_leg behavior
    prepare_outcome: str = "ready"  # ready | odds_shifted | capped | rejected | uncertain
    prepare_odds_override: Decimal | str | None = None
    prepare_odds_delta: Decimal | str | None = None
    prepare_max_stake_cents: int | None = None
    prepare_confirmed_at_override: float | None = None
    prepare_storno_available: bool | None = None
    prepare_reason: str = ""
    prepare_latency_sec: float = 0.0

    # submit_leg behavior
    submit_outcome: str = "accepted"  # accepted | capped | rejected | uncertain
    submit_cap_cents: int | None = None
    submit_odds_override: Decimal | str | None = None
    submit_odds_delta: Decimal | str | None = None
    submit_reason: str = ""
    submit_latency_sec: float = 0.0
    storno_activated: bool | None = None
    ticket_storno_deadline_offset_sec: float | None = None

    # query_ticket_status reconciliation behavior (when submit is UNCERTAIN or crashed after submit)
    uncertain_underlying: str = "confirmed"  # confirmed | capped | rejected | unknown
    delayed_accept_polls: int = 0
    reconcile_missing_proof: bool = False
    reconcile_wrong_bookmaker: bool = False


@dataclass(frozen=True)
class CancelFaultSpec:
    """Deterministic fault specification for Leg 1 storno/cancellation."""

    cancel_outcome: str = "cancelled"  # cancelled | window_expired | unavailable | rejected | uncertain
    refund_proof_mode: RefundProofMode = RefundProofMode.VALID_DUAL_PROOF
    force_window_expired: bool = False
    cancel_latency_sec: float = 0.0
    cancel_reason: str = ""
    delayed_cancel_polls: int = 0
    include_balance_delta_with_trap: bool = True
    wrong_refund_delta_cents: int = -1


@dataclass(frozen=True)
class ExecutionFaultPlan:
    """Combined deterministic fault plan for a 2-leg execution scenario."""

    leg1: LegFaultSpec = field(default_factory=LegFaultSpec)
    leg2: LegFaultSpec = field(default_factory=LegFaultSpec)
    cancel: CancelFaultSpec = field(default_factory=CancelFaultSpec)
    crash_rules: tuple[AdapterCrashRule, ...] = ()


@dataclass(frozen=True)
class AdapterCallRecord:
    """Immutable audit entry for every mock adapter invocation."""

    call_seq: int
    method: str
    execution_id: str
    intent_id: str | None
    bookmaker: str
    leg_role: LegRole | None
    timestamp: float
    status: str
    stake_cents: int | None = None
    odds: Decimal | None = None
    reason: str = ""


@dataclass
class _RemoteSubmitRecord:
    execution_id: str
    intent_id: str
    leg_role: LegRole
    bookmaker: str
    requested_cents: int
    underlying_status: TicketStatus  # CONFIRMED | CAPPED | REJECTED | UNKNOWN
    ticket_id: str | None
    accepted_cents: int | None
    accepted_odds: Decimal | None
    accepted_at: float | None
    delayed_polls_remaining: int = 0
    reconcile_missing_proof: bool = False
    reconcile_wrong_bookmaker: bool = False
    reason: str = ""
    receipt: Leg1ReceiptProof | SubmissionProof | None = None


@dataclass
class _RemoteCancelRecord:
    execution_id: str
    intent_id: str
    bookmaker: str
    ticket_id: str
    expected_refund_cents: int
    accepted_at: float
    cancelled_at: float
    status: TicketStatus  # CANCELLED | REJECTED | UNKNOWN
    evidence: DualProofCancellationEvidence
    final_evidence: DualProofCancellationEvidence
    delayed_polls_remaining: int = 0
    reason: str = ""


def _apply_odds_shift(
    base_odds: Decimal,
    override: Decimal | str | None,
    delta: Decimal | str | None,
) -> Decimal:
    if override is not None:
        return coerce_exact_odds(override, "odds_override")
    if delta is not None:
        if isinstance(delta, float) or isinstance(delta, bool):
            raise TypeError("odds_delta must be Decimal or str, not float/bool")
        d_shift = Decimal(str(delta))
        shifted = base_odds + d_shift
        if shifted <= Decimal("1.01"):
            shifted = Decimal("1.02")
        return coerce_exact_odds(shifted, "shifted_odds")
    return base_odds


class DeterministicMockAdapter:
    """Deterministic, seeded Offline Mock Adapter implementing ``BookmakerExecutionAdapter``.

    Maintains an isolated in-memory simulated provider state across local process
    restarts (close/reopen of ``ExecutionJournal``), allowing realistic testing of
    pre-submit vs post-submit crashes, delayed acceptance, capped stakes, odds
    shifts, storno window expiry, and adversarial refund proof traps.
    """

    def __init__(
        self,
        *,
        seed: int = 20261215,
        adapter_name: str = "deterministic_offline_mock",
        default_plan: ExecutionFaultPlan | None = None,
        plans_by_execution: Mapping[str, ExecutionFaultPlan] | None = None,
        cap_drop_rules: Sequence[BookmakerCapDropRule] = (),
        crash_hook: Callable[[AdapterBoundary, Any], None] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._seed = int(seed)
        self._rng = random.Random(self._seed)
        self._adapter_name = str(adapter_name)
        self._default_plan = default_plan or ExecutionFaultPlan()
        self._plans: dict[str, ExecutionFaultPlan] = dict(plans_by_execution or {})
        self._cap_drops: dict[str, BookmakerCapDropRule] = {
            r.bookmaker: r for r in cap_drop_rules
        }
        self._crash_hook = crash_hook
        self._env = env

        self._call_seq = 0
        self._id_counter = 0
        self._accepted_counts_by_book: dict[str, int] = {}
        self._calls: list[AdapterCallRecord] = []
        self._submit_attempts_by_intent: dict[str, int] = {}
        self._cancel_attempts_by_intent: dict[str, int] = {}
        self._remote_submits: dict[str, _RemoteSubmitRecord] = {}
        self._remote_cancels: dict[str, _RemoteCancelRecord] = {}
        self._crash_match_counts: dict[tuple[str, int], int] = {}
        self._crash_fired: set[tuple[str, int]] = set()
        self._crash_events: list[str] = []

    @property
    def adapter_name(self) -> str:
        return self._adapter_name

    @property
    def execution_mode(self) -> ExecutionMode:
        return ExecutionMode.OFFLINE_DRY_RUN

    @property
    def is_offline_mock(self) -> bool:
        return True

    @property
    def calls(self) -> tuple[AdapterCallRecord, ...]:
        return tuple(self._calls)

    @property
    def submit_attempts_by_intent(self) -> dict[str, int]:
        return dict(self._submit_attempts_by_intent)

    @property
    def cancel_attempts_by_intent(self) -> dict[str, int]:
        return dict(self._cancel_attempts_by_intent)

    @property
    def crash_events(self) -> tuple[str, ...]:
        return tuple(self._crash_events)

    def register_plan(self, execution_id: str, plan: ExecutionFaultPlan) -> None:
        """Bind a deterministic ``ExecutionFaultPlan`` to ``execution_id``."""
        self._plans[execution_id] = plan

    def _plan_for(self, execution_id: str) -> ExecutionFaultPlan:
        return self._plans.get(execution_id, self._default_plan)

    def _next_id(self, prefix: str) -> str:
        self._id_counter += 1
        token = self._rng.randrange(10**8, 10**9)
        return f"{prefix}-{self._id_counter:06d}-{token}"

    def _effective_book_cap_cents(self, bookmaker: str) -> int | None:
        cb = canonical_bookmaker(bookmaker)
        rule = self._cap_drops.get(cb)
        if rule is None:
            return None
        if self._accepted_counts_by_book.get(cb, 0) >= rule.after_accepted:
            return rule.new_cap_cents
        return None

    def _maybe_crash(
        self,
        boundary: AdapterBoundary,
        *,
        execution_id: str,
        leg_role: LegRole | None,
        payload: Any,
    ) -> None:
        plan = self._plan_for(execution_id)
        for idx, rule in enumerate(plan.crash_rules):
            if rule.boundary != boundary:
                continue
            if rule.execution_id is not None and rule.execution_id != execution_id:
                continue
            if rule.leg_role is not None and rule.leg_role != leg_role:
                continue
            key = (execution_id, idx)
            if key in self._crash_fired:
                continue
            count = self._crash_match_counts.get(key, 0) + 1
            self._crash_match_counts[key] = count
            if count == rule.on_call_index:
                self._crash_fired.add(key)
                tag = f"{boundary.value}:{leg_role.value if leg_role else 'STORNO'}"
                self._crash_events.append(tag)
                raise AdapterSimulatedCrash(boundary, context=f"{execution_id}:{tag}")

        if self._crash_hook is not None:
            self._crash_hook(boundary, payload)

    def _record_call(
        self,
        *,
        method: str,
        execution_id: str,
        intent_id: str | None,
        bookmaker: str,
        leg_role: LegRole | None,
        timestamp: float,
        status: str,
        stake_cents: int | None = None,
        odds: Decimal | None = None,
        reason: str = "",
    ) -> None:
        self._call_seq += 1
        self._calls.append(
            AdapterCallRecord(
                call_seq=self._call_seq,
                method=method,
                execution_id=execution_id,
                intent_id=intent_id,
                bookmaker=canonical_bookmaker(bookmaker),
                leg_role=leg_role,
                timestamp=float(timestamp),
                status=status,
                stake_cents=stake_cents,
                odds=odds,
                reason=reason,
            )
        )

    def prepare_leg(self, request: PrepareLegRequest) -> PrepareLegResult:
        """Deterministically simulate pre-submit quote, cap, and availability check."""
        assert_phase_b_offline_safety(self, env=self._env)
        if not isinstance(request, PrepareLegRequest):
            raise TypeError("request must be a PrepareLegRequest")

        self._maybe_crash(
            AdapterBoundary.BEFORE_PREPARE_LEG,
            execution_id=request.execution_id,
            leg_role=request.leg_role,
            payload=request,
        )

        plan = self._plan_for(request.execution_id)
        spec = plan.leg1 if request.leg_role == LegRole.LEG1 else plan.leg2
        observed_at = float(request.requested_at) + max(0.0, float(spec.prepare_latency_sec))
        live_odds = _apply_odds_shift(
            request.expected_odds,
            spec.prepare_odds_override,
            spec.prepare_odds_delta,
        )
        book_cap = self._effective_book_cap_cents(request.bookmaker)
        eff_max_cap: int | None = spec.prepare_max_stake_cents
        if book_cap is not None:
            eff_max_cap = book_cap if eff_max_cap is None else min(eff_max_cap, book_cap)

        prep_storno_avail = (
            spec.prepare_storno_available
            if spec.prepare_storno_available is not None
            else spec.storno_activated
        )
        prep_meta = (
            {"confirmed_at_override": float(spec.prepare_confirmed_at_override)}
            if spec.prepare_confirmed_at_override is not None
            else {}
        )
        outcome = spec.prepare_outcome
        if outcome == "rejected":
            result = PrepareLegResult(
                status=PrepareStatus.REJECTED,
                bookmaker=request.bookmaker,
                observed_at=observed_at,
                live_odds=None,
                max_stake_cents=0,
                selection_open=False,
                reason=spec.prepare_reason or "selection_suspended_pre_submit",
                metadata=prep_meta,
            )
        elif outcome == "uncertain":
            result = PrepareLegResult(
                status=PrepareStatus.UNCERTAIN,
                bookmaker=request.bookmaker,
                observed_at=observed_at,
                live_odds=None,
                selection_open=False,
                reason=spec.prepare_reason or "prepare_timeout",
                metadata=prep_meta,
            )
        elif outcome == "capped" or (eff_max_cap is not None and eff_max_cap < request.requested_stake_cents):
            cap_val = eff_max_cap if eff_max_cap is not None else max(100, request.requested_stake_cents // 2)
            result = PrepareLegResult(
                status=PrepareStatus.CAPPED,
                bookmaker=request.bookmaker,
                observed_at=observed_at,
                live_odds=live_odds,
                max_stake_cents=cap_val,
                selection_open=True,
                storno_available=prep_storno_avail,
                prepare_token=self._next_id("prep"),
                reason=spec.prepare_reason or "bookmaker_stake_cap",
                metadata=prep_meta,
            )
        elif outcome == "odds_shifted" or live_odds != request.expected_odds:
            result = PrepareLegResult(
                status=PrepareStatus.ODDS_SHIFTED,
                bookmaker=request.bookmaker,
                observed_at=observed_at,
                live_odds=live_odds,
                max_stake_cents=eff_max_cap,
                selection_open=True,
                storno_available=prep_storno_avail,
                prepare_token=self._next_id("prep"),
                reason=spec.prepare_reason or "live_odds_shifted",
                metadata=prep_meta,
            )
        else:
            result = PrepareLegResult(
                status=PrepareStatus.READY,
                bookmaker=request.bookmaker,
                observed_at=observed_at,
                live_odds=live_odds,
                max_stake_cents=eff_max_cap,
                selection_open=True,
                storno_available=prep_storno_avail,
                prepare_token=self._next_id("prep"),
                reason=spec.prepare_reason,
                metadata=prep_meta,
            )

        self._record_call(
            method="prepare_leg",
            execution_id=request.execution_id,
            intent_id=None,
            bookmaker=request.bookmaker,
            leg_role=request.leg_role,
            timestamp=observed_at,
            status=result.status.value,
            stake_cents=result.max_stake_cents,
            odds=result.live_odds,
            reason=result.reason,
        )
        self._maybe_crash(
            AdapterBoundary.AFTER_PREPARE_LEG,
            execution_id=request.execution_id,
            leg_role=request.leg_role,
            payload=result,
        )
        return result

    def submit_leg(self, request: SubmitLegRequest) -> SubmitLegResult:
        """Deterministically simulate single leg submission bound to durable ``intent_id``."""
        assert_phase_b_offline_safety(self, env=self._env)
        if not isinstance(request, SubmitLegRequest):
            raise TypeError("request must be a SubmitLegRequest")

        self._submit_attempts_by_intent[request.intent_id] = (
            self._submit_attempts_by_intent.get(request.intent_id, 0) + 1
        )
        self._maybe_crash(
            AdapterBoundary.BEFORE_SUBMIT_LEG,
            execution_id=request.execution_id,
            leg_role=request.leg_role,
            payload=request,
        )

        plan = self._plan_for(request.execution_id)
        spec = plan.leg1 if request.leg_role == LegRole.LEG1 else plan.leg2
        observed_at = float(request.submitted_at) + max(0.0, float(spec.submit_latency_sec))
        accepted_odds = _apply_odds_shift(
            request.expected_odds,
            spec.submit_odds_override,
            spec.submit_odds_delta,
        )
        book_cap = self._effective_book_cap_cents(request.bookmaker)
        eff_cap = spec.submit_cap_cents
        if book_cap is not None:
            eff_cap = book_cap if eff_cap is None else min(eff_cap, book_cap)

        outcome = spec.submit_outcome
        if (
            request.min_acceptable_odds is not None
            and accepted_odds < request.min_acceptable_odds
            and outcome in ("accepted", "capped")
        ):
            outcome = "rejected"

        deadline_at = (
            observed_at + float(spec.ticket_storno_deadline_offset_sec)
            if spec.ticket_storno_deadline_offset_sec is not None
            else None
        )

        if outcome == "rejected":
            self._remote_submits[request.intent_id] = _RemoteSubmitRecord(
                execution_id=request.execution_id,
                intent_id=request.intent_id,
                leg_role=request.leg_role,
                bookmaker=request.bookmaker,
                requested_cents=request.stake_cents,
                underlying_status=TicketStatus.REJECTED,
                ticket_id=None,
                accepted_cents=None,
                accepted_odds=None,
                accepted_at=None,
                reason=spec.submit_reason or "provider_rejected",
            )
            result = SubmitLegResult(
                status=SubmitStatus.REJECTED,
                bookmaker=request.bookmaker,
                observed_at=observed_at,
                reason=spec.submit_reason or "provider_rejected",
            )
        elif outcome == "uncertain":
            underlying = spec.uncertain_underlying
            if underlying == "confirmed":
                ticket_id = self._next_id("tkt")
                self._accepted_counts_by_book[request.bookmaker] = (
                    self._accepted_counts_by_book.get(request.bookmaker, 0) + 1
                )
                rem = _RemoteSubmitRecord(
                    execution_id=request.execution_id,
                    intent_id=request.intent_id,
                    leg_role=request.leg_role,
                    bookmaker=request.bookmaker,
                    requested_cents=request.stake_cents,
                    underlying_status=TicketStatus.CONFIRMED,
                    ticket_id=ticket_id,
                    accepted_cents=request.stake_cents,
                    accepted_odds=accepted_odds,
                    accepted_at=observed_at,
                    delayed_polls_remaining=max(0, int(spec.delayed_accept_polls)),
                    reconcile_missing_proof=spec.reconcile_missing_proof,
                    reconcile_wrong_bookmaker=spec.reconcile_wrong_bookmaker,
                    reason="delayed_confirm_after_timeout",
                )
            elif underlying == "capped":
                ticket_id = self._next_id("tkt")
                cap_cents = eff_cap if (eff_cap is not None and 0 < eff_cap < request.stake_cents) else max(1, request.stake_cents // 2)
                self._accepted_counts_by_book[request.bookmaker] = (
                    self._accepted_counts_by_book.get(request.bookmaker, 0) + 1
                )
                rem = _RemoteSubmitRecord(
                    execution_id=request.execution_id,
                    intent_id=request.intent_id,
                    leg_role=request.leg_role,
                    bookmaker=request.bookmaker,
                    requested_cents=request.stake_cents,
                    underlying_status=TicketStatus.CAPPED,
                    ticket_id=ticket_id,
                    accepted_cents=cap_cents,
                    accepted_odds=accepted_odds,
                    accepted_at=observed_at,
                    delayed_polls_remaining=max(0, int(spec.delayed_accept_polls)),
                    reconcile_missing_proof=spec.reconcile_missing_proof,
                    reconcile_wrong_bookmaker=spec.reconcile_wrong_bookmaker,
                    reason="delayed_capped_after_timeout",
                )
            elif underlying == "rejected":
                rem = _RemoteSubmitRecord(
                    execution_id=request.execution_id,
                    intent_id=request.intent_id,
                    leg_role=request.leg_role,
                    bookmaker=request.bookmaker,
                    requested_cents=request.stake_cents,
                    underlying_status=TicketStatus.REJECTED,
                    ticket_id=None,
                    accepted_cents=None,
                    accepted_odds=None,
                    accepted_at=None,
                    delayed_polls_remaining=max(0, int(spec.delayed_accept_polls)),
                    reconcile_missing_proof=spec.reconcile_missing_proof,
                    reconcile_wrong_bookmaker=spec.reconcile_wrong_bookmaker,
                    reason="delayed_rejected_after_timeout",
                )
            else:
                rem = _RemoteSubmitRecord(
                    execution_id=request.execution_id,
                    intent_id=request.intent_id,
                    leg_role=request.leg_role,
                    bookmaker=request.bookmaker,
                    requested_cents=request.stake_cents,
                    underlying_status=TicketStatus.UNKNOWN,
                    ticket_id=None,
                    accepted_cents=None,
                    accepted_odds=None,
                    accepted_at=None,
                    delayed_polls_remaining=max(0, int(spec.delayed_accept_polls)),
                    reason="provider_status_unknown",
                )
            self._remote_submits[request.intent_id] = rem
            result = SubmitLegResult(
                status=SubmitStatus.UNCERTAIN,
                bookmaker=request.bookmaker,
                observed_at=observed_at,
                reason=spec.submit_reason or "submit_timeout_network_drop",
            )
        elif outcome == "capped" or (eff_cap is not None and 0 < eff_cap < request.stake_cents):
            cap_cents = (
                eff_cap
                if (eff_cap is not None and 0 < eff_cap < request.stake_cents)
                else max(1, request.stake_cents - 100)
            )
            ticket_id = self._next_id("tkt")
            self._accepted_counts_by_book[request.bookmaker] = (
                self._accepted_counts_by_book.get(request.bookmaker, 0) + 1
            )
            self._remote_submits[request.intent_id] = _RemoteSubmitRecord(
                execution_id=request.execution_id,
                intent_id=request.intent_id,
                leg_role=request.leg_role,
                bookmaker=request.bookmaker,
                requested_cents=request.stake_cents,
                underlying_status=TicketStatus.CAPPED,
                ticket_id=ticket_id,
                accepted_cents=cap_cents,
                accepted_odds=accepted_odds,
                accepted_at=observed_at,
                reason=spec.submit_reason or "bookmaker_stake_capped",
            )
            result = SubmitLegResult(
                status=SubmitStatus.CAPPED,
                bookmaker=request.bookmaker,
                observed_at=observed_at,
                ticket_id=ticket_id,
                accepted_cents=cap_cents,
                accepted_odds=accepted_odds,
                accepted_at=observed_at,
                storno_activated=spec.storno_activated,
                ticket_storno_deadline_at=deadline_at,
                reason=spec.submit_reason or "bookmaker_stake_capped",
            )
        else:
            ticket_id = self._next_id("tkt")
            self._accepted_counts_by_book[request.bookmaker] = (
                self._accepted_counts_by_book.get(request.bookmaker, 0) + 1
            )
            self._remote_submits[request.intent_id] = _RemoteSubmitRecord(
                execution_id=request.execution_id,
                intent_id=request.intent_id,
                leg_role=request.leg_role,
                bookmaker=request.bookmaker,
                requested_cents=request.stake_cents,
                underlying_status=TicketStatus.CONFIRMED,
                ticket_id=ticket_id,
                accepted_cents=request.stake_cents,
                accepted_odds=accepted_odds,
                accepted_at=observed_at,
                reason=spec.submit_reason,
            )
            result = SubmitLegResult(
                status=SubmitStatus.ACCEPTED,
                bookmaker=request.bookmaker,
                observed_at=observed_at,
                ticket_id=ticket_id,
                accepted_cents=request.stake_cents,
                accepted_odds=accepted_odds,
                accepted_at=observed_at,
                storno_activated=spec.storno_activated,
                ticket_storno_deadline_at=deadline_at,
                reason=spec.submit_reason,
            )

        # Model the terms held by the simulated provider even when the caller
        # loses its response. A conditional ticket has no implicit activation.
        remote = self._remote_submits[request.intent_id]
        if remote.underlying_status == TicketStatus.REJECTED or (
                request.leg_role == LegRole.LEG2 and remote.ticket_id):
            remote.receipt = SubmissionProof(
                request.bookmaker, self._next_id("receipt"), observed_at, ticket_id=remote.ticket_id,
                evidence_type=("provider_rejection_receipt" if remote.underlying_status == TicketStatus.REJECTED
                               else "provider_ticket_query"),
                intent_id=request.intent_id, fixture=request.fixture, market_id=request.market_id,
                selection_id=request.selection_id, outcome=request.outcome, accepted_at=remote.accepted_at,
                accepted_cents=remote.accepted_cents, accepted_odds=remote.accepted_odds,
            )
        elif request.leg_role == LegRole.LEG1 and remote.ticket_id:
            window = get_storno_rule(request.bookmaker).window_seconds
            if deadline_at is None and window is not None:
                deadline_at = observed_at + window
            if deadline_at is not None and (spec.storno_activated is not None or window is not None):
                remote.receipt = Leg1ReceiptProof(
                    request.bookmaker, "receipt:" + remote.ticket_id, observed_at, ticket_id=remote.ticket_id,
                    intent_id=request.intent_id,
                    fixture=request.fixture, market_id=request.market_id, selection_id=request.selection_id,
                    outcome=request.outcome, accepted_at=observed_at, storno_activated=spec.storno_activated is not False,
                    ticket_storno_deadline_at=deadline_at,
                )
        self._record_call(
            method="submit_leg",
            execution_id=request.execution_id,
            intent_id=request.intent_id,
            bookmaker=request.bookmaker,
            leg_role=request.leg_role,
            timestamp=observed_at,
            status=result.status.value,
            stake_cents=result.accepted_cents if result.accepted_cents is not None else request.stake_cents,
            odds=result.accepted_odds if result.accepted_odds is not None else accepted_odds,
            reason=result.reason,
        )
        self._maybe_crash(
            AdapterBoundary.AFTER_SUBMIT_LEG,
            execution_id=request.execution_id,
            leg_role=request.leg_role,
            payload=result,
        )
        return result

    def _build_refund_evidence(
        self,
        request: CancelTicketRequest,
        spec: CancelFaultSpec,
        observed_at: float,
    ) -> tuple[DualProofCancellationEvidence, DualProofCancellationEvidence]:
        """Return ``(immediate_evidence, eventual_evidence)`` per ``RefundProofMode``."""
        mode = spec.refund_proof_mode
        book = request.bookmaker
        tid = request.ticket_id
        cents = request.expected_refund_cents

        valid_cancel = CancellationProof(
            ticket_id=tid,
            bookmaker=book,
            cancellation_ref=self._next_id("cref"),
            cancelled_at=observed_at,
            evidence_type="provider_cancellation_receipt",
        )
        valid_ledger = LedgerRefundConfirmation(
            ticket_id=tid,
            bookmaker=book,
            ledger_entry_id=self._next_id("ledg"),
            refunded_cents=cents,
            confirmed_at=observed_at,
            currency="EUR",
            source="ledger_payment",
        )
        bal_delta = BalanceDeltaObservation(
            bookmaker=book,
            delta_cents=cents,
            observed_at=observed_at,
            ticket_id=tid,
        )

        if mode in (RefundProofMode.VALID_DUAL_PROOF, RefundProofMode.UNCERTAIN_THEN_DUAL_PROOF):
            ev = DualProofCancellationEvidence(
                cancellation_proof=valid_cancel,
                ledger_refund=valid_ledger,
                balance_delta=bal_delta,
            )
            return ev, ev

        if mode in (RefundProofMode.BALANCE_DELTA_ONLY, RefundProofMode.UNCERTAIN_THEN_BALANCE_DELTA_ONLY):
            ev = DualProofCancellationEvidence(
                cancellation_proof=None,
                ledger_refund=None,
                balance_delta=bal_delta,
            )
            return ev, ev

        if mode in (RefundProofMode.TICKET_PROOF_WITHOUT_LEDGER, RefundProofMode.UNCERTAIN_THEN_TICKET_ONLY):
            ev = DualProofCancellationEvidence(
                cancellation_proof=valid_cancel,
                ledger_refund=None,
                balance_delta=bal_delta if spec.include_balance_delta_with_trap else None,
            )
            return ev, ev

        if mode == RefundProofMode.LEDGER_WITHOUT_TICKET_PROOF:
            ev = DualProofCancellationEvidence(
                cancellation_proof=None,
                ledger_refund=valid_ledger,
                balance_delta=bal_delta if spec.include_balance_delta_with_trap else None,
            )
            return ev, ev

        if mode == RefundProofMode.WRONG_REFUND_AMOUNT:
            wrong_cents = max(1, cents + int(spec.wrong_refund_delta_cents))
            if wrong_cents == cents:
                wrong_cents = cents + 1
            bad_ledger = LedgerRefundConfirmation(
                ticket_id=tid,
                bookmaker=book,
                ledger_entry_id=self._next_id("ledg-bad"),
                refunded_cents=wrong_cents,
                confirmed_at=observed_at,
                currency="EUR",
                source="ledger_payment",
            )
            ev = DualProofCancellationEvidence(
                cancellation_proof=valid_cancel,
                ledger_refund=bad_ledger,
            )
            return ev, ev

        if mode == RefundProofMode.MISMATCHED_TICKET_ID:
            bad_ledger = LedgerRefundConfirmation(
                ticket_id=f"{tid}-OTHER",
                bookmaker=book,
                ledger_entry_id=self._next_id("ledg-tid"),
                refunded_cents=cents,
                confirmed_at=observed_at,
                currency="EUR",
                source="ledger_payment",
            )
            ev = DualProofCancellationEvidence(
                cancellation_proof=valid_cancel,
                ledger_refund=bad_ledger,
            )
            return ev, ev

        if mode == RefundProofMode.MISMATCHED_BOOKMAKER:
            other_book = "NikeSK" if book != "NikeSK" else "FortunaSK"
            bad_ledger = LedgerRefundConfirmation(
                ticket_id=tid,
                bookmaker=other_book,
                ledger_entry_id=self._next_id("ledg-bm"),
                refunded_cents=cents,
                confirmed_at=observed_at,
                currency="EUR",
                source="ledger_payment",
            )
            ev = DualProofCancellationEvidence(
                cancellation_proof=valid_cancel,
                ledger_refund=bad_ledger,
            )
            return ev, ev

        if mode == RefundProofMode.RECYCLED_PROOF_REF:
            recycled_ref = valid_cancel.cancellation_ref
            bad_ledger = LedgerRefundConfirmation(
                ticket_id=tid,
                bookmaker=book,
                ledger_entry_id=recycled_ref,
                refunded_cents=cents,
                confirmed_at=observed_at,
                currency="EUR",
                source="ledger_payment",
            )
            ev = DualProofCancellationEvidence(
                cancellation_proof=valid_cancel,
                ledger_refund=bad_ledger,
            )
            return ev, ev

        if mode == RefundProofMode.SPLIT_ARRIVAL_VALID:
            imm = DualProofCancellationEvidence(
                cancellation_proof=valid_cancel,
                ledger_refund=None,
                balance_delta=bal_delta,
            )
            final = DualProofCancellationEvidence(
                cancellation_proof=valid_cancel,
                ledger_refund=valid_ledger,
                balance_delta=bal_delta,
            )
            return imm, final

        # UNCERTAIN_THEN_UNKNOWN
        empty = DualProofCancellationEvidence()
        return empty, empty

    def cancel_ticket(self, request: CancelTicketRequest) -> CancelTicketResult:
        """Deterministically simulate Leg 1 storno cancellation with dual-proof refund semantics."""
        assert_phase_b_offline_safety(self, env=self._env)
        if not isinstance(request, CancelTicketRequest):
            raise TypeError("request must be a CancelTicketRequest")

        self._cancel_attempts_by_intent[request.intent_id] = (
            self._cancel_attempts_by_intent.get(request.intent_id, 0) + 1
        )
        self._maybe_crash(
            AdapterBoundary.BEFORE_CANCEL_TICKET,
            execution_id=request.execution_id,
            leg_role=None,
            payload=request,
        )

        plan = self._plan_for(request.execution_id)
        spec = plan.cancel
        observed_at = float(request.requested_at) + max(0.0, float(spec.cancel_latency_sec))

        sw = evaluate_storno_window(
            request.bookmaker,
            request.accepted_at,
            observed_at,
            event_start_at=request.event_start_at,
            ticket_deadline_at=request.ticket_storno_deadline_at,
        )

        outcome = spec.cancel_outcome
        if spec.refund_proof_mode in (
            RefundProofMode.UNCERTAIN_THEN_DUAL_PROOF,
            RefundProofMode.UNCERTAIN_THEN_BALANCE_DELTA_ONLY,
            RefundProofMode.UNCERTAIN_THEN_TICKET_ONLY,
            RefundProofMode.UNCERTAIN_THEN_UNKNOWN,
        ):
            outcome = "uncertain"

        if spec.force_window_expired or outcome == "window_expired" or (
            not sw.eligible and sw.reason in ("storno_window_expired", "event_already_started")
        ):
            reason = spec.cancel_reason or sw.reason or "storno_window_expired"
            result = CancelTicketResult(
                status=CancelStatus.REJECTED_WINDOW_EXPIRED,
                bookmaker=request.bookmaker,
                ticket_id=request.ticket_id,
                observed_at=observed_at,
                evidence=DualProofCancellationEvidence(),
                reason=reason,
            )
        elif outcome == "unavailable" or not sw.eligible:
            reason = spec.cancel_reason or sw.reason or "storno_unavailable"
            result = CancelTicketResult(
                status=CancelStatus.REJECTED_UNAVAILABLE,
                bookmaker=request.bookmaker,
                ticket_id=request.ticket_id,
                observed_at=observed_at,
                evidence=DualProofCancellationEvidence(),
                reason=reason,
            )
        elif outcome == "rejected":
            result = CancelTicketResult(
                status=CancelStatus.REJECTED,
                bookmaker=request.bookmaker,
                ticket_id=request.ticket_id,
                observed_at=observed_at,
                evidence=DualProofCancellationEvidence(),
                reason=spec.cancel_reason or "provider_rejected_storno",
            )
        elif outcome == "uncertain":
            imm_ev, final_ev = self._build_refund_evidence(request, spec, observed_at)
            rem_status = (
                TicketStatus.UNKNOWN
                if spec.refund_proof_mode == RefundProofMode.UNCERTAIN_THEN_UNKNOWN
                else TicketStatus.CANCELLED
            )
            self._remote_cancels[request.intent_id] = _RemoteCancelRecord(
                execution_id=request.execution_id,
                intent_id=request.intent_id,
                bookmaker=request.bookmaker,
                ticket_id=request.ticket_id,
                expected_refund_cents=request.expected_refund_cents,
                accepted_at=request.accepted_at,
                cancelled_at=observed_at,
                status=rem_status,
                evidence=imm_ev,
                final_evidence=final_ev,
                delayed_polls_remaining=max(0, int(spec.delayed_cancel_polls)),
                reason=spec.cancel_reason or "storno_timeout_uncertain",
            )
            result = CancelTicketResult(
                status=CancelStatus.UNCERTAIN,
                bookmaker=request.bookmaker,
                ticket_id=request.ticket_id,
                observed_at=observed_at,
                evidence=DualProofCancellationEvidence(),
                reason=spec.cancel_reason or "storno_timeout_network_drop",
            )
        else:
            imm_ev, final_ev = self._build_refund_evidence(request, spec, observed_at)
            self._remote_cancels[request.intent_id] = _RemoteCancelRecord(
                execution_id=request.execution_id,
                intent_id=request.intent_id,
                bookmaker=request.bookmaker,
                ticket_id=request.ticket_id,
                expected_refund_cents=request.expected_refund_cents,
                accepted_at=request.accepted_at,
                cancelled_at=observed_at,
                status=TicketStatus.CANCELLED,
                evidence=imm_ev,
                final_evidence=final_ev,
                delayed_polls_remaining=max(0, int(spec.delayed_cancel_polls)),
                reason=spec.cancel_reason or "storno_processed",
            )
            result = CancelTicketResult(
                status=CancelStatus.CANCELLED,
                bookmaker=request.bookmaker,
                ticket_id=request.ticket_id,
                observed_at=observed_at,
                evidence=imm_ev,
                reason=spec.cancel_reason or "storno_processed",
            )

        self._record_call(
            method="cancel_ticket",
            execution_id=request.execution_id,
            intent_id=request.intent_id,
            bookmaker=request.bookmaker,
            leg_role=None,
            timestamp=observed_at,
            status=result.status.value,
            stake_cents=request.expected_refund_cents,
            reason=result.reason,
        )
        self._maybe_crash(
            AdapterBoundary.AFTER_CANCEL_TICKET,
            execution_id=request.execution_id,
            leg_role=None,
            payload=result,
        )
        return result

    def query_ticket_status(self, request: TicketStatusRequest) -> TicketStatusResult:
        """Query simulated remote provider state to reconcile ``*_UNCERTAIN`` outcomes."""
        assert_phase_b_offline_safety(self, env=self._env)
        if not isinstance(request, TicketStatusRequest):
            raise TypeError("request must be a TicketStatusRequest")

        self._maybe_crash(
            AdapterBoundary.BEFORE_QUERY_TICKET_STATUS,
            execution_id=request.execution_id,
            leg_role=request.leg_role,
            payload=request,
        )

        observed_at = float(request.queried_at)
        if request.for_cancellation:
            rem_cancel = self._remote_cancels.get(request.intent_id)
            if rem_cancel is None:
                # Crash happened BEFORE_CANCEL_TICKET reached remote provider (or cancel rejected).
                result = TicketStatusResult(
                    status=TicketStatus.UNKNOWN,
                    bookmaker=request.bookmaker,
                    observed_at=observed_at,
                    ticket_id=request.ticket_id,
                    dual_proof=DualProofCancellationEvidence(),
                    reason="cancellation_not_found_on_provider",
                )
            elif rem_cancel.delayed_polls_remaining > 0:
                rem_cancel.delayed_polls_remaining -= 1
                result = TicketStatusResult(
                    status=TicketStatus.PENDING,
                    bookmaker=request.bookmaker,
                    observed_at=observed_at,
                    ticket_id=rem_cancel.ticket_id,
                    dual_proof=rem_cancel.evidence,
                    reason="cancellation_pending_ledger_settlement",
                )
            elif rem_cancel.status == TicketStatus.CANCELLED:
                result = TicketStatusResult(
                    status=TicketStatus.CANCELLED,
                    bookmaker=request.bookmaker,
                    observed_at=observed_at,
                    ticket_id=rem_cancel.ticket_id,
                    dual_proof=rem_cancel.final_evidence,
                    reason=rem_cancel.reason,
                )
            else:
                result = TicketStatusResult(
                    status=TicketStatus.UNKNOWN,
                    bookmaker=request.bookmaker,
                    observed_at=observed_at,
                    ticket_id=rem_cancel.ticket_id,
                    dual_proof=rem_cancel.final_evidence,
                    reason=rem_cancel.reason or "cancellation_status_unknown",
                )
        else:
            rem_sub = self._remote_submits.get(request.intent_id)
            if rem_sub is None:
                # An absent order supplies no receipt or selection evidence.
                result = TicketStatusResult(
                    status=TicketStatus.UNKNOWN,
                    bookmaker=request.bookmaker,
                    observed_at=observed_at,
                    reason="no_provider_record",
                )
            elif rem_sub.delayed_polls_remaining > 0:
                rem_sub.delayed_polls_remaining -= 1
                result = TicketStatusResult(
                    status=TicketStatus.PENDING,
                    bookmaker=request.bookmaker,
                    observed_at=observed_at,
                    reason="ticket_acceptance_pending",
                )
            elif rem_sub.underlying_status in (TicketStatus.CONFIRMED, TicketStatus.CAPPED):
                proof_book = (
                    ("NikeSK" if rem_sub.bookmaker != "NikeSK" else "FortunaSK")
                    if rem_sub.reconcile_wrong_bookmaker
                    else rem_sub.bookmaker
                )
                proof = (
                    None
                    if rem_sub.reconcile_missing_proof
                    else ProviderOutcomeProof(
                        bookmaker=proof_book,
                        proof_ref=self._next_id("qprf"),
                        observed_at=observed_at,
                        ticket_id=rem_sub.ticket_id,
                        evidence_type="provider_ticket_query",
                    )
                )
                if proof is not None and rem_sub.receipt is not None:
                    proof = replace(rem_sub.receipt, bookmaker=proof.bookmaker, proof_ref=proof.proof_ref,
                                    observed_at=proof.observed_at)
                result = TicketStatusResult(
                    status=rem_sub.underlying_status,
                    bookmaker=rem_sub.bookmaker,
                    observed_at=observed_at,
                    ticket_id=rem_sub.ticket_id,
                    accepted_cents=rem_sub.accepted_cents,
                    accepted_odds=rem_sub.accepted_odds,
                    accepted_at=rem_sub.accepted_at,
                    provider_proof=proof,
                    reason=rem_sub.reason,
                )
            elif rem_sub.underlying_status == TicketStatus.REJECTED:
                proof_book = (
                    ("NikeSK" if rem_sub.bookmaker != "NikeSK" else "FortunaSK")
                    if rem_sub.reconcile_wrong_bookmaker
                    else rem_sub.bookmaker
                )
                proof = (
                    None
                    if rem_sub.reconcile_missing_proof or rem_sub.receipt is None
                    else replace(rem_sub.receipt, bookmaker=proof_book, proof_ref=self._next_id("qrej"),
                                 observed_at=observed_at)
                )
                result = TicketStatusResult(
                    status=TicketStatus.REJECTED,
                    bookmaker=rem_sub.bookmaker,
                    observed_at=observed_at,
                    provider_proof=proof,
                    reason=rem_sub.reason or "reconciled_provider_rejected",
                )
            else:
                result = TicketStatusResult(
                    status=TicketStatus.UNKNOWN,
                    bookmaker=rem_sub.bookmaker,
                    observed_at=observed_at,
                    reason=rem_sub.reason or "provider_status_unknown",
                )

        self._record_call(
            method="query_ticket_status",
            execution_id=request.execution_id,
            intent_id=request.intent_id,
            bookmaker=request.bookmaker,
            leg_role=request.leg_role,
            timestamp=observed_at,
            status=result.status.value,
            stake_cents=result.accepted_cents,
            odds=result.accepted_odds,
            reason=result.reason,
        )
        self._maybe_crash(
            AdapterBoundary.AFTER_QUERY_TICKET_STATUS,
            execution_id=request.execution_id,
            leg_role=request.leg_role,
            payload=result,
        )
        return result


__all__ = [
    "AdapterBoundary",
    "AdapterCallRecord",
    "AdapterCrashRule",
    "AdapterSimulatedCrash",
    "BookmakerCapDropRule",
    "CancelFaultSpec",
    "DeterministicMockAdapter",
    "ExecutionFaultPlan",
    "LegFaultSpec",
    "RefundProofMode",
]
