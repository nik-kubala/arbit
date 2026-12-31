"""Internal provider_receipt/v1 evidence for operators and developers.

The transport must supply the complete response set (before any filtering),
independent submission evidence and trusted press/receive times. A parsed
record alone is not bound. Only bind_provider_receipt checks the whole set.
ReceiptError after a possible press means uncertainty: HALT, retain exposure,
never retry or infer a rejection. Only reason_code may leave this boundary.

No DOM selector, generic history row, local clock or legacy SubmitLegResult
can establish these facts. This module grants no capability or authorization.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, fields
from decimal import Decimal
from sys import float_info
from typing import Literal

from ..adapter import LegRole
from ..pilot_contracts import (
    PILOT_BOOKMAKERS, PilotAnomalyCode, PilotSubmitRequest, PilotSubmitResult, PilotSubmitStatus,
)

_SCHEMA = "provider_receipt/v1"
_IDENTITY = ("bookmaker", "fixture", "market_id", "selection_id", "outcome", "intent_id")
_TERMS = ("ticket_id", "accepted_cents", "accepted_odds", "accepted_at",
          "storno_activated", "ticket_storno_deadline_at")


class ReceiptError(ValueError):
    """Bounded diagnostic; never interpolate the payload or an exception from it."""

    def __init__(self, reason_code: str):
        self.reason_code = reason_code
        super().__init__(reason_code)


def _identifier(value: object) -> bool:
    return type(value) is str and bool(value) and value == value.strip() and value.isprintable()


def _require_times(*values: object) -> None:
    for value in values:
        if type(value) not in (int, float) or not 0 < value <= float_info.max:
            raise ReceiptError("receipt_time_invalid")


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class ProviderReceipt:
    """One provider observation. Keep decimal text verbatim, including trailing zeros."""

    bookmaker: str
    leg: Literal[1, 2]
    fixture: str
    market_id: str
    selection_id: str
    outcome: str
    intent_id: str
    status: Literal["accepted", "rejected"]
    proof_ref: str
    provider_at: float
    observed_at: float
    ticket_id: str | None
    accepted_cents: int | None
    accepted_odds: str | None
    accepted_at: float | None
    storno_activated: bool | None
    ticket_storno_deadline_at: float | None
    schema: str = _SCHEMA

    def __post_init__(self) -> None:
        if (type(self.schema) is not str or self.schema != _SCHEMA
                or type(self.leg) is not int or self.leg not in (1, 2)
                or type(self.status) is not str or self.status not in ("accepted", "rejected")):
            raise ReceiptError("schema_invalid")
        # This version covers only the ordered pilot scope, independent of any
        # wider rehearsal permissions. The pair is not an enablement list.
        if (not all(_identifier(getattr(self, name)) for name in (*_IDENTITY, "proof_ref"))
                or self.bookmaker != PILOT_BOOKMAKERS[self.leg - 1]):
            raise ReceiptError("receipt_unbound")
        _require_times(self.provider_at, self.observed_at)
        if self.provider_at > self.observed_at:
            raise ReceiptError("receipt_time_invalid")
        if self.status == "rejected":
            if any(getattr(self, name) is not None for name in _TERMS):
                raise ReceiptError("receipt_terms_invalid")
            return

        _require_times(self.accepted_at)
        if self.accepted_at > self.provider_at:
            raise ReceiptError("receipt_time_invalid")
        if (not _identifier(self.ticket_id)
                or type(self.accepted_cents) is not int or self.accepted_cents <= 0
                or type(self.accepted_odds) is not str
                or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", self.accepted_odds)
                or Decimal(self.accepted_odds) <= 1):
            raise ReceiptError("receipt_terms_invalid")
        deadline = self.ticket_storno_deadline_at
        if deadline is not None:
            _require_times(deadline)
        if ((self.storno_activated is not None and type(self.storno_activated) is not bool)
                or (self.storno_activated is True) != (deadline is not None)
                or (self.leg == 1 and (deadline is None or deadline <= self.observed_at))
                or (deadline is not None and deadline <= self.accepted_at)):
            raise ReceiptError("receipt_terms_invalid")


_FIELDS = frozenset(f.name for f in fields(ProviderReceipt))


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ReceiptError("schema_invalid")
    return row


def _single_receipt(rows: object) -> ProviderReceipt:
    if type(rows) is str:
        try:
            rows = json.loads(rows, object_pairs_hook=_unique_fields)
        except (ValueError, RecursionError):
            raise ReceiptError("schema_invalid") from None
    if type(rows) not in (list, tuple):
        raise ReceiptError("schema_invalid")
    if len(rows) != 1:
        raise ReceiptError("receipt_ambiguous")
    row = rows[0]
    if type(row) is ProviderReceipt:
        return row
    if type(row) is not dict or any(type(key) is not str for key in row):
        raise ReceiptError("schema_invalid")
    if row.get("status") == "rejected":
        row = dict.fromkeys(_TERMS) | row
    if row.keys() != _FIELDS:
        raise ReceiptError("schema_invalid")
    return ProviderReceipt(**row)


def bind_provider_receipt(receipts: object, *, request: PilotSubmitRequest, result: PilotSubmitResult,
                          press_times: tuple[float, ...] | list[float], received_at: float,
                          direct: bool = True) -> ProviderReceipt:
    """Bind the unfiltered observations to the reserved intent and independent result.

    L3/L8 must establish press delivery and supply *all* verified press timestamps.
    Pass raw JSON arrays at the wire boundary to detect duplicate keys. Only the
    separate history path may set direct=False; it still needs the original press.
    A bound fill preserves the actual cents (including overfills); the caller
    must account for exposure and enforce the approved limit before continuing.
    """
    if type(press_times) not in (list, tuple) or len(press_times) != 1:
        raise ReceiptError("receipt_press_count")
    if type(request) is not PilotSubmitRequest or type(result) is not PilotSubmitResult or type(direct) is not bool:
        raise ReceiptError("schema_invalid")
    receipt = _single_receipt(receipts)
    role = LegRole.LEG1 if receipt.leg == 1 else LegRole.LEG2
    if (request.leg_role is not role or result.missing_receipt_bookmaker is not False
            or result.anomaly_code is not PilotAnomalyCode.NONE
            or result.status not in (PilotSubmitStatus.ACCEPTED, PilotSubmitStatus.CAPPED, PilotSubmitStatus.REJECTED)
            or (receipt.status == "rejected") != (result.status is PilotSubmitStatus.REJECTED)):
        raise ReceiptError("receipt_unbound")
    for source in (request, result):
        for key in _IDENTITY:
            value = getattr(source, key)
            if not _identifier(value) or value != getattr(receipt, key):
                raise ReceiptError("receipt_unbound")

    pressed_at = press_times[0]
    _require_times(request.submitted_at, pressed_at, received_at, result.observed_at)
    if (not request.submitted_at <= pressed_at <= receipt.provider_at
            or not receipt.observed_at == result.observed_at <= received_at
            or (direct and received_at >= request.submitted_at + 15)):
        raise ReceiptError("receipt_time_invalid")
    if receipt.status == "rejected":
        if any(getattr(result, name) is not None for name in _TERMS):
            raise ReceiptError("receipt_terms_invalid")
        return receipt

    if not pressed_at <= receipt.accepted_at == result.accepted_at:
        raise ReceiptError("receipt_time_invalid")
    odds = Decimal(receipt.accepted_odds)
    if (receipt.ticket_id != result.ticket_id or receipt.accepted_cents != result.accepted_cents
            or (receipt.accepted_cents < request.stake_cents) != (result.status is PilotSubmitStatus.CAPPED)
            or odds != result.accepted_odds or odds < request.expected_odds
            or (request.min_acceptable_odds is not None and odds < request.min_acceptable_odds)
            or receipt.storno_activated is not result.storno_activated
            or receipt.ticket_storno_deadline_at != result.ticket_storno_deadline_at
            or (receipt.leg == 1 and (receipt.storno_activated is not True
                                     or receipt.ticket_storno_deadline_at <= received_at))):
        raise ReceiptError("receipt_terms_invalid")
    return receipt
