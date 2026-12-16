"""Active Browser Execution Adapters for Phase B micro-pilot (FortunaSK & NikeSK).

Strictly separate from ``surebet/execution/readers/`` (which remains 100% AST-verified
read-only with zero clicks).
"""
from __future__ import annotations

from typing import Any

from ..storno import canonical_bookmaker
from .base import (
    ActiveSelectorMap,
    AdapterPrepareStatus,
    AdapterSubmitStatus,
    AnomalyCode,
    BaseBrowserExecutionAdapter,
    CoreExecutionAdapterBridge,
    DEFAULT_PILOT_MAX_STAKE_EUR,
    PHASE_B_LIVE_EXECUTION_ENV,
    PilotArmGuard,
    PilotLockError,
    PrepareLegResult,
    SELECTOR_STATUS_HYBRID_LIVE_R21,
    SELECTOR_STATUS_PROVISIONAL,
    SELECTOR_STATUS_VERIFIED_LIVE_R21,
    SessionHealthResult,
    SessionHealthStatus,
    StornoResult,
    StornoStatus,
    SubmitLegResult,
    TicketQueryResult,
)
from .driver import (
    ActiveCdpClient,
    ActiveCdpElement,
    ActiveCdpPageDriver,
    BoundingBox,
    BrowserDriver,
    BrowserDriverError,
    BrowserElement,
    NavigationResponse,
    PlaywrightElement,
    PlaywrightPageDriver,
    RESERVED_CDP_PORTS,
    ReadOnlyDriverPageView,
    UnsafeNavigationUrlError,
    assert_safe_http_url,
    cleanup_stale_profile_locks,
    ensure_driver,
)
from .fortuna import (
    FORTUNA_ACTIVE_SELECTORS,
    FORTUNA_BETSLIP_SLOT_SELECTORS,
    FORTUNA_HISTORY_DETAIL_WRAPPER,
    FORTUNA_HISTORY_MFE_ROOT,
    FORTUNA_HISTORY_NO_TICKETS_SELECTOR,
    FORTUNA_SELECTOR_PROVENANCE,
    FORTUNA_STORNO_WINDOW_SECONDS,
    FORTUNA_TICKETS_URL,
    FortunaSKAdapter,
)
from .nike import (
    NIKE_ACTIVE_SELECTORS,
    NIKE_HEADER_CONTAINER,
    NIKE_LOCKED_BET_BOX_SELECTOR,
    NIKE_MY_TICKETS_FILTER_TABS,
    NIKE_SELECTOR_PROVENANCE,
    NIKE_STICKY_SUBMIT_CONTAINER,
    NIKE_STORNO_WINDOW_SECONDS,
    NIKE_TICKETS_URL,
    NIKE_TICKET_TAB_SELECTOR,
    NikeSKAdapter,
)

ACTIVE_ADAPTER_CLASSES: dict[str, type[BaseBrowserExecutionAdapter]] = {
    "FortunaSK": FortunaSKAdapter,
    "NikeSK": NikeSKAdapter,
}


def get_execution_adapter(
    bookmaker: str,
    page_or_driver: Any,
    **kwargs: Any,
) -> BaseBrowserExecutionAdapter:
    """Instantiate the canonical active execution adapter for ``FortunaSK`` or ``NikeSK``."""
    canonical = canonical_bookmaker(bookmaker)
    cls = ACTIVE_ADAPTER_CLASSES.get(canonical)
    if cls is None:
        raise KeyError(
            f"Unsupported active browser execution bookmaker {bookmaker!r} "
            f"(supported: {sorted(ACTIVE_ADAPTER_CLASSES)})"
        )
    return cls(page_or_driver, **kwargs)


__all__ = [
    "ACTIVE_ADAPTER_CLASSES",
    "ActiveCdpClient",
    "ActiveCdpElement",
    "ActiveCdpPageDriver",
    "ActiveSelectorMap",
    "AdapterPrepareStatus",
    "AdapterSubmitStatus",
    "AnomalyCode",
    "BaseBrowserExecutionAdapter",
    "BoundingBox",
    "BrowserDriver",
    "BrowserDriverError",
    "BrowserElement",
    "CoreExecutionAdapterBridge",
    "DEFAULT_PILOT_MAX_STAKE_EUR",
    "FORTUNA_ACTIVE_SELECTORS",
    "FORTUNA_BETSLIP_SLOT_SELECTORS",
    "FORTUNA_HISTORY_DETAIL_WRAPPER",
    "FORTUNA_HISTORY_MFE_ROOT",
    "FORTUNA_HISTORY_NO_TICKETS_SELECTOR",
    "FORTUNA_SELECTOR_PROVENANCE",
    "FORTUNA_STORNO_WINDOW_SECONDS",
    "FORTUNA_TICKETS_URL",
    "FortunaSKAdapter",
    "NIKE_ACTIVE_SELECTORS",
    "NIKE_HEADER_CONTAINER",
    "NIKE_LOCKED_BET_BOX_SELECTOR",
    "NIKE_MY_TICKETS_FILTER_TABS",
    "NIKE_SELECTOR_PROVENANCE",
    "NIKE_STICKY_SUBMIT_CONTAINER",
    "NIKE_STORNO_WINDOW_SECONDS",
    "NIKE_TICKETS_URL",
    "NIKE_TICKET_TAB_SELECTOR",
    "NavigationResponse",
    "NikeSKAdapter",
    "PHASE_B_LIVE_EXECUTION_ENV",
    "PilotArmGuard",
    "PilotLockError",
    "PlaywrightElement",
    "PlaywrightPageDriver",
    "PrepareLegResult",
    "RESERVED_CDP_PORTS",
    "ReadOnlyDriverPageView",
    "SELECTOR_STATUS_HYBRID_LIVE_R21",
    "SELECTOR_STATUS_PROVISIONAL",
    "SELECTOR_STATUS_VERIFIED_LIVE_R21",
    "SessionHealthResult",
    "SessionHealthStatus",
    "StornoResult",
    "StornoStatus",
    "SubmitLegResult",
    "TicketQueryResult",
    "UnsafeNavigationUrlError",
    "assert_safe_http_url",
    "cleanup_stale_profile_locks",
    "ensure_driver",
    "get_execution_adapter",
]
