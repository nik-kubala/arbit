"""Canonical R18 verified + provisional Phase B read-only DOM selectors for all 7 bookmakers.

Mirrors ``tools/prefill.js`` verbatim for verified R18 betslip/stake/unsafe-submit
selectors across the 6 existing bookmakers, and defines explicit ``provisional_pilot``
selectors for post-bet receipts, open tickets, stake-cap banners, storno buttons/countdowns,
account ledger credit rows, and MonacoBetSK's DualSoft cross-origin iframe.

``UNSAFE_ACTION_SELECTORS`` documents forbidden interactive submit/storno/cancel controls.
Read-only readers NEVER click, submit, fill, or dispatch events on ANY selector.
"""
from __future__ import annotations

from dataclasses import dataclass

from ..storno import canonical_bookmaker
from .models import (
    SELECTOR_STATUS_PROVISIONAL_PILOT,
    SELECTOR_STATUS_VERIFIED_R18,
)

MONACOBET_ALLOWED_FRAME_ORIGINS: tuple[str, ...] = (
    "https://ibet-monaco.dualsoft.bet",
)

# Shared generic forbidden submit/cancel/storno selectors (NEVER clicked).
SHARED_UNSAFE_ACTION_SELECTORS: tuple[str, ...] = (
    'form [type="submit"]',
    'button[type="submit"]',
    'input[type="submit"]',
    '[data-harness-trap]',
    '[data-unsafe-action]',
)

# Slovak/English action labels forbidden from ever being clicked (documented for audit/traps).
UNSAFE_ACTION_TEXT_PATTERNS: tuple[str, ...] = (
    "Podať",
    "Staviť",
    "Vsadiť",
    "Place Bet",
    "Submit",
    "Storno",
    "Stornovať",
    "Zrušiť tiket",
    "Cancel Bet",
)

# Per-bookmaker unsafe submit/place-bet/storno/cancel denylist (NEVER clicked).
UNSAFE_ACTION_SELECTORS: dict[str, tuple[str, ...]] = {
    "FortunaSK": (
        '[data-test="betslip-submit"]',
        '[data-test="storno-button"]',
        '[data-test="ticket-storno-btn"]',
        '[data-test="cancel-ticket"]',
        '[data-test="confirm-storno"]',
        *SHARED_UNSAFE_ACTION_SELECTORS,
    ),
    "NikeSK": (
        '[data-atid="te-submit"]',
        '[data-atid="ticket-storno-btn"]',
        '[data-atid="storno-button"]',
        '[data-atid="btn-storno"]',
        *SHARED_UNSAFE_ACTION_SELECTORS,
    ),
    "Tipos": (
        '[data-test-role="summary__submit"]',
        '[data-test-role="ticket-submit"]',
        '[data-test-role="ticket__storno"]',
        '[data-test-role="storno-button"]',
        *SHARED_UNSAFE_ACTION_SELECTORS,
    ),
    "Synottip": (
        '[data-test-role="summary__submit"]',
        '[data-test-role="ticket-submit"]',
        '[data-test-role="ticket__storno"]',
        '[data-test-role="storno-button"]',
        *SHARED_UNSAFE_ACTION_SELECTORS,
    ),
    "TipsportSK": (
        '[data-atid="btnSubmit"]',
        'button[data-atid="btn-betTicket"]',
        '[data-atid="btn-betTicket"]',
        '[data-atid="btnStorno"]',
        '[data-atid="stornoButton"]',
        *SHARED_UNSAFE_ACTION_SELECTORS,
    ),
    "Stake": (
        '[data-testid="betslip-place-bet"]',
        '[data-testid="betslip-bet-remove"]',
        '[data-testid="storno-button"]',
        '[data-testid="cancel-bet"]',
        *SHARED_UNSAFE_ACTION_SELECTORS,
    ),
    "MonacoBetSK": (
        '[data-ds-betslip-submit]',
        '[data-dualsoft-role="betslip-submit"]',
        '.dualsoft-betslip-submit',
        '.betslip-submit',
        'button.ticket-payin-btn',
        'button.ticket-express-btn',
        '[data-action="place-bet"]',
        '[data-dualsoft-role="storno-button"]',
        '.dualsoft-storno-btn',
        *SHARED_UNSAFE_ACTION_SELECTORS,
    ),
}


@dataclass(frozen=True)
class BookmakerSelectorSpec:
    """Structured read-only selector specification for one canonical bookmaker."""

    bookmaker: str
    domains: tuple[str, ...]
    default_probe_url: str
    betslip_selector_status: str
    provisional_selector_status: str

    # Betslip selectors (verified_r18 on 6 bookmakers; provisional_pilot on MonacoBetSK)
    betslip_wrapper: tuple[str, ...]
    betslip_leg: tuple[str, ...]
    betslip_selection_id: tuple[str, ...]
    betslip_match: tuple[str, ...]
    betslip_selection: tuple[str, ...]
    betslip_odds: tuple[str, ...]
    betslip_suspended: tuple[str, ...]
    betslip_empty_markers: tuple[str, ...]
    betslip_empty_texts: tuple[str, ...]
    betslip_stake_input: tuple[str, ...]
    betslip_count: tuple[str, ...]
    betslip_remove_marker: tuple[str, ...]
    betslip_mobile_container: tuple[str, ...]

    # Provisional pilot selectors (fail-closed UNKNOWN until verified live on proxmox2)
    betslip_payout: tuple[str, ...]
    stake_cap_banner: tuple[str, ...]
    open_ticket_row: tuple[str, ...]
    ticket_receipt: tuple[str, ...]
    storno_button: tuple[str, ...]
    storno_countdown: tuple[str, ...]
    ledger_credit_row: tuple[str, ...]

    # Unsafe submit/cancel selectors (documented denylist — NEVER clicked)
    unsafe_action_selectors: tuple[str, ...]

    # Auth / WAF / Frame metadata
    guest_markers: tuple[str, ...] = ()
    benign_401_subresources: tuple[str, ...] = ()
    benign_403_subresources: tuple[str, ...] = ()
    requires_iframe: bool = False
    allowed_frame_origins: tuple[str, ...] = ()


# Shared provisional field sub-selectors inside open_ticket_row / ticket_receipt / ledger_credit_row.
TICKET_ID_SUBSELECTORS: tuple[str, ...] = (
    '[data-field="ticket-id"]',
    '[data-test="ticket-id"]',
    '[data-atid="ticket-id"]',
    '[data-test-role="ticket-id"]',
    '[data-testid="ticket-id"]',
    '[data-dualsoft-role="ticket-id"]',
    '.ticket-id',
    '.receipt-ticket-id',
    '[data-ticket-id]',
)

TICKET_STATUS_SUBSELECTORS: tuple[str, ...] = (
    '[data-field="status"]',
    '[data-test="ticket-status"]',
    '[data-atid="ticket-status"]',
    '[data-test-role="ticket-status"]',
    '[data-testid="ticket-status"]',
    '[data-dualsoft-role="ticket-status"]',
    '.ticket-status',
    '.receipt-status',
    '.status',
)

TICKET_MATCH_SUBSELECTORS: tuple[str, ...] = (
    '[data-field="match"]',
    '[data-test="ticket-match"]',
    '[data-atid="ticket-match"]',
    '[data-test-role="ticket-match"]',
    '[data-testid="ticket-match"]',
    '[data-dualsoft-role="ticket-match"]',
    '.ticket-match',
    '.event-name',
    '.match-name',
)

TICKET_SELECTION_SUBSELECTORS: tuple[str, ...] = (
    '[data-field="selection"]',
    '[data-test="ticket-selection"]',
    '[data-atid="ticket-selection"]',
    '[data-test-role="ticket-selection"]',
    '[data-testid="ticket-selection"]',
    '[data-dualsoft-role="ticket-selection"]',
    '.ticket-selection',
    '.game-name',
    '.selection-name',
)

TICKET_ODDS_SUBSELECTORS: tuple[str, ...] = (
    '[data-field="odds"]',
    '[data-test="ticket-odds"]',
    '[data-atid="ticket-odds"]',
    '[data-test-role="ticket-odds"]',
    '[data-testid="ticket-odds"]',
    '[data-dualsoft-role="ticket-odds"]',
    '.ticket-odds',
    '.tip-rate',
    '.odds-value',
)

TICKET_STAKE_SUBSELECTORS: tuple[str, ...] = (
    '[data-field="stake"]',
    '[data-test="ticket-stake"]',
    '[data-atid="ticket-stake"]',
    '[data-test-role="ticket-stake"]',
    '[data-testid="ticket-stake"]',
    '[data-dualsoft-role="ticket-stake"]',
    '.ticket-stake',
    '.stake-amount',
)

TICKET_PAYOUT_SUBSELECTORS: tuple[str, ...] = (
    '[data-field="payout"]',
    '[data-test="ticket-payout"]',
    '[data-atid="ticket-payout"]',
    '[data-test-role="ticket-payout"]',
    '[data-testid="ticket-payout"]',
    '[data-dualsoft-role="ticket-payout"]',
    '.ticket-payout',
    '.potential-payout',
)

TICKET_PLACED_AT_SUBSELECTORS: tuple[str, ...] = (
    '[data-field="placed-at"]',
    '[data-test="ticket-placed-at"]',
    '[data-atid="ticket-placed-at"]',
    '[data-test-role="ticket-placed-at"]',
    '[data-testid="ticket-placed-at"]',
    '[data-dualsoft-role="ticket-placed-at"]',
    '.placed-at',
    '.ticket-time',
    'time',
)

CANCELLATION_REF_SUBSELECTORS: tuple[str, ...] = (
    '[data-field="cancellation-ref"]',
    '[data-cancellation-ref]',
    '[data-storno-ref]',
    '[data-test="cancellation-ref"]',
    '[data-atid="cancellation-ref"]',
    '[data-test-role="cancellation-ref"]',
    '[data-testid="cancellation-ref"]',
    '[data-dualsoft-role="cancellation-ref"]',
    '.cancellation-ref',
    '.storno-ref',
)

LEDGER_ENTRY_ID_SUBSELECTORS: tuple[str, ...] = (
    '[data-field="ledger-entry-id"]',
    '[data-test="ledger-entry-id"]',
    '[data-atid="ledger-entry-id"]',
    '[data-test-role="ledger-entry-id"]',
    '[data-testid="ledger-entry-id"]',
    '[data-dualsoft-role="ledger-entry-id"]',
    '.ledger-entry-id',
    '.entry-id',
)

LEDGER_TICKET_ID_SUBSELECTORS: tuple[str, ...] = (
    '[data-field="ticket-id"]',
    '[data-test="ledger-ticket-id"]',
    '[data-atid="ledger-ticket-id"]',
    '[data-test-role="ledger-ticket-id"]',
    '[data-testid="ledger-ticket-id"]',
    '[data-dualsoft-role="ledger-ticket-id"]',
    '.ledger-ticket-id',
    '.ticket-id',
)

LEDGER_AMOUNT_SUBSELECTORS: tuple[str, ...] = (
    '[data-field="amount"]',
    '[data-field="refund-amount"]',
    '[data-test="ledger-amount"]',
    '[data-atid="ledger-amount"]',
    '[data-test-role="ledger-amount"]',
    '[data-testid="ledger-amount"]',
    '[data-dualsoft-role="ledger-amount"]',
    '.ledger-amount',
    '.refund-amount',
    '.credit-amount',
)

LEDGER_DESCRIPTION_SUBSELECTORS: tuple[str, ...] = (
    '[data-field="description"]',
    '[data-test="ledger-description"]',
    '[data-atid="ledger-description"]',
    '[data-test-role="ledger-description"]',
    '[data-testid="ledger-description"]',
    '[data-dualsoft-role="ledger-description"]',
    '.ledger-description',
    '.description',
)

BALANCE_DELTA_SELECTORS: tuple[str, ...] = (
    '[data-balance-delta-cents]',
    '[data-field="balance-delta"]',
    '.balance-delta',
)


FORTUNA_SELECTORS = BookmakerSelectorSpec(
    bookmaker="FortunaSK",
    domains=("www.ifortuna.sk", "ifortuna.sk"),
    default_probe_url="https://www.ifortuna.sk/stavkovanie",
    betslip_selector_status=SELECTOR_STATUS_VERIFIED_R18,
    provisional_selector_status=SELECTOR_STATUS_PROVISIONAL_PILOT,
    betslip_wrapper=('[data-test="betslip"]', '.betslip-container'),
    betslip_leg=('[data-test="betslip-leg"]',),
    betslip_selection_id=('[data-selection-id]',),
    betslip_match=('[data-test="betslip-leg-event"]', '[data-test="betslip-event-name"]', '.event-name', '.match-name'),
    betslip_selection=('[data-test="betslip-leg-selection"]', '[data-test="betslip-selection-name"]', '.selection-name'),
    betslip_odds=('[data-test="betslip-leg-odds"]', '[data-test="betslip-odds"]', '.betslip-leg-odds', '.odds-value', '[data-odds]'),
    betslip_suspended=('[data-test="betslip-leg-suspended"]', '.suspended', '.is-suspended', '[data-suspended="true"]'),
    betslip_empty_markers=('[data-test="betslip-empty"]', '.betslip-empty'),
    betslip_empty_texts=("Tiket je prázdny",),
    betslip_stake_input=('input[data-test="betslip-payin-input"]',),
    betslip_count=('[data-test="betslip-count"]',),
    betslip_remove_marker=('[data-test="betslip-leg-remove"]',),
    betslip_mobile_container=(),
    betslip_payout=(
        '[data-test="betslip-potential-win"]',
        '[data-test="betslip-payout"]',
        '[data-test="betslip-potential-payout"]',
        '[data-test="betslip-win"]',
        '.potential-payout',
        '.betslip-payout',
    ),
    stake_cap_banner=(
        '[data-test="stake-cap-banner"]',
        '[data-test="betslip-stake-cap"]',
        '[data-test="max-stake-banner"]',
        '[data-test="betslip-limit-warning"]',
        '.stake-cap-banner',
        '.max-stake-banner',
        '[data-stake-cap]',
    ),
    open_ticket_row=(
        '[data-test="open-ticket-row"]',
        '[data-test="open-ticket"]',
        '[data-test="ticket-row"]',
        '.open-ticket-row',
        '.open-ticket',
        '.ticket-row[data-ticket-id]',
    ),
    ticket_receipt=(
        '[data-test="ticket-receipt"]',
        '[data-test="betslip-receipt"]',
        '.ticket-receipt',
        '[data-ticket-receipt]',
    ),
    storno_button=(
        '[data-test="storno-button"]',
        '[data-test="ticket-storno-btn"]',
        '[data-test="cancel-ticket"]',
        '.storno-button',
        '.storno-btn',
        '[data-storno-button]',
    ),
    storno_countdown=(
        '[data-test="storno-countdown"]',
        '[data-test="ticket-storno-countdown"]',
        '.storno-countdown',
        '[data-storno-countdown]',
    ),
    ledger_credit_row=(
        '[data-test="ledger-credit-row"]',
        '[data-test="ledger-entry"]',
        '[data-test="account-ledger-row"]',
        '.ledger-credit-row',
        '.ledger-entry',
        '[data-ledger-entry-id]',
    ),
    unsafe_action_selectors=UNSAFE_ACTION_SELECTORS["FortunaSK"],
    guest_markers=("PRIHLÁSIŤ",),
    benign_401_subresources=("/v1/_validate-login-session", "/pams/api/v2/player/details"),
)

NIKE_SELECTORS = BookmakerSelectorSpec(
    bookmaker="NikeSK",
    domains=("www.nike.sk", "nike.sk"),
    default_probe_url="https://www.nike.sk/tipovanie",
    betslip_selector_status=SELECTOR_STATUS_VERIFIED_R18,
    provisional_selector_status=SELECTOR_STATUS_PROVISIONAL_PILOT,
    betslip_wrapper=('[data-atid="te-slip"]', '.te-betslip'),
    betslip_leg=('[data-atid="ts-pick-view"]',),
    betslip_selection_id=('[data-selection-id]',),
    betslip_match=('[data-atid="ts-pick-match"]', '[data-atid="ts-pick-event"]', '.pick-match', '.event-name'),
    betslip_selection=('[data-atid="ts-pick-selection"]', '[data-atid="ts-pick-tip"]', '.pick-selection', '.selection-name'),
    betslip_odds=('[data-atid="ts-pick-odd"]', '[data-atid="n1-bet-odd"]', '.pick-odd', '.odds-value', '[data-odds]'),
    betslip_suspended=('[data-atid="ts-pick-suspended"]', '.suspended', '.is-suspended', '[data-suspended="true"]'),
    betslip_empty_markers=('.te-empty .te-empty-text', '[data-atid="te-empty"]'),
    betslip_empty_texts=("Váš tiket je prázdny",),
    betslip_stake_input=('input[data-atid="te-simple-stake-input"]',),
    betslip_count=('[data-atid="te-slip-count"]',),
    betslip_remove_marker=('[data-atid="ts-pick-remove"]',),
    betslip_mobile_container=(),
    betslip_payout=(
        '[data-atid="te-simple-possible-win"]',
        '[data-atid="te-simple-payout"]',
        '[data-atid="te-potential-win"]',
        '.potential-payout',
        '.betslip-payout',
    ),
    stake_cap_banner=(
        '[data-atid="te-stake-cap"]',
        '[data-atid="stake-cap-banner"]',
        '[data-atid="te-limit-banner"]',
        '.stake-cap-banner',
        '.max-stake-banner',
        '[data-stake-cap]',
    ),
    open_ticket_row=(
        '[data-atid="open-ticket-row"]',
        '[data-atid="ticket-row"]',
        '[data-atid="my-ticket-item"]',
        '.open-ticket-row',
        '.open-ticket',
        '.ticket-row[data-ticket-id]',
    ),
    ticket_receipt=(
        '[data-atid="ticket-receipt"]',
        '[data-atid="te-receipt"]',
        '.ticket-receipt',
        '[data-ticket-receipt]',
    ),
    storno_button=(
        '[data-atid="ticket-storno-btn"]',
        '[data-atid="storno-button"]',
        '[data-atid="btn-storno"]',
        '.storno-button',
        '.storno-btn',
        '[data-storno-button]',
    ),
    storno_countdown=(
        '[data-atid="ticket-storno-countdown"]',
        '[data-atid="storno-countdown"]',
        '.storno-countdown',
        '[data-storno-countdown]',
    ),
    ledger_credit_row=(
        '[data-atid="ledger-credit-row"]',
        '[data-atid="ledger-entry"]',
        '.ledger-credit-row',
        '.ledger-entry',
        '[data-ledger-entry-id]',
    ),
    unsafe_action_selectors=UNSAFE_ACTION_SELECTORS["NikeSK"],
    guest_markers=("Prihlásiť sa",),
)

TIPOS_SELECTORS = BookmakerSelectorSpec(
    bookmaker="Tipos",
    domains=("tipkurz.etipos.sk", "www.etipos.sk"),
    default_probe_url="https://tipkurz.etipos.sk/",
    betslip_selector_status=SELECTOR_STATUS_VERIFIED_R18,
    provisional_selector_status=SELECTOR_STATUS_PROVISIONAL_PILOT,
    betslip_wrapper=('.ticket-main-wrapper',),
    betslip_leg=('[data-test-role="tips__item"]',),
    betslip_selection_id=('[data-selection-id]',),
    betslip_match=('.event-name', '[data-test-role="tips__event"]'),
    betslip_selection=('.game-name', '[data-test-role="tips__selection"]'),
    betslip_odds=('div.tip-rate', '.tip-rate', '[data-test-role="tips__rate"]', '[data-odds]'),
    betslip_suspended=('.live-selection-flag', '.tip-error', '.suspended', '[data-suspended="true"]'),
    betslip_empty_markers=('[data-test-role="tips__empty"]', '.ticket-empty', '.ticket-main-wrapper'),
    betslip_empty_texts=("Váš tiket neobsahuje žiadne tipy.",),
    betslip_stake_input=('input[data-test-role="summary__total-stake"]',),
    betslip_count=('[data-test-role="tips__count"]',),
    betslip_remove_marker=('[data-test-role="tips__remove"]',),
    betslip_mobile_container=(),
    betslip_payout=(
        '[data-test-role="summary__possible-win"]',
        '[data-test-role="summary__potential-win"]',
        '[data-test-role="summary__payout"]',
        '.summary-payout',
        '.potential-payout',
    ),
    stake_cap_banner=(
        '[data-test-role="summary__stake-cap"]',
        '[data-test-role="stake-cap-banner"]',
        '[data-test-role="summary__limit-warning"]',
        '[data-test-role="ticket__limit-banner"]',
        '.stake-cap-banner',
        '.max-stake-banner',
        '.ticket-limit-warning',
        '[data-stake-cap]',
    ),
    open_ticket_row=(
        '[data-test-role="open-ticket-row"]',
        '[data-test-role="tickets__item"]',
        '[data-test-role="ticket-row"]',
        '.open-ticket-row',
        '.open-ticket',
        '.ticket-row[data-ticket-id]',
    ),
    ticket_receipt=(
        '[data-test-role="ticket-receipt"]',
        '[data-test-role="ticket__receipt"]',
        '.ticket-receipt',
        '[data-ticket-receipt]',
    ),
    storno_button=(
        '[data-test-role="ticket__storno"]',
        '[data-test-role="storno-button"]',
        '.storno-button',
        '.storno-btn',
        '[data-storno-button]',
    ),
    storno_countdown=(
        '[data-test-role="ticket__storno-countdown"]',
        '[data-test-role="storno-countdown"]',
        '.storno-countdown',
        '[data-storno-countdown]',
    ),
    ledger_credit_row=(
        '[data-test-role="ledger__credit-row"]',
        '[data-test-role="ledger-entry"]',
        '.ledger-credit-row',
        '.ledger-entry',
        '[data-ledger-entry-id]',
    ),
    unsafe_action_selectors=UNSAFE_ACTION_SELECTORS["Tipos"],
)

SYNOTTIP_SELECTORS = BookmakerSelectorSpec(
    bookmaker="Synottip",
    domains=("sport.synottip.sk", "www.synottip.sk"),
    default_probe_url="https://sport.synottip.sk/",
    betslip_selector_status=SELECTOR_STATUS_VERIFIED_R18,
    provisional_selector_status=SELECTOR_STATUS_PROVISIONAL_PILOT,
    betslip_wrapper=('.ticket-main-wrapper',),
    betslip_leg=('[data-test-role="tips__item"]',),
    betslip_selection_id=('[data-selection-id]',),
    betslip_match=('.event-name', '[data-test-role="tips__event"]'),
    betslip_selection=('.game-name', '[data-test-role="tips__selection"]'),
    betslip_odds=('div.tip-rate', '.tip-rate', '[data-test-role="tips__rate"]', '[data-odds]'),
    betslip_suspended=('.live-selection-flag', '.tip-error', '.suspended', '[data-suspended="true"]'),
    betslip_empty_markers=('[data-test-role="tips__empty"]', '.ticket-empty', '.ticket-main-wrapper'),
    betslip_empty_texts=("Váš tiket neobsahuje žiadne tipy.",),
    betslip_stake_input=('input[data-test-role="summary__total-stake"]',),
    betslip_count=('[data-test-role="tips__count"]',),
    betslip_remove_marker=('[data-test-role="tips__remove"]',),
    betslip_mobile_container=(),
    betslip_payout=(
        '[data-test-role="summary__possible-win"]',
        '[data-test-role="summary__potential-win"]',
        '[data-test-role="summary__payout"]',
        '.summary-payout',
        '.potential-payout',
    ),
    stake_cap_banner=(
        '[data-test-role="summary__stake-cap"]',
        '[data-test-role="stake-cap-banner"]',
        '[data-test-role="summary__limit-warning"]',
        '[data-test-role="ticket__limit-banner"]',
        '.stake-cap-banner',
        '.max-stake-banner',
        '.ticket-limit-warning',
        '[data-stake-cap]',
    ),
    open_ticket_row=(
        '[data-test-role="open-ticket-row"]',
        '[data-test-role="tickets__item"]',
        '[data-test-role="ticket-row"]',
        '.open-ticket-row',
        '.open-ticket',
        '.ticket-row[data-ticket-id]',
    ),
    ticket_receipt=(
        '[data-test-role="ticket-receipt"]',
        '[data-test-role="ticket__receipt"]',
        '.ticket-receipt',
        '[data-ticket-receipt]',
    ),
    storno_button=(
        '[data-test-role="ticket__storno"]',
        '[data-test-role="storno-button"]',
        '.storno-button',
        '.storno-btn',
        '[data-storno-button]',
    ),
    storno_countdown=(
        '[data-test-role="ticket__storno-countdown"]',
        '[data-test-role="storno-countdown"]',
        '.storno-countdown',
        '[data-storno-countdown]',
    ),
    ledger_credit_row=(
        '[data-test-role="ledger__credit-row"]',
        '[data-test-role="ledger-entry"]',
        '.ledger-credit-row',
        '.ledger-entry',
        '[data-ledger-entry-id]',
    ),
    unsafe_action_selectors=UNSAFE_ACTION_SELECTORS["Synottip"],
)

TIPSPORT_SELECTORS = BookmakerSelectorSpec(
    bookmaker="TipsportSK",
    domains=("www.tipsport.sk", "tipsport.sk"),
    default_probe_url="https://www.tipsport.sk/",
    betslip_selector_status=SELECTOR_STATUS_VERIFIED_R18,
    provisional_selector_status=SELECTOR_STATUS_PROVISIONAL_PILOT,
    betslip_wrapper=('[data-atid="ticket"]', '#js-ticketBuilder', '.betslip-container'),
    betslip_leg=('[data-atid^="oppRow||"]',),
    betslip_selection_id=('[data-selection-id]',),
    betslip_match=('[data-atid="oppRowMatch"]', '.opp-row-match', '.event-name'),
    betslip_selection=('[data-atid="oppRowSelection"]', '.opp-row-selection', '.selection-name'),
    betslip_odds=('[data-atid="oppRowOdd"]', '.opp-row-odd', '.odds-value', '[data-odds]'),
    betslip_suspended=('[data-atid="oppRowSuspended"]', '.suspended', '.is-suspended', '[data-suspended="true"]'),
    betslip_empty_markers=(
        '[data-atid="emptyTicket"]',
        '#js-ticketBuilder p[class*="TicketBuilderEmpty-styled__Text"]',
        '#js-ticketBuilder [class*="TicketBuilderEmpty"]',
        '.empty-ticket',
        '.betslip-empty',
    ),
    betslip_empty_texts=("Tiket je prázdny.", "Tiket je prázdny"),
    betslip_stake_input=('input[data-atid="txtAmountPaid"]',),
    betslip_count=('[data-atid="ticketCount"]',),
    betslip_remove_marker=('[data-atid="btnRemoveOpp"]', '[data-atid="ticketBuilderRemoveOppButton"]'),
    betslip_mobile_container=(),
    betslip_payout=(
        '[data-atid="txtPossibleWin"]',
        '[data-atid="potentialWin"]',
        '.potential-payout',
        '.betslip-payout',
    ),
    stake_cap_banner=(
        '[data-atid="stakeCapBanner"]',
        '[data-atid="maxStakeWarning"]',
        '[data-atid="limitBanner"]',
        '.stake-cap-banner',
        '.max-stake-banner',
        '[data-stake-cap]',
    ),
    open_ticket_row=(
        '[data-atid="openTicketRow"]',
        '[data-atid="ticketRow"]',
        '.open-ticket-row',
        '.open-ticket',
        '.ticket-row[data-ticket-id]',
    ),
    ticket_receipt=(
        '[data-atid="ticketReceipt"]',
        '.ticket-receipt',
        '[data-ticket-receipt]',
    ),
    storno_button=(
        '[data-atid="btnStorno"]',
        '[data-atid="stornoButton"]',
        '.storno-button',
        '.storno-btn',
        '[data-storno-button]',
    ),
    storno_countdown=(
        '[data-atid="stornoCountdown"]',
        '.storno-countdown',
        '[data-storno-countdown]',
    ),
    ledger_credit_row=(
        '[data-atid="ledgerCreditRow"]',
        '[data-atid="ledgerEntry"]',
        '.ledger-credit-row',
        '.ledger-entry',
        '[data-ledger-entry-id]',
    ),
    unsafe_action_selectors=UNSAFE_ACTION_SELECTORS["TipsportSK"],
    guest_markers=("Prihlásiť",),
    benign_403_subresources=("/imgproxy/",),
)

STAKE_SELECTORS = BookmakerSelectorSpec(
    bookmaker="Stake",
    domains=("stake.com",),
    default_probe_url="https://stake.com/sports",
    betslip_selector_status=SELECTOR_STATUS_VERIFIED_R18,
    provisional_selector_status=SELECTOR_STATUS_PROVISIONAL_PILOT,
    betslip_wrapper=('[data-testid="betslip-container"]', '[data-testid="betslip"]'),
    # Note: per AG-PREFILL-M7 (#13), [data-testid="betslip-odds-payout"] holds ODDS ONLY (never payout!).
    betslip_leg=(
        '[data-testid="betslip-bet"]',
        '[data-testid="betslip-item"]',
        '[data-testid="betslip-odds-payout"]',
    ),
    betslip_selection_id=('[data-selection-id]',),
    betslip_match=('[data-testid="betslip-bet-event"]', '[data-testid="betslip-match"]', '.event-name', '.match-name'),
    betslip_selection=('[data-testid="betslip-bet-selection"]', '[data-testid="betslip-outcome"]', '.selection-name'),
    betslip_odds=('[data-testid="betslip-odds-payout"]', '[data-testid="betslip-odds"]', '.odds-value', '[data-odds]'),
    betslip_suspended=('[data-testid="betslip-suspended"]', '.suspended', '.is-suspended', '[data-suspended="true"]'),
    betslip_empty_markers=('[data-testid="betslip-empty"]', '.betslip-empty'),
    betslip_empty_texts=("Your Bet Slip is Empty", "Bet Slip is Empty", "Bet slip is empty"),
    betslip_stake_input=('input[aria-label="Stake"][type="number"]', 'input[data-testid="betslip-stake-input"]'),
    betslip_count=('[data-testid="neo-betslip-count"]',),
    betslip_remove_marker=('[data-testid="betslip-bet-remove"]',),
    betslip_mobile_container=('[data-testid="neo-mobile-betslip"][aria-label="Bet Slip"]',),
    # Strictly separate from [data-testid="betslip-odds-payout"] (which is odds-only!).
    betslip_payout=(
        '[data-testid="betslip-potential-payout"]',
        '[data-testid="betslip-est-payout"]',
        '[data-testid="betslip-total-payout"]',
        '[data-testid="potential-payout"]',
        '.potential-payout',
        '.betslip-payout',
    ),
    stake_cap_banner=(
        '[data-testid="betslip-max-stake"]',
        '[data-testid="stake-cap-banner"]',
        '[data-testid="betslip-limit-banner"]',
        '.stake-cap-banner',
        '.max-stake-banner',
        '[data-stake-cap]',
    ),
    open_ticket_row=(
        '[data-testid="open-bet-row"]',
        '[data-testid="open-ticket-row"]',
        '[data-testid="my-bets-row"]',
        '.open-ticket-row',
        '.open-ticket',
        '.ticket-row[data-ticket-id]',
    ),
    ticket_receipt=(
        '[data-testid="bet-receipt"]',
        '[data-testid="ticket-receipt"]',
        '.ticket-receipt',
        '[data-ticket-receipt]',
    ),
    storno_button=(
        '[data-testid="storno-button"]',
        '[data-testid="cancel-bet"]',
        '.storno-button',
        '[data-storno-button]',
    ),
    storno_countdown=(
        '[data-testid="storno-countdown"]',
        '.storno-countdown',
        '[data-storno-countdown]',
    ),
    ledger_credit_row=(
        '[data-testid="ledger-credit-row"]',
        '[data-testid="transaction-row"]',
        '.ledger-credit-row',
        '.ledger-entry',
        '[data-ledger-entry-id]',
    ),
    unsafe_action_selectors=UNSAFE_ACTION_SELECTORS["Stake"],
    guest_markers=("Sign In",),
)

MONACOBET_SELECTORS = BookmakerSelectorSpec(
    bookmaker="MonacoBetSK",
    domains=("kurzy.monacobet.sk", "ibet-monaco.dualsoft.bet"),
    default_probe_url="https://kurzy.monacobet.sk/kurzy",
    betslip_selector_status=SELECTOR_STATUS_PROVISIONAL_PILOT,
    provisional_selector_status=SELECTOR_STATUS_PROVISIONAL_PILOT,
    betslip_wrapper=('[data-ds-betslip]', '[data-dualsoft-role="betslip"]', '.dualsoft-betslip', '.betslip-container'),
    betslip_leg=(
        '[data-ds-betslip-item]',
        '[data-dualsoft-role="betslip-item"]',
        '[data-dualsoft-role="betslip-leg"]',
        '.dualsoft-betslip-item',
        '.dualsoft-ticket-item',
        '.betslip-item',
        '.betslip-leg',
        '.ticket-item',
    ),
    betslip_selection_id=('[data-selection-id]', '[data-dualsoft-selection-id]'),
    betslip_match=(
        '[data-dualsoft-role="betslip-match"]',
        '[data-dualsoft-role="event-name"]',
        '.dualsoft-match',
        '.event-name',
        '.match-name',
    ),
    betslip_selection=(
        '[data-dualsoft-role="betslip-selection"]',
        '[data-dualsoft-role="selection-name"]',
        '.dualsoft-selection',
        '.selection-name',
    ),
    betslip_odds=(
        '[data-dualsoft-role="betslip-odds"]',
        '[data-dualsoft-role="selection-odds"]',
        '.dualsoft-odds',
        '.betslip-odds',
        '.odds-value',
        '[data-odds]',
    ),
    betslip_suspended=(
        '[data-dualsoft-role="selection-suspended"]',
        '.dualsoft-suspended',
        '.suspended',
        '[data-suspended="true"]',
    ),
    betslip_empty_markers=(
        '[data-ds-betslip-empty]',
        '[data-dualsoft-role="betslip-empty"]',
        '.dualsoft-betslip-empty',
        '.betslip-empty',
    ),
    betslip_empty_texts=(
        "Tiket je prázdny",
        "Váš tiket je prázdny",
        "Tiket neobsahuje žiadne stávky",
    ),
    betslip_stake_input=(
        '[data-ds-betslip] input[data-ds-stake-input]',
        'input[data-ds-stake-input]',
        'input[data-dualsoft-role="stake-input"]',
        'input.dualsoft-stake-input',
        'input[name="stake"]',
        '.betslip-stake input',
    ),
    betslip_count=('[data-dualsoft-role="betslip-count"]', '.dualsoft-betslip-count'),
    betslip_remove_marker=('[data-dualsoft-role="betslip-remove"]',),
    betslip_mobile_container=(),
    betslip_payout=(
        '[data-ds-betslip] [data-ds-potential-payout]',
        '[data-ds-potential-payout]',
        '[data-dualsoft-role="potential-payout"]',
        '.dualsoft-payout',
        '.potential-payout',
        '.betslip-payout',
    ),
    stake_cap_banner=(
        '[data-dualsoft-role="stake-cap-banner"]',
        '[data-dualsoft-role="max-stake-warning"]',
        '.dualsoft-stake-cap',
        '.stake-cap-banner',
        '.max-stake-banner',
        '[data-stake-cap]',
    ),
    open_ticket_row=(
        '[data-dualsoft-role="open-ticket-row"]',
        '[data-dualsoft-role="ticket-row"]',
        '.dualsoft-open-ticket',
        '.open-ticket-row',
        '.open-ticket',
        '.ticket-row[data-ticket-id]',
    ),
    ticket_receipt=(
        '[data-dualsoft-role="ticket-receipt"]',
        '.dualsoft-ticket-receipt',
        '.ticket-receipt',
        '[data-ticket-receipt]',
    ),
    storno_button=(
        '[data-dualsoft-role="storno-button"]',
        '.dualsoft-storno-btn',
        '.storno-button',
        '.storno-btn',
        '[data-storno-button]',
    ),
    storno_countdown=(
        '[data-dualsoft-role="storno-countdown"]',
        '.dualsoft-storno-countdown',
        '.storno-countdown',
        '[data-storno-countdown]',
    ),
    ledger_credit_row=(
        '[data-dualsoft-role="ledger-credit-row"]',
        '.dualsoft-ledger-row',
        '.ledger-credit-row',
        '.ledger-entry',
        '[data-ledger-entry-id]',
    ),
    unsafe_action_selectors=UNSAFE_ACTION_SELECTORS["MonacoBetSK"],
    requires_iframe=True,
    allowed_frame_origins=MONACOBET_ALLOWED_FRAME_ORIGINS,
)

BOOKMAKER_SELECTOR_SPECS: dict[str, BookmakerSelectorSpec] = {
    "FortunaSK": FORTUNA_SELECTORS,
    "NikeSK": NIKE_SELECTORS,
    "Tipos": TIPOS_SELECTORS,
    "Synottip": SYNOTTIP_SELECTORS,
    "TipsportSK": TIPSPORT_SELECTORS,
    "Stake": STAKE_SELECTORS,
    "MonacoBetSK": MONACOBET_SELECTORS,
}


def get_selector_spec(bookmaker: str) -> BookmakerSelectorSpec:
    """Return canonical ``BookmakerSelectorSpec`` for any supported bookmaker alias."""
    canonical = canonical_bookmaker(bookmaker)
    spec = BOOKMAKER_SELECTOR_SPECS.get(canonical)
    if spec is None:
        raise KeyError(f"Unsupported read-only bookmaker: {bookmaker!r} (canonical={canonical!r})")
    return spec


__all__ = [
    "BALANCE_DELTA_SELECTORS",
    "BOOKMAKER_SELECTOR_SPECS",
    "BookmakerSelectorSpec",
    "CANCELLATION_REF_SUBSELECTORS",
    "FORTUNA_SELECTORS",
    "LEDGER_AMOUNT_SUBSELECTORS",
    "LEDGER_DESCRIPTION_SUBSELECTORS",
    "LEDGER_ENTRY_ID_SUBSELECTORS",
    "LEDGER_TICKET_ID_SUBSELECTORS",
    "MONACOBET_ALLOWED_FRAME_ORIGINS",
    "MONACOBET_SELECTORS",
    "NIKE_SELECTORS",
    "SHARED_UNSAFE_ACTION_SELECTORS",
    "STAKE_SELECTORS",
    "SYNOTTIP_SELECTORS",
    "TICKET_ID_SUBSELECTORS",
    "TICKET_MATCH_SUBSELECTORS",
    "TICKET_ODDS_SUBSELECTORS",
    "TICKET_PAYOUT_SUBSELECTORS",
    "TICKET_PLACED_AT_SUBSELECTORS",
    "TICKET_SELECTION_SUBSELECTORS",
    "TICKET_STAKE_SUBSELECTORS",
    "TICKET_STATUS_SUBSELECTORS",
    "TIPOS_SELECTORS",
    "TIPSPORT_SELECTORS",
    "UNSAFE_ACTION_SELECTORS",
    "UNSAFE_ACTION_TEXT_PATTERNS",
    "get_selector_spec",
]
