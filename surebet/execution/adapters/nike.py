"""Active browser execution adapter for NikeSK (R16 Rank 2 — 5 min / 300s online storno).

Selector provenance (bound to ``/tmp/ag-main-r21-logged-in-dom.md``, 2026-12-16 live
read-only DOM capture on ``proxmox2``, plus verified R18 ``tools/prefill.js``):
- **Verified live R21:** Header & guest markers (``header[data-atid="header-container"]``,
  ``button[data-atid="header-login-button"]``, ``button[data-atid="registracia"]``,
  ``div[data-atid="tiket-header-ico-nonregistered"]``,
  ``div[class*="guestTicketsEmptyState"]`` on ``/moje-tikety``), match odds buttons
  (``[data-atid="bet-group-view"]``, ``[data-atid="bets-opponents"]``,
  ``[data-atid="bet-info-time"]``, ``a[data-atid="n1-bet-box"]``, locked
  ``[data-atid="n1-bet-box-locked"]``, ``[data-atid="n1-bet-odd"]``, ``.bet-left``),
  betslip shell (``button[data-atid="tiket-tab-right-column"]``, ``.te-empty``,
  ``.te-empty-text``, ``div#TeStickySubmit.ticket-editor-sticky``), and
  ``/moje-tikety`` filter tabs (``button[data-atid="nav-my-tickets-btn-*"]``).
- **Verified R18:** Betslip leg/stake/payout/submit (``[data-atid="te-slip"]``,
  ``[data-atid="ts-pick-view"]``, ``[data-atid="te-slip-count"]``,
  ``[data-atid="ts-pick-remove"]``, ``input[data-atid="te-simple-stake-input"]``,
  ``[data-atid="te-simple-possible-win"]``, ``[data-atid="te-submit"]``).
- **Provisional (not yet observed authenticated — fail-closed ``DOM_SELECTOR_MISSING`` / ``STORNO_FAILED``):**
  Inner authenticated user/balance header widget, open ticket row internals, post-submit
  receipt modal, storno trigger/confirm/countdown, and ledger credit rows.
"""
from __future__ import annotations

import re
from types import MappingProxyType
from typing import Any, Optional

from ..readers.models import parse_eur_cents, parse_odds_decimal, sanitize_text
from ..readers.selectors import UNSAFE_ACTION_SELECTORS
from .base import (
    ActiveSelectorMap,
    BaseBrowserExecutionAdapter,
    SELECTOR_STATUS_HYBRID_LIVE_R21,
    _extract_odds_from_text,
    _first_element_text,
    _is_unsafe_control,
    _norm_ci,
    _norm_text,
)
from .driver import BrowserElement

NIKE_STORNO_WINDOW_SECONDS: int = 300
NIKE_TICKETS_URL: str = "/moje-tikety"
NIKE_HEADER_CONTAINER: str = 'header[data-atid="header-container"]'
NIKE_STICKY_SUBMIT_CONTAINER: str = "div#TeStickySubmit.ticket-editor-sticky"
NIKE_TICKET_TAB_SELECTOR: str = 'button[data-atid="tiket-tab-right-column"]'
NIKE_LOCKED_BET_BOX_SELECTOR: str = '[data-atid="n1-bet-box-locked"]'
NIKE_MY_TICKETS_FILTER_TABS = MappingProxyType(
    {
        "all": 'button[data-atid="nav-my-tickets-btn-all"]',
        "onsale": 'button[data-atid="nav-my-tickets-btn-onsale"]',
        "prematch": 'button[data-atid="nav-my-tickets-btn-prematch"]',
        "hybrid": 'button[data-atid="nav-my-tickets-btn-hybrid"]',
        "live": 'button[data-atid="nav-my-tickets-btn-live"]',
        "virtual": 'button[data-atid="nav-my-tickets-btn-virtual"]',
        "saved": 'button[data-atid="nav-my-tickets-btn-saved"]',
        "ticket_check": 'button[data-atid="nav-my-tickets-btn-ticket-check"]',
    }
)

_NIKE_STORNO_LABEL_RE = re.compile(r"^\s*(?:storno(?:va[tť])?|zru[sš]i[tť]\s+tiket)\b", re.IGNORECASE)

NIKE_SELECTOR_PROVENANCE = MappingProxyType(
    {
        "header_and_logged_out_indicators": "verified_live_r21",
        "selection_candidates_and_locked": "verified_live_r21",
        "betslip_empty_and_sticky_submit": "verified_live_r21",
        "betslip_core": "verified_r18",
        "tickets_nav_and_filter_tabs": "verified_live_r21",
        "logged_in_inner_widget": "verified_live_r21_2",
        "balance_display": "verified_live_r21_2",
        "ticket_receipt": "provisional_unobserved_authenticated",
        "open_ticket_row": "provisional_unobserved_authenticated",
        "storno_controls": "provisional_unobserved_authenticated",
        "ledger_credit_row": "provisional_unobserved_authenticated",
    }
)

NIKE_ACTIVE_SELECTORS = ActiveSelectorMap(
    bookmaker="NikeSK",
    selector_status=SELECTOR_STATUS_HYBRID_LIVE_R21,
    dom_source="/tmp/ag-main-r21-logged-in-dom.md + R21.2 live logged-in proxmox2 capture + verified_r18 tools/prefill.js",
    default_tickets_url=NIKE_TICKETS_URL,
    default_ledger_url="/moj-ucet/transakcie",
    # Session health — verified live R21.2 header infobox + overridable fallbacks
    logged_in_indicators=(
        '[data-atid="infobox-username"]',
        '[data-atid="infobox-deposit-value"]',
        '[data-atid="infobox-avatar"]',
        '[data-atid="infobox-deposit"]',
        '[data-atid="header-user"]',
        '[data-atid="user-balance"]',
        '[data-atid="account-balance"]',
        '[data-atid="user-menu"]',
        '[data-atid="logout-btn"]',
        '[data-logged-in="true"]',
    ),
    balance_display=(
        '[data-atid="infobox-deposit-value"]',
        '[data-atid="infobox-deposit"]',
        ".infobox-user-wallet .infobox-value",
        '[data-atid="user-balance"]',
        '[data-atid="account-balance"]',
        '[data-atid="header-balance"]',
        ".user-balance",
        ".account-balance",
    ),
    # Verified live R21 guest/logged-out markers (FAIL CLOSED if ANY visible!)
    logged_out_indicators=(
        'button[data-atid="header-login-button"]',
        'button[data-atid="registracia"]',
        'div[data-atid="tiket-header-ico-nonregistered"]',
        'div[class*="guestTicketsEmptyState"]',
        '[data-atid="login-btn"]',
        '[data-atid="header-login"]',
        '[data-atid="login-form"]',
    ),
    guest_text_markers=("Prihlásiť sa",),
    # Match offer selection (verified live R21 + R18 tools/prefill.js)
    selection_candidates=(
        '[data-game-state="PREMATCH"] a[data-atid="n1-bet-box"]',
        'a[data-atid="n1-bet-box"]',
        '[data-atid="n1-bet-box"]',
    ),
    selection_label_subselectors=(
        ".bet-left",
        '[data-atid="n1-bet-name"]',
        ".selection-name",
    ),
    selection_odds_subselectors=(
        '[data-atid="n1-bet-odd"]',
        ".odds-value",
    ),
    market_container_selectors=(
        '[data-game-state="PREMATCH"]',
        '[data-atid="bet-group-view"]',
        '[data-atid="market-row"]',
        "section[data-market]",
    ),
    market_heading_subselectors=(
        '[data-atid="market-name"]',
        ".bet-group-title",
        "h2",
        "h3",
    ),
    # Betslip (verified live R21 empty & sticky submit + R18 core selectors)
    betslip_wrapper=('[data-atid="te-slip"]', ".te-betslip"),
    betslip_leg=('[data-atid="ts-pick-view"]',),
    betslip_selection_id=("[data-selection-id]",),
    betslip_match=(
        '[data-atid="ts-pick-match"]',
        '[data-atid="ts-pick-event"]',
        ".pick-match",
        ".event-name",
    ),
    betslip_selection=(
        '[data-atid="ts-pick-selection"]',
        '[data-atid="ts-pick-tip"]',
        ".pick-selection",
        ".selection-name",
    ),
    betslip_odds=(
        '[data-atid="te-pick-odds"]',
        '[data-atid="ts-pick-odd"]',
        '[data-atid="te-submit-odds"]',
        '[data-atid="n1-bet-odd"]',
        ".pick-odd",
        ".odds-value",
        "[data-odds]",
    ),
    betslip_suspended=(
        '[data-atid="ts-pick-suspended"]',
        '[data-atid="n1-bet-box-locked"]',
        ".suspended",
        ".is-suspended",
        '[data-suspended="true"]',
    ),
    betslip_empty_markers=(".te-empty .te-empty-text", ".te-empty", '[data-atid="te-empty"]'),
    betslip_empty_texts=("Váš tiket je prázdny",),
    betslip_count=('[data-atid="te-slip-count"]',),
    betslip_remove_marker=('[data-atid="te-pick-close-button"]', '[data-atid="ts-pick-remove"]'),
    betslip_clear_button=('[data-atid="te-clear-button"]', '[data-atid="te-pick-close-button"]', '[data-atid="te-clear-slip"]', '[data-atid="ts-clear-all"]'),
    betslip_stake_input=('input[data-atid="te-simple-stake-input"]',),
    betslip_payout=(
        '[data-atid="te-submit-win"]',
        '[data-atid="te-simple-possible-win"]',
        '[data-atid="te-simple-payout"]',
        '[data-atid="te-potential-win"]',
        ".potential-payout",
        ".betslip-payout",
    ),
    stake_cap_banner=(
        '[data-atid="te-stake-cap"]',
        '[data-atid="stake-cap-banner"]',
        '[data-atid="te-limit-banner"]',
        ".stake-cap-banner",
        ".max-stake-banner",
        "[data-stake-cap]",
    ),
    submit_button=(
        'div#TeStickySubmit [data-atid="te-submit-button"]',
        '[data-atid="te-submit-button"]',
        'div#TeStickySubmit [data-atid="te-submit"]',
        '[data-atid="te-submit"]',
    ),
    # Post-submit receipt & rejection (provisional authenticated)
    ticket_receipt=(
        '[data-atid="ticket-receipt"]',
        '[data-atid="te-receipt"]',
        ".ticket-receipt",
        "[data-ticket-receipt]",
    ),
    submit_error_banner=(
        '[data-atid="te-error"]',
        '[data-atid="submit-error"]',
        ".te-error",
        '[role="alert"][data-error]',
    ),
    # Open tickets (/moje-tikety verified live R21 + provisional authenticated rows/storno)
    open_tickets_nav=(
        'a[href="/moje-tikety"]',
        'button[data-atid="nav-my-tickets-btn-all"]',
        '[data-atid="my-tickets-link"]',
        '[data-atid="nav-my-tickets"]',
        'a[href*="moje-tikety"]',
        'a[href*="tiket"]',
    ),
    open_ticket_row=(
        '[data-atid="open-ticket-row"]',
        '[data-atid="ticket-row"]',
        '[data-atid="my-ticket-item"]',
        ".open-ticket-row",
        ".open-ticket",
        ".ticket-row[data-ticket-id]",
    ),
    storno_button=(
        '[data-atid="ticket-storno-btn"]',
        '[data-atid="storno-button"]',
        '[data-atid="btn-storno"]',
        ".storno-button",
        ".storno-btn",
        "[data-storno-button]",
    ),
    storno_confirm_button=(
        '[data-atid="confirm-storno"]',
        '[data-atid="storno-confirm"]',
        "[data-confirm-storno]",
    ),
    storno_countdown=(
        '[data-atid="ticket-storno-countdown"]',
        '[data-atid="storno-countdown"]',
        ".storno-countdown",
        "[data-storno-countdown]",
    ),
    storno_error_banner=(
        '[data-atid="storno-error"]',
        ".storno-error",
    ),
    # Ledger / transactions (provisional authenticated)
    ledger_nav=(
        '[data-atid="ledger-link"]',
        '[data-atid="transactions-link"]',
        'a[href*="transakc"]',
        'a[href*="ledger"]',
    ),
    ledger_credit_row=(
        '[data-atid="ledger-credit-row"]',
        '[data-atid="ledger-entry"]',
        ".ledger-credit-row",
        ".ledger-entry",
        "[data-ledger-entry-id]",
    ),
    unsafe_action_selectors=UNSAFE_ACTION_SELECTORS["NikeSK"],
    selector_provenance=NIKE_SELECTOR_PROVENANCE,
)


class NikeSKAdapter(BaseBrowserExecutionAdapter):
    """Active browser execution adapter for NikeSK (300s / 5 min online storno)."""

    BOOKMAKER = "NikeSK"

    def _default_selector_map(self) -> ActiveSelectorMap:
        return NIKE_ACTIVE_SELECTORS

    def _detect_bookmaker_logged_out(self, body_raw: str) -> Optional[str]:
        del body_raw
        for sel in (
            'button[data-atid="header-login-button"]',
            'button[data-atid="registracia"]',
            'div[data-atid="tiket-header-ico-nonregistered"]',
            'div[class*="guestTicketsEmptyState"]',
            ".empty-state._guestTicketsEmptyState_mhk1k_104",
        ):
            if any(el.is_visible() for el in self._driver.query_all(sel)):
                return f"nike_guest_marker:{sel}"
        return None

    def _read_logged_in_and_balance(self) -> tuple[bool, Optional[int], Optional[str], Optional[str]]:
        """Verify POSITIVE NikeSK logged-in evidence, scoping through ``NIKE_HEADER_CONTAINER`` first."""
        headers = self._driver.query_all(NIKE_HEADER_CONTAINER)
        if headers:
            vis_headers = [h for h in headers if h.is_visible()]
            if not vis_headers:
                # Header container exists in DOM but is hidden -> fail closed!
                return False, None, None, None

            matched_sel: Optional[str] = None
            balance_minor: Optional[int] = None
            balance_text: Optional[str] = None
            balance_sel: Optional[str] = None

            for header_el in vis_headers:
                if (header_el.get_attribute("data-logged-in") or "").strip().lower() == "true":
                    matched_sel = f'{NIKE_HEADER_CONTAINER}[data-logged-in="true"]'
                    break
                for sel in self._selectors.logged_in_indicators:
                    if any(el.is_visible() for el in header_el.query_all(sel)):
                        matched_sel = f"{NIKE_HEADER_CONTAINER} {sel}"
                        break
                if matched_sel is not None:
                    break

            for header_el in vis_headers:
                for sel in self._selectors.balance_display:
                    vis = [el for el in header_el.query_all(sel) if el.is_visible()]
                    if not vis:
                        continue
                    txt = _norm_text(vis[0].inner_text())
                    if txt:
                        parsed = parse_eur_cents(txt)
                        if parsed is not None:
                            balance_minor = parsed
                            balance_text = sanitize_text(txt)
                            balance_sel = f"{NIKE_HEADER_CONTAINER} {sel}"
                            break
                if balance_minor is not None:
                    break

            if matched_sel is not None or balance_minor is not None:
                if balance_minor is None:
                    # Fallback read for display-only balance if rendered outside header children.
                    _in, bal_m, bal_t, _bsel = super()._read_logged_in_and_balance()
                    balance_minor = bal_m
                    balance_text = bal_t
                return True, balance_minor, balance_text, (matched_sel or balance_sel)

        return super()._read_logged_in_and_balance()

    def _is_selection_locked(
        self,
        *,
        market: str,
        selection: str,
        selection_id: Optional[str] = None,
        market_id: Optional[str] = None,
    ) -> bool:
        """Detect verified live R21 ``[data-atid="n1-bet-box-locked"]`` suspended/locked boxes."""
        for locked in self._driver.query_all(NIKE_LOCKED_BET_BOX_SELECTOR):
            if not locked.is_visible():
                continue
            if self._selection_matches_target(
                locked,
                market=market,
                selection=selection,
                selection_id=selection_id,
                market_id=market_id,
            ):
                return True
        return False

    def _find_scoped_storno_button(self, ticket_row: BrowserElement) -> tuple[Optional[str], list[BrowserElement]]:
        sel, btns = super()._find_scoped_storno_button(ticket_row)
        if btns:
            return sel, btns
        text_matches: list[BrowserElement] = []
        for el in ticket_row.query_all("button"):
            if not el.is_visible():
                continue
            label = _norm_text(el.inner_text())
            aria = _norm_text(el.get_attribute("aria-label"))
            if (label and _NIKE_STORNO_LABEL_RE.match(label)) or (aria and _NIKE_STORNO_LABEL_RE.match(aria)):
                text_matches.append(el)
        if text_matches:
            return "button[text~=Storno]", text_matches
        return None, []

    def _find_selection_candidates(
        self,
        *,
        market: str,
        selection: str,
        selection_id: Optional[str] = None,
        market_id: Optional[str] = None,
        event_name: Optional[str] = None,
    ) -> tuple[Optional[str], list[BrowserElement]]:
        # Support NikeSK's verified R18/R21 [data-game-state="PREMATCH"] row with title "<Market> | Bet ID: <market_id>".
        target_mkt = _norm_ci(market)
        target_sel = _norm_ci(selection)
        prematch_rows = self._driver.query_all('[data-game-state="PREMATCH"]')
        if prematch_rows:
            matched: list[BrowserElement] = []
            seen_nodes: set[Any] = set()
            for row in prematch_rows:
                if not row.is_visible():
                    continue
                row_title = _norm_text(row.get_attribute("title"))
                row_mkt_attr = _norm_ci(row.get_attribute("data-market") or row.get_attribute("data-market-name"))
                heading = _norm_ci(_first_element_text(row, self._selectors.market_heading_subselectors))
                market_id_matched = False
                if market_id and row_title:
                    bet_id_re = re.compile(rf"\bBet ID:\s*{re.escape(market_id)}(?![A-Za-z0-9_-])")
                    if bet_id_re.search(row_title) is None:
                        continue
                    market_id_matched = True
                market_ok = market_id_matched
                if not market_ok:
                    if not target_mkt:
                        market_ok = True
                    elif row_mkt_attr == target_mkt or heading == target_mkt:
                        market_ok = True
                    elif row_title and _norm_ci(row_title).startswith(f"{target_mkt} | "):
                        market_ok = True
                if not market_ok:
                    continue

                boxes = row.query_all('a[data-atid="n1-bet-box"]')
                if not boxes:
                    boxes = row.query_all('[data-atid="n1-bet-box"]')
                for box in boxes:
                    if not box.is_visible() or _is_unsafe_control(box):
                        continue
                    box_key = getattr(box, "_node_id", None)
                    if box_key is not None and box_key in seen_nodes:
                        continue
                    if selection_id:
                        box_sid = box.get_attribute("data-selection-id") or box.get_attribute("data-id")
                        if box_sid and box_sid.strip() == selection_id.strip():
                            matched.append(box)
                            if box_key is not None:
                                seen_nodes.add(box_key)
                            continue
                        if box_sid and box_sid.strip() != selection_id.strip():
                            continue
                    lbl = _first_element_text(box, self._selectors.selection_label_subselectors)
                    if lbl and _norm_ci(lbl) == target_sel:
                        matched.append(box)
                        if box_key is not None:
                            seen_nodes.add(box_key)
                    elif self._selection_matches_target(
                        box,
                        market=market,
                        selection=selection,
                        selection_id=selection_id,
                        market_id=market_id,
                    ):
                        matched.append(box)
                        if box_key is not None:
                            seen_nodes.add(box_key)
            if matched:
                return '[data-game-state="PREMATCH"] a[data-atid="n1-bet-box"]', matched

        return super()._find_selection_candidates(
            market=market,
            selection=selection,
            selection_id=selection_id,
            market_id=market_id,
            event_name=event_name,
        )

    def _read_betslip_leg_info(self, leg_el: BrowserElement) -> dict[str, Any]:
        info = super()._read_betslip_leg_info(leg_el)
        lines = [ln.strip() for ln in leg_el.inner_text().splitlines() if ln.strip()]
        if info["live_odds"] is None and lines:
            info["live_odds"] = _extract_odds_from_text("\n".join(lines))
        if not info["match_text"] and lines:
            info["match_text"] = lines[0]
        if not info["selection_text"] and len(lines) >= 2:
            info["selection_text"] = lines[1]
        if not info["selection_id"]:
            raw_id = leg_el.get_attribute("id") or ""
            if raw_id.startswith("te-pick-simple-"):
                info["selection_id"] = raw_id
        return info

    def _read_candidate_odds(self, el: BrowserElement) -> Optional[Any]:
        odd_txt = _first_element_text(el, ('[data-atid="n1-bet-odd"]',))
        if odd_txt:
            parsed = parse_odds_decimal(odd_txt)
            if parsed is not None:
                return parsed
        return super()._read_candidate_odds(el)


__all__ = [
    "NIKE_ACTIVE_SELECTORS",
    "NIKE_HEADER_CONTAINER",
    "NIKE_LOCKED_BET_BOX_SELECTOR",
    "NIKE_MY_TICKETS_FILTER_TABS",
    "NIKE_SELECTOR_PROVENANCE",
    "NIKE_STICKY_SUBMIT_CONTAINER",
    "NIKE_STORNO_WINDOW_SECONDS",
    "NIKE_TICKETS_URL",
    "NIKE_TICKET_TAB_SELECTOR",
    "NikeSKAdapter",
]
