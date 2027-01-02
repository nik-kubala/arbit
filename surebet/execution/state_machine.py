"""Offline 2-leg execution state machine enforcing R16 safety invariants.

Deterministic 16-state lifecycle, storno-first leg ordering, exact fixed-cent
Leg 2 recalculation, zero automatic retry on ``*_UNCERTAIN``, strict allowlisted
dual-proof storno confirmation (``CancellationProof`` + independent
``LedgerRefundConfirmation``), fail-closed kill-switch / offline-only Phase B
guard, and crash-safe SQLite WAL recovery. Pure Python stdlib only, 100% offline.
"""
from __future__ import annotations

import math
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from decimal import Decimal
from enum import Enum
from fractions import Fraction
from typing import Any

from .calculator import (
    CapSpec,
    caps_whole,
    fit_fixed,
    fit_suggested,
    is_over_cap_fixed,
    parse_price,
    parse_price_fraction,
    whole_euros,
    worst_net_cents,
)
from .journal import (
    ALLOWED_CANCELLATION_EVIDENCE_TYPES,
    ALLOWED_LEDGER_REFUND_SOURCES,
    ALLOWED_PROVIDER_OUTCOME_EVIDENCE_TYPES,
    ALLOWED_TRANSITIONS,
    BalanceDeltaInsufficientError,
    ExecutionError,
    ExecutionJournal,
    ExecutionRecord,
    ExecutionState,
    IntentSpec,
    InvalidStateTransitionError,
    JournalCommitResult,
    JournalIntegrityError,
    LiveExecutionForbiddenError,
    RecoveredExecution,
    StornoConfirmationError,
    TERMINAL_STATES,
    UNCERTAIN_STATES,
    UncertainOutcomeRetryForbiddenError,
    recover_all_inflight,
    recover_execution,
)
from .policy import (
    AcceptedTicketRecord,
    ActiveHoldRecord,
    EventIdentity,
    ExecutionPolicy,
    LegQuote,
    OpenExposure,
    PolicyEvaluation,
    PolicyIssue,
    evaluate_policy,
    evaluate_pilot_policy,
)
from . import pilot_settlement
from .storno import (PILOT_V2_STORNO_RESERVE_S, OrderedLeg, canonical_bookmaker,
                     evaluate_storno_window, get_storno_rule, select_leg_order)

OFFLINE_ONLY_PHASE_B: bool = True
PHASE_B_LIVE_EXECUTION_ENV: str = "PHASE_B_LIVE_EXECUTION"
_OFFLINE_ENV_FALSE_VALUES: frozenset[str] = frozenset({"", "0", "false", "off", "no"})

_BALANCE_DELTA_LABELS: frozenset[str] = frozenset(
    {
        "balance_delta",
        "balance_change",
        "balance_diff",
        "wallet_delta",
        "account_balance_delta",
        "account_delta",
    }
)


def is_live_execution_requested(env: Mapping[str, str] | None = None) -> bool:
    """Return True if ``PHASE_B_LIVE_EXECUTION`` is set to any non-zero/non-false value (fail-closed)."""
    source = os.environ if env is None else env
    raw = source.get(PHASE_B_LIVE_EXECUTION_ENV)
    if raw is None:
        return False
    return str(raw).strip().lower() not in _OFFLINE_ENV_FALSE_VALUES


def assert_offline_only(env: Mapping[str, str] | None = None) -> None:
    """Fail-closed Phase B guard forbidding any live bookmaker execution attempt."""
    if not OFFLINE_ONLY_PHASE_B or is_live_execution_requested(env):
        raise LiveExecutionForbiddenError(
            f"Live execution is strictly forbidden in Phase B ({PHASE_B_LIVE_EXECUTION_ENV} must remain 0/unset)"
        )


def _is_balance_delta_label(label: str) -> bool:
    norm = label.strip().lower().replace("-", "_").replace(" ", "_")
    if norm in _BALANCE_DELTA_LABELS:
        return True
    return "balance" in norm and any(tok in norm for tok in ("delta", "diff", "change"))


def _is_finite_num(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, Decimal):
        return value.is_finite()
    if isinstance(value, Fraction):
        return True
    if isinstance(value, (int, float)):
        try:
            return math.isfinite(float(value))
        except OverflowError:
            return False
    return False


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _format_exact_price(value: Any) -> str:
    d = parse_price(value)
    # Keep rational storage when the exact expansion exceeds the decimal reader's limit.
    if d is not None and (not isinstance(value, Fraction) or parse_price(d) is not None):
        return format(d, "f")
    f = parse_price_fraction(value)
    if f is not None:
        return f"{f.numerator}/{f.denominator}"
    return str(value)


def _parse_stored_price(value: Any) -> Fraction | None:
    if isinstance(value, str) and "/" in value:
        parts = value.split("/", 1)
        try:
            f = Fraction(int(parts[0]), int(parts[1]))
        except (ValueError, ZeroDivisionError):
            return None
        return f if f > 1 else None
    return parse_price_fraction(value)


class _ImplicitProofLabel(str):
    """Keep historical normalized defaults distinguishable at provider ingress."""


class CreditFinality(str, Enum):
    FINAL = "final"
    PENDING = "pending"
    REVERSED = "reversed"
    UNKNOWN = "unknown"


REFUND_SCHEMA = "refund_credit/v1"
# (canonical bookmaker, independent ledger source, exact native status).
# No real provider has demonstrated an irrevocable principal credit yet.
_FINAL_CREDIT_STATUSES: frozenset[tuple[str, str, str]] = frozenset()
# The DOM scan must also see a counter-entry carrying only a status and text.
REVERSED_CREDIT_STATUSES = frozenset({"reversed", "reversal", "revoked"})
PENDING_CREDIT_STATUSES = frozenset({"pending"})


class _SimulatorStatus(str, Enum):
    """In-process MockPilotAdapter only. The string on a wire is never trusted."""

    REFUNDED = "simulated_refund"


def credit_finality(bookmaker: str, source: str, status: str | None) -> CreditFinality:
    if status is _SimulatorStatus.REFUNDED and source in ("ledger_refund", "ledger_credit"):
        return CreditFinality.FINAL
    if type(status) is not str or type(source) is not str or type(bookmaker) is not str:
        return CreditFinality.UNKNOWN
    if status.casefold() in REVERSED_CREDIT_STATUSES:
        return CreditFinality.REVERSED
    if status.casefold() in PENDING_CREDIT_STATUSES:
        return CreditFinality.PENDING
    if (bookmaker, source, status) in _FINAL_CREDIT_STATUSES:
        return CreditFinality.FINAL
    return CreditFinality.UNKNOWN


def supports_final_refund(bookmaker: str) -> bool:
    """Whether an independent source can ever prove final credit for this first leg."""
    return any(book == bookmaker and source in ALLOWED_LEDGER_REFUND_SOURCES
               and type(status) is str and bool(status.strip())
               and credit_finality(book, source, status) is CreditFinality.FINAL
               for book, source, status in _FINAL_CREDIT_STATUSES)


@dataclass(frozen=True)
class CancellationProof:
    """Explicit provider-level proof that the Leg 1 ticket was cancelled."""

    ticket_id: str
    bookmaker: str
    cancellation_ref: str
    cancelled_at: float
    evidence_type: str = _ImplicitProofLabel("provider_cancellation_receipt")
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
        et = self.evidence_type.strip().lower()
        if _is_balance_delta_label(et):
            raise BalanceDeltaInsufficientError("Balance delta cannot serve as CancellationProof")
        if et not in ALLOWED_CANCELLATION_EVIDENCE_TYPES:
            raise StornoConfirmationError(
                f"evidence_type {self.evidence_type!r} is not in ALLOWED_CANCELLATION_EVIDENCE_TYPES"
            )
        if not _is_finite_num(self.cancelled_at):
            raise StornoConfirmationError("CancellationProof.cancelled_at must be a finite timestamp")


@dataclass(frozen=True)
class LedgerRefundConfirmation:
    """Independent accounting ledger credit confirming refunded cents == leg1_accepted_cents."""

    ticket_id: str
    bookmaker: str
    ledger_entry_id: str
    refunded_cents: int
    confirmed_at: float
    currency: str = _ImplicitProofLabel("EUR")
    source: str = _ImplicitProofLabel("ledger_payment")
    metadata: dict[str, Any] = field(default_factory=dict)
    # Provider ingress only. Replayed normalized journal records are not provider observations.
    direction: str | None = None
    entry_type: str | None = None
    credit_finality: CreditFinality | None = None
    provider_status: str | None = None
    observed_at: float | None = None
    schema: str | None = None

    @property
    def legacy_normalized(self) -> bool:
        """Only for the original offline model, never a provider ingress."""
        return all(v is None for v in (self.direction, self.entry_type, self.schema,
                                       self.credit_finality, self.provider_status, self.observed_at))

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
        src = self.source.strip().lower()
        if _is_balance_delta_label(src):
            raise BalanceDeltaInsufficientError("Balance delta cannot serve as LedgerRefundConfirmation")
        if src not in ALLOWED_LEDGER_REFUND_SOURCES:
            raise StornoConfirmationError(
                f"source {self.source!r} is not in ALLOWED_LEDGER_REFUND_SOURCES"
            )
        if not _is_finite_num(self.confirmed_at):
            raise StornoConfirmationError("LedgerRefundConfirmation.confirmed_at must be a finite timestamp")


def validate_refund_finality(
    cancellation_proof: CancellationProof | None, ledger_refund: LedgerRefundConfirmation | None, *,
    bookmaker: str, ticket_id: str, observed_at: float, received_at: float,
    expected_refund_cents: int | None = None, accepted_at: float | None = None,
    complete: bool = False,
) -> None:
    """Validate every supplied half atomically, before storing or joining it.

    Parsers can inspect incomplete evidence without an acceptance record. Only
    complete=True, with the original fill and an independent receipt clock, can
    authorize a terminal transition. Neither a balance nor a wire enum proves
    provider finality. Failures contain stable, non-identifying codes only.
    """
    def identifier(value: Any) -> bool:
        return type(value) is str and bool(value) and value == value.strip()

    def timestamp(value: Any) -> bool:
        return type(value) in (float, int) and _is_finite_num(value) and value > 0

    cp, lr = cancellation_proof, ledger_refund
    if not identifier(bookmaker) or not identifier(ticket_id) or canonical_bookmaker(bookmaker) != bookmaker:
        raise StornoConfirmationError("refund_unbound")
    if (not timestamp(observed_at) or not timestamp(received_at) or observed_at > received_at
            or (accepted_at is not None and (not timestamp(accepted_at) or accepted_at > observed_at))):
        raise StornoConfirmationError("refund_time_invalid")
    if complete and (cp is None or lr is None or accepted_at is None or expected_refund_cents is None):
        raise StornoConfirmationError("refund_unbound")
    if expected_refund_cents is not None and (type(expected_refund_cents) is not int or expected_refund_cents <= 0):
        raise StornoConfirmationError("refund_unbound")
    for proof, cls in ((cp, CancellationProof), (lr, LedgerRefundConfirmation)):
        if proof is not None and (
            type(proof) is not cls or type(proof.metadata) is not dict or vars(proof).keys() != cls.__dataclass_fields__.keys()
            or not identifier(proof.bookmaker) or not identifier(proof.ticket_id)
            or proof.bookmaker != bookmaker or proof.ticket_id != ticket_id
        ):
            raise StornoConfirmationError("refund_unbound")
    if cp is not None:
        if (not identifier(cp.cancellation_ref) or not identifier(cp.evidence_type)
                or cp.evidence_type not in ALLOWED_CANCELLATION_EVIDENCE_TYPES):
            raise StornoConfirmationError("refund_unbound")
        if (not timestamp(cp.cancelled_at) or cp.cancelled_at > observed_at
                or accepted_at is not None and cp.cancelled_at < accepted_at):
            raise StornoConfirmationError("refund_time_invalid")
    if lr is not None:
        if type(lr.schema) is not str or lr.schema != REFUND_SCHEMA:
            raise StornoConfirmationError("schema_invalid")
        if (not identifier(lr.ledger_entry_id) or not identifier(lr.source)
                or lr.source not in ALLOWED_LEDGER_REFUND_SOURCES
                or not identifier(lr.currency) or lr.currency != "EUR"
                or not identifier(lr.direction) or lr.direction != "credit"
                or not identifier(lr.entry_type) or lr.entry_type != "storno_refund"
                or type(lr.refunded_cents) is not int or lr.refunded_cents <= 0
                or expected_refund_cents is not None and (
                    type(expected_refund_cents) is not int or lr.refunded_cents != expected_refund_cents)
                or cp is not None and cp.cancellation_ref.casefold() == lr.ledger_entry_id.casefold()):
            raise StornoConfirmationError("refund_conflict")
        status = credit_finality(bookmaker, lr.source, lr.provider_status)
        if status is CreditFinality.REVERSED or lr.credit_finality is CreditFinality.REVERSED:
            raise StornoConfirmationError("refund_reversed")
        if status is not CreditFinality.FINAL or lr.credit_finality is not status:
            raise StornoConfirmationError("refund_nonfinal")
        if (not timestamp(lr.confirmed_at) or not timestamp(lr.observed_at)
                or not lr.confirmed_at <= lr.observed_at <= observed_at
                or cp is not None and cp.cancelled_at > lr.confirmed_at
                or accepted_at is not None and accepted_at > lr.confirmed_at):
            raise StornoConfirmationError("refund_time_invalid")
    if (cp and cp.metadata) or (lr and lr.metadata):
        from .readers.models import consistent_refund_metadata
        if not consistent_refund_metadata(cp, lr):
            raise StornoConfirmationError("refund_conflict")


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
        if not isinstance(self.evidence_type, str) or not self.evidence_type.strip():
            raise ExecutionError("ProviderOutcomeProof.evidence_type must be non-empty")
        et = self.evidence_type.strip().lower()
        if _is_balance_delta_label(et):
            raise BalanceDeltaInsufficientError("Balance delta alone cannot reconcile uncertain submit outcome")
        if et not in ALLOWED_PROVIDER_OUTCOME_EVIDENCE_TYPES:
            raise ExecutionError(
                f"evidence_type {self.evidence_type!r} is not in ALLOWED_PROVIDER_OUTCOME_EVIDENCE_TYPES"
            )


@dataclass(frozen=True, kw_only=True)
class SubmissionProof(ProviderOutcomeProof):
    """One provider response to a specific intent. A rejection issues no ticket."""

    intent_id: str
    fixture: str
    market_id: str
    selection_id: str
    outcome: str
    accepted_at: float | None = None
    accepted_cents: int | None = None
    accepted_odds: Any = None
    schema: str | None = None
    leg: int | None = None
    status: str | None = None
    provider_at: float | None = None
    storno_activated: bool | None = None
    ticket_storno_deadline_at: float | None = None


@dataclass(frozen=True, kw_only=True)
class Leg1ReceiptProof(ProviderOutcomeProof):
    """Original ticket terms observed together in one provider response.

    A plain ProviderOutcomeProof proves only the fill. Keep its serialized
    shape unchanged for replay of commands written before receipt binding.
    """

    intent_id: str
    fixture: str
    market_id: str
    selection_id: str
    outcome: str
    accepted_at: float
    storno_activated: bool
    ticket_storno_deadline_at: float
    accepted_cents: int | None = None
    accepted_odds: str | None = None
    schema: str | None = None
    leg: int | None = None
    status: str | None = None
    provider_at: float | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        if (not isinstance(self.ticket_id, str) or not self.ticket_id.strip()
                or type(self.intent_id) is not str or not self.intent_id.strip()
                or type(self.storno_activated) is not bool
                or any(type(t) not in (int, float) or not _is_finite_num(t)
                       for t in (self.accepted_at, self.observed_at, self.ticket_storno_deadline_at))):
            raise ExecutionError("Invalid Leg 1 receipt evidence")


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
        return replace(leg, storno_verified=leg.storno_verified is True, storno_activated=leg.storno_activated is True)
    if not isinstance(leg, Mapping):
        raise TypeError(f"Expected LegQuote or Mapping, got {type(leg).__name__}")
    raw_price = leg["price"]
    parsed_frac = _parse_stored_price(raw_price) if isinstance(raw_price, str) and "/" in raw_price else None
    return LegQuote(
        bookmaker=str(leg["bookmaker"]),
        price=parsed_frac if parsed_frac is not None else raw_price,
        outcome=leg.get("outcome", ""),
        fixture=leg.get("fixture", ""),
        market_id=leg.get("market_id", ""),
        selection_id=leg.get("selection_id", ""),
        confirmed_at=leg.get("confirmed_at"),
        status=str(leg.get("status", "open")),
        currency=str(leg.get("currency", "EUR")),
        semantics=leg.get("semantics"),
        event_start_at=leg.get("event_start_at"),
        is_live=bool(leg.get("is_live", False)),
        storno_verified=leg.get("storno_verified", True) is True,
        storno_activated=leg.get("storno_activated", True) is True,
        ticket_storno_deadline_at=leg.get("ticket_storno_deadline_at"),
    )


def _selection_identity(leg: LegQuote | Leg1ReceiptProof | SubmissionProof) -> tuple[str, ...] | None:
    """Bookmaker is checked separately. A price refresh cannot retarget the hedge."""
    identity = (leg.fixture, leg.market_id, leg.selection_id, leg.outcome)
    return identity if all(type(part) is str and part.strip() for part in identity) else None


def _same_selection(planned: LegQuote, quote: LegQuote | Leg1ReceiptProof | SubmissionProof) -> bool:
    expected = _selection_identity(planned)
    return expected is not None and expected == _selection_identity(quote)


def _require_submission_proof(proof: ProviderOutcomeProof, leg: LegQuote, intent_id: str,
                              submitted: float | None, now: float, *, rejected: bool,
                              ticket_id: str | None, accepted_at: float | None,
                              accepted_cents: int | None, accepted_odds: Any) -> None:
    if (not isinstance(proof, SubmissionProof) or proof.intent_id != intent_id
            or not _same_selection(leg, proof) or not _is_finite_num(submitted)
            or not submitted <= proof.observed_at <= now):
        raise ExecutionError("Unbound or stale provider response")
    kind = proof.evidence_type.strip().lower()
    if rejected:
        if (kind != "provider_rejection_receipt" or any(v is not None for v in (
                ticket_id, accepted_at, accepted_cents, accepted_odds, proof.ticket_id,
                proof.accepted_at, proof.accepted_cents, proof.accepted_odds))):
            raise ExecutionError("Expected an explicit rejection without a fill")
        return
    if (kind not in {"provider_ticket_query", "provider_order_status", "provider_receipt", "account_history_ticket"}
            or type(ticket_id) is not str or not ticket_id.strip()
            or ticket_id != proof.ticket_id or ticket_id != ticket_id.strip()
            or not _is_finite_num(accepted_at) or not _is_finite_num(proof.accepted_at)
            or proof.accepted_at != accepted_at or not submitted <= accepted_at <= proof.observed_at
            or not _is_strict_int(proof.accepted_cents) or proof.accepted_cents != accepted_cents
            or parse_price_fraction(proof.accepted_odds) != parse_price_fraction(accepted_odds)):
        raise ExecutionError("Provider response does not establish this fill")


def _same_future_start(planned: Any, observed: Any, now: float) -> bool:
    return (all(type(t) in (int, float) and _is_finite_num(t) for t in (planned, observed))
            and observed == planned and now < observed)


def receipt_window_seconds(bookmaker: str) -> int:
    """Upper bound for a protected receipt. The ticket must separately prove activation and expiry."""
    rule = get_storno_rule(bookmaker)
    seconds = rule.min_window_seconds if rule.online_conditional else rule.window_seconds
    if not rule.is_verified_online_cancellable or type(seconds) is not int or seconds <= 0:
        raise ValueError("press_deadline_missing")
    return seconds


def _conditional_deadline(bookmaker: str, accepted_at: float) -> float | None:
    seconds = get_storno_rule(bookmaker).min_window_seconds
    if seconds is None:
        return None
    return _deadline_after(accepted_at, seconds)


def _deadline_after(accepted_at: float, seconds: int) -> float:
    # Match the decimal window check without rounding the stored upper bound up.
    bound = Decimal(str(accepted_at)) + seconds
    deadline = min(float(bound), accepted_at + seconds)
    return math.nextafter(deadline, -math.inf) if Decimal(str(deadline)) > bound else deadline


def _protected_leg1(leg: LegQuote, runtime: Mapping[str, Any], activated: bool | None,
                    deadline: float | None, *, now_ts: float | None = None) -> LegQuote:
    """A later receipt or a restart cannot extend or reactivate prior protection."""
    prior = runtime.get("leg1_storno_deadline_at")
    deadlines = (leg.ticket_storno_deadline_at, runtime.get("leg1_prepared_deadline_at"), prior, deadline)
    if any(t is not None and not _is_finite_num(t) for t in deadlines):
        raise ValueError("Invalid Leg 1 storno deadline")
    # Legacy rows can contain a True copied from the plan, even following a
    # crash. Only a new acceptance transition can establish provenance.
    accepted = runtime.get("leg1_accepted_at") is not None
    source = runtime.get("leg1_protection_source")
    queried = runtime.get("leg1_reconciled_at")
    proven = (not accepted or (source == "submit" and
              (prior is not None or not get_storno_rule(leg.bookmaker).online_conditional)) or
              (source == "ticket" and now_ts is not None and _is_finite_num(queried)
               and queried <= now_ts and prior is not None))
    return replace(
        leg,
        storno_activated=(proven and leg.storno_activated is True
                          and runtime.get("leg1_storno_activated", not accepted) is True
                          and (activated is None or activated is True)),
        ticket_storno_deadline_at=min((t for t in deadlines if t is not None), default=None),
    )


def _deadline_value(deadline: float) -> int | float:
    """Equivalent integer/float seconds must replay without rounding a deadline up."""
    if type(deadline) not in (int, float) or not _is_finite_num(deadline):
        raise ValueError("Storno deadline must be a finite timestamp")
    return int(deadline) if deadline == int(deadline) else deadline


def _receipt_evidence(activated: bool | None, deadline: float | None) -> dict[str, Any]:
    """Bind the receipt to the command, retaining legacy hashes when evidence is absent."""
    evidence: dict[str, Any] = {}
    if activated is not None:
        if type(activated) is not bool:
            raise ValueError("storno_activated must be a bool or None")
        evidence["storno_activated"] = activated
    if deadline is not None:
        evidence["ticket_storno_deadline_at"] = _deadline_value(deadline)
    return evidence


def _protection_block(leg: LegQuote, accepted_at: float, now: float, is_live: bool, margin: float,
                      *, pilot_v2_submit: bool = False) -> str | None:
    """R16 describes a ticket; an intent additionally needs positive time within the hard cap."""
    if leg.storno_verified is not True:
        return "storno_unverified"
    if leg.event_start_at is None:
        return "missing_event_start"
    window = evaluate_storno_window(
        leg.bookmaker, accepted_at, now, event_start_at=leg.event_start_at, is_live=is_live or leg.is_live,
        storno_activated=leg.storno_activated, ticket_deadline_at=leg.ticket_storno_deadline_at,
        safety_margin_sec=0 if pilot_v2_submit else margin,
    )
    if not window.eligible or window.remaining_sec is None or window.remaining_sec <= 0:
        return window.reason or "storno_window_expired"
    if pilot_v2_submit:
        # A veto on a new bet must leave the remaining time available for cancellation.
        end = min(Decimal(str(window.deadline_at)), Decimal(str(accepted_at)) + receipt_window_seconds(leg.bookmaker))
        if Decimal(str(now)) + max(Decimal(str(margin)), PILOT_V2_STORNO_RESERVE_S) >= end:
            return "storno_reserve_exhausted"
    if window.rule.window_seconds is not None:
        remaining = Decimal(str(accepted_at)) + window.rule.window_seconds - Decimal(str(now))
        if remaining <= 0 or remaining < Decimal(str(margin)):
            return "storno_window_expired"
    return None


def _leg_to_dict(leg: LegQuote) -> dict[str, Any]:
    d = asdict(leg)
    d["price"] = _format_exact_price(leg.price)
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
        # A partial or mixed pilot event must survive projection as a veto.
        revalidation = event.get("revalidation")
        ambiguous = (any(k in event for k in ("settlement_proof", "settlement_risk_codes", "pilot"))
                     or isinstance(revalidation, Mapping) and "pilot" in revalidation)
        if pilot_settlement.is_v2(event.get("pilot_plan")):
            ambiguous |= pilot_settlement.event_conflict(event, event["pilot_plan"])
        elif "pilot_plan" in event:
            ambiguous |= pilot_settlement.publication_conflict({k: v for k, v in event.items() if k != "pilot_plan"})
        return {
            **({"pilot_plan": None if ambiguous else event["pilot_plan"]}
               if ambiguous or "pilot_plan" in event else {}),
            **({"receipt_schema": event["receipt_schema"]} if "receipt_schema" in event else {}),
            **{k: event[k] for k in ("net_terms", "reservation_binding") if k in event},
            "event_id": event.get("event_id", ""),
            "canonical_id": event.get("canonical_id", ""),
            "sport": event.get("sport", ""),
            "home": event.get("home", ""),
            "away": event.get("away", ""),
            "start": event.get("start"),
            "legs": [dict(l) for l in (event.get("legs") or ())],
        }
    raise TypeError("Invalid event specification")


def _execution_net(snapshot, first, left, second, right):
    from . import live_policy as live
    event = snapshot.get("event") or {}
    if "net_terms" not in event and "reservation_binding" not in event:
        return worst_net_cents(first, left, second, right)
    try:
        return live.check_net(first, left, second, right, snapshot["pilot_min_roi_bp"],
                              **event["net_terms"]).net_cents
    except (KeyError, TypeError, live.NetVeto):
        return None


def _select_initial_anchor_euros(price1: Any, price2: Any, cap: CapSpec, explicit_anchor: int | None) -> int:
    if explicit_anchor is not None:
        if not _is_strict_int(explicit_anchor) or explicit_anchor < 0:
            raise ValueError("anchor_euros must be a non-negative integer")
        return explicit_anchor
    if cap.leg_cap_euros is not None:
        max_anchor = cap.leg_cap_euros
    elif cap.total_cap_euros is not None:
        max_anchor = max(0, cap.total_cap_euros - 1)
    else:
        max_anchor = 15
    if cap.total_cap_euros is not None:
        max_anchor = min(max_anchor, max(0, cap.total_cap_euros - 1))
    if max_anchor < 1:
        return 0
    low = max(1, max_anchor - 500)
    for cand in range(max_anchor, low - 1, -1):
        s1, s2 = fit_suggested(0, cand, (price1, price2), cap)
        w = worst_net_cents(s1, price1, s2, price2)
        if w is not None and w > 0:
            return cand
    return max_anchor


def _cap_for_leg2(policy: ExecutionPolicy, daily_turnover_remaining_cents: int | None) -> CapSpec:
    """Build CapSpec for sizing unplaced Leg 2 (preserving exact accepted Leg 1 cents).

    Keeps ``per_arb_cap_cents`` separate from ``daily_turnover_cap_cents`` so cross-midnight
    hedges and daily remaining budgets never falsely reject an already-accepted Leg 1.
    """
    leg2_cap_candidates: list[int] = []
    if policy.per_leg_cap_cents is not None and policy.per_leg_cap_cents > 0:
        leg2_cap_candidates.append(policy.per_leg_cap_cents)
    if daily_turnover_remaining_cents is not None:
        if not _is_strict_int(daily_turnover_remaining_cents) or daily_turnover_remaining_cents < 0:
            raise ValueError("daily_turnover_remaining_cents must be a non-negative integer")
        leg2_cap_candidates.append(daily_turnover_remaining_cents)

    leg_cap_euros = whole_euros(min(leg2_cap_candidates)) if leg2_cap_candidates else None
    total_cap_cents = (
        policy.per_arb_cap_cents
        if (policy.per_arb_cap_cents is not None and policy.per_arb_cap_cents > 0)
        else None
    )
    total_cap_euros = whole_euros(total_cap_cents) if total_cap_cents is not None else None
    return CapSpec(
        leg_cap_euros=leg_cap_euros,
        total_cap_cents=total_cap_cents,
        total_cap_euros=total_cap_euros,
    )


def _is_leg2_over_cap(
    leg1_cents: int,
    leg2_cents: int,
    policy: ExecutionPolicy,
    daily_turnover_remaining_cents: int | None = None,
) -> bool:
    """Check Leg 2 + total arb cap without retroactively failing already-accepted Leg 1 cents."""
    if policy.per_leg_cap_cents is not None and policy.per_leg_cap_cents > 0:
        if leg2_cents > policy.per_leg_cap_cents:
            return True
    if policy.per_arb_cap_cents is not None and policy.per_arb_cap_cents > 0:
        if leg1_cents + leg2_cents > policy.per_arb_cap_cents:
            return True
    if daily_turnover_remaining_cents is not None:
        if leg2_cents > daily_turnover_remaining_cents:
            return True
    return False


_LEG1_INFLIGHT_HOLD_STATES: frozenset[ExecutionState] = frozenset(
    {
        ExecutionState.LEG1_SUBMITTING,
        ExecutionState.LEG1_UNCERTAIN,
    }
)

_LEG2_INFLIGHT_HOLD_STATES: frozenset[ExecutionState] = frozenset(
    {
        ExecutionState.LEG1_CONFIRMED,
        ExecutionState.LEG1_CAPPED,
        ExecutionState.LEG2_RECALC,
        ExecutionState.LEG2_SUBMITTING,
        ExecutionState.LEG2_UNCERTAIN,
    }
)


def active_holds_from_journal(
    journal: ExecutionJournal,
    *,
    exclude_execution_id: str = "",
) -> tuple[ActiveHoldRecord, ...]:
    """Build prospective ``ActiveHoldRecord`` entries for other open executions in ``journal`` (BUG-16)."""
    open_states = _LEG1_INFLIGHT_HOLD_STATES | _LEG2_INFLIGHT_HOLD_STATES
    holds: list[ActiveHoldRecord] = []
    for rec in journal.list_executions(states=open_states):
        if exclude_execution_id and rec.execution_id == exclude_execution_id:
            continue
        rt = rec.runtime
        ordered_legs = rec.snapshot.get("ordered_legs") or ()
        l1_cur = str(ordered_legs[0].get("currency", "EUR")) if len(ordered_legs) >= 1 else "EUR"
        l2_cur = str(ordered_legs[1].get("currency", "EUR")) if len(ordered_legs) >= 2 else "EUR"
        if rec.state in _LEG1_INFLIGHT_HOLD_STATES:
            s1 = int(rt.get("planned_leg1_cents") or 0)
            s2 = int(rt.get("planned_leg2_cents") or 0)
            if s1 > 0:
                holds.append(
                    ActiveHoldRecord(
                        op_id=rec.execution_id,
                        stake_cents=s1,
                        currency=l1_cur,
                        bookmaker=str(rt.get("leg1_bookmaker") or ""),
                        ticket_count=1,
                        kind="reserved",
                    )
                )
            if s2 > 0:
                holds.append(
                    ActiveHoldRecord(
                        op_id=rec.execution_id,
                        stake_cents=s2,
                        currency=l2_cur,
                        bookmaker=str(rt.get("leg2_bookmaker") or ""),
                        ticket_count=1,
                        kind="reserved",
                    )
                )
        elif rec.state in _LEG2_INFLIGHT_HOLD_STATES:
            raw_s2 = rt.get("leg2_recalc_cents")
            s2 = int(raw_s2) if raw_s2 is not None else int(rt.get("planned_leg2_cents") or 0)
            if s2 > 0:
                holds.append(
                    ActiveHoldRecord(
                        op_id=rec.execution_id,
                        stake_cents=s2,
                        currency=l2_cur,
                        bookmaker=str(rt.get("leg2_bookmaker") or ""),
                        ticket_count=1,
                        kind="reserved",
                    )
                )
    return tuple(holds)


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

    def _receipt_leg(self, number: int) -> LegQuote:
        """Provider proofs use the bookmaker's side. Policy and exposure use the canonical side."""
        quotes = self.ordered_legs
        planned = quotes[number - 1]
        plan = (self.snapshot.get("event") or {}).get("pilot_plan")
        if not pilot_settlement.is_v2(plan):
            return planned
        if pilot_settlement.risks(plan, quotes=quotes):
            raise ExecutionError("Invalid receipt selection plan")
        return replace(planned, outcome=plan["legs"][number - 1]["native_role"])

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
        pilot_stakes_cents: tuple[int, int] | None = None,
        pilot_min_roi_bp: int | None = None,
        event: EventIdentity | Mapping[str, Any] | None = None,
        detected_at: float | None = None,
        roi_pct: float | int | Decimal | Fraction | None = None,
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
        if roi_pct is not None and not _is_finite_num(roi_pct):
            raise ValueError(f"Invalid roi_pct: {roi_pct!r}")

        pol = _coerce_policy(policy)
        coerced_legs = [_coerce_leg_quote(l) for l in legs]
        for idx, lg in enumerate(coerced_legs):
            if parse_price_fraction(lg.price) is None:
                raise ValueError(f"Invalid price on leg[{idx}]: {lg.price!r}")

        ordered: tuple[OrderedLeg, ...] = select_leg_order(coerced_legs)
        leg1_q = ordered[0].leg
        leg2_q = ordered[1].leg

        cap = caps_whole(pol)
        if pilot_stakes_cents is None:
            if pilot_min_roi_bp is not None:
                raise ValueError("Pilot ROI floor requires the approved pair")
            anchor = _select_initial_anchor_euros(leg1_q.price, leg2_q.price, cap, anchor_euros)
            s1_cents, s2_cents = fit_suggested(0, anchor, (leg1_q.price, leg2_q.price), cap)
        else:
            # Stakes belong to the input selections, even if storno ordering swaps them.
            if (anchor_euros is not None or not isinstance(pilot_stakes_cents, tuple)
                    or len(pilot_stakes_cents) != 2
                    or any(type(s) is not int or s < 100 or s % 100 for s in pilot_stakes_cents)
                    or is_over_cap_fixed(pilot_stakes_cents, cap)):
                raise ValueError("Invalid pilot stakes")
            s1_cents, s2_cents = (pilot_stakes_cents[item.original_index] for item in ordered)
        ev_dict = _event_to_dict(event)
        w_cents = _execution_net(dict(event=ev_dict, pilot_min_roi_bp=pilot_min_roi_bp),
                                 s1_cents, leg1_q.price, s2_cents, leg2_q.price)
        if pilot_min_roi_bp is not None:
            from . import live_policy as live
            # Detect any disagreement with full-fill sizing BEFORE opening exposure.
            args = s1_cents, leg1_q.price, leg2_q.price, cap, pilot_min_roi_bp
            fixed = (live.net_fixed_hedge_cents(*args, **ev_dict["net_terms"])
                     if "net_terms" in (ev_dict or {}) else live.fixed_hedge_cents(*args))
            if fixed != s2_cents or w_cents is None:
                raise ValueError("Invalid pilot ROI floor or allocation")

        leg1_dict = _leg_to_dict(leg1_q)
        leg2_dict = _leg_to_dict(leg2_q)

        roi_stored = None
        if roi_pct is not None:
            roi_stored = float(roi_pct) if isinstance(roi_pct, (int, float)) else str(roi_pct)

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
            "roi_pct": roi_stored,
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
        if pilot_stakes_cents is not None:
            # Snapshot only: do not change the digest of historical PLAN commands.
            snapshot["refund_schema"] = REFUND_SCHEMA
        if pilot_min_roi_bp is not None:
            # Bind the sizing rule to the new command and retain it across recovery.
            snapshot["pilot_min_roi_bp"] = payload["pilot_min_roi_bp"] = pilot_min_roi_bp
        # Normalization can move the other book to Leg 1. A malformed flag must
        # never grant that direction; bind the refusal to the plan's command too.
        if any(type(getattr(leg, field) if isinstance(leg, LegQuote) else leg.get(field, True)) is not bool
               for leg in legs for field in ("storno_verified", "storno_activated")):
            snapshot["invalid_storno_flags"] = payload["invalid_storno_flags"] = True
        journal.create_execution(
            command_id,
            execution_id,
            initial_state=ExecutionState.PLANNED,
            snapshot=snapshot,
            runtime=runtime,
            payload=payload,
            recorded_at=float(now_ts),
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
        crash_hook: Callable[[str], None] | None = None,
    ) -> tuple[ExecutionStateMachine, RecoveredExecution]:
        """Recover execution state from SQLite journal (converting in-flight submits to *_UNCERTAIN)."""
        rec = recover_execution(journal, execution_id, now_ts=now_ts, crash_hook=crash_hook)
        return cls(journal, execution_id), rec

    @classmethod
    def recover_all(
        cls,
        journal: ExecutionJournal,
        *,
        now_ts: float | None = None,
    ) -> tuple[tuple[ExecutionStateMachine, RecoveredExecution], ...]:
        """Recover every in-flight execution in ``journal`` to ``*_UNCERTAIN``."""
        recs = recover_all_inflight(journal, now_ts=now_ts)
        return tuple((cls(journal, rec.execution_id), rec) for rec in recs)

    def _assert_not_uncertain_for_submit(self) -> None:
        if self.state in UNCERTAIN_STATES:
            raise UncertainOutcomeRetryForbiddenError(
                f"Execution {self.execution_id!r} is in {self.state.value}; "
                "automatic retry/resubmit is forbidden — use reconcile_* or manual intervention"
            )

    def _assert_state_in(self, allowed: set[ExecutionState] | frozenset[ExecutionState], op_name: str) -> None:
        if self.state not in allowed:
            raise InvalidStateTransitionError(
                f"Cannot {op_name} from state {self.state.value}"
            )

    def _submit_policy(self, policy, quotes, now_ts, **kwargs):
        """Recognize LIVE by the durable pilot sizing rule, never the in-play flag."""
        snap = self.snapshot
        try:
            plan = self.journal.submit_plan(self.execution_id, snap)
        except JournalIntegrityError:
            plan = None
        event = kwargs["event"] or {}
        if (plan is not None and "pilot_min_roi_bp" not in plan
                and "refund_schema" not in snap and "pilot_plan" not in event):
            return evaluate_policy(policy, quotes, now_ts, **kwargs)
        evidence = event.get("pilot_plan")
        if (plan is not None and "pilot_min_roi_bp" in plan
                and (not pilot_settlement.is_v2(evidence) or event.get("receipt_schema") == "provider_receipt/v1")
                and not pilot_settlement.risks(evidence, quotes=quotes,
                     stakes=(snap["planned_leg1_cents"], snap["planned_leg2_cents"]))
                and event["sport"] == evidence["sport"]):
            kwargs["event"] = {**event, **pilot_settlement.policy_fields(evidence)}
        else:
            # Explicitly enter the strict policy even for a missing legacy event.
            kwargs["settlement_proof"] = None
        return evaluate_pilot_policy(policy, quotes, now_ts, **kwargs)

    def evaluate_pre_submit(
        self,
        now_ts: float,
        *,
        accepted_tickets: Sequence[AcceptedTicketRecord] = (),
        active_holds: Sequence[ActiveHoldRecord] | None = None,
        open_exposures: Sequence[OpenExposure] = (),
        detected_at: float | None = None,
        roi_pct: float | int | Decimal | Fraction | None = None,
        review_approved: bool = False,
        kill_switch_active: bool = False,
    ) -> tuple[PolicyEvaluation, int | None]:
        """Evaluate R16 policy, holds, pair risk, freshness, settlement, and worst_net > 0 before Leg 1 submit."""
        self.refresh()
        snap = self.snapshot
        rt = self.runtime
        pol = self.policy
        l1, l2 = self.ordered_legs
        s1 = int(rt["planned_leg1_cents"])
        s2 = int(rt["planned_leg2_cents"])
        eff_detected = snap["detected_at"] if detected_at is None else detected_at
        eff_roi = snap["roi_pct"] if roi_pct is None else roi_pct
        if isinstance(eff_roi, str):
            if "/" in eff_roi:
                num_s, den_s = eff_roi.split("/", 1)
                eff_roi = Fraction(int(num_s), int(den_s))
            else:
                eff_roi = Decimal(eff_roi)
        eff_holds = (
            active_holds_from_journal(self.journal, exclude_execution_id=self.execution_id)
            if active_holds is None
            else active_holds
        )
        eval_res = self._submit_policy(
            pol,
            (l1, l2),
            now_ts,
            stakes_cents=(s1, s2),
            accepted_leg_indices=frozenset(),
            current_op_id=self.execution_id,
            event=snap["event"],
            accepted_tickets=accepted_tickets,
            active_holds=eff_holds,
            open_exposures=open_exposures,
            detected_at=eff_detected,
            roi_pct=eff_roi,
            settlement_completed=snap["settlement_completed"],
            settlement_status=snap["settlement_status"],
            identity_verified=bool(snap["identity_verified"]),
            is_live=bool(snap["is_live"]),
            review_approved=review_approved,
            kill_switch_active=kill_switch_active,
        )
        w = _execution_net(snap, s1, l1.price, s2, l2.price)
        issues = list(eval_res.blocks)
        if snap.get("invalid_storno_flags"):
            issues.append(PolicyIssue("invalid_storno_flags", "Storno evidence must use boolean flags"))
        for index, leg in enumerate((l1, l2), 1):
            if _selection_identity(leg) is None:
                issues.append(PolicyIssue(f"leg{index}_missing_native_ids", "Incomplete native selection identity"))
        if l2.event_start_at is None:
            issues.append(PolicyIssue("missing_event_start", "Leg 2 freshness requires a planned start time"))
        v2 = pilot_settlement.is_v2((snap["event"] or {}).get("pilot_plan"))
        if pol.require_online_cancellable_leg1 or v2:
            block = _protection_block(l1, now_ts, now_ts, bool(snap["is_live"]), pol.storno_safety_margin_sec,
                                      pilot_v2_submit=v2)
            if block:
                issues.append(PolicyIssue(block, "Leg 1 protection unavailable"))
        elif l1.event_start_at is None:
            issues.append(PolicyIssue("missing_event_start", "Leg 1 protection requires a planned start time"))
        if issues:
            eval_res = replace(eval_res, allowed=False, blocks=tuple(issues))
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
        """Abort a clean refusal or quarantine a legacy unproven rejection."""
        if not _is_finite_num(now_ts):
            raise ValueError(f"Invalid now_ts: {now_ts!r}")
        payload = {"action": "abort", "reason": reason, "details": dict(details or {})}
        replay = self.journal.replay_if_committed(command_id, {"ABORT"}, self.execution_id, payload)
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        self.refresh()
        self._assert_state_in({ExecutionState.PLANNED, ExecutionState.LEG1_REJECTED}, "abort")

        # Older reconciliations could mark an unrelated rejection as definitive.
        manual = self.state == ExecutionState.LEG1_REJECTED and not self._safe_refusal("LEG1")
        if manual:
            reason = "unbound_leg1_rejection"

        def _upd(rt: dict[str, Any]) -> dict[str, Any]:
            rt["terminal_reason"] = reason
            return rt

        res = self.journal.record_transition(
            command_id,
            self.execution_id,
            command_kind="ABORT",
            allowed_from={ExecutionState.PLANNED, ExecutionState.LEG1_REJECTED},
            to_state=ExecutionState.MANUAL_INTERVENTION_REQUIRED if manual else ExecutionState.ABORTED,
            event_type="LEG1_REJECTION_UNPROVEN" if manual else "EXECUTION_ABORTED",
            payload=payload,
            runtime_updater=_upd,
            result_builder=lambda st, rt: {"state": st.value, "reason": reason},
            recorded_at=float(now_ts),
            crash_hook=crash_hook,
        )
        self.refresh()
        return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)

    def _clock_rolled_back(self, now_ts: float) -> bool:
        # A later non-financial transition (e.g. failed preparation) can have
        # an earlier timestamp. updated_at alone loses the prior observation.
        return any(entry.recorded_at > now_ts for entry in self.journal.list_entries(self.execution_id))

    def _safe_refusal(self, phase: str) -> bool:
        # Direct refusals are distinct from uncertain intents resolved by a
        # later query. Old RECONCILED rows lack the bound rejection marker.
        intent = next((i for i in self.journal.list_intents(self.execution_id) if i.phase == phase), None)
        if intent is None:
            # A failed preparation can legitimately have no Leg 2 intent.
            return (phase == "LEG2" and self.runtime.get("leg2_submitted_at") is None
                    and self.runtime.get("uncertain_phase") != phase)
        if intent.status == "REJECTED":
            return True
        return (intent.status == "RECONCILED"
                and self.runtime.get(f"{phase.lower()}_rejection_intent") == intent.intent_id)

    def begin_leg1_submit(
        self,
        command_id: str,
        now_ts: float,
        *,
        accepted_tickets: Sequence[AcceptedTicketRecord] = (),
        active_holds: Sequence[ActiveHoldRecord] | None = None,
        open_exposures: Sequence[OpenExposure] = (),
        detected_at: float | None = None,
        roi_pct: float | int | Decimal | Fraction | None = None,
        review_approved: bool = False,
        kill_switch_active: bool = False,
        prepared_deadline_at: float | None = None,
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Gate pre-submit invariants and persist durable LEG1 intent BEFORE external submit."""
        if not _is_finite_num(now_ts):
            raise ValueError(f"Invalid now_ts: {now_ts!r}")
        if detected_at is not None and not _is_finite_num(detected_at):
            raise ValueError(f"Invalid detected_at: {detected_at!r}")
        if roi_pct is not None and not _is_finite_num(roi_pct):
            raise ValueError(f"Invalid roi_pct: {roi_pct!r}")
        if type(kill_switch_active) is not bool:
            raise TypeError("kill_switch_active must be a bool")

        self.refresh()
        rt = self.runtime
        req_payload = {
            "action": "begin_leg1_submit",
            "now_ts": float(now_ts),
            "leg1_bookmaker": rt["leg1_bookmaker"],
            "planned_leg1_cents": int(rt["planned_leg1_cents"]),
            "planned_leg2_cents": int(rt["planned_leg2_cents"]),
            "detected_at": float(detected_at) if detected_at is not None else None,
            "roi_pct": (float(roi_pct) if isinstance(roi_pct, (int, float)) else str(roi_pct)) if roi_pct is not None else None,
            "review_approved": bool(review_approved),
            "kill_switch_active": kill_switch_active,
        }
        if prepared_deadline_at is not None:
            req_payload["prepared_deadline_at"] = _deadline_value(prepared_deadline_at)
        expected_kinds = {"LEG1_PRE_SUBMIT_INTENT", "PRE_SUBMIT_ABORT"}
        replay = self.journal.replay_if_committed(
            command_id,
            expected_kinds,
            self.execution_id,
            req_payload,
        )
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        self._assert_not_uncertain_for_submit()
        self._assert_state_in({ExecutionState.PLANNED}, "begin_leg1_submit")

        eval_res, w = self.evaluate_pre_submit(
            float(now_ts),
            accepted_tickets=accepted_tickets,
            active_holds=active_holds,
            open_exposures=open_exposures,
            detected_at=detected_at,
            roi_pct=roi_pct,
            review_approved=review_approved,
            kill_switch_active=kill_switch_active,
        )
        expired = (prepared_deadline_at is not None and
                   (prepared_deadline_at <= now_ts or prepared_deadline_at - now_ts < self.policy.storno_safety_margin_sec))
        if pilot_settlement.is_v2((self.snapshot["event"] or {}).get("pilot_plan")):
            expired = (prepared_deadline_at is None or prepared_deadline_at - now_ts <=
                       max(self.policy.storno_safety_margin_sec, PILOT_V2_STORNO_RESERVE_S))
        rollback = self._clock_rolled_back(now_ts)
        if not eval_res.allowed or w is None or w <= 0 or expired or rollback:
            reasons = list(eval_res.block_codes)
            if rollback:
                reasons.append("storno_clock_rollback")
            if expired:
                reasons.append("storno_window_expired")
            if w is None or w <= 0:
                reasons.append("non_positive_worst_net")
            reasons = list(dict.fromkeys(reasons))

            def _upd_abort(r: dict[str, Any]) -> dict[str, Any]:
                r["terminal_reason"] = ",".join(reasons)
                r["pre_submit_blocks"] = reasons
                return r

            res = self.journal.record_transition(
                command_id,
                self.execution_id,
                command_kind="PRE_SUBMIT_ABORT",
                expected_kinds=expected_kinds,
                allowed_from={ExecutionState.PLANNED},
                to_state=ExecutionState.ABORTED,
                event_type="PRE_SUBMIT_REJECTED",
                payload=req_payload,
                runtime_updater=_upd_abort,
                result_builder=lambda st, r: {"state": st.value, "blocks": reasons, "worst_net_cents": w},
                recorded_at=float(now_ts),
                crash_hook=crash_hook,
            )
            self.refresh()
            return TransitionOutcome(self.execution_id, res.state, res.seq, res.replayed, False, res.result)

        l1 = self.leg1
        intent = IntentSpec(
            intent_id=f"{self.execution_id}:LEG1",
            phase="LEG1",
            bookmaker=rt["leg1_bookmaker"],
            stake_cents=int(rt["planned_leg1_cents"]),
            price=_format_exact_price(l1.price),
        )

        def _upd_sub(r: dict[str, Any]) -> dict[str, Any]:
            r["leg1_submitted_at"] = float(now_ts)
            if prepared_deadline_at is not None:
                r["leg1_prepared_deadline_at"] = prepared_deadline_at
            return r

        res = self.journal.record_transition(
            command_id,
            self.execution_id,
            command_kind="LEG1_PRE_SUBMIT_INTENT",
            expected_kinds=expected_kinds,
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
            recorded_at=float(now_ts),
            crash_hook=crash_hook,
        )
        self.refresh()
        return TransitionOutcome(self.execution_id, res.state, res.seq, res.replayed, not res.replayed, res.result)

    def retry_leg1(self, *args: Any, **kwargs: Any) -> TransitionOutcome:
        """Explicitly forbidden retry entrypoint on LEG1_UNCERTAIN."""
        self.refresh()
        self._assert_not_uncertain_for_submit()
        raise InvalidStateTransitionError(f"Retry not allowed in state {self.state.value}")

    def retry_leg2(self, *args: Any, **kwargs: Any) -> TransitionOutcome:
        """Explicitly forbidden retry entrypoint on LEG2_UNCERTAIN."""
        self.refresh()
        self._assert_not_uncertain_for_submit()
        raise InvalidStateTransitionError(f"Retry not allowed in state {self.state.value}")

    def retry_storno(self, *args: Any, **kwargs: Any) -> TransitionOutcome:
        """Explicitly forbidden retry entrypoint on STORNO_UNCERTAIN."""
        self.refresh()
        self._assert_not_uncertain_for_submit()
        raise InvalidStateTransitionError(f"Retry not allowed in state {self.state.value}")

    def _submit_evidence(self, leg, proof, pressed_at, deadline, now, *, fill=None, direct=True, command_id=None,
                         external_overfill=False):
        """Check evidence against the persisted intent, never a repeated RPC request."""
        from .adapters.provider_receipts import proof_receipt, proof_wire
        from .adapters.submit_trace import PressDeadline

        schema = (self.snapshot.get("event") or {}).get("receipt_schema")
        if schema is None and proof is None and pressed_at is None and deadline is None:
            return {}
        if schema != "provider_receipt/v1" or type(deadline) is not PressDeadline:
            raise ExecutionError("Missing submit evidence")
        self.journal.submit_plan(self.execution_id, self.snapshot)
        try:
            wire = proof_wire(proof)
            row = proof_receipt(wire)
        except ValueError:
            raise ExecutionError("Invalid submit proof") from None
        planned = self._receipt_leg(leg)
        submitted = self.runtime.get(f"leg{leg}_submitted_at")
        # A late idempotent ACK is checked at the original commit time. The
        # journal still compares the entire command digest before replay.
        if command_id is not None and self.state.value != f"LEG{leg}_SUBMITTING":
            now = next((e.recorded_at for e in self.journal.list_entries(self.execution_id)
                        if e.command_id == command_id), now)
        intent = next((i for i in self.journal.list_intents(self.execution_id) if i.phase == f"LEG{leg}"), None)
        if (intent is None or intent.intent_id != row.intent_id or intent.bookmaker != row.bookmaker
                or row.leg != leg or deadline.leg != leg or row.bookmaker != planned.bookmaker
                or not _same_selection(planned, proof) or row.intent_id != f"{self.execution_id}:LEG{leg}"
                or not _is_finite_num(submitted) or not _is_finite_num(pressed_at)
                or not submitted == deadline.journal_max_at <= pressed_at < deadline.press_deadline_at
                or not pressed_at <= row.provider_at <= row.observed_at <= now
                or direct and now >= submitted + 15
                or (fill is None) != (row.status == "rejected")):
            raise ExecutionError("Unbound submit proof")
        if fill is not None:
            ticket, cents, odds, at = fill
            if (row.ticket_id != ticket or row.accepted_cents != cents or not _is_strict_int(cents)
                    or parse_price_fraction(row.accepted_odds) != parse_price_fraction(odds)
                    or _parse_stored_price(intent.price) is None
                    or (external_overfill and (direct or cents <= intent.stake_cents))
                    or (not external_overfill and parse_price_fraction(row.accepted_odds) < _parse_stored_price(intent.price))
                    or not pressed_at <= row.accepted_at == at
                    or leg == 1 and row.ticket_storno_deadline_at <= now):
                raise ExecutionError("Unbound fill")
        return {"provider_proof": wire, "pressed_at": pressed_at, "press_deadline": asdict(deadline)}

    def verify_receipts(self, entries, intents):
        """Rebind persisted decisions to their intent, press and original protection on restart."""
        from .adapters.provider_receipts import provider_proof, proof_receipt
        from .adapters.submit_trace import PressDeadline
        if self.snapshot["event"]["receipt_schema"] != "provider_receipt/v1":
            raise ExecutionError("Unknown receipt schema")
        seen = set()
        for index, entry in enumerate(entries):
            payload = entry.payload
            kind = entry.command_kind
            if kind not in {"LEG1_CONFIRM", "LEG1_CAP", "LEG1_REJECT", "LEG2_CONFIRM", "LEG2_REJECT",
                            "RECONCILE_LEG1", "RECONCILE_LEG2", "LEG1_UNCERTAIN", "LEG2_UNCERTAIN"}:
                continue
            history = kind.startswith("RECONCILE_")
            phase = kind[-4:] if history else kind[:4]
            leg = int(phase[-1])
            intent = intents[phase]
            original = next(e for e in entries if e.seq == intent.created_seq)
            if (original.command_kind != f"{phase}_PRE_SUBMIT_INTENT"
                    or original.payload_sha256 != intent.payload_sha256
                    or original.recorded_at != self.runtime[f"leg{leg}_submitted_at"]):
                raise ExecutionError("Invalid submit intent")
            if kind.endswith("_UNCERTAIN"):
                if "pending_delivery" in payload:
                    self._pending_press(leg, payload["pending_delivery"], entry.recorded_at)
                continue
            if history and payload["outcome"] == "manual":
                continue
            proof = provider_proof(proof_receipt(payload["proof" if history else "provider_proof"]))
            rejection = payload["outcome"] == "rejected" if history else kind.endswith("_REJECT")
            fill = None if rejection else tuple(payload[k] for k in (
                "ticket_id", "accepted_cents", "accepted_odds", "accepted_at"))
            if history:
                previous = entries[index-1]
                pending = previous.payload["pending_delivery"]
                if (previous.command_kind != f"{phase}_UNCERTAIN" or proof.observed_at < previous.recorded_at
                        or fill and proof.ticket_id != pending["ticket_id"]):
                    raise ExecutionError("Unbound history proof")
                press = pending
            else:
                press = payload
            deadline = PressDeadline.from_wire(press["press_deadline"], leg=leg)
            self._submit_evidence(leg, proof, press["pressed_at"], deadline, entry.recorded_at,
                                  fill=fill, direct=not history,
                                  external_overfill=history and payload["outcome"] == "external_overfill")
            if fill:
                if history and payload["outcome"] == "external_overfill":
                    if (fill[1] <= intent.stake_cents or self.state != ExecutionState.MANUAL_INTERVENTION_REQUIRED
                            or self.runtime.get(f"leg{leg}_accepted_at") is not None):
                        raise ExecutionError("Invalid overfill escalation")
                    continue
                seen.add(leg)
                if any(self.runtime[f"leg{leg}_{k}"] != payload[k] for k in (
                        "ticket_id", "accepted_cents", "accepted_odds", "accepted_at")):
                    raise ExecutionError("Unbound recorded fill")
                if leg == 1:
                    prepared = original.payload["prepared_deadline_at"]
                    check = self._record_leg1_acceptance(
                        {"leg1_prepared_deadline_at": prepared}, *fill, payload.get("storno_activated"),
                        payload.get("ticket_storno_deadline_at"), reconciliation=proof if history else None,
                        direct=None if history else proof)
                    if (self.runtime["leg1_prepared_deadline_at"] != prepared
                            or self.runtime["leg1_protection_source"] != check["leg1_protection_source"]
                            or self.runtime["leg1_storno_deadline_at"] > check["leg1_storno_deadline_at"]
                            or self.runtime["leg1_storno_activated"] and not check["leg1_storno_activated"]):
                        raise ExecutionError("Unbound recorded protection")
        if seen != {leg for leg in (1, 2) if self.runtime.get(f"leg{leg}_accepted_at") is not None}:
            raise ExecutionError("Missing submit decision")

    def _pending_press(self, leg, pending, now):
        from .adapters.submit_trace import PressDeadline
        if (type(pending) is not dict or pending.keys() != {
                "ticket_id", "intent_id", "pressed_at", "observed_at", "press_deadline"}
                or pending["intent_id"] != f"{self.execution_id}:LEG{leg}"
                or type(pending["ticket_id"]) is not str or not pending["ticket_id"].isprintable()
                or not pending["ticket_id"] or pending["ticket_id"] != pending["ticket_id"].strip()
                or any(type(pending[k]) not in (int, float) for k in ("observed_at", "pressed_at"))):
            raise ExecutionError("Invalid pending delivery")
        limit = PressDeadline.from_wire(pending["press_deadline"], leg=leg)
        if (not self.runtime.get(f"leg{leg}_submitted_at") == limit.journal_max_at
                <= pending["pressed_at"] < limit.press_deadline_at
                or not pending["pressed_at"] <= pending["observed_at"] <= now):
            raise ExecutionError("Stale pending delivery")
        return limit

    def _history_evidence(self, leg, proof, now, outcome, ticket, cents, odds, accepted_at):
        if (self.snapshot.get("event") or {}).get("receipt_schema") is None:
            if getattr(proof, "schema", None) is not None:
                raise ExecutionError("Missing original delivery")
            return
        previous = self.journal.list_entries(self.execution_id)[-1]
        if previous.command_kind != f"LEG{leg}_UNCERTAIN" or self._clock_rolled_back(now):
            raise ExecutionError("Missing original delivery")
        pending = previous.payload.get("pending_delivery")
        limit = self._pending_press(leg, pending, previous.recorded_at)
        fill = None if outcome == "rejected" else (ticket, cents, odds, accepted_at)
        self._submit_evidence(leg, proof, pending["pressed_at"], limit, now, fill=fill, direct=False,
                              external_overfill=outcome == "external_overfill")
        if proof.observed_at < previous.recorded_at or (fill and pending["ticket_id"] != ticket):
            raise ExecutionError("Unbound ticket history")

    def escalate_overfill(self, command_id, now, leg, proof):
        """Preserve a bound excess as evidence without granting protection or a hedge."""
        from .adapters.provider_receipts import proof_wire
        phase = f"LEG{leg}"
        intent = next(i for i in self.journal.list_intents(self.execution_id) if i.phase == phase)
        if not _is_strict_int(proof.accepted_cents) or proof.accepted_cents <= intent.stake_cents:
            raise ExecutionError("Expected external overfill")
        payload = dict(outcome="external_overfill", proof=proof_wire(proof), ticket_id=proof.ticket_id,
                       accepted_cents=proof.accepted_cents, accepted_odds=proof.accepted_odds,
                       accepted_at=proof.accepted_at)
        kind = f"RECONCILE_{phase}"
        if self.journal.replay_if_committed(command_id, {kind}, self.execution_id, payload) is None:
            self._history_evidence(leg, proof, now, "external_overfill", proof.ticket_id, proof.accepted_cents,
                                   proof.accepted_odds, proof.accepted_at)
            self.journal.record_transition(command_id, self.execution_id, command_kind=kind,
                allowed_from={ExecutionState[f"{phase}_UNCERTAIN"]},
                to_state=ExecutionState.MANUAL_INTERVENTION_REQUIRED, event_type="EXTERNAL_OVERFILL",
                payload=payload, runtime_updater=lambda r: dict(r, terminal_reason="external_overfill"),
                intent_status_update=(phase, "MANUAL"), recorded_at=now)
        self.refresh()

    def _record_leg1_acceptance(
        self, runtime: dict[str, Any], ticket_id: str, cents: int, odds: str, accepted_at: float,
        activated: bool | None, deadline: float | None, *, reconciliation: ProviderOutcomeProof | None = None,
        direct: Leg1ReceiptProof | None = None,
    ) -> dict[str, Any]:
        # A failed Leg 2 prepare can lead straight to cancellation, bypassing the hedge gate.
        leg = self.leg1
        rule = get_storno_rule(leg.bookmaker)
        source = "submit"
        if direct is not None:
            seconds = receipt_window_seconds(leg.bookmaker)
            if activated is not True:
                raise ExecutionError("Missing submit protection")
            deadline = min(t for t in (deadline, direct.ticket_storno_deadline_at, leg.event_start_at,
                                       _deadline_after(accepted_at, seconds)) if t is not None)
        if reconciliation is not None:
            # Hints can revoke or shorten the provider terms, never establish
            # protection. In particular, never restart a window at query time.
            if isinstance(reconciliation, Leg1ReceiptProof):
                source = "ticket"
                activated = reconciliation.storno_activated and activated is not False
                limits = [reconciliation.ticket_storno_deadline_at, deadline, leg.event_start_at]
                seconds = (receipt_window_seconds(leg.bookmaker) if reconciliation.schema is not None
                           else rule.window_seconds or rule.min_window_seconds)
                if seconds is not None:
                    limits.append(_deadline_after(float(accepted_at), seconds))
                deadline = min(t for t in limits if t is not None)
            else:
                source = None
                activated = False
        elif rule.online_conditional:
            activated = activated is True
            if deadline is None:
                deadline = _conditional_deadline(leg.bookmaker, float(accepted_at))
        protected = _protected_leg1(leg, runtime, activated, deadline)
        runtime.update(
            leg1_ticket_id=ticket_id.strip(),
            leg1_accepted_cents=cents,
            leg1_accepted_odds=odds,
            leg1_accepted_at=float(accepted_at),
            leg1_protection_source=source,
            leg1_storno_activated=protected.storno_activated,
            leg1_storno_deadline_at=protected.ticket_storno_deadline_at,
        )
        return runtime

    def confirm_leg1(
        self,
        command_id: str,
        now_ts: float,
        *,
        ticket_id: str,
        accepted_cents: int,
        accepted_odds: Any,
        accepted_at: float,
        storno_activated: bool | None = None,
        ticket_storno_deadline_at: float | None = None,
        provider_proof=None, pressed_at=None, press_deadline=None,
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Record full Leg 1 acceptance: LEG1_SUBMITTING -> LEG1_CONFIRMED."""
        if not _is_finite_num(now_ts):
            raise ValueError(f"Invalid now_ts: {now_ts!r}")
        f_odds = parse_price_fraction(accepted_odds)
        if not isinstance(ticket_id, str) or not ticket_id.strip():
            raise ValueError("ticket_id must be non-empty")
        if not _is_strict_int(accepted_cents) or accepted_cents <= 0:
            raise ValueError("accepted_cents must be a positive integer")
        if f_odds is None:
            raise ValueError(f"Invalid accepted_odds: {accepted_odds!r}")
        if not _is_finite_num(accepted_at):
            raise ValueError("accepted_at must be finite")

        odds_str = _format_exact_price(accepted_odds)
        payload = {
            "action": "confirm_leg1",
            **self._submit_evidence(1, provider_proof, pressed_at, press_deadline, now_ts,
                                    command_id=command_id, fill=(ticket_id, accepted_cents, accepted_odds, accepted_at)),
            "ticket_id": ticket_id.strip(),
            "accepted_cents": accepted_cents,
            "accepted_odds": odds_str,
            "accepted_at": float(accepted_at),
            **_receipt_evidence(storno_activated, ticket_storno_deadline_at),
        }
        replay = self.journal.replay_if_committed(command_id, {"LEG1_CONFIRM"}, self.execution_id, payload)
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        self.refresh()
        self._assert_state_in({ExecutionState.LEG1_SUBMITTING}, "confirm_leg1")

        planned = int(self.runtime["planned_leg1_cents"])
        if accepted_cents < planned:
            raise ValueError("Use cap_leg1 when accepted_cents < planned_leg1_cents")
        if accepted_cents != planned:
            raise ValueError("accepted_cents cannot exceed planned_leg1_cents")
        sub_at = self.runtime.get("leg1_submitted_at")
        if sub_at is not None and float(accepted_at) < float(sub_at):
            raise ValueError("accepted_at cannot precede leg1_submitted_at")

        def _upd(r: dict[str, Any]) -> dict[str, Any]:
            return self._record_leg1_acceptance(r, ticket_id, accepted_cents, odds_str, accepted_at,
                                                storno_activated, ticket_storno_deadline_at,
                                                direct=provider_proof)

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
            recorded_at=float(now_ts),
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
        storno_activated: bool | None = None,
        ticket_storno_deadline_at: float | None = None,
        provider_proof=None, pressed_at=None, press_deadline=None,
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Record partial/capped Leg 1 acceptance, preserving exact reduced cents."""
        if not _is_finite_num(now_ts):
            raise ValueError(f"Invalid now_ts: {now_ts!r}")
        f_odds = parse_price_fraction(accepted_odds)
        if not isinstance(ticket_id, str) or not ticket_id.strip():
            raise ValueError("ticket_id must be non-empty")
        if not _is_strict_int(accepted_cents) or accepted_cents <= 0:
            raise ValueError("accepted_cents must be a positive integer")
        if f_odds is None:
            raise ValueError(f"Invalid accepted_odds: {accepted_odds!r}")
        if not _is_finite_num(accepted_at):
            raise ValueError("accepted_at must be finite")

        odds_str = _format_exact_price(accepted_odds)
        payload = {
            "action": "cap_leg1",
            **self._submit_evidence(1, provider_proof, pressed_at, press_deadline, now_ts,
                                    command_id=command_id, fill=(ticket_id, accepted_cents, accepted_odds, accepted_at)),
            "ticket_id": ticket_id.strip(),
            "accepted_cents": accepted_cents,
            "accepted_odds": odds_str,
            "accepted_at": float(accepted_at),
            **_receipt_evidence(storno_activated, ticket_storno_deadline_at),
        }
        replay = self.journal.replay_if_committed(command_id, {"LEG1_CAP"}, self.execution_id, payload)
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        self.refresh()
        self._assert_state_in({ExecutionState.LEG1_SUBMITTING}, "cap_leg1")

        planned = int(self.runtime["planned_leg1_cents"])
        if accepted_cents >= planned:
            raise ValueError("cap_leg1 requires 0 < accepted_cents < planned_leg1_cents")
        sub_at = self.runtime.get("leg1_submitted_at")
        if sub_at is not None and float(accepted_at) < float(sub_at):
            raise ValueError("accepted_at cannot precede leg1_submitted_at")

        def _upd(r: dict[str, Any]) -> dict[str, Any]:
            return self._record_leg1_acceptance(r, ticket_id, accepted_cents, odds_str, accepted_at,
                                                storno_activated, ticket_storno_deadline_at,
                                                direct=provider_proof)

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
            recorded_at=float(now_ts),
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
        provider_proof=None, pressed_at=None, press_deadline=None,
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Record clean Leg 1 rejection: LEG1_SUBMITTING -> LEG1_REJECTED (optionally -> ABORTED)."""
        if not _is_finite_num(now_ts):
            raise ValueError(f"Invalid now_ts: {now_ts!r}")
        payload = {"action": "reject_leg1", "reason": reason, "auto_abort": bool(auto_abort)}
        payload.update(self._submit_evidence(1, provider_proof, pressed_at, press_deadline, now_ts, command_id=command_id))
        replay = self.journal.replay_if_committed(command_id, {"LEG1_REJECT"}, self.execution_id, payload)
        if replay is not None:
            self.refresh()
            if auto_abort:
                if self.state == ExecutionState.LEG1_REJECTED:
                    return self.abort(f"{command_id}:abort", float(now_ts), reason=reason, crash_hook=crash_hook)
                abort_replay = self.journal.replay_if_committed(
                    f"{command_id}:abort",
                    {"ABORT"},
                    self.execution_id,
                    {"action": "abort", "reason": reason, "details": {}},
                )
                if abort_replay is not None:
                    return TransitionOutcome(
                        self.execution_id, abort_replay.state, abort_replay.seq, True, False, abort_replay.result
                    )
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        self.refresh()
        self._assert_state_in({ExecutionState.LEG1_SUBMITTING}, "reject_leg1")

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
            recorded_at=float(now_ts),
            crash_hook=None if auto_abort else crash_hook,
        )
        self.refresh()
        if auto_abort:
            return self.abort(f"{command_id}:abort", float(now_ts), reason=reason, crash_hook=crash_hook)
        return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)

    def mark_leg1_uncertain(
        self,
        command_id: str,
        now_ts: float,
        *,
        reason: str = "timeout",
        pending_delivery: dict | None = None,
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Record uncertain Leg 1 outcome: LEG1_SUBMITTING -> LEG1_UNCERTAIN."""
        if not _is_finite_num(now_ts):
            raise ValueError(f"Invalid now_ts: {now_ts!r}")
        payload = {"action": "mark_leg1_uncertain", "reason": reason}
        if pending_delivery is not None:
            self._pending_press(1, pending_delivery, now_ts)
            payload["pending_delivery"] = pending_delivery
        replay = self.journal.replay_if_committed(command_id, {"LEG1_UNCERTAIN"}, self.execution_id, payload)
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        self.refresh()
        self._assert_state_in({ExecutionState.LEG1_SUBMITTING}, "mark_leg1_uncertain")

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
            recorded_at=float(now_ts),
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
        ticket_id: str | None = None,
        accepted_cents: int | None = None,
        accepted_odds: Any = None,
        accepted_at: float | None = None,
        storno_activated: bool | None = None,
        ticket_storno_deadline_at: float | None = None,
        reason: str = "",
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Explicitly reconcile LEG1_UNCERTAIN with definitive provider proof or escalate."""
        if not _is_finite_num(now_ts):
            raise ValueError(f"Invalid now_ts: {now_ts!r}")
        if outcome not in ("confirmed", "capped", "rejected", "manual"):
            raise ValueError(f"Invalid reconcile_leg1 outcome: {outcome!r}")
        if outcome in ("rejected", "manual") and (storno_activated is not None or ticket_storno_deadline_at is not None):
            raise ValueError("Leg 1 protection requires a confirmed or capped fill")
        odds_norm = _format_exact_price(accepted_odds) if accepted_odds is not None and parse_price_fraction(accepted_odds) is not None else accepted_odds
        payload = {
            "action": "reconcile_leg1",
            **({"ticket_id": ticket_id} if ticket_id is not None else {}),
            "outcome": outcome,
            "proof": proof,
            "accepted_cents": accepted_cents,
            "accepted_odds": odds_norm,
            "accepted_at": float(accepted_at) if accepted_at is not None and _is_finite_num(accepted_at) else accepted_at,
            "reason": reason,
            **_receipt_evidence(storno_activated, ticket_storno_deadline_at),
        }
        replay = self.journal.replay_if_committed(command_id, {"RECONCILE_LEG1"}, self.execution_id, payload)
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        self.refresh()
        self._assert_state_in({ExecutionState.LEG1_UNCERTAIN}, "reconcile_leg1")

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
                recorded_at=float(now_ts),
                crash_hook=crash_hook,
            )
            self.refresh()
            return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)

        if isinstance(proof, BalanceDeltaObservation):
            raise BalanceDeltaInsufficientError("Balance delta alone cannot reconcile LEG1_UNCERTAIN")
        if not isinstance(proof, ProviderOutcomeProof):
            raise ExecutionError("reconcile_leg1 requires definitive ProviderOutcomeProof")
        if canonical_bookmaker(proof.bookmaker) != self.runtime["leg1_bookmaker"]:
            raise ExecutionError("ProviderOutcomeProof.bookmaker does not match Leg 1")
        self._history_evidence(1, proof, now_ts, outcome, ticket_id, accepted_cents, accepted_odds, accepted_at)

        if outcome == "rejected":
            _require_submission_proof(proof, self._receipt_leg(1), f"{self.execution_id}:LEG1",
                                      self.runtime.get("leg1_submitted_at"), now_ts, rejected=True,
                                      ticket_id=ticket_id, accepted_at=accepted_at, accepted_cents=accepted_cents,
                                      accepted_odds=accepted_odds)

            def _upd_rej(r: dict[str, Any]) -> dict[str, Any]:
                r["leg1_rejection_intent"] = proof.intent_id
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
                recorded_at=float(now_ts),
                crash_hook=crash_hook,
            )
            self.refresh()
            return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)

        if (not isinstance(proof.ticket_id, str) or not proof.ticket_id.strip()
                or (ticket_id is not None and proof.ticket_id != ticket_id)):
            raise ExecutionError("ProviderOutcomeProof.ticket_id required for confirmed/capped Leg 1")
        f_odds = parse_price_fraction(accepted_odds)
        if f_odds is None or not _is_strict_int(accepted_cents) or accepted_cents <= 0 or not _is_finite_num(accepted_at):
            raise ValueError("reconcile_leg1 confirmed/capped requires valid accepted_cents, accepted_odds, accepted_at")
        if (proof.evidence_type.strip().lower() == "provider_rejection_receipt"
                or not accepted_at <= proof.observed_at <= now_ts):
            raise ExecutionError("Provider evidence does not establish this Leg 1 acceptance")
        if isinstance(proof, Leg1ReceiptProof) and (
                proof.intent_id != f"{self.execution_id}:LEG1" or proof.accepted_at != accepted_at
                or not _same_selection(self._receipt_leg(1), proof)):
            raise ExecutionError("Leg 1 receipt does not match the fill")
        sub_at = self.runtime.get("leg1_submitted_at")
        if sub_at is not None and float(accepted_at) < float(sub_at):
            raise ValueError("accepted_at cannot precede leg1_submitted_at")
        planned = int(self.runtime["planned_leg1_cents"])
        if outcome == "confirmed" and accepted_cents != planned:
            raise ValueError("confirmed reconcile requires accepted_cents == planned_leg1_cents")
        if outcome == "capped" and not (0 < accepted_cents < planned):
            raise ValueError("capped reconcile requires 0 < accepted_cents < planned_leg1_cents")
        to_st = ExecutionState.LEG1_CONFIRMED if outcome == "confirmed" else ExecutionState.LEG1_CAPPED

        odds_str = _format_exact_price(accepted_odds)

        def _upd_acc(r: dict[str, Any]) -> dict[str, Any]:
            r["leg1_reconciled_at"] = float(now_ts)
            return self._record_leg1_acceptance(r, proof.ticket_id, accepted_cents, odds_str, accepted_at,
                                                storno_activated, ticket_storno_deadline_at, reconciliation=proof)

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
            recorded_at=float(now_ts),
            crash_hook=crash_hook,
        )
        self.refresh()
        return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)

    def fail_leg2_prepare(
        self,
        command_id: str,
        now_ts: float,
        *,
        reason: str = "leg2_prepare_failed",
        leg2_quote: LegQuote | Mapping[str, Any] | None = None,
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Cleanly route LEG1_CONFIRMED/LEG1_CAPPED/LEG2_RECALC -> LEG2_REJECTED_STORNO_NEEDED on prepare failure."""
        if not _is_finite_num(now_ts):
            raise ValueError(f"Invalid now_ts: {now_ts!r}")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("reason must be non-empty")
        quote_dict = _leg_to_dict(_coerce_leg_quote(leg2_quote)) if leg2_quote is not None else None
        payload = {
            "action": "fail_leg2_prepare",
            "reason": reason.strip(),
            "leg2_quote": quote_dict,
        }
        replay = self.journal.replay_if_committed(command_id, {"LEG2_PREPARE_FAIL"}, self.execution_id, payload)
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        self.refresh()
        allowed = {
            ExecutionState.LEG1_CONFIRMED,
            ExecutionState.LEG1_CAPPED,
            ExecutionState.LEG2_RECALC,
        }
        self._assert_state_in(allowed, "fail_leg2_prepare")

        def _upd(r: dict[str, Any]) -> dict[str, Any]:
            r["leg2_reject_reasons"] = [reason.strip()]
            if quote_dict is not None:
                r["leg2_recalc_quote"] = quote_dict
            return r

        res = self.journal.record_transition(
            command_id,
            self.execution_id,
            command_kind="LEG2_PREPARE_FAIL",
            allowed_from=allowed,
            to_state=ExecutionState.LEG2_REJECTED_STORNO_NEEDED,
            event_type="LEG2_PREPARE_FAILED_STORNO_NEEDED",
            payload=payload,
            runtime_updater=_upd,
            result_builder=lambda st, r: {"state": st.value, "reason": reason.strip()},
            recorded_at=float(now_ts),
            crash_hook=crash_hook,
        )
        self.refresh()
        return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)

    abort_leg2_to_storno = fail_leg2_prepare

    def pilot_hedge_cents(self, price: Any, remaining_cents: int | None = None) -> int:
        """Size against the journaled fill. This calculation never authorizes a submit."""
        from . import live_policy as live
        first = self.runtime.get("leg1_accepted_cents")
        odds = _parse_stored_price(self.runtime.get("leg1_accepted_odds"))
        if first != self.snapshot["planned_leg1_cents"] or odds is None:
            return 0
        cap = _cap_for_leg2(self.policy, remaining_cents)
        args = first, odds, price, cap, self.snapshot.get("pilot_min_roi_bp")
        event = self.snapshot.get("event") or {}
        if "net_terms" in event or "reservation_binding" in event:
            try:
                return live.net_fixed_hedge_cents(*args, **event["net_terms"])
            except (KeyError, TypeError, live.NetVeto):
                return 0
        return live.fixed_hedge_cents(*args)

    def enter_leg2_recalc(
        self,
        command_id: str,
        now_ts: float,
        *,
        leg2_quote: LegQuote | Mapping[str, Any] | None = None,
        daily_turnover_remaining_cents: int | None = None,
        storno_on_unavailable: bool = False,
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Transition LEG1_CONFIRMED/LEG1_CAPPED -> LEG2_RECALC using exact fixed Leg 1 cents.

        If ``storno_on_unavailable=True`` and ``leg2_quote`` is suspended/closed/live/invalid-price,
        routes cleanly to ``LEG2_REJECTED_STORNO_NEEDED`` instead of stranding Leg 1.
        """
        if not _is_finite_num(now_ts):
            raise ValueError(f"Invalid now_ts: {now_ts!r}")
        self.refresh()
        l2_q = _coerce_leg_quote(leg2_quote) if leg2_quote is not None else self.leg2
        if canonical_bookmaker(l2_q.bookmaker) != self.runtime["leg2_bookmaker"]:
            raise ValueError("leg2_quote bookmaker does not match planned Leg 2 bookmaker")

        f_l2 = parse_price_fraction(l2_q.price)
        unavail_reasons: list[str] = []
        identity_changed = not _same_selection(self.leg2, l2_q)
        if identity_changed:
            unavail_reasons.append("leg2_identity_mismatch")
        invalid_start = not _same_future_start(self.leg2.event_start_at, l2_q.event_start_at, now_ts)
        if invalid_start:
            unavail_reasons.append("leg2_event_start_mismatch")
        if f_l2 is None:
            unavail_reasons.append("invalid_leg2_price")
        if l2_q.status != "open":
            unavail_reasons.append(f"selection_unavailable:{l2_q.status}")
        if l2_q.is_live:
            unavail_reasons.append("live_not_allowed")

        payload = {
            "action": "enter_leg2_recalc",
            "leg2_quote": _leg_to_dict(l2_q),
            "daily_turnover_remaining_cents": daily_turnover_remaining_cents,
            "storno_on_unavailable": bool(storno_on_unavailable),
        }
        expected_kinds = {"LEG2_RECALC", "LEG2_PREPARE_FAIL"}
        replay = self.journal.replay_if_committed(command_id, expected_kinds, self.execution_id, payload)
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        self._assert_state_in({ExecutionState.LEG1_CONFIRMED, ExecutionState.LEG1_CAPPED}, "enter_leg2_recalc")

        pilot = "pilot_min_roi_bp" in self.snapshot
        if pilot_settlement.is_v2((self.snapshot["event"] or {}).get("pilot_plan")):
            if (f_l2 != parse_price_fraction(self.leg2.price)
                    or _parse_stored_price(self.runtime.get("leg1_accepted_odds")) != parse_price_fraction(self.leg1.price)):
                unavail_reasons.append("pilot_price_changed")
        pilot_s2 = None
        if pilot and not unavail_reasons:
            pilot_s2 = self.pilot_hedge_cents(f_l2, daily_turnover_remaining_cents)
            if not pilot_s2:
                unavail_reasons.append("post_rounding_roi_below_floor")
        if identity_changed or invalid_start or (unavail_reasons and (storno_on_unavailable or pilot)):
            reason_str = ",".join(unavail_reasons)

            def _upd_fail(r: dict[str, Any]) -> dict[str, Any]:
                r["leg2_reject_reasons"] = unavail_reasons
                r["leg2_recalc_quote"] = _leg_to_dict(l2_q)
                return r

            res = self.journal.record_transition(
                command_id,
                self.execution_id,
                command_kind="LEG2_PREPARE_FAIL",
                expected_kinds=expected_kinds,
                allowed_from={ExecutionState.LEG1_CONFIRMED, ExecutionState.LEG1_CAPPED},
                to_state=ExecutionState.LEG2_REJECTED_STORNO_NEEDED,
                event_type="LEG2_PREPARE_FAILED_STORNO_NEEDED",
                payload=payload,
                runtime_updater=_upd_fail,
                result_builder=lambda st, r: {"state": st.value, "reasons": unavail_reasons, "reason": reason_str},
                recorded_at=float(now_ts),
                crash_hook=crash_hook,
            )
            self.refresh()
            return TransitionOutcome(self.execution_id, res.state, res.seq, res.replayed, False, res.result)

        if f_l2 is None:
            raise ValueError(f"Invalid leg2 price: {l2_q.price!r}")

        rt = self.runtime
        leg1_cents = rt.get("leg1_accepted_cents")
        leg1_odds_raw = rt.get("leg1_accepted_odds")
        leg1_odds_frac = _parse_stored_price(leg1_odds_raw)
        if not _is_strict_int(leg1_cents) or leg1_cents <= 0 or leg1_odds_frac is None:
            raise InvalidStateTransitionError("Leg 1 accepted cents/odds missing before LEG2_RECALC")

        if pilot_s2 is not None:
            s1, s2 = leg1_cents, pilot_s2
        else:
            cap = _cap_for_leg2(self.policy, daily_turnover_remaining_cents)
            s1, s2 = fit_fixed(0, leg1_cents, (leg1_odds_frac, f_l2), cap)
        w = _execution_net(self.snapshot, s1, leg1_odds_frac, s2, f_l2)
        l2_price_str = _format_exact_price(l2_q.price)

        def _upd(r: dict[str, Any]) -> dict[str, Any]:
            assert s1 == leg1_cents
            r["leg2_recalc_cents"] = s2
            r["leg2_recalc_price"] = l2_price_str
            r["leg2_recalc_confirmed_at"] = l2_q.confirmed_at
            r["leg2_recalc_worst_net_cents"] = w
            r["leg2_recalc_quote"] = _leg_to_dict(l2_q)
            return r

        res = self.journal.record_transition(
            command_id,
            self.execution_id,
            command_kind="LEG2_RECALC",
            expected_kinds=expected_kinds,
            allowed_from={ExecutionState.LEG1_CONFIRMED, ExecutionState.LEG1_CAPPED},
            to_state=ExecutionState.LEG2_RECALC,
            event_type="LEG2_RECALCULATED",
            payload=payload,
            runtime_updater=_upd,
            result_builder=lambda st, r: {
                "state": st.value,
                "leg1_accepted_cents": leg1_cents,
                "leg2_recalc_cents": s2,
                "leg2_recalc_price": l2_price_str,
                "worst_net_cents": w,
            },
            recorded_at=float(now_ts),
            crash_hook=crash_hook,
        )
        self.refresh()
        return TransitionOutcome(self.execution_id, res.state, res.seq, res.replayed, False, res.result)

    def evaluate_and_begin_leg2_submit(
        self,
        command_id: str,
        now_ts: float,
        *,
        leg2_quote: LegQuote | Mapping[str, Any] | None = None,
        accepted_tickets: Sequence[AcceptedTicketRecord] = (),
        active_holds: Sequence[ActiveHoldRecord] | None = None,
        open_exposures: Sequence[OpenExposure] = (),
        detected_at: float | None = None,
        roi_pct: float | int | Decimal | Fraction | None = None,
        review_approved: bool = False,
        daily_turnover_remaining_cents: int | None = None,
        storno_activated: bool | None = None,
        ticket_storno_deadline_at: float | None = None,
        storno_safety_margin_sec: float | None = None,
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Gate LEG2_RECALC -> LEG2_SUBMITTING vs LEG2_REJECTED_STORNO_NEEDED.

        Advances to ``LEG2_SUBMITTING`` ONLY if ``worst_net_cents > 0``, within
        caps/holds/freshness/policy, and within Leg 1's active storno window.
        """
        if not _is_finite_num(now_ts):
            raise ValueError(f"Invalid now_ts: {now_ts!r}")
        if detected_at is not None and not _is_finite_num(detected_at):
            raise ValueError(f"Invalid detected_at: {detected_at!r}")
        if roi_pct is not None and not _is_finite_num(roi_pct):
            raise ValueError(f"Invalid roi_pct: {roi_pct!r}")
        if ticket_storno_deadline_at is not None and not _is_finite_num(ticket_storno_deadline_at):
            raise ValueError(f"Invalid ticket_storno_deadline_at: {ticket_storno_deadline_at!r}")
        if storno_safety_margin_sec is not None and (
            not _is_finite_num(storno_safety_margin_sec) or float(storno_safety_margin_sec) < 0
        ):
            raise ValueError(f"Invalid storno_safety_margin_sec: {storno_safety_margin_sec!r}")

        self.refresh()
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
            "detected_at": float(detected_at) if detected_at is not None else None,
            "roi_pct": (float(roi_pct) if isinstance(roi_pct, (int, float)) else str(roi_pct)) if roi_pct is not None else None,
            "review_approved": bool(review_approved),
            "daily_turnover_remaining_cents": daily_turnover_remaining_cents,
            "storno_activated": storno_activated,
            "ticket_storno_deadline_at": float(ticket_storno_deadline_at) if ticket_storno_deadline_at is not None else None,
            "storno_safety_margin_sec": float(storno_safety_margin_sec) if storno_safety_margin_sec is not None else None,
        }
        expected_kinds = {"LEG2_PRE_SUBMIT_INTENT", "LEG2_RECALC_REJECT"}
        replay = self.journal.replay_if_committed(
            command_id,
            expected_kinds,
            self.execution_id,
            req_payload,
        )
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        self._assert_not_uncertain_for_submit()
        self._assert_state_in({ExecutionState.LEG2_RECALC}, "evaluate_and_begin_leg2_submit")

        leg1_cents = int(rt["leg1_accepted_cents"])
        leg1_odds_raw = rt["leg1_accepted_odds"]
        leg1_odds_frac = _parse_stored_price(leg1_odds_raw)
        assert leg1_odds_frac is not None
        leg1_accepted_at = float(rt["leg1_accepted_at"])
        l1 = replace(
            _protected_leg1(self.leg1, rt, storno_activated, ticket_storno_deadline_at, now_ts=now_ts),
            price=leg1_odds_frac,
            confirmed_at=leg1_accepted_at,
            status="open",
            currency="EUR",
        )
        protection = {
            "leg1_storno_activated": l1.storno_activated,
            "leg1_storno_deadline_at": l1.ticket_storno_deadline_at,
        }

        # Auto-include this execution's own accepted Leg 1 ticket if caller omitted it (Finding #14),
        # so same-day daily limits are never undercounted while cross-midnight Day-1 tickets roll off cleanly.
        eff_accepted_tickets = list(accepted_tickets)
        if not any(rec.op_id == self.execution_id for rec in eff_accepted_tickets):
            eff_accepted_tickets.append(
                AcceptedTicketRecord(
                    op_id=self.execution_id,
                    accepted_at=leg1_accepted_at,
                    stake_cents=leg1_cents,
                    currency=l1.currency,
                    bookmaker=l1.bookmaker,
                )
            )

        eff_holds = (
            active_holds_from_journal(self.journal, exclude_execution_id=self.execution_id)
            if active_holds is None
            else active_holds
        )

        cap = _cap_for_leg2(pol, daily_turnover_remaining_cents)
        f_l2 = parse_price_fraction(l2_q.price)
        reasons: list[str] = []
        s2 = 0
        w: int | None = None

        # Local import: live_policy also imports the pilot contracts backed by this machine.
        from .live_policy import fresh_hedge

        planned_leg2 = self.leg2
        v2 = pilot_settlement.is_v2((snap["event"] or {}).get("pilot_plan"))
        if v2 and (f_l2 != parse_price_fraction(planned_leg2.price)
                   or f_l2 != _parse_stored_price(rt.get("leg2_recalc_price"))
                   or leg1_odds_frac != parse_price_fraction(self.leg1.price)):
            reasons.append("pilot_price_changed")
        if self._clock_rolled_back(now_ts):
            reasons.append("storno_clock_rollback")
        if not _same_selection(planned_leg2, l2_q):
            reasons.append("leg2_identity_mismatch")
        # A replacement quote must not erase a conflicting recalc stored before restart.
        recalc_start = (rt.get("leg2_recalc_quote") or {}).get("event_start_at")
        if not all(_same_future_start(planned_leg2.event_start_at, start, now_ts)
                   for start in (recalc_start, l2_q.event_start_at)):
            reasons.append("leg2_event_start_mismatch")
        elif v2:
            if (type(l2_q.confirmed_at) not in (int, float)
                    or not 0 < leg1_accepted_at <= l2_q.confirmed_at <= now_ts):
                reasons.append("leg2_hedge_not_fresh")
        elif not fresh_hedge(leg1_accepted_at, l2_q.confirmed_at, now_ts, l2_q.event_start_at):
            reasons.append("leg2_hedge_not_fresh")
        if f_l2 is None:
            reasons.append("invalid_leg2_price")
        else:
            if "pilot_min_roi_bp" in snap:
                s1 = leg1_cents
                s2 = self.pilot_hedge_cents(f_l2, daily_turnover_remaining_cents)
                if s1 != snap["planned_leg1_cents"] or s2 != rt["leg2_recalc_cents"]:
                    reasons.append("leg2_recalc_stake_changed")
            else:
                s1, s2 = fit_fixed(0, leg1_cents, (leg1_odds_frac, f_l2), cap)
            w = _execution_net(snap, s1, leg1_odds_frac, s2, f_l2)
            if s2 <= 0 or s2 % 100 != 0:
                reasons.append("no_valid_whole_euro_leg2")
            if _is_leg2_over_cap(s1, s2, pol, daily_turnover_remaining_cents):
                reasons.append("over_cap_fixed")
            if w is None or w <= 0:
                reasons.append("non_positive_worst_net")

            if s2 > 0:
                eff_detected = snap["detected_at"] if detected_at is None else detected_at
                # When evaluating fresh Leg 2 odds, recompute exact ROI from (leg1_odds, f_l2) unless overridden.
                eval_res = self._submit_policy(
                    pol,
                    (l1, l2_q),
                    float(now_ts),
                    stakes_cents=(s1, s2),
                    accepted_leg_indices=frozenset({0}),
                    current_op_id=self.execution_id,
                    event=snap["event"],
                    accepted_tickets=eff_accepted_tickets,
                    active_holds=eff_holds,
                    open_exposures=open_exposures,
                    detected_at=eff_detected,
                    roi_pct=roi_pct,
                    settlement_completed=snap["settlement_completed"],
                    settlement_status=snap["settlement_status"],
                    identity_verified=bool(snap["identity_verified"]),
                    is_live=bool(snap["is_live"]),
                    review_approved=review_approved,
                )
                reasons.extend(eval_res.block_codes)

        l1_rule = get_storno_rule(l1.bookmaker)
        check_storno = pol.enforce_storno_window_before_leg2 and (
            pol.require_online_cancellable_leg1 or l1_rule.is_verified_online_cancellable
        )
        if (v2 or check_storno or rt.get("leg1_protection_source") != "submit" or l1_rule.online_conditional
                or l1.ticket_storno_deadline_at is not None):
            margin = pol.storno_safety_margin_sec if storno_safety_margin_sec is None else storno_safety_margin_sec
            if v2:
                margin = max(margin, pol.storno_safety_margin_sec)
            block = _protection_block(l1, leg1_accepted_at, float(now_ts), bool(snap["is_live"]), margin,
                                      pilot_v2_submit=v2)
            if block:
                reasons.append(block)

        l2_price_str = _format_exact_price(l2_q.price) if f_l2 is not None else str(l2_q.price)

        if reasons:
            uniq = list(dict.fromkeys(reasons))

            def _upd_rej(r: dict[str, Any]) -> dict[str, Any]:
                r.update(protection)
                r["leg2_recalc_cents"] = s2
                r["leg2_recalc_price"] = l2_price_str
                r["leg2_recalc_worst_net_cents"] = w
                r["leg2_reject_reasons"] = uniq
                return r

            res = self.journal.record_transition(
                command_id,
                self.execution_id,
                command_kind="LEG2_RECALC_REJECT",
                expected_kinds=expected_kinds,
                allowed_from={ExecutionState.LEG2_RECALC},
                to_state=ExecutionState.LEG2_REJECTED_STORNO_NEEDED,
                event_type="LEG2_RECALC_REJECTED_STORNO_NEEDED",
                payload=req_payload,
                runtime_updater=_upd_rej,
                result_builder=lambda st, r: {"state": st.value, "reasons": uniq, "worst_net_cents": w},
                recorded_at=float(now_ts),
                crash_hook=crash_hook,
            )
            self.refresh()
            return TransitionOutcome(self.execution_id, res.state, res.seq, res.replayed, False, res.result)

        intent = IntentSpec(
            intent_id=f"{self.execution_id}:LEG2",
            phase="LEG2",
            bookmaker=rt["leg2_bookmaker"],
            stake_cents=s2,
            price=l2_price_str,
        )

        def _upd_sub(r: dict[str, Any]) -> dict[str, Any]:
            r.update(protection)
            r["leg2_recalc_cents"] = s2
            r["leg2_recalc_price"] = l2_price_str
            r["leg2_recalc_confirmed_at"] = l2_q.confirmed_at
            r["leg2_recalc_worst_net_cents"] = w
            r["leg2_submitted_at"] = float(now_ts)
            return r

        res = self.journal.record_transition(
            command_id,
            self.execution_id,
            command_kind="LEG2_PRE_SUBMIT_INTENT",
            expected_kinds=expected_kinds,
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
                "price": l2_price_str,
                "worst_net_cents": w,
            },
            recorded_at=float(now_ts),
            crash_hook=crash_hook,
        )
        self.refresh()
        return TransitionOutcome(self.execution_id, res.state, res.seq, res.replayed, not res.replayed, res.result)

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
        provider_proof=None, pressed_at=None, press_deadline=None,
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Record Leg 2 acceptance -> HEDGED (or MANUAL_INTERVENTION_REQUIRED if partial/non-positive)."""
        if not _is_finite_num(now_ts):
            raise ValueError(f"Invalid now_ts: {now_ts!r}")
        f_odds = parse_price_fraction(accepted_odds)
        if not isinstance(ticket_id, str) or not ticket_id.strip():
            raise ValueError("ticket_id must be non-empty")
        if not _is_strict_int(accepted_cents) or accepted_cents <= 0:
            raise ValueError("accepted_cents must be positive integer")
        if f_odds is None:
            raise ValueError(f"Invalid accepted_odds: {accepted_odds!r}")
        if not _is_finite_num(accepted_at):
            raise ValueError("accepted_at must be finite")

        odds_str = _format_exact_price(accepted_odds)
        payload = {
            "action": "confirm_leg2",
            **self._submit_evidence(2, provider_proof, pressed_at, press_deadline, now_ts,
                                    command_id=command_id, fill=(ticket_id, accepted_cents, accepted_odds, accepted_at)),
            "ticket_id": ticket_id.strip(),
            "accepted_cents": accepted_cents,
            "accepted_odds": odds_str,
            "accepted_at": float(accepted_at),
        }
        replay = self.journal.replay_if_committed(command_id, {"LEG2_CONFIRM"}, self.execution_id, payload)
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        self.refresh()
        self._assert_state_in({ExecutionState.LEG2_SUBMITTING}, "confirm_leg2")

        rt = self.runtime
        sub_at = rt.get("leg2_submitted_at")
        if sub_at is not None and float(accepted_at) < float(sub_at):
            raise ValueError("accepted_at cannot precede leg2_submitted_at")
        leg1_cents = int(rt["leg1_accepted_cents"])
        leg1_odds_frac = _parse_stored_price(rt["leg1_accepted_odds"])
        assert leg1_odds_frac is not None
        w = _execution_net(self.snapshot, leg1_cents, leg1_odds_frac, accepted_cents, f_odds)
        planned2 = int(rt["leg2_recalc_cents"])
        hedged_ok = (
            accepted_cents == planned2
            and not _is_leg2_over_cap(leg1_cents, accepted_cents, self.policy)
            and w is not None
            and w > 0
        )
        to_st = ExecutionState.HEDGED if hedged_ok else ExecutionState.MANUAL_INTERVENTION_REQUIRED

        def _upd(r: dict[str, Any]) -> dict[str, Any]:
            r["leg2_ticket_id"] = ticket_id.strip()
            r["leg2_accepted_cents"] = accepted_cents
            r["leg2_accepted_odds"] = odds_str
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
            recorded_at=float(now_ts),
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
        provider_proof=None, pressed_at=None, press_deadline=None,
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Record clean Leg 2 rejection -> LEG2_REJECTED_STORNO_NEEDED."""
        if not _is_finite_num(now_ts):
            raise ValueError(f"Invalid now_ts: {now_ts!r}")
        payload = {"action": "reject_leg2", "reason": reason}
        payload.update(self._submit_evidence(2, provider_proof, pressed_at, press_deadline, now_ts, command_id=command_id))
        replay = self.journal.replay_if_committed(command_id, {"LEG2_REJECT"}, self.execution_id, payload)
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        self.refresh()
        self._assert_state_in({ExecutionState.LEG2_SUBMITTING}, "reject_leg2")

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
            recorded_at=float(now_ts),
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
        pending_delivery: dict | None = None,
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Record uncertain Leg 2 outcome: LEG2_SUBMITTING -> LEG2_UNCERTAIN."""
        if not _is_finite_num(now_ts):
            raise ValueError(f"Invalid now_ts: {now_ts!r}")
        payload = {"action": "mark_leg2_uncertain", "reason": reason}
        if pending_delivery is not None:
            self._pending_press(2, pending_delivery, now_ts)
            payload["pending_delivery"] = pending_delivery
        replay = self.journal.replay_if_committed(command_id, {"LEG2_UNCERTAIN"}, self.execution_id, payload)
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        self.refresh()
        self._assert_state_in({ExecutionState.LEG2_SUBMITTING}, "mark_leg2_uncertain")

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
            recorded_at=float(now_ts),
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
        ticket_id: str | None = None,
        accepted_cents: int | None = None,
        accepted_odds: Any = None,
        accepted_at: float | None = None,
        reason: str = "",
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Reconcile LEG2_UNCERTAIN with definitive provider proof or escalate to manual."""
        if not _is_finite_num(now_ts):
            raise ValueError(f"Invalid now_ts: {now_ts!r}")
        if outcome not in ("confirmed", "rejected", "manual"):
            raise ValueError(f"Invalid reconcile_leg2 outcome: {outcome!r}")
        odds_norm = _format_exact_price(accepted_odds) if accepted_odds is not None and parse_price_fraction(accepted_odds) is not None else accepted_odds
        payload = {
            "action": "reconcile_leg2",
            **({"ticket_id": ticket_id} if ticket_id is not None else {}),
            "outcome": outcome,
            "proof": proof,
            "accepted_cents": accepted_cents,
            "accepted_odds": odds_norm,
            "accepted_at": float(accepted_at) if accepted_at is not None and _is_finite_num(accepted_at) else accepted_at,
            "reason": reason,
        }
        replay = self.journal.replay_if_committed(command_id, {"RECONCILE_LEG2"}, self.execution_id, payload)
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        self.refresh()
        self._assert_state_in({ExecutionState.LEG2_UNCERTAIN}, "reconcile_leg2")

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
                recorded_at=float(now_ts),
                crash_hook=crash_hook,
            )
            self.refresh()
            return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)

        if isinstance(proof, BalanceDeltaObservation):
            raise BalanceDeltaInsufficientError("Balance delta alone cannot reconcile LEG2_UNCERTAIN")
        if not isinstance(proof, ProviderOutcomeProof):
            raise ExecutionError("reconcile_leg2 requires definitive ProviderOutcomeProof")
        if canonical_bookmaker(proof.bookmaker) != self.runtime["leg2_bookmaker"]:
            raise ExecutionError("ProviderOutcomeProof.bookmaker does not match Leg 2")
        self._history_evidence(2, proof, now_ts, outcome, ticket_id, accepted_cents, accepted_odds, accepted_at)

        _require_submission_proof(proof, self._receipt_leg(2), f"{self.execution_id}:LEG2",
                                  self.runtime.get("leg2_submitted_at"), now_ts, rejected=outcome == "rejected",
                                  ticket_id=ticket_id, accepted_at=accepted_at, accepted_cents=accepted_cents,
                                  accepted_odds=accepted_odds)
        if outcome == "rejected":
            def _upd_rej(r: dict[str, Any]) -> dict[str, Any]:
                r["leg2_rejection_intent"] = proof.intent_id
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
                recorded_at=float(now_ts),
                crash_hook=crash_hook,
            )
            self.refresh()
            return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)

        f_odds = parse_price_fraction(accepted_odds)
        if f_odds is None or not _is_strict_int(accepted_cents) or accepted_cents <= 0 or not _is_finite_num(accepted_at):
            raise ValueError("reconcile_leg2 confirmed requires valid accepted_cents, accepted_odds, accepted_at")

        rt = self.runtime
        leg1_cents = int(rt["leg1_accepted_cents"])
        leg1_odds_frac = _parse_stored_price(rt["leg1_accepted_odds"])
        assert leg1_odds_frac is not None
        w = _execution_net(self.snapshot, leg1_cents, leg1_odds_frac, accepted_cents, f_odds)
        planned2 = int(rt["leg2_recalc_cents"])
        hedged_ok = (
            accepted_cents == planned2
            and not _is_leg2_over_cap(leg1_cents, accepted_cents, self.policy)
            and w is not None
            and w > 0
        )
        to_st = ExecutionState.HEDGED if hedged_ok else ExecutionState.MANUAL_INTERVENTION_REQUIRED
        odds_str = _format_exact_price(accepted_odds)

        def _upd_acc(r: dict[str, Any]) -> dict[str, Any]:
            r["leg2_ticket_id"] = proof.ticket_id.strip() if proof.ticket_id else None
            r["leg2_accepted_cents"] = accepted_cents
            r["leg2_accepted_odds"] = odds_str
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
            recorded_at=float(now_ts),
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
        safety_margin_sec: float | None = None,
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Transition LEG2_REJECTED_STORNO_NEEDED -> STORNO_SUBMITTING or MANUAL_INTERVENTION_REQUIRED."""
        if not _is_finite_num(now_ts):
            raise ValueError("now_ts must be finite")
        if ticket_deadline_at is not None and not _is_finite_num(ticket_deadline_at):
            raise ValueError(f"Invalid ticket_deadline_at: {ticket_deadline_at!r}")
        if safety_margin_sec is not None and (not _is_finite_num(safety_margin_sec) or float(safety_margin_sec) < 0):
            raise ValueError(f"Invalid safety_margin_sec: {safety_margin_sec!r}")

        self.refresh()
        rt = self.runtime
        snap = self.snapshot
        pol = self.policy
        l1 = self.leg1
        eff_margin = pol.storno_safety_margin_sec if safety_margin_sec is None else float(safety_margin_sec)

        req_payload = {
            "action": "begin_storno",
            "now_ts": float(now_ts),
            "leg1_ticket_id": rt.get("leg1_ticket_id"),
            "leg1_bookmaker": rt.get("leg1_bookmaker"),
            "storno_activated": storno_activated,
            "ticket_deadline_at": float(ticket_deadline_at) if ticket_deadline_at is not None else None,
            "safety_margin_sec": float(eff_margin),
        }
        expected_kinds = {"STORNO_PRE_SUBMIT_INTENT", "STORNO_ESCALATE_MANUAL"}
        replay = self.journal.replay_if_committed(
            command_id,
            expected_kinds,
            self.execution_id,
            req_payload,
        )
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        self._assert_not_uncertain_for_submit()
        self._assert_state_in({ExecutionState.LEG2_REJECTED_STORNO_NEEDED}, "begin_storno")

        leg1_accepted_at = rt.get("leg1_accepted_at")
        leg1_cents = rt.get("leg1_accepted_cents")
        leg1_ticket_id = rt.get("leg1_ticket_id")
        if leg1_accepted_at is None or leg1_cents is None or not leg1_ticket_id:
            raise InvalidStateTransitionError("Leg 1 acceptance details required before storno")

        protected = _protected_leg1(l1, rt, storno_activated, ticket_deadline_at, now_ts=now_ts)
        reason = _protection_block(protected, float(leg1_accepted_at), float(now_ts), bool(snap["is_live"]), eff_margin)
        if not self._safe_refusal("LEG2"):
            reason = "unbound_leg2_rejection"
        elif "storno_window_expired" in rt.get("leg2_reject_reasons", ()):
            reason = "storno_window_expired"
        elif self._clock_rolled_back(now_ts):
            reason = "storno_clock_rollback"
        if reason:

            def _upd_man(r: dict[str, Any]) -> dict[str, Any]:
                r["terminal_reason"] = reason
                return r

            res = self.journal.record_transition(
                command_id,
                self.execution_id,
                command_kind="STORNO_ESCALATE_MANUAL",
                expected_kinds=expected_kinds,
                allowed_from={ExecutionState.LEG2_REJECTED_STORNO_NEEDED},
                to_state=ExecutionState.MANUAL_INTERVENTION_REQUIRED,
                event_type="STORNO_UNAVAILABLE_MANUAL",
                payload=req_payload,
                runtime_updater=_upd_man,
                result_builder=lambda st, r: {"state": st.value, "reason": reason},
                recorded_at=float(now_ts),
                crash_hook=crash_hook,
            )
            self.refresh()
            return TransitionOutcome(self.execution_id, res.state, res.seq, res.replayed, False, res.result)

        # Hand off the same upper bound we just checked, even if the caller
        # lost the receipt in a crash or supplied a later estimate.
        limits = [protected.ticket_storno_deadline_at, protected.event_start_at]
        fixed = get_storno_rule(protected.bookmaker).window_seconds
        if fixed is not None:
            limits.append(_deadline_after(float(leg1_accepted_at), fixed))
        deadline = min(t for t in limits if t is not None)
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
            expected_kinds=expected_kinds,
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
                "ticket_storno_deadline_at": deadline,
            },
            recorded_at=float(now_ts),
            crash_hook=crash_hook,
        )
        self.refresh()
        return TransitionOutcome(self.execution_id, res.state, res.seq, res.replayed, not res.replayed, res.result)

    def _check_refund_input(
        self, cp: CancellationProof | None, lr: LedgerRefundConfirmation | None,
        now_ts: float, *, complete: bool = False,
    ) -> None:
        """Only committed commands can replay without re-authorizing pilot proofs."""
        rt = self.runtime
        stored_lr = rt.get("ledger_refund_confirmation")
        # The generic offline minimax model still uses pre-provider, normalized
        # records. Pilot plans and all new evidence use the strict contract.
        if ("pilot_min_roi_bp" not in self.snapshot and "refund_schema" not in self.snapshot
                and (lr is None or type(lr) is LedgerRefundConfirmation and lr.legacy_normalized)
                and not (stored_lr and set(stored_lr) & {"direction", "entry_type", "schema",
                                                         "credit_finality", "provider_status", "observed_at"})):
            return
        if self._clock_rolled_back(now_ts):
            raise StornoConfirmationError("refund_time_invalid")
        if (self.snapshot.get("refund_schema") != REFUND_SCHEMA
                and (rt.get("cancellation_proof") is not None or stored_lr is not None)):
            # No provenance for a pre-v1 half: replay the old command, never promote it.
            raise StornoConfirmationError("refund_unbound")
        try:
            if cp is None and rt.get("cancellation_proof") is not None:
                cp = CancellationProof(**rt["cancellation_proof"])
            if lr is None and stored_lr is not None:
                lr = LedgerRefundConfirmation(**{**stored_lr, "credit_finality": CreditFinality(stored_lr["credit_finality"])})
        except (TypeError, ValueError, KeyError):
            raise StornoConfirmationError("schema_invalid") from None
        validate_refund_finality(
            cp, lr, bookmaker=rt["leg1_bookmaker"], ticket_id=rt["leg1_ticket_id"],
            expected_refund_cents=rt["leg1_accepted_cents"], accepted_at=rt["leg1_accepted_at"],
            observed_at=now_ts, received_at=now_ts, complete=complete,
        )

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
            "evidence_type": proof.evidence_type.strip().lower(),
            "metadata": dict(proof.metadata),
        }

    def _validate_cancellation_proof_dict(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        proof = CancellationProof(
            ticket_id=raw.get("ticket_id", ""),  # type: ignore[arg-type]
            bookmaker=raw.get("bookmaker", ""),  # type: ignore[arg-type]
            cancellation_ref=raw.get("cancellation_ref", ""),  # type: ignore[arg-type]
            cancelled_at=raw.get("cancelled_at"),  # type: ignore[arg-type]
            evidence_type=raw.get("evidence_type", ""),  # type: ignore[arg-type]
            metadata=dict(raw.get("metadata") or {}),
        )
        return self._validate_cancellation_proof(proof)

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
        if not refund.legacy_normalized:
            return asdict(refund)
        return {
            "ticket_id": refund.ticket_id.strip(),
            "bookmaker": canonical_bookmaker(refund.bookmaker),
            "ledger_entry_id": refund.ledger_entry_id.strip(),
            "refunded_cents": refund.refunded_cents,
            "confirmed_at": float(refund.confirmed_at),
            "currency": refund.currency,
            "source": refund.source.strip().lower(),
            "metadata": dict(refund.metadata),
        }

    def _validate_ledger_refund_dict(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        if "schema" in raw:
            return self._validate_ledger_refund(LedgerRefundConfirmation(**raw))
        refund = LedgerRefundConfirmation(
            ticket_id=raw.get("ticket_id", ""),  # type: ignore[arg-type]
            bookmaker=raw.get("bookmaker", ""),  # type: ignore[arg-type]
            ledger_entry_id=raw.get("ledger_entry_id", ""),  # type: ignore[arg-type]
            refunded_cents=raw.get("refunded_cents"),  # type: ignore[arg-type]
            confirmed_at=raw.get("confirmed_at"),  # type: ignore[arg-type]
            currency=raw.get("currency", ""),  # type: ignore[arg-type]
            source=raw.get("source", ""),  # type: ignore[arg-type]
            metadata=dict(raw.get("metadata") or {}),
        )
        return self._validate_ledger_refund(refund)

    def record_cancellation_proof(
        self,
        command_id: str,
        now_ts: float,
        proof: CancellationProof,
        *,
        crash_hook: Callable[[str], None] | None = None,
    ) -> TransitionOutcome:
        """Durably record CancellationProof without yet reaching STORNO_CONFIRMED."""
        if not _is_finite_num(now_ts):
            raise ValueError(f"Invalid now_ts: {now_ts!r}")
        if isinstance(proof, BalanceDeltaObservation):
            raise BalanceDeltaInsufficientError("Balance delta cannot serve as CancellationProof")
        if not isinstance(proof, CancellationProof):
            raise StornoConfirmationError("Expected CancellationProof instance")
        payload = {"action": "record_cancellation_proof", "proof": proof}
        replay = self.journal.replay_if_committed(command_id, {"RECORD_CANCELLATION_PROOF"}, self.execution_id, payload)
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        self.refresh()
        self._assert_state_in(
            {ExecutionState.STORNO_SUBMITTING, ExecutionState.STORNO_UNCERTAIN},
            "record_cancellation_proof",
        )
        current_state = self.state
        self._check_refund_input(proof, None, now_ts)
        proof_dict = self._validate_cancellation_proof(proof)

        existing = self.runtime.get("cancellation_proof")
        if existing is not None and existing != proof_dict:
            raise StornoConfirmationError("Conflicting CancellationProof already recorded for this execution")
        stored_lr = self.runtime.get("ledger_refund_confirmation")
        if isinstance(stored_lr, Mapping):
            stored_lid = str(stored_lr.get("ledger_entry_id", "")).strip()
            if stored_lid and stored_lid.casefold() == proof_dict["cancellation_ref"].strip().casefold():
                raise StornoConfirmationError(
                    "CancellationProof.cancellation_ref must be distinct from recorded LedgerRefundConfirmation.ledger_entry_id"
                )

        def _upd(r: dict[str, Any]) -> dict[str, Any]:
            r["cancellation_proof"] = proof_dict
            return r

        res = self.journal.record_transition(
            command_id,
            self.execution_id,
            command_kind="RECORD_CANCELLATION_PROOF",
            allowed_from={current_state},
            to_state=current_state,
            event_type="CANCELLATION_PROOF_RECORDED",
            payload=payload,
            runtime_updater=_upd,
            result_builder=lambda st, r: {"state": st.value, "cancellation_proof_recorded": True},
            recorded_at=float(now_ts),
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
        if not _is_finite_num(now_ts):
            raise ValueError(f"Invalid now_ts: {now_ts!r}")
        if isinstance(refund, BalanceDeltaObservation):
            raise BalanceDeltaInsufficientError("Balance delta cannot serve as LedgerRefundConfirmation")
        if not isinstance(refund, LedgerRefundConfirmation):
            raise StornoConfirmationError("Expected LedgerRefundConfirmation instance")
        payload = {"action": "record_ledger_refund_confirmation", "refund": refund}
        replay = self.journal.replay_if_committed(command_id, {"RECORD_LEDGER_REFUND"}, self.execution_id, payload)
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        self.refresh()
        self._assert_state_in(
            {ExecutionState.STORNO_SUBMITTING, ExecutionState.STORNO_UNCERTAIN},
            "record_ledger_refund_confirmation",
        )
        current_state = self.state
        self._check_refund_input(None, refund, now_ts)
        refund_dict = self._validate_ledger_refund(refund)

        existing = self.runtime.get("ledger_refund_confirmation")
        if existing is not None and existing != refund_dict:
            raise StornoConfirmationError("Conflicting LedgerRefundConfirmation already recorded for this execution")
        stored_cp = self.runtime.get("cancellation_proof")
        if isinstance(stored_cp, Mapping):
            stored_cref = str(stored_cp.get("cancellation_ref", "")).strip()
            if stored_cref and stored_cref.casefold() == refund_dict["ledger_entry_id"].strip().casefold():
                raise StornoConfirmationError(
                    "LedgerRefundConfirmation.ledger_entry_id must be distinct from recorded CancellationProof.cancellation_ref"
                )

        def _upd(r: dict[str, Any]) -> dict[str, Any]:
            r["ledger_refund_confirmation"] = refund_dict
            return r

        res = self.journal.record_transition(
            command_id,
            self.execution_id,
            command_kind="RECORD_LEDGER_REFUND",
            allowed_from={current_state},
            to_state=current_state,
            event_type="LEDGER_REFUND_CONFIRMATION_RECORDED",
            payload=payload,
            runtime_updater=_upd,
            result_builder=lambda st, r: {"state": st.value, "ledger_refund_recorded": True},
            recorded_at=float(now_ts),
            crash_hook=crash_hook,
        )
        self.refresh()
        return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)

    def _resolve_dual_storno_proofs(
        self,
        cancellation_proof: CancellationProof | None,
        ledger_refund: LedgerRefundConfirmation | None,
        balance_delta: BalanceDeltaObservation | int | None,
        now_ts: float,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        rt = self.runtime
        if isinstance(cancellation_proof, BalanceDeltaObservation) or isinstance(ledger_refund, BalanceDeltaObservation):
            raise BalanceDeltaInsufficientError(
                "Balance delta alone cannot confirm storno; both CancellationProof and LedgerRefundConfirmation are required"
            )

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

        self._check_refund_input(cancellation_proof, ledger_refund, now_ts, complete=True)
        if cancellation_proof is not None:
            if not isinstance(cancellation_proof, CancellationProof):
                raise StornoConfirmationError("cancellation_proof must be a CancellationProof")
            cancel_dict = self._validate_cancellation_proof(cancellation_proof)
            stored_cancel = rt.get("cancellation_proof")
            if stored_cancel is not None and stored_cancel != cancel_dict:
                raise StornoConfirmationError("Supplied CancellationProof conflicts with previously recorded proof")
        else:
            cancel_dict = self._validate_cancellation_proof_dict(rt["cancellation_proof"])

        if ledger_refund is not None:
            if not isinstance(ledger_refund, LedgerRefundConfirmation):
                raise StornoConfirmationError("ledger_refund must be a LedgerRefundConfirmation")
            refund_dict = self._validate_ledger_refund(ledger_refund)
            stored_refund = rt.get("ledger_refund_confirmation")
            if stored_refund is not None and stored_refund != refund_dict:
                raise StornoConfirmationError("Supplied LedgerRefundConfirmation conflicts with previously recorded proof")
        else:
            refund_dict = self._validate_ledger_refund_dict(rt["ledger_refund_confirmation"])

        # Enforce strict independence between cancellation receipt and accounting ledger entry.
        if cancel_dict["cancellation_ref"].strip().casefold() == refund_dict["ledger_entry_id"].strip().casefold():
            raise StornoConfirmationError(
                "CancellationProof.cancellation_ref and LedgerRefundConfirmation.ledger_entry_id must be distinct independent proofs"
            )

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
        """Confirm storno ONLY when BOTH CancellationProof and independent LedgerRefundConfirmation are valid."""
        if not _is_finite_num(now_ts):
            raise ValueError(f"Invalid now_ts: {now_ts!r}")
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

        self.refresh()
        self._assert_state_in({ExecutionState.STORNO_SUBMITTING}, "confirm_storno")

        cancel_dict, refund_dict = self._resolve_dual_storno_proofs(
            cancellation_proof, ledger_refund, balance_delta, now_ts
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
            recorded_at=float(now_ts),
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
        if not _is_finite_num(now_ts):
            raise ValueError(f"Invalid now_ts: {now_ts!r}")
        payload = {"action": "mark_storno_uncertain", "reason": reason}
        replay = self.journal.replay_if_committed(command_id, {"STORNO_UNCERTAIN"}, self.execution_id, payload)
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        self.refresh()
        self._assert_state_in({ExecutionState.STORNO_SUBMITTING}, "mark_storno_uncertain")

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
            recorded_at=float(now_ts),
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
        if not _is_finite_num(now_ts):
            raise ValueError(f"Invalid now_ts: {now_ts!r}")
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

        self.refresh()
        self._assert_state_in({ExecutionState.STORNO_UNCERTAIN}, "reconcile_storno")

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
                recorded_at=float(now_ts),
                crash_hook=crash_hook,
            )
            self.refresh()
            return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)

        cancel_dict, refund_dict = self._resolve_dual_storno_proofs(
            cancellation_proof, ledger_refund, balance_delta, now_ts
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
            recorded_at=float(now_ts),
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
        if not _is_finite_num(now_ts):
            raise ValueError(f"Invalid now_ts: {now_ts!r}")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("reason must be non-empty")
        payload = {"action": "escalate_to_manual", "reason": reason.strip()}
        replay = self.journal.replay_if_committed(command_id, {"ESCALATE_MANUAL"}, self.execution_id, payload)
        if replay is not None:
            self.refresh()
            return TransitionOutcome(self.execution_id, replay.state, replay.seq, True, False, replay.result)

        self.refresh()
        allowed = {
            ExecutionState.LEG1_CONFIRMED,
            ExecutionState.LEG1_CAPPED,
            ExecutionState.LEG1_UNCERTAIN,
            ExecutionState.LEG2_RECALC,
            ExecutionState.LEG2_SUBMITTING,
            ExecutionState.LEG2_UNCERTAIN,
            ExecutionState.LEG2_REJECTED_STORNO_NEEDED,
            ExecutionState.STORNO_SUBMITTING,
            ExecutionState.STORNO_UNCERTAIN,
        }
        self._assert_state_in(allowed, "escalate_to_manual")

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
            recorded_at=float(now_ts),
            crash_hook=crash_hook,
        )
        self.refresh()
        return TransitionOutcome(self.execution_id, res.state, res.seq, False, False, res.result)
