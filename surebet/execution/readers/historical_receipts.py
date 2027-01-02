"""Offline comparison of an archived pilot receipt with a separate ticket detail.

An agent diagnostic only. Never use as a submit result, cancellation proof,
capability, or readiness signal. Every new submission (including the first)
needs a fresh independent read of its own receipt. Ambiguity after a press
means UNCERTAIN and HALT without retry, even after a historical match.
"""
from __future__ import annotations

import json
import math
import re
from decimal import Decimal
from enum import Enum
from sys import float_info

from ..adapters.provider_receipts import (
    _unique_fields, bind_provider_receipt, proof_receipt, proof_wire, provider_proof,
)
from ..pilot_contracts import PilotSubmitRequest, PilotSubmitResult
from .models import ReadOnlyLockViolationError, assert_readonly_pilot_locks

_BOUND_FIELDS = (
    "bookmaker", "leg", "fixture", "market_id", "selection_id", "outcome",
    "intent_id", "proof_ref", "ticket_id", "accepted_cents", "accepted_odds", "accepted_at",
)
_DETAIL_FIELDS = frozenset(_BOUND_FIELDS) | {
    "schema", "account_ref", "currency", "read_ref", "observed_at", "status",
}


class HistoryCheck(Enum):
    HISTORICAL_MATCH = "historical_match"
    UNVERIFIED = "unverified"
    OFFLINE_LOCK_REQUIRED = "offline_lock_required"

    def __bool__(self) -> bool:
        raise TypeError("Historical evidence cannot authorize an action")


def _wire_float(text: str) -> float:
    # Refuse differences which would disappear on the pilot timestamp boundary.
    value = float(text)
    if not math.isfinite(value) or Decimal(str(value)) != Decimal(text):
        raise ValueError("invalid_number")
    return value


def _one_row(wire: str) -> dict:
    if type(wire) is not str or len(wire) > 65536:
        raise ValueError("invalid_input")
    rows = json.loads(wire, object_pairs_hook=_unique_fields,
                      parse_float=_wire_float, parse_constant=_wire_float)
    if type(rows) is not list or len(rows) != 1 or type(rows[0]) is not dict:
        raise ValueError("ambiguous_input")
    return rows[0]


def check_historical_receipt(*, original: str, history: str, account_ref: str,
                             request: PilotSubmitRequest, result: PilotSubmitResult,
                             press_times: tuple[float, ...] | list[float], received_at: float) -> HistoryCheck:
    """Compare two complete unfiltered JSON arrays, each containing exactly one row.

    ``original`` is the original provider_receipt/v1. Request, result, delivery
    times, receive time and the account pseudonym (64 lowercase hex characters)
    must come from the trusted original archive, never from the later detail.
    ``history`` is an independently captured historical_ticket/v1: all fields
    in _BOUND_FIELDS verbatim, account_ref, EUR currency, original proof_ref,
    a separate read_ref, later observed_at and status accepted or settled.
    Do not copy missing fields from the original. The caller must establish
    provenance and completeness; this comparison cannot authenticate a file.
    """
    try:
        assert_readonly_pilot_locks()
    except ReadOnlyLockViolationError:
        return HistoryCheck.OFFLINE_LOCK_REQUIRED

    try:
        # Replay the original direct checks at the original times. Later
        # settlement must neither expire nor renew the original protection.
        archived = _one_row(original)
        receipt = bind_provider_receipt(
            [archived], request=request, result=result,
            press_times=press_times, received_at=received_at,
        )
        if receipt.status != "accepted" or result.pending_delivery is not None:
            return HistoryCheck.UNVERIFIED
        if result.pressed_at is not None and (
                type(result.pressed_at) not in (int, float) or result.pressed_at != press_times[0]):
            return HistoryCheck.UNVERIFIED
        proof = result.provider_proof
        if proof is not None and (type(proof) is not type(provider_proof(receipt))
                                  or proof_receipt(proof_wire(proof)) != receipt):
            return HistoryCheck.UNVERIFIED

        row = _one_row(history)
        if (row.keys() != _DETAIL_FIELDS or row["schema"] != "historical_ticket/v1"
                or row["status"] not in ("accepted", "settled") or row["currency"] != "EUR"
                or type(account_ref) is not str or not re.fullmatch("[0-9a-f]{64}", account_ref)
                or row["account_ref"] != account_ref):
            return HistoryCheck.UNVERIFIED
        ref = row["read_ref"]
        if (type(ref) is not str or not ref or not ref.isprintable() or ref != ref.strip()
                or ref == receipt.proof_ref or type(row["observed_at"]) not in (int, float)
                or not received_at < row["observed_at"] <= float_info.max):
            return HistoryCheck.UNVERIFIED
        for key in _BOUND_FIELDS:
            expected = archived[key]
            if type(row[key]) is not type(expected) or row[key] != expected:
                return HistoryCheck.UNVERIFIED
    except (ValueError, TypeError, ArithmeticError, RecursionError):
        return HistoryCheck.UNVERIFIED
    return HistoryCheck.HISTORICAL_MATCH
