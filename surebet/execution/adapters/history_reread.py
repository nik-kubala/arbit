"""Narrow engine-facing interface for a single post-accept history re-read.

Audience: operator and diagnostics. Never submits, cancels, retries, or enables
capabilities. Any missing capability, invalid input, exception, or verification
mismatch returns ``UNCERTAIN_HALT`` with ``halt_required=True``.
"""
from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import Any

from ..readers.accepted_ticket_reread import (
    AcceptedTicketHistoryReader,
    AcceptedTicketRereadRequest,
    AcceptedTicketRereadResult,
    REREAD_REASON_CODES,
    RereadStatus,
    _halt_result,
    _safe_bookmaker_leg,
    verify_accepted_ticket_reread,
    verify_ticket_status_reread,
)
from .provider_receipts import ReceiptError, _validate_original_acceptance


def _accepts_audit_kwarg(fn: Callable[..., Any]) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    audit_param = params.get("audit")
    if audit_param is not None and audit_param.kind in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.KEYWORD_ONLY,
    ):
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def reread_accepted_ticket_once(
    adapter: Any,
    reread_request: AcceptedTicketRereadRequest,
    *,
    clock: Callable[[], float],
    audit: Any = None,
    require_adapter_capability: bool = True,
) -> AcceptedTicketRereadResult:
    """Invoke a single read-only history re-read on ``adapter`` and strictly verify the result."""
    book, leg = _safe_bookmaker_leg(reread_request)
    if type(reread_request) is not AcceptedTicketRereadRequest or not callable(clock):
        return _halt_result("schema_invalid", bookmaker=book, leg=leg)

    if require_adapter_capability and (
        getattr(adapter, "receipt_binding_verified", False) is not True
        or getattr(adapter, "history_reread_verified", False) is not True
    ):
        return _halt_result("history_reread_unverified", bookmaker=book, leg=leg)

    adapter_book = getattr(adapter, "bookmaker", None)
    if adapter_book is not None and adapter_book != book:
        return _halt_result("receipt_unbound", bookmaker=book, leg=leg)

    try:
        _validate_original_acceptance(
            request=reread_request.request,
            accepted_result=reread_request.accepted_result,
            press_times=reread_request.press_times,
            original_received_at=reread_request.original_received_at,
            queried_at=reread_request.queried_at,
            original_receipt=reread_request.original_receipt,
            press_deadline=reread_request.press_deadline,
            deadline_at=reread_request.deadline_at,
        )
    except ReceiptError as exc:
        return _halt_result(exc.reason_code, bookmaker=book, leg=leg)
    except (ValueError, TypeError, KeyError, ArithmeticError, RecursionError):
        return _halt_result("schema_invalid", bookmaker=book, leg=leg)

    reread_fn = getattr(adapter, "reread_accepted_ticket", None)
    if callable(reread_fn):
        try:
            kwargs = {"audit": audit} if _accepts_audit_kwarg(reread_fn) else {}
            res = reread_fn(reread_request, **kwargs)
        except Exception:
            return _halt_result("history_read_failed", bookmaker=book, leg=leg)
        if type(res) is not AcceptedTicketRereadResult:
            return _halt_result("schema_invalid", bookmaker=book, leg=leg)
        if res.status is not RereadStatus.CONFIRMED:
            return res
        try:
            completed = clock()
        except Exception:
            return _halt_result("history_read_failed", bookmaker=book, leg=leg)
        if (
            type(completed) not in (int, float)
            or res.received_at is None
            or not res.observed_at <= res.received_at <= completed
        ):
            return _halt_result("receipt_time_invalid", bookmaker=book, leg=leg)
        verified = verify_accepted_ticket_reread(
            reread_request,
            history_receipts=[res.history_receipt],
            received_at=completed,
        )
        if (
            verified.status is not RereadStatus.CONFIRMED
            or res.provider_proof != verified.provider_proof
            or res.bookmaker != verified.bookmaker
            or res.leg != verified.leg
        ):
            return (
                verified
                if verified.status is RereadStatus.UNCERTAIN_HALT
                else _halt_result("receipt_unbound", bookmaker=book, leg=leg)
            )
        return verified

    query_fn = getattr(adapter, "query_ticket_status", None)
    if callable(query_fn):
        try:
            ts_req = reread_request.to_ticket_status_request()
        except ReceiptError as exc:
            return _halt_result(exc.reason_code, bookmaker=book, leg=leg)
        try:
            kwargs = {"audit": audit} if _accepts_audit_kwarg(query_fn) else {}
            raw = query_fn(ts_req, **kwargs)
            completed = clock()
        except Exception:
            return _halt_result("history_read_failed", bookmaker=book, leg=leg)
        return verify_ticket_status_reread(
            reread_request,
            status_result=raw,
            received_at=completed,
        )

    return _halt_result("history_reread_unverified", bookmaker=book, leg=leg)


__all__ = [
    "AcceptedTicketHistoryReader",
    "AcceptedTicketRereadRequest",
    "AcceptedTicketRereadResult",
    "REREAD_REASON_CODES",
    "RereadStatus",
    "reread_accepted_ticket_once",
    "verify_accepted_ticket_reread",
    "verify_ticket_status_reread",
]
