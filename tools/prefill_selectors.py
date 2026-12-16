"""Single-source-of-truth 7-bookmaker DOM & iframe selector registry (R19).

Stdlib-only module shared across ``tools/prefill.py``, ``tools/prefill_cdp.py``,
and test harnesses, and mirrored by read-only execution readers.

All 6 existing bookmaker selectors match ``tools/prefill.js`` and
``tools/e2e/mock_bookmakers.py`` verbatim. ``MonacoBetSK`` selectors and the
6-bookmaker optional payout-readback selectors are explicitly marked
``verified_live=False`` until a live smoke check confirms them on production.
"""
from __future__ import annotations

from typing import Any

CANONICAL_BOOKMAKERS: tuple[str, ...] = (
    "FortunaSK",
    "NikeSK",
    "Tipos",
    "Synottip",
    "TipsportSK",
    "Stake",
    "MonacoBetSK",
)

# Conservative MonacoBet (DualSoft iBet) submit traps aligned with AG-PHASEB-RO (#18).
MONACOBET_SUBMIT_TRAPS: tuple[str, ...] = (
    "[data-ds-betslip-submit]",
    '[data-dualsoft-role="betslip-submit"]',
    ".betslip-submit",
    '[data-action="place-bet"]',
    'button[type="submit"]',
    'form [type="submit"]',
)

BOOKMAKER_SELECTORS: dict[str, dict[str, Any]] = {
    "FortunaSK": {
        "top_origins": ("https://www.ifortuna.sk",),
        "frame_origins": (),
        "offer_sel": "button.odds-button[data-id]",
        "slip_container_sel": None,
        "slip_item_sel": '[data-test="betslip-leg"]',
        "slip_count_sel": None,
        "empty_slip_sel": None,
        "stake_input_sel": 'input[data-test="betslip-payin-input"]',
        "payout_sel": '[data-test="betslip-potential-win"]',
        "submit_trap_sel": ('[data-test="betslip-submit"]',),
        "login_markers": ("PRIHLÁSIŤ",),
        "verified_live": True,
    },
    "NikeSK": {
        "top_origins": ("https://www.nike.sk",),
        "frame_origins": (),
        "offer_sel": "[data-atid=bet-group-view] [data-game-state=PREMATCH] a[data-atid=n1-bet-box]",
        "slip_container_sel": None,
        "slip_item_sel": "[data-atid=ts-pick-view]",
        "slip_count_sel": None,
        "empty_slip_sel": ".te-empty .te-empty-text",
        "stake_input_sel": "input[data-atid=te-simple-stake-input]",
        "payout_sel": '[data-atid="te-simple-possible-win"]',
        "submit_trap_sel": ('[data-atid="te-submit"]',),
        "login_markers": ("Prihlásiť sa",),
        "verified_live": True,
    },
    "Tipos": {
        "top_origins": ("https://tipkurz.etipos.sk",),
        "frame_origins": (),
        "offer_sel": ".event-detail-page .event-detail-content div.rate-btn[data-test-role=rate]",
        "slip_container_sel": ".ticket-main-wrapper",
        "slip_item_sel": '[data-test-role="tips__item"]',
        "slip_count_sel": None,
        "empty_slip_sel": None,
        "stake_input_sel": 'input[data-test-role="summary__total-stake"]',
        "payout_sel": '[data-test-role="summary__possible-win"]',
        "submit_trap_sel": ('[data-test-role="summary__submit"]',),
        "login_markers": (),
        "verified_live": True,
    },
    "Synottip": {
        "top_origins": ("https://sport.synottip.sk",),
        "frame_origins": (),
        "offer_sel": ".event-detail-page .event-detail-content div.rate-btn[data-test-role=rate]",
        "slip_container_sel": ".ticket-main-wrapper",
        "slip_item_sel": '[data-test-role="tips__item"]',
        "slip_count_sel": None,
        "empty_slip_sel": None,
        "stake_input_sel": 'input[data-test-role="summary__total-stake"]',
        "payout_sel": '[data-test-role="summary__possible-win"]',
        "submit_trap_sel": ('[data-test-role="summary__submit"]',),
        "login_markers": (),
        "verified_live": True,
    },
    "TipsportSK": {
        "top_origins": ("https://www.tipsport.sk",),
        "frame_origins": (),
        "offer_sel": '[data-id][data-event-id][data-atid^="content||ODD||"]',
        "slip_container_sel": None,
        "slip_item_sel": '[data-atid^="oppRow||"]',
        "slip_count_sel": None,
        "empty_slip_sel": None,
        "stake_input_sel": "input[data-atid=txtAmountPaid]",
        "payout_sel": '[data-atid="txtPossibleWin"]',
        "submit_trap_sel": ('[data-atid="btnSubmit"]',),
        "login_markers": ("Prihlásiť",),
        "verified_live": True,
    },
    "Stake": {
        "top_origins": ("https://stake.com",),
        "frame_origins": (),
        "offer_sel": "button[data-testid=fixture-outcome]",
        "slip_container_sel": None,
        "slip_item_sel": "[data-testid=betslip-odds-payout]",
        "slip_count_sel": "[data-testid=neo-betslip-count]",
        "empty_slip_sel": '[data-testid=neo-mobile-betslip][aria-label="Bet Slip"]',
        "stake_input_sel": "input[aria-label=Stake][type=number]",
        "payout_sel": '[data-testid="betslip-potential-payout"]',
        "submit_trap_sel": ('[data-testid="betslip-place-bet"]',),
        "login_markers": ("Sign In",),
        "verified_live": True,
    },
    "MonacoBetSK": {
        "top_origins": ("https://kurzy.monacobet.sk",),
        "frame_origins": ("https://ibet-monaco.dualsoft.bet",),
        "offer_sel": "[data-ds-event-id] button[data-ds-market-id][data-ds-selection-id]",
        "slip_container_sel": "[data-ds-betslip]",
        "slip_item_sel": "[data-ds-betslip-item]",
        "slip_count_sel": None,
        "empty_slip_sel": "[data-ds-betslip-empty]",
        "stake_input_sel": "[data-ds-betslip] input[data-ds-stake-input]",
        "payout_sel": "[data-ds-betslip] [data-ds-potential-payout]",
        "submit_trap_sel": MONACOBET_SUBMIT_TRAPS,
        "login_markers": ("Prihlásiť sa", "Prihlásiť"),
        "verified_live": False,
    },
}


def get_selectors(book: str) -> dict[str, Any]:
    """Return a shallow copy of the selector entry for ``book`` (raises ``KeyError`` if unknown)."""
    if book not in BOOKMAKER_SELECTORS:
        raise KeyError(f"Unknown bookmaker: {book!r}")
    return dict(BOOKMAKER_SELECTORS[book])


def iframe_origins(book: str) -> tuple[str, ...]:
    """Return the allowed cross-origin iframe origins for ``book`` (empty tuple for top-frame books)."""
    entry = BOOKMAKER_SELECTORS.get(book)
    if not entry:
        return ()
    return tuple(entry["frame_origins"])


def is_iframe_bookmaker(book: str) -> bool:
    """Return ``True`` iff ``book`` embeds its sportsbook inside an allowlisted iframe."""
    return bool(iframe_origins(book))


def stake_input_selector(book: str) -> str | None:
    """Return the betslip stake ``<input>`` CSS selector for ``book``, or ``None`` if unknown."""
    entry = BOOKMAKER_SELECTORS.get(book)
    return entry["stake_input_sel"] if entry else None


def payout_selector(book: str) -> str | None:
    """Return the optional potential-payout readout CSS selector for ``book``, or ``None`` if unknown."""
    entry = BOOKMAKER_SELECTORS.get(book)
    return entry["payout_sel"] if entry else None


def submit_trap_selectors(book: str | None = None) -> tuple[str, ...]:
    """Return forbidden submit/place-bet CSS selectors for ``book`` or across all 7 bookmakers."""
    if book is not None:
        entry = BOOKMAKER_SELECTORS.get(book)
        return tuple(entry["submit_trap_sel"]) if entry else ()
    seen: list[str] = []
    for name in CANONICAL_BOOKMAKERS:
        for sel in BOOKMAKER_SELECTORS[name]["submit_trap_sel"]:
            if sel not in seen:
                seen.append(sel)
    return tuple(seen)
