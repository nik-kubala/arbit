"""Dry-Run Execution Adapter Protocol, typed exact-math DTOs, and Phase B offline safety gate.

Defines the strict ``BookmakerExecutionAdapter`` runtime-checkable Protocol with
the 4 canonical operations (``prepare_leg``, ``submit_leg``, ``query_ticket_status``,
``cancel_ticket``), immutable request/response dataclasses using exact integer-cent
and ``Decimal``/``Fraction`` arithmetic (ZERO float drift), dual-proof cancellation
evidence containers, and the fail-closed ``PHASE_B_LIVE_EXECUTION`` safety boundary.

Pure Python stdlib only, 100% offline. ZERO live bookmaker submission capability.
"""
from __future__ import annotations

import math
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from fractions import Fraction
from pathlib import Path
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable

from .calculator import parse_price
from .journal import (
    BalanceDeltaInsufficientError,
    ExecutionError,
    LiveExecutionForbiddenError,
    StornoConfirmationError,
)
from .state_machine import (
    ALLOWED_CANCELLATION_EVIDENCE_TYPES,
    ALLOWED_LEDGER_REFUND_SOURCES,
    ALLOWED_PROVIDER_OUTCOME_EVIDENCE_TYPES,
    BalanceDeltaObservation,
    CancellationProof,
    LedgerRefundConfirmation,
    OFFLINE_ONLY_PHASE_B,
    PHASE_B_LIVE_EXECUTION_ENV,
    ProviderOutcomeProof,
    assert_offline_only,
)
from .storno import canonical_bookmaker

PHASE_B_LIVE_EXECUTION_DEFAULT: str = "0"
PHASE_B_KILL_SWITCH_ENV: str = "PHASE_B_KILL_SWITCH"

_FALSEY_FLAGS: frozenset[str] = frozenset({"", "0", "false", "no", "off"})
_TRUTHY_FLAGS: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_EMPTY_METADATA: Mapping[str, Any] = MappingProxyType({})
_BALANCE_DELTA_ALIASES: frozenset[str] = frozenset(
    {
        "balance_delta",
        "balance_change",
        "wallet_delta",
        "balance_diff",
        "account_balance_delta",
        "account_delta",
    }
)


class ExecutionSafetyError(ExecutionError):
    """Base error raised when an offline-only or kill-switch safety boundary is violated."""


class LiveExecutionDisabledError(ExecutionSafetyError, LiveExecutionForbiddenError):
    """Raised whenever live execution is requested, enabled, or attempted in Phase B."""


class KillSwitchEngagedError(ExecutionSafetyError):
    """Raised when the master fail-closed execution kill-switch is engaged."""


class ExecutionMode(str, Enum):
    """Explicit adapter operating mode (only ``OFFLINE_DRY_RUN`` is allowed in Phase B)."""

    OFFLINE_DRY_RUN = "OFFLINE_DRY_RUN"
    LIVE = "LIVE"


class LegRole(str, Enum):
    """Role of a leg inside a 2-leg execution."""

    LEG1 = "LEG1"
    LEG2 = "LEG2"


class PrepareStatus(str, Enum):
    """Outcome of pre-submit quote / cap / availability inspection."""

    READY = "READY"
    ODDS_SHIFTED = "ODDS_SHIFTED"
    CAPPED = "CAPPED"
    REJECTED = "REJECTED"
    UNCERTAIN = "UNCERTAIN"


class SubmitStatus(str, Enum):
    """Outcome of a single ticket submission attempt (never auto-retried on UNCERTAIN)."""

    ACCEPTED = "ACCEPTED"
    CAPPED = "CAPPED"
    REJECTED = "REJECTED"
    UNCERTAIN = "UNCERTAIN"


class TicketStatus(str, Enum):
    """Reconciliation status returned by ``query_ticket_status``."""

    CONFIRMED = "CONFIRMED"
    CAPPED = "CAPPED"
    REJECTED = "REJECTED"
    PENDING = "PENDING"
    CANCELLED = "CANCELLED"
    UNKNOWN = "UNKNOWN"


class CancelStatus(str, Enum):
    """Outcome of a single Leg 1 storno/cancellation attempt."""

    CANCELLED = "CANCELLED"
    REJECTED_WINDOW_EXPIRED = "REJECTED_WINDOW_EXPIRED"
    REJECTED_UNAVAILABLE = "REJECTED_UNAVAILABLE"
    REJECTED = "REJECTED"
    UNCERTAIN = "UNCERTAIN"


def _require_nonempty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()


def _require_strict_int(value: Any, name: str, *, allow_zero: bool = False) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be a strict int (no bool/float), got {type(value).__name__}")
    if allow_zero:
        if value < 0:
            raise ValueError(f"{name} must be >= 0, got {value}")
    else:
        if value <= 0:
            raise ValueError(f"{name} must be > 0, got {value}")
    return value


def _require_finite_ts(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite numeric timestamp, got {value!r}")
    try:
        fval = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} overflows float: {value!r}") from exc
    if not math.isfinite(fval):
        raise ValueError(f"{name} must be a finite numeric timestamp, got {value!r}")
    return fval


def _fraction_to_exact_decimal(frac: Fraction, name: str) -> Decimal:
    """Convert a terminating rational ``Fraction`` to exact ``Decimal``, rejecting repeating decimals."""
    den = frac.denominator
    twos = 0
    while den % 2 == 0:
        den //= 2
        twos += 1
    fives = 0
    while den % 5 == 0:
        den //= 5
        fives += 1
    if den != 1:
        raise ValueError(f"{name} Fraction {frac!r} is non-terminating in base 10")
    scale = max(twos, fives)
    scaled_num = frac.numerator * (5 ** (scale - fives)) * (2 ** (scale - twos))
    return Decimal(scaled_num).scaleb(-scale)


def coerce_exact_odds(value: Decimal | Fraction | str | int, name: str = "odds") -> Decimal:
    """Validate and coerce decimal odds > 1 to exact ``Decimal`` (raw ``float`` is forbidden)."""
    if isinstance(value, float):
        raise TypeError(f"{name} must not be a raw float (use Decimal, Fraction, int, or str)")
    if isinstance(value, bool):
        raise TypeError(f"{name} must not be a bool")
    if isinstance(value, Fraction):
        value = _fraction_to_exact_decimal(value, name)
    parsed = parse_price(value)
    if parsed is None:
        raise ValueError(f"{name} must be finite decimal odds > 1, got {value!r}")
    return parsed


def cents_to_decimal_eur(cents: int) -> Decimal:
    """Convert exact integer EUR cents to exact ``Decimal`` euros without float drift."""
    c = _require_strict_int(cents, "cents", allow_zero=True)
    return Decimal(c) / Decimal(100)


def odds_to_fraction(odds: Decimal) -> Fraction:
    """Convert exact ``Decimal`` odds to exact rational ``Fraction``."""
    return Fraction(coerce_exact_odds(odds, "odds"))


def _freeze_metadata(metadata: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if not metadata:
        return _EMPTY_METADATA
    if not isinstance(metadata, Mapping):
        raise TypeError(f"metadata must be a Mapping, got {type(metadata).__name__}")
    return MappingProxyType({str(k): v for k, v in metadata.items()})


def _freeze_optional_str(value: Any, name: str) -> str | None:
    if value is None:
        return None
    return _require_nonempty_str(value, name)


@dataclass(frozen=True)
class DualProofCancellationEvidence:
    """Dual-proof storno container: explicit ticket-ID cancellation proof + independent ledger credit.

    Balance delta alone (``balance_delta``) is explicitly insufficient and NEVER confirms a refund.
    """

    cancellation_proof: CancellationProof | None = None
    ledger_refund: LedgerRefundConfirmation | None = None
    balance_delta: BalanceDeltaObservation | None = None

    def __post_init__(self) -> None:
        if self.cancellation_proof is not None and not isinstance(self.cancellation_proof, CancellationProof):
            raise StornoConfirmationError("cancellation_proof must be a CancellationProof or None")
        if self.ledger_refund is not None and not isinstance(self.ledger_refund, LedgerRefundConfirmation):
            raise StornoConfirmationError("ledger_refund must be a LedgerRefundConfirmation or None")
        if self.balance_delta is not None and not isinstance(self.balance_delta, BalanceDeltaObservation):
            raise StornoConfirmationError("balance_delta must be a BalanceDeltaObservation or None")

    @property
    def has_cancellation_proof(self) -> bool:
        return self.cancellation_proof is not None

    @property
    def has_ledger_refund(self) -> bool:
        return self.ledger_refund is not None

    @property
    def has_balance_delta_only(self) -> bool:
        return (
            self.balance_delta is not None
            and self.cancellation_proof is None
            and self.ledger_refund is None
        )

    def explicit_provider_evidence(self, *, observed_at: Any, completed_at: Any) -> bool:
        """Check even a single provider proof before it can join a stored counterpart.

        The producer's observation must itself be bounded by a local clock. Exact
        primitive types exclude implicit labels on historical normalized proofs.
        """
        def timestamp(value: Any) -> bool:
            return type(value) in (float, int) and 0 < value <= completed_at and math.isfinite(value)

        if type(completed_at) not in (float, int) or not 0 < completed_at < math.inf or not timestamp(observed_at):
            return False
        cp, lr = self.cancellation_proof, self.ledger_refund
        if cp is not None and (
            type(cp) is not CancellationProof or type(cp.evidence_type) is not str
            or cp.evidence_type not in ALLOWED_CANCELLATION_EVIDENCE_TYPES
            or not timestamp(cp.cancelled_at) or cp.cancelled_at > observed_at
        ):
            return False
        if lr is not None and (
            type(lr) is not LedgerRefundConfirmation or type(lr.currency) is not str or lr.currency != "EUR"
            or type(lr.source) is not str or lr.source not in ALLOWED_LEDGER_REFUND_SOURCES
            or type(lr.direction) is not str or lr.direction != "credit"
            or type(lr.entry_type) is not str or lr.entry_type != "storno_refund"
            or type(lr.refunded_cents) is not int or lr.refunded_cents <= 0
            or not timestamp(lr.confirmed_at) or lr.confirmed_at > observed_at
        ):
            return False
        for proof in (cp, lr):
            if proof is not None and (not isinstance(proof.metadata, Mapping) or any(
                type(value) is not str or value != value.strip() or not value
                for value in (proof.bookmaker, proof.ticket_id)
            )):
                return False
        if lr is not None and any(
            key in lr.metadata and lr.metadata[key] != getattr(lr, key)
            for key in ("currency", "direction", "entry_type", "source", "refunded_cents")
        ):
            return False
        return True

    def validate_complete(
        self,
        *,
        ticket_id: str,
        bookmaker: str,
        expected_refund_cents: int,
        accepted_at: float | None = None,
    ) -> tuple[CancellationProof, LedgerRefundConfirmation]:
        """Validate BOTH proofs strictly against ticket_id, bookmaker, exact cents, and timestamp."""
        expected_tid = _require_nonempty_str(ticket_id, "ticket_id")
        expected_book = canonical_bookmaker(bookmaker)
        expected_cents = _require_strict_int(expected_refund_cents, "expected_refund_cents")
        if accepted_at is not None:
            accepted_at = _require_finite_ts(accepted_at, "accepted_at")

        if self.balance_delta is not None and not (self.has_cancellation_proof and self.has_ledger_refund):
            raise BalanceDeltaInsufficientError(
                "Balance delta alone cannot confirm refund; both CancellationProof and "
                "independent LedgerRefundConfirmation are required"
            )
        if not self.has_cancellation_proof and not self.has_ledger_refund:
            raise StornoConfirmationError(
                "Both CancellationProof and independent LedgerRefundConfirmation are required"
            )
        if not self.has_cancellation_proof:
            raise StornoConfirmationError(
                "Missing explicit ticket-ID CancellationProof; ledger refund alone is insufficient"
            )
        if not self.has_ledger_refund:
            raise StornoConfirmationError(
                "Missing independent LedgerRefundConfirmation; ticket-ID cancellation proof alone is insufficient"
            )

        assert self.cancellation_proof is not None
        assert self.ledger_refund is not None

        if self.cancellation_proof.ticket_id.strip() != expected_tid:
            raise StornoConfirmationError(
                f"CancellationProof.ticket_id {self.cancellation_proof.ticket_id!r} != {expected_tid!r}"
            )
        if canonical_bookmaker(self.cancellation_proof.bookmaker) != expected_book:
            raise StornoConfirmationError(
                f"CancellationProof.bookmaker {self.cancellation_proof.bookmaker!r} != {expected_book!r}"
            )
        if self.ledger_refund.ticket_id.strip() != expected_tid:
            raise StornoConfirmationError(
                f"LedgerRefundConfirmation.ticket_id {self.ledger_refund.ticket_id!r} != {expected_tid!r}"
            )
        if canonical_bookmaker(self.ledger_refund.bookmaker) != expected_book:
            raise StornoConfirmationError(
                f"LedgerRefundConfirmation.bookmaker {self.ledger_refund.bookmaker!r} != {expected_book!r}"
            )
        if self.ledger_refund.refunded_cents != expected_cents:
            raise StornoConfirmationError(
                f"LedgerRefundConfirmation.refunded_cents {self.ledger_refund.refunded_cents} "
                f"!= expected {expected_cents}"
            )
        cancel_ev_type = self.cancellation_proof.evidence_type.strip().lower()
        if cancel_ev_type in _BALANCE_DELTA_ALIASES:
            raise BalanceDeltaInsufficientError(
                f"Balance delta alias {self.cancellation_proof.evidence_type!r} cannot prove cancellation"
            )
        if cancel_ev_type not in ALLOWED_CANCELLATION_EVIDENCE_TYPES:
            raise StornoConfirmationError(
                f"CancellationProof.evidence_type {self.cancellation_proof.evidence_type!r} is not allowlisted"
            )
        ledger_src = self.ledger_refund.source.strip().lower()
        if ledger_src in _BALANCE_DELTA_ALIASES:
            raise BalanceDeltaInsufficientError(
                f"Balance delta alias {self.ledger_refund.source!r} cannot confirm ledger refund"
            )
        if ledger_src not in ALLOWED_LEDGER_REFUND_SOURCES:
            raise StornoConfirmationError(
                f"LedgerRefundConfirmation.source {self.ledger_refund.source!r} is not allowlisted"
            )
        if self.cancellation_proof.cancellation_ref.strip().casefold() == self.ledger_refund.ledger_entry_id.strip().casefold():
            raise StornoConfirmationError(
                "CancellationProof.cancellation_ref and LedgerRefundConfirmation.ledger_entry_id "
                "must be distinct independent references"
            )
        if accepted_at is not None:
            if float(self.cancellation_proof.cancelled_at) < accepted_at:
                raise StornoConfirmationError("CancellationProof.cancelled_at precedes accepted_at")
            if float(self.ledger_refund.confirmed_at) < accepted_at:
                raise StornoConfirmationError("LedgerRefundConfirmation.confirmed_at precedes accepted_at")
        return (self.cancellation_proof, self.ledger_refund)

    def is_complete_for(
        self,
        *,
        ticket_id: str,
        bookmaker: str,
        expected_refund_cents: int,
        accepted_at: float | None = None,
    ) -> bool:
        try:
            self.validate_complete(
                ticket_id=ticket_id,
                bookmaker=bookmaker,
                expected_refund_cents=expected_refund_cents,
                accepted_at=accepted_at,
            )
        except ExecutionError:
            return False
        return True


@dataclass(frozen=True)
class PrepareLegRequest:
    """Typed immutable request for ``BookmakerExecutionAdapter.prepare_leg``."""

    execution_id: str
    command_id: str
    leg_role: LegRole
    bookmaker: str
    requested_stake_cents: int
    expected_odds: Decimal
    requested_at: float
    outcome: str = ""
    fixture: str = ""
    market_id: str = ""
    selection_id: str = ""
    currency: str = "EUR"
    event_start_at: float | None = None
    metadata: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_METADATA)

    def __post_init__(self) -> None:
        object.__setattr__(self, "execution_id", _require_nonempty_str(self.execution_id, "execution_id"))
        object.__setattr__(self, "command_id", _require_nonempty_str(self.command_id, "command_id"))
        if not isinstance(self.leg_role, LegRole):
            raise TypeError("leg_role must be a LegRole")
        object.__setattr__(self, "bookmaker", canonical_bookmaker(self.bookmaker))
        object.__setattr__(
            self,
            "requested_stake_cents",
            _require_strict_int(self.requested_stake_cents, "requested_stake_cents"),
        )
        object.__setattr__(
            self,
            "expected_odds",
            coerce_exact_odds(self.expected_odds, "expected_odds"),
        )
        object.__setattr__(self, "requested_at", _require_finite_ts(self.requested_at, "requested_at"))
        if self.currency != "EUR":
            raise ValueError(f"Only EUR currency is supported, got {self.currency!r}")
        if self.event_start_at is not None:
            object.__setattr__(
                self,
                "event_start_at",
                _require_finite_ts(self.event_start_at, "event_start_at"),
            )
        object.__setattr__(self, "metadata", _freeze_metadata(self.metadata))

    @property
    def expected_odds_fraction(self) -> Fraction:
        return Fraction(self.expected_odds)

    @property
    def requested_stake_eur(self) -> Decimal:
        return cents_to_decimal_eur(self.requested_stake_cents)


@dataclass(frozen=True)
class PrepareLegResult:
    """Typed immutable response from ``BookmakerExecutionAdapter.prepare_leg``."""

    status: PrepareStatus
    bookmaker: str
    observed_at: float
    live_odds: Decimal | None = None
    max_stake_cents: int | None = None
    selection_open: bool = True
    storno_available: bool | None = None
    ticket_storno_deadline_at: float | None = None
    prepare_token: str | None = None
    reason: str = ""
    metadata: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_METADATA)

    def __post_init__(self) -> None:
        if not isinstance(self.status, PrepareStatus):
            raise TypeError("status must be a PrepareStatus")
        object.__setattr__(self, "bookmaker", canonical_bookmaker(self.bookmaker))
        object.__setattr__(self, "observed_at", _require_finite_ts(self.observed_at, "observed_at"))
        if self.live_odds is not None:
            object.__setattr__(self, "live_odds", coerce_exact_odds(self.live_odds, "live_odds"))
        if self.max_stake_cents is not None:
            object.__setattr__(
                self,
                "max_stake_cents",
                _require_strict_int(self.max_stake_cents, "max_stake_cents", allow_zero=True),
            )
        if type(self.selection_open) is not bool:
            raise TypeError("selection_open must be a bool")
        if self.storno_available is not None and type(self.storno_available) is not bool:
            raise TypeError("storno_available must be a bool or None")
        if self.ticket_storno_deadline_at is not None:
            object.__setattr__(
                self,
                "ticket_storno_deadline_at",
                _require_finite_ts(self.ticket_storno_deadline_at, "ticket_storno_deadline_at"),
            )
        object.__setattr__(self, "prepare_token", _freeze_optional_str(self.prepare_token, "prepare_token"))
        if self.status in (PrepareStatus.READY, PrepareStatus.ODDS_SHIFTED, PrepareStatus.CAPPED):
            if self.live_odds is None:
                raise ValueError(f"PrepareStatus.{self.status.value} requires live_odds")
            if not self.selection_open:
                raise ValueError(f"PrepareStatus.{self.status.value} requires selection_open=True")
        if self.status == PrepareStatus.CAPPED and self.max_stake_cents is None:
            raise ValueError("PrepareStatus.CAPPED requires max_stake_cents")
        object.__setattr__(self, "metadata", _freeze_metadata(self.metadata))

    @property
    def live_odds_fraction(self) -> Fraction | None:
        return None if self.live_odds is None else Fraction(self.live_odds)

    @property
    def max_stake_eur(self) -> Decimal | None:
        return None if self.max_stake_cents is None else cents_to_decimal_eur(self.max_stake_cents)


@dataclass(frozen=True)
class SubmitLegRequest:
    """Typed immutable request for ``BookmakerExecutionAdapter.submit_leg``."""

    execution_id: str
    intent_id: str
    command_id: str
    leg_role: LegRole
    bookmaker: str
    stake_cents: int
    expected_odds: Decimal
    submitted_at: float
    min_acceptable_odds: Decimal | None = None
    outcome: str = ""
    fixture: str = ""
    market_id: str = ""
    selection_id: str = ""
    currency: str = "EUR"
    prepare_token: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_METADATA)

    def __post_init__(self) -> None:
        object.__setattr__(self, "execution_id", _require_nonempty_str(self.execution_id, "execution_id"))
        object.__setattr__(self, "intent_id", _require_nonempty_str(self.intent_id, "intent_id"))
        object.__setattr__(self, "command_id", _require_nonempty_str(self.command_id, "command_id"))
        if not isinstance(self.leg_role, LegRole):
            raise TypeError("leg_role must be a LegRole")
        object.__setattr__(self, "bookmaker", canonical_bookmaker(self.bookmaker))
        object.__setattr__(self, "stake_cents", _require_strict_int(self.stake_cents, "stake_cents"))
        object.__setattr__(
            self,
            "expected_odds",
            coerce_exact_odds(self.expected_odds, "expected_odds"),
        )
        if self.min_acceptable_odds is not None:
            object.__setattr__(
                self,
                "min_acceptable_odds",
                coerce_exact_odds(self.min_acceptable_odds, "min_acceptable_odds"),
            )
        object.__setattr__(self, "submitted_at", _require_finite_ts(self.submitted_at, "submitted_at"))
        if self.currency != "EUR":
            raise ValueError(f"Only EUR currency is supported, got {self.currency!r}")
        object.__setattr__(self, "prepare_token", _freeze_optional_str(self.prepare_token, "prepare_token"))
        object.__setattr__(self, "metadata", _freeze_metadata(self.metadata))

    @property
    def expected_odds_fraction(self) -> Fraction:
        return Fraction(self.expected_odds)

    @property
    def stake_eur(self) -> Decimal:
        return cents_to_decimal_eur(self.stake_cents)


@dataclass(frozen=True)
class SubmitLegResult:
    """Typed immutable response from ``BookmakerExecutionAdapter.submit_leg``."""

    status: SubmitStatus
    bookmaker: str
    observed_at: float
    ticket_id: str | None = None
    accepted_cents: int | None = None
    accepted_odds: Decimal | None = None
    accepted_at: float | None = None
    storno_activated: bool | None = None
    ticket_storno_deadline_at: float | None = None
    reason: str = ""
    metadata: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_METADATA)

    def __post_init__(self) -> None:
        if not isinstance(self.status, SubmitStatus):
            raise TypeError("status must be a SubmitStatus")
        object.__setattr__(self, "bookmaker", canonical_bookmaker(self.bookmaker))
        object.__setattr__(self, "observed_at", _require_finite_ts(self.observed_at, "observed_at"))
        object.__setattr__(self, "ticket_id", _freeze_optional_str(self.ticket_id, "ticket_id"))
        if self.accepted_cents is not None:
            object.__setattr__(
                self,
                "accepted_cents",
                _require_strict_int(self.accepted_cents, "accepted_cents"),
            )
        if self.accepted_odds is not None:
            object.__setattr__(
                self,
                "accepted_odds",
                coerce_exact_odds(self.accepted_odds, "accepted_odds"),
            )
        if self.accepted_at is not None:
            object.__setattr__(self, "accepted_at", _require_finite_ts(self.accepted_at, "accepted_at"))
        if self.storno_activated is not None and type(self.storno_activated) is not bool:
            raise TypeError("storno_activated must be a bool or None")
        if self.ticket_storno_deadline_at is not None:
            object.__setattr__(
                self,
                "ticket_storno_deadline_at",
                _require_finite_ts(self.ticket_storno_deadline_at, "ticket_storno_deadline_at"),
            )
        if self.status in (SubmitStatus.ACCEPTED, SubmitStatus.CAPPED):
            if not self.ticket_id:
                raise ValueError(f"SubmitStatus.{self.status.value} requires ticket_id")
            if self.accepted_cents is None:
                raise ValueError(f"SubmitStatus.{self.status.value} requires accepted_cents")
            if self.accepted_odds is None:
                raise ValueError(f"SubmitStatus.{self.status.value} requires accepted_odds")
            if self.accepted_at is None:
                raise ValueError(f"SubmitStatus.{self.status.value} requires accepted_at")
        if self.status == SubmitStatus.REJECTED and self.accepted_cents is not None:
            raise ValueError("SubmitStatus.REJECTED must not report accepted_cents")
        object.__setattr__(self, "metadata", _freeze_metadata(self.metadata))

    @property
    def accepted_odds_fraction(self) -> Fraction | None:
        return None if self.accepted_odds is None else Fraction(self.accepted_odds)

    @property
    def accepted_eur(self) -> Decimal | None:
        return None if self.accepted_cents is None else cents_to_decimal_eur(self.accepted_cents)


@dataclass(frozen=True)
class TicketStatusRequest:
    """Typed immutable request for ``BookmakerExecutionAdapter.query_ticket_status``."""

    execution_id: str
    intent_id: str
    bookmaker: str
    queried_at: float
    ticket_id: str | None = None
    leg_role: LegRole | None = None
    expected_stake_cents: int | None = None
    for_cancellation: bool = False
    metadata: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_METADATA)

    def __post_init__(self) -> None:
        object.__setattr__(self, "execution_id", _require_nonempty_str(self.execution_id, "execution_id"))
        object.__setattr__(self, "intent_id", _require_nonempty_str(self.intent_id, "intent_id"))
        object.__setattr__(self, "bookmaker", canonical_bookmaker(self.bookmaker))
        object.__setattr__(self, "queried_at", _require_finite_ts(self.queried_at, "queried_at"))
        object.__setattr__(self, "ticket_id", _freeze_optional_str(self.ticket_id, "ticket_id"))
        if self.leg_role is not None and not isinstance(self.leg_role, LegRole):
            raise TypeError("leg_role must be a LegRole or None")
        if self.expected_stake_cents is not None:
            object.__setattr__(
                self,
                "expected_stake_cents",
                _require_strict_int(self.expected_stake_cents, "expected_stake_cents"),
            )
        if type(self.for_cancellation) is not bool:
            raise TypeError("for_cancellation must be a bool")
        object.__setattr__(self, "metadata", _freeze_metadata(self.metadata))


@dataclass(frozen=True)
class TicketStatusResult:
    """Typed immutable response from ``BookmakerExecutionAdapter.query_ticket_status``."""

    status: TicketStatus
    bookmaker: str
    observed_at: float
    ticket_id: str | None = None
    accepted_cents: int | None = None
    accepted_odds: Decimal | None = None
    accepted_at: float | None = None
    provider_proof: ProviderOutcomeProof | None = None
    dual_proof: DualProofCancellationEvidence | None = None
    reason: str = ""
    metadata: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_METADATA)

    def __post_init__(self) -> None:
        if not isinstance(self.status, TicketStatus):
            raise TypeError("status must be a TicketStatus")
        object.__setattr__(self, "bookmaker", canonical_bookmaker(self.bookmaker))
        object.__setattr__(self, "observed_at", _require_finite_ts(self.observed_at, "observed_at"))
        object.__setattr__(self, "ticket_id", _freeze_optional_str(self.ticket_id, "ticket_id"))
        if self.accepted_cents is not None:
            object.__setattr__(
                self,
                "accepted_cents",
                _require_strict_int(self.accepted_cents, "accepted_cents"),
            )
        if self.accepted_odds is not None:
            object.__setattr__(
                self,
                "accepted_odds",
                coerce_exact_odds(self.accepted_odds, "accepted_odds"),
            )
        if self.accepted_at is not None:
            object.__setattr__(self, "accepted_at", _require_finite_ts(self.accepted_at, "accepted_at"))
        if self.provider_proof is not None and not isinstance(self.provider_proof, ProviderOutcomeProof):
            raise TypeError("provider_proof must be a ProviderOutcomeProof or None")
        if self.dual_proof is not None and not isinstance(self.dual_proof, DualProofCancellationEvidence):
            raise TypeError("dual_proof must be a DualProofCancellationEvidence or None")
        if self.status in (TicketStatus.CONFIRMED, TicketStatus.CAPPED):
            if not self.ticket_id or self.accepted_cents is None or self.accepted_odds is None or self.accepted_at is None:
                raise ValueError(
                    f"TicketStatus.{self.status.value} requires ticket_id, accepted_cents, accepted_odds, accepted_at"
                )
        object.__setattr__(self, "metadata", _freeze_metadata(self.metadata))

    @property
    def accepted_odds_fraction(self) -> Fraction | None:
        return None if self.accepted_odds is None else Fraction(self.accepted_odds)


@dataclass(frozen=True)
class CancelTicketRequest:
    """Typed immutable request for ``BookmakerExecutionAdapter.cancel_ticket``."""

    execution_id: str
    intent_id: str
    command_id: str
    bookmaker: str
    ticket_id: str
    expected_refund_cents: int
    accepted_at: float
    requested_at: float
    event_start_at: float | None = None
    ticket_storno_deadline_at: float | None = None
    metadata: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_METADATA)

    def __post_init__(self) -> None:
        object.__setattr__(self, "execution_id", _require_nonempty_str(self.execution_id, "execution_id"))
        object.__setattr__(self, "intent_id", _require_nonempty_str(self.intent_id, "intent_id"))
        object.__setattr__(self, "command_id", _require_nonempty_str(self.command_id, "command_id"))
        object.__setattr__(self, "bookmaker", canonical_bookmaker(self.bookmaker))
        object.__setattr__(self, "ticket_id", _require_nonempty_str(self.ticket_id, "ticket_id"))
        object.__setattr__(
            self,
            "expected_refund_cents",
            _require_strict_int(self.expected_refund_cents, "expected_refund_cents"),
        )
        object.__setattr__(self, "accepted_at", _require_finite_ts(self.accepted_at, "accepted_at"))
        object.__setattr__(self, "requested_at", _require_finite_ts(self.requested_at, "requested_at"))
        if self.event_start_at is not None:
            object.__setattr__(
                self,
                "event_start_at",
                _require_finite_ts(self.event_start_at, "event_start_at"),
            )
        if self.ticket_storno_deadline_at is not None:
            object.__setattr__(
                self,
                "ticket_storno_deadline_at",
                _require_finite_ts(self.ticket_storno_deadline_at, "ticket_storno_deadline_at"),
            )
        object.__setattr__(self, "metadata", _freeze_metadata(self.metadata))

    @property
    def expected_refund_eur(self) -> Decimal:
        return cents_to_decimal_eur(self.expected_refund_cents)


@dataclass(frozen=True)
class CancelTicketResult:
    """Typed immutable response from ``BookmakerExecutionAdapter.cancel_ticket``.

    Carries dual-proof refund evidence (explicit ``CancellationProof`` + independent
    ``LedgerRefundConfirmation``). Balance delta alone NEVER confirms cancellation.
    """

    status: CancelStatus
    bookmaker: str
    ticket_id: str
    observed_at: float
    evidence: DualProofCancellationEvidence = field(default_factory=DualProofCancellationEvidence)
    reason: str = ""
    metadata: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_METADATA)

    def __post_init__(self) -> None:
        if not isinstance(self.status, CancelStatus):
            raise TypeError("status must be a CancelStatus")
        object.__setattr__(self, "bookmaker", canonical_bookmaker(self.bookmaker))
        object.__setattr__(self, "ticket_id", _require_nonempty_str(self.ticket_id, "ticket_id"))
        object.__setattr__(self, "observed_at", _require_finite_ts(self.observed_at, "observed_at"))
        if not isinstance(self.evidence, DualProofCancellationEvidence):
            raise StornoConfirmationError("evidence must be a DualProofCancellationEvidence")
        object.__setattr__(self, "metadata", _freeze_metadata(self.metadata))

    @property
    def cancellation_proof(self) -> CancellationProof | None:
        return self.evidence.cancellation_proof

    @property
    def ledger_refund(self) -> LedgerRefundConfirmation | None:
        return self.evidence.ledger_refund

    @property
    def balance_delta(self) -> BalanceDeltaObservation | None:
        return self.evidence.balance_delta

    def has_valid_dual_proof(
        self,
        expected_refund_cents: int,
        *,
        accepted_at: float | None = None,
    ) -> bool:
        return self.evidence.is_complete_for(
            ticket_id=self.ticket_id,
            bookmaker=self.bookmaker,
            expected_refund_cents=expected_refund_cents,
            accepted_at=accepted_at,
        )


@runtime_checkable
class BookmakerExecutionAdapter(Protocol):
    """Strict runtime-checkable contract for Phase B bookmaker execution adapters."""

    @property
    def adapter_name(self) -> str:
        """Stable identifier of the adapter implementation."""
        ...

    @property
    def execution_mode(self) -> ExecutionMode:
        """Operating mode — MUST be ``ExecutionMode.OFFLINE_DRY_RUN`` in Phase B."""
        ...

    @property
    def is_offline_mock(self) -> bool:
        """True strictly for zero-network offline/mock adapters."""
        ...

    def prepare_leg(self, request: PrepareLegRequest) -> PrepareLegResult:
        """Inspect live quote, selection availability, and stake cap before submission."""
        ...

    def submit_leg(self, request: SubmitLegRequest) -> SubmitLegResult:
        """Attempt a single leg placement bound to a durable pre-submit ``intent_id``."""
        ...

    def query_ticket_status(self, request: TicketStatusRequest) -> TicketStatusResult:
        """Query authoritative provider status to reconcile ``*_UNCERTAIN`` outcomes."""
        ...

    def cancel_ticket(self, request: CancelTicketRequest) -> CancelTicketResult:
        """Attempt Leg 1 storno cancellation and return dual-proof refund evidence."""
        ...


@dataclass(frozen=True)
class KillSwitch:
    """Fail-closed master kill-switch supporting flag, env var, sentinel file, and callback."""

    engaged: bool = False
    sentinel_file: Path | str | None = None
    env_var: str = PHASE_B_KILL_SWITCH_ENV
    check_fn: Callable[[], bool] | None = None

    def is_engaged(self, env: Mapping[str, str] | None = None) -> tuple[bool, str]:
        """Return ``(True, reason)`` if any kill-switch source is tripped or unreadable (fail-closed)."""
        if self.engaged:
            return (True, "kill_switch_flag_engaged")

        environ = os.environ if env is None else env
        raw_env = environ.get(self.env_var)
        if raw_env is not None:
            norm = raw_env.strip().lower()
            if norm in _TRUTHY_FLAGS:
                return (True, f"kill_switch_env:{self.env_var}={raw_env!r}")
            if norm not in _FALSEY_FLAGS:
                return (True, f"kill_switch_env_invalid_fail_closed:{self.env_var}={raw_env!r}")

        if self.sentinel_file is not None:
            try:
                p = Path(self.sentinel_file)
                if p.exists():
                    return (True, f"kill_switch_sentinel_exists:{p}")
            except OSError as exc:
                return (True, f"kill_switch_sentinel_unreadable_fail_closed:{exc}")

        if self.check_fn is not None:
            try:
                if bool(self.check_fn()):
                    return (True, "kill_switch_callback_engaged")
            except Exception as exc:  # fail-closed on unexpected callback error
                return (True, f"kill_switch_callback_error_fail_closed:{exc}")

        return (False, "")

    def assert_clear(self, env: Mapping[str, str] | None = None) -> None:
        tripped, reason = self.is_engaged(env=env)
        if tripped:
            raise KillSwitchEngagedError(f"Execution halted by kill-switch ({reason})")


def is_live_execution_requested(env: Mapping[str, str] | None = None) -> bool:
    """Inspect ``PHASE_B_LIVE_EXECUTION`` (default ``'0'`` / disabled), failing closed on invalid values."""
    environ = os.environ if env is None else env
    raw = environ.get(PHASE_B_LIVE_EXECUTION_ENV, PHASE_B_LIVE_EXECUTION_DEFAULT)
    if not isinstance(raw, str):
        raise LiveExecutionDisabledError(
            f"Invalid non-string {PHASE_B_LIVE_EXECUTION_ENV} value; failing closed"
        )
    norm = raw.strip().lower()
    if norm in _FALSEY_FLAGS:
        return False
    if norm in _TRUTHY_FLAGS:
        return True
    raise LiveExecutionDisabledError(
        f"Unrecognized {PHASE_B_LIVE_EXECUTION_ENV}={raw!r}; fail-closed offline-only gate"
    )


def assert_live_execution_forbidden(
    *,
    env: Mapping[str, str] | None = None,
    operation: str = "live_execution",
) -> None:
    """Unconditionally fail closed whenever live bookmaker execution is attempted in Phase B."""
    requested = is_live_execution_requested(env=env)
    if requested:
        raise LiveExecutionDisabledError(
            f"{operation!r} blocked: {PHASE_B_LIVE_EXECUTION_ENV} is set, but Phase B strictly "
            "permits offline/mock dry-run adapters only (zero live bookmaker submission enabled)"
        )
    raise LiveExecutionDisabledError(
        f"{operation!r} blocked: {PHASE_B_LIVE_EXECUTION_ENV}={PHASE_B_LIVE_EXECUTION_DEFAULT} "
        "(live bookmaker execution is disabled by default in Phase B)"
    )


def assert_phase_b_offline_safety(
    adapter: Any,
    *,
    env: Mapping[str, str] | None = None,
    kill_switch: KillSwitch | None = None,
    check_kill_switch: bool = True,
) -> BookmakerExecutionAdapter:
    """Enforce Phase B fail-closed offline safety boundary before any adapter interaction.

    Verifies:
    1. Master kill-switch is clear (fail-closed if engaged or unreadable), unless
       ``check_kill_switch=False`` is explicitly passed for graceful new-entry-only gating.
    2. ``PHASE_B_LIVE_EXECUTION`` is disabled (``0``/unset); fails closed if enabled or invalid.
    3. ``adapter`` implements ``BookmakerExecutionAdapter`` protocol, runs in
       ``ExecutionMode.OFFLINE_DRY_RUN``, and declares ``is_offline_mock is True``.
    """
    if check_kill_switch:
        ks = kill_switch if kill_switch is not None else KillSwitch()
        ks.assert_clear(env=env)

    if is_live_execution_requested(env=env):
        raise LiveExecutionDisabledError(
            f"Refusing to run with {PHASE_B_LIVE_EXECUTION_ENV} enabled: "
            "Phase B strictly permits offline/mock dry-run execution only"
        )
    try:
        assert_offline_only(env=env)
    except LiveExecutionForbiddenError as exc:
        raise LiveExecutionDisabledError(str(exc)) from exc

    if not isinstance(adapter, BookmakerExecutionAdapter):
        raise LiveExecutionDisabledError(
            f"Adapter {type(adapter).__name__!r} does not satisfy BookmakerExecutionAdapter Protocol"
        )
    if getattr(adapter, "execution_mode", None) != ExecutionMode.OFFLINE_DRY_RUN:
        raise LiveExecutionDisabledError(
            f"Adapter {adapter.adapter_name!r} has execution_mode={adapter.execution_mode!r}; "
            "only ExecutionMode.OFFLINE_DRY_RUN is permitted in Phase B"
        )
    if getattr(adapter, "is_offline_mock", False) is not True:
        raise LiveExecutionDisabledError(
            f"Adapter {adapter.adapter_name!r} is not an offline mock (is_offline_mock != True); "
            "live bookmaker adapters are forbidden in Phase B"
        )
    return adapter


__all__ = [
    "ALLOWED_CANCELLATION_EVIDENCE_TYPES",
    "ALLOWED_LEDGER_REFUND_SOURCES",
    "ALLOWED_PROVIDER_OUTCOME_EVIDENCE_TYPES",
    "BookmakerExecutionAdapter",
    "CancelStatus",
    "CancelTicketRequest",
    "CancelTicketResult",
    "DualProofCancellationEvidence",
    "ExecutionMode",
    "ExecutionSafetyError",
    "KillSwitch",
    "KillSwitchEngagedError",
    "LegRole",
    "LiveExecutionDisabledError",
    "LiveExecutionForbiddenError",
    "OFFLINE_ONLY_PHASE_B",
    "PHASE_B_KILL_SWITCH_ENV",
    "PHASE_B_LIVE_EXECUTION_DEFAULT",
    "PHASE_B_LIVE_EXECUTION_ENV",
    "PrepareLegRequest",
    "PrepareLegResult",
    "PrepareStatus",
    "SubmitLegRequest",
    "SubmitLegResult",
    "SubmitStatus",
    "TicketStatus",
    "TicketStatusRequest",
    "TicketStatusResult",
    "assert_live_execution_forbidden",
    "assert_phase_b_offline_safety",
    "cents_to_decimal_eur",
    "coerce_exact_odds",
    "is_live_execution_requested",
    "odds_to_fraction",
]
