"""Strictly read-only post-accept history re-read verification (provider_receipt/v1).

Audience: operator and diagnostics. Never submits, cancels, navigates, or invents
bindings, timestamps, or proofs. Every ambiguity, mismatch, missing receipt, replay,
or clock violation fails closed as ``UNCERTAIN_HALT`` with ``halt_required=True``.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from typing import Any, Protocol, runtime_checkable

from ..adapter import LegRole, TicketStatus, TicketStatusRequest, TicketStatusResult
from ..adapters.base import AnomalyCode, TicketQueryResult
from ..adapters.provider_receipts import (
    ProviderReceipt,
    ReceiptError,
    _identifier,
    _require_times,
    bind_accepted_history_receipt,
    history_proof,
    proof_receipt,
    proof_wire,
    provider_proof,
)
from ..pilot_contracts import (
    PilotAnomalyCode,
    PilotSubmitRequest,
    PilotSubmitResult,
    PilotSubmitStatus,
    PilotTicketStatusResult,
)
from ..state_machine import Leg1ReceiptProof, SubmissionProof

REREAD_REASON_CODES: frozenset[str] = frozenset(
    {
        "history_reread_confirmed",
        "history_reread_unverified",
        "history_receipt_missing",
        "history_receipt_mismatch",
        "history_receipt_not_fresh",
        "history_read_failed",
        "schema_invalid",
        "receipt_ambiguous",
        "receipt_unbound",
        "receipt_terms_invalid",
        "receipt_time_invalid",
        "receipt_press_count",
    }
)

_WIRE_STATUS_KEYS: frozenset[str] = frozenset(
    {
        "bookmaker",
        "ticket_id",
        "status",
        "observed_at",
        "accepted_stake_cents",
        "accepted_odds",
        "accepted_at",
        "provider_proof",
        "anomaly_code",
        "reason",
        "dual_proof_confirmed",
        "balance_delta_only",
        "evidence",
    }
)


class RereadStatus(Enum):
    CONFIRMED = "confirmed"
    UNCERTAIN_HALT = "uncertain_halt"

    def __bool__(self) -> bool:
        raise TypeError("RereadStatus cannot be used as a truth value")


def _safe_bookmaker_leg(reread_request: Any) -> tuple[str | None, int | None]:
    if type(reread_request) is not AcceptedTicketRereadRequest:
        return None, None
    req = reread_request.request
    if type(req) is not PilotSubmitRequest:
        return None, None
    leg_num = 1 if req.leg_role is LegRole.LEG1 else (2 if req.leg_role is LegRole.LEG2 else None)
    return req.bookmaker, leg_num


def _halt_result(
    reason_code: str,
    *,
    bookmaker: str | None = None,
    leg: int | None = None,
) -> AcceptedTicketRereadResult:
    safe_code = reason_code if type(reason_code) is str and reason_code in REREAD_REASON_CODES else "schema_invalid"
    return AcceptedTicketRereadResult(
        status=RereadStatus.UNCERTAIN_HALT,
        halt_required=True,
        reason_code=safe_code,
        bookmaker=bookmaker,
        leg=leg,
    )


@dataclass(frozen=True, slots=True, repr=False)
class AcceptedTicketRereadRequest:
    """Immutable request describing the original accepted single-press submission to re-read."""

    request: PilotSubmitRequest
    accepted_result: PilotSubmitResult
    press_times: tuple[float, ...] | list[float]
    original_received_at: float
    queried_at: float
    original_receipt: object = None
    press_deadline: object = None
    deadline_at: float | None = None

    def __repr__(self) -> str:
        book, leg = _safe_bookmaker_leg(self)
        return f"AcceptedTicketRereadRequest(bookmaker={book!r}, leg={leg!r})"

    def to_ticket_status_request(self) -> TicketStatusRequest:
        req = self.request
        acc = self.accepted_result
        if type(req) is not PilotSubmitRequest or type(acc) is not PilotSubmitResult:
            raise ReceiptError("receipt_unbound")
        if not _identifier(acc.ticket_id):
            raise ReceiptError("receipt_unbound")
        try:
            _require_times(acc.accepted_at, self.queried_at)
        except ReceiptError:
            raise ReceiptError("receipt_unbound") from None
        return TicketStatusRequest(
            execution_id=req.execution_id,
            intent_id=req.intent_id,
            bookmaker=req.bookmaker,
            queried_at=self.queried_at,
            ticket_id=acc.ticket_id,
            leg_role=req.leg_role,
            expected_stake_cents=req.stake_cents,
            for_cancellation=False,
            accepted_at=acc.accepted_at,
        )


@dataclass(frozen=True, slots=True, repr=False)
class AcceptedTicketRereadResult:
    """Bounded outcome of a single post-accept history re-read."""

    status: RereadStatus
    halt_required: bool
    reason_code: str
    bookmaker: str | None = None
    leg: int | None = None
    observed_at: float | None = None
    received_at: float | None = None
    history_receipt: ProviderReceipt | None = None
    provider_proof: Leg1ReceiptProof | SubmissionProof | None = None
    second_submit_attempted: bool = False

    def __post_init__(self) -> None:
        if type(self.status) is not RereadStatus:
            raise ValueError("status must be a RereadStatus")
        if type(self.halt_required) is not bool:
            raise ValueError("halt_required must be a bool")
        if type(self.second_submit_attempted) is not bool or self.second_submit_attempted is not False:
            raise ValueError("second_submit_attempted must be False")
        if type(self.reason_code) is not str or self.reason_code not in REREAD_REASON_CODES:
            raise ValueError("reason_code must be a bounded REREAD_REASON_CODES member")
        if self.bookmaker is not None and type(self.bookmaker) is not str:
            raise ValueError("bookmaker must be a str or None")
        if self.leg is not None and (type(self.leg) is not int or self.leg not in (1, 2)):
            raise ValueError("leg must be 1, 2 or None")

        if self.status is RereadStatus.CONFIRMED:
            if (
                self.halt_required is not False
                or self.reason_code != "history_reread_confirmed"
                or type(self.history_receipt) is not ProviderReceipt
                or self.history_receipt.status != "accepted"
                or type(self.provider_proof) not in (Leg1ReceiptProof, SubmissionProof)
                or self.bookmaker != self.history_receipt.bookmaker
                or self.leg != self.history_receipt.leg
                or type(self.observed_at) not in (int, float)
                or self.observed_at != self.history_receipt.observed_at
                or type(self.received_at) not in (int, float)
                or not self.observed_at <= self.received_at
            ):
                raise ValueError("invalid confirmed reread result")
            expected_proof = provider_proof(self.history_receipt)
            if (
                type(self.provider_proof) is not type(expected_proof)
                or proof_receipt(proof_wire(self.provider_proof)) != self.history_receipt
            ):
                raise ValueError("provider_proof does not match history_receipt")
            return

        if (
            self.halt_required is not True
            or self.reason_code == "history_reread_confirmed"
            or self.history_receipt is not None
            or self.provider_proof is not None
        ):
            raise ValueError("invalid uncertain halt reread result")

    @property
    def confirmed(self) -> bool:
        return self.status is RereadStatus.CONFIRMED and self.halt_required is False

    def __bool__(self) -> bool:
        raise TypeError("AcceptedTicketRereadResult cannot be used as a truth value")

    def __repr__(self) -> str:
        return (
            f"AcceptedTicketRereadResult(status={self.status.value!r}, "
            f"halt_required={self.halt_required!r}, reason_code={self.reason_code!r}, "
            f"bookmaker={self.bookmaker!r}, leg={self.leg!r})"
        )


@runtime_checkable
class AcceptedTicketHistoryReader(Protocol):
    """Narrow protocol for an adapter exposing post-accept history re-read."""

    bookmaker: str
    receipt_binding_verified: bool
    history_reread_verified: bool

    def reread_accepted_ticket(
        self,
        reread_request: AcceptedTicketRereadRequest,
        *,
        now_ts: float | None = None,
    ) -> AcceptedTicketRereadResult: ...


def verify_accepted_ticket_reread(
    reread_request: AcceptedTicketRereadRequest,
    *,
    history_receipts: object,
    received_at: float,
) -> AcceptedTicketRereadResult:
    """Validate raw unfiltered history provider_receipt/v1 against the original acceptance."""
    book, leg = _safe_bookmaker_leg(reread_request)
    if type(reread_request) is not AcceptedTicketRereadRequest:
        return _halt_result("schema_invalid", bookmaker=book, leg=leg)
    try:
        row = bind_accepted_history_receipt(
            history_receipts,
            request=reread_request.request,
            accepted_result=reread_request.accepted_result,
            press_times=reread_request.press_times,
            original_received_at=reread_request.original_received_at,
            queried_at=reread_request.queried_at,
            received_at=received_at,
            original_receipt=reread_request.original_receipt,
            press_deadline=reread_request.press_deadline,
            deadline_at=reread_request.deadline_at,
        )
        proof = provider_proof(row)
        return AcceptedTicketRereadResult(
            status=RereadStatus.CONFIRMED,
            halt_required=False,
            reason_code="history_reread_confirmed",
            bookmaker=row.bookmaker,
            leg=row.leg,
            observed_at=row.observed_at,
            received_at=received_at,
            history_receipt=row,
            provider_proof=proof,
            second_submit_attempted=False,
        )
    except ReceiptError as exc:
        return _halt_result(exc.reason_code, bookmaker=book, leg=leg)
    except (ValueError, TypeError, KeyError, ArithmeticError, RecursionError):
        return _halt_result("schema_invalid", bookmaker=book, leg=leg)


def verify_ticket_status_reread(
    reread_request: AcceptedTicketRereadRequest,
    *,
    status_result: object,
    received_at: float,
) -> AcceptedTicketRereadResult:
    """Validate a typed ticket status envelope or raw broker wire dict from a history read."""
    book, leg = _safe_bookmaker_leg(reread_request)
    if type(reread_request) is not AcceptedTicketRereadRequest:
        return _halt_result("schema_invalid", bookmaker=book, leg=leg)
    try:
        expected_status = (
            TicketStatus.CAPPED
            if reread_request.accepted_result.status is PilotSubmitStatus.CAPPED
            else TicketStatus.CONFIRMED
        )
        env_type = type(status_result)
        if env_type is dict:
            ts_req = reread_request.to_ticket_status_request()
            if (
                "provider_proof" not in status_result
                or not set(status_result).issubset(_WIRE_STATUS_KEYS)
                or status_result.get("status") != expected_status.value
            ):
                return _halt_result("receipt_unbound", bookmaker=book, leg=leg)
            proof = history_proof(status_result, ts_req, received_at)
            row = proof_receipt(proof_wire(proof))
            return verify_accepted_ticket_reread(
                reread_request,
                history_receipts=[row],
                received_at=received_at,
            )

        if env_type not in (PilotTicketStatusResult, TicketQueryResult, TicketStatusResult):
            return _halt_result("schema_invalid", bookmaker=book, leg=leg)

        if status_result.status is not expected_status:
            return _halt_result("history_receipt_mismatch", bookmaker=book, leg=leg)
        if status_result.dual_proof is not None or status_result.metadata != {}:
            return _halt_result("receipt_unbound", bookmaker=book, leg=leg)

        if env_type is PilotTicketStatusResult:
            if status_result.anomaly_code is not PilotAnomalyCode.NONE:
                return _halt_result("receipt_unbound", bookmaker=book, leg=leg)
        elif env_type is TicketQueryResult:
            if (
                status_result.anomaly_code is not AnomalyCode.NONE
                or status_result.ticket_id_cancelled_proof is not None
                or status_result.ledger_credit_proof is not None
                or status_result.dual_proof_confirmed is not False
                or status_result.balance_delta_only is not False
                or status_result.balance_delta_cents is not None
                or (status_result.session_health is not None and status_result.session_health.healthy is not True)
            ):
                return _halt_result("receipt_unbound", bookmaker=book, leg=leg)

        proof = status_result.provider_proof
        if type(proof) not in (Leg1ReceiptProof, SubmissionProof):
            return _halt_result("receipt_unbound", bookmaker=book, leg=leg)
        row = proof_receipt(proof_wire(proof))
        if row.status != "accepted":
            return _halt_result("history_receipt_mismatch", bookmaker=book, leg=leg)
        if (
            status_result.bookmaker != row.bookmaker
            or status_result.ticket_id != row.ticket_id
            or type(status_result.observed_at) not in (int, float)
            or status_result.observed_at != row.observed_at
            or type(status_result.accepted_cents) is not int
            or status_result.accepted_cents != row.accepted_cents
            or status_result.accepted_odds is None
            or status_result.accepted_odds != Decimal(row.accepted_odds)
            or type(status_result.accepted_at) not in (int, float)
            or status_result.accepted_at != row.accepted_at
        ):
            return _halt_result("history_receipt_mismatch", bookmaker=book, leg=leg)
        return verify_accepted_ticket_reread(
            reread_request,
            history_receipts=[row],
            received_at=received_at,
        )
    except ReceiptError as exc:
        return _halt_result(exc.reason_code, bookmaker=book, leg=leg)
    except (ValueError, TypeError, KeyError, ArithmeticError, RecursionError):
        return _halt_result("schema_invalid", bookmaker=book, leg=leg)


__all__ = [
    "AcceptedTicketHistoryReader",
    "AcceptedTicketRereadRequest",
    "AcceptedTicketRereadResult",
    "REREAD_REASON_CODES",
    "RereadStatus",
    "verify_accepted_ticket_reread",
    "verify_ticket_status_reread",
]
