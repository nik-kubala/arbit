"""Registry and module-level read-only inspection wrappers for all 7 canonical bookmakers."""
from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Optional

from ..storno import canonical_bookmaker
from .base import BaseReadOnlyReader
from .bookmakers import BOOKMAKER_READER_CLASSES
from .models import (
    BetslipSnapshot,
    OpenTicketsSnapshot,
    ReadOnlyProbeReport,
    StakeCapBanner,
    StornoButtonState,
    TicketReceiptSnapshot,
)


def get_readonly_reader(
    bookmaker: str,
    *,
    allowed_frame_origins: Optional[Sequence[str]] = None,
) -> BaseReadOnlyReader:
    """Return the concrete strictly read-only reader for any supported bookmaker alias."""
    canonical = canonical_bookmaker(bookmaker)
    cls = BOOKMAKER_READER_CLASSES.get(canonical)
    if cls is None:
        raise KeyError(
            f"Unsupported read-only bookmaker: {bookmaker!r} (canonical={canonical!r}; "
            f"supported={tuple(BOOKMAKER_READER_CLASSES)})"
        )
    if allowed_frame_origins is not None:
        return cls(allowed_frame_origins=allowed_frame_origins)
    return cls()


def inspect_betslip(
    bookmaker: str,
    page: Any,
    *,
    response_meta: Any = None,
    observed_at: Optional[float] = None,
    allowed_frame_origins: Optional[Sequence[str]] = None,
) -> BetslipSnapshot:
    reader = get_readonly_reader(bookmaker, allowed_frame_origins=allowed_frame_origins)
    return reader.inspect_betslip(page, response_meta=response_meta, observed_at=observed_at)


def inspect_open_tickets(
    bookmaker: str,
    page: Any,
    *,
    response_meta: Any = None,
    observed_at: Optional[float] = None,
    allowed_frame_origins: Optional[Sequence[str]] = None,
) -> OpenTicketsSnapshot:
    reader = get_readonly_reader(bookmaker, allowed_frame_origins=allowed_frame_origins)
    return reader.inspect_open_tickets(page, response_meta=response_meta, observed_at=observed_at)


def inspect_ticket_receipt(
    bookmaker: str,
    page: Any,
    *,
    ticket_id: Optional[str] = None,
    response_meta: Any = None,
    observed_at: Optional[float] = None,
    allowed_frame_origins: Optional[Sequence[str]] = None,
) -> TicketReceiptSnapshot:
    reader = get_readonly_reader(bookmaker, allowed_frame_origins=allowed_frame_origins)
    return reader.inspect_ticket_receipt(
        page,
        ticket_id=ticket_id,
        response_meta=response_meta,
        observed_at=observed_at,
    )


def detect_storno_button_state(
    bookmaker: str,
    page: Any,
    *,
    ticket_id: Optional[str] = None,
    response_meta: Any = None,
    observed_at: Optional[float] = None,
    allowed_frame_origins: Optional[Sequence[str]] = None,
) -> StornoButtonState:
    reader = get_readonly_reader(bookmaker, allowed_frame_origins=allowed_frame_origins)
    return reader.detect_storno_button_state(
        page,
        ticket_id=ticket_id,
        response_meta=response_meta,
        observed_at=observed_at,
    )


def detect_stake_cap_banner(
    bookmaker: str,
    page: Any,
    *,
    response_meta: Any = None,
    observed_at: Optional[float] = None,
    allowed_frame_origins: Optional[Sequence[str]] = None,
) -> StakeCapBanner:
    reader = get_readonly_reader(bookmaker, allowed_frame_origins=allowed_frame_origins)
    return reader.detect_stake_cap_banner(page, response_meta=response_meta, observed_at=observed_at)


def probe_readonly_page(
    bookmaker: str,
    page: Any,
    *,
    ticket_id: Optional[str] = None,
    response_meta: Any = None,
    observed_at: Optional[float] = None,
    allowed_frame_origins: Optional[Sequence[str]] = None,
) -> ReadOnlyProbeReport:
    reader = get_readonly_reader(bookmaker, allowed_frame_origins=allowed_frame_origins)
    return reader.probe_readonly_page(
        page,
        ticket_id=ticket_id,
        response_meta=response_meta,
        observed_at=observed_at,
    )


__all__ = [
    "detect_stake_cap_banner",
    "detect_storno_button_state",
    "get_readonly_reader",
    "inspect_betslip",
    "inspect_open_tickets",
    "inspect_ticket_receipt",
    "probe_readonly_page",
]
