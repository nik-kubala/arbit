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
from dataclasses import replace
from types import MappingProxyType
from typing import Any, Optional
from urllib.parse import urlsplit

from ...session_balance import read_session_balance
from ..readers.models import parse_countdown_seconds, parse_odds_decimal, sanitize_text
from ..readers.selectors import UNSAFE_ACTION_SELECTORS
from .base import (
    ActiveSelectorMap,
    AnomalyCode,
    SessionHealthStatus,
    BaseBrowserExecutionAdapter,
    SELECTOR_STATUS_HYBRID_LIVE_R21,
    _extract_odds_from_text,
    _first_element_text,
    _is_unsafe_control,
    _norm_ci,
    _norm_text,
    _pick_attributes,
)
from .submit_evidence import with_submit_evidence
from .driver import (
    ActiveCdpElement,
    ActiveCdpPageDriver,
    BrowserDriverError,
    BrowserElement,
    PlaywrightElement,
    PlaywrightPageDriver,
)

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

_NIKE_STORNO_LABEL_RE = re.compile(r"storno(?: tiketu|va[tť](?: tiket)?)?|zru[sš]i[tť] tiket", re.IGNORECASE)
_COOKIE_DENY = '#cookie-veil.cookie-veil > .cookie-box > button.uc-deny-button[type="button"]:not([form]):not(form *)'
_PREMATCH = '[data-game-state="PREMATCH"]'
_NESTED_MARKET = '[data-game-state], [title*="Bet ID:" i]'
_NIKE_MATCH_PATH_RE = re.compile(r"^/tipovanie/zapas/([0-9]+)(?:/|$)")


def _parse_nike_match_url(raw: Any) -> Optional[tuple[str, str]]:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    parts = urlsplit(text)
    host = (parts.hostname or "").lower()
    if parts.scheme.lower() != "https" or not host or parts.username or parts.password:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    if port not in (None, 443):
        return None
    match = _NIKE_MATCH_PATH_RE.match(parts.path)
    if not match:
        return None
    return host, match.group(1)


def _nike_url_matches(requested_url: Optional[str], current_url: Optional[str]) -> bool:
    if not requested_url:
        return True
    req = _parse_nike_match_url(requested_url)
    if req is None:
        return True
    cur = _parse_nike_match_url(current_url)
    return cur is not None and cur == req


def _title_teams_match(text: str, event_name: Optional[str]) -> bool:
    if not event_name:
        return True
    teams = [t.strip() for t in re.split(r" (?:-|–|—|vs\.?) ", _norm_ci(event_name)) if t.strip()]
    if len(teams) != 2:
        return True
    home, away = teams
    norm_text = _norm_ci(text)
    has_vs = re.search(r"\bvs\.?\b", norm_text) is not None
    has_home = re.search(rf"(?<!\w){re.escape(home)}(?!\w)", norm_text) is not None
    has_away = re.search(rf"(?<!\w){re.escape(away)}(?!\w)", norm_text) is not None
    if not has_vs and not (has_home and has_away):
        return True
    pair_re = re.compile(rf"(?<!\w){re.escape(home)}\s*(?:-|–|—|vs\.?)\s*{re.escape(away)}(?!\w)")
    return pair_re.search(norm_text) is not None


_MATCH_DOUBLE = {"52": "1x", "51": "12", "53": "x2"}


def _native_bet(market_id, market, selection_id, selection):
    # Ingestion splits one native bet into winner and /double; the ticket uses the parent ID.
    if not isinstance(market_id, str) or not re.fullmatch(r"[0-9]+(?:/double)?", market_id):
        return None
    if not isinstance(selection_id, str) or not re.fullmatch(r"[0-9]+", selection_id):
        return None
    if market_id.endswith("/double"):
        if _norm_ci(market) != "zápas – dvojtip" or _MATCH_DOUBLE.get(selection_id) != _norm_ci(selection):
            return None
        return market_id.removesuffix("/double"), "zápas"
    return market_id, _norm_ci(market)


def _bet_rows(bet_id):
    # CSS escape for a literal LF. Keep the end boundary for both portal formats.
    return (f'{_PREMATCH}:is([title$="Bet ID: {bet_id}"],'
            rf'[title$="Bet ID: {bet_id}\a tvrdý povrch"])')


def _title_matches(row, title, market_id, market, event_name, requested_url=None):
    parts = title.split("|")
    if title.casefold().count("bet id:") != 1:
        return False
    tail = parts[-1].strip()
    if tail != f"Bet ID: {market_id}":
        fixture = _parse_nike_match_url(requested_url)
        if (tail != f"Bet ID: {market_id}\ntvrdý povrch" or len(parts) != 6 or not fixture
                or parts[1].strip() != f"ID: {fixture[1]}" or not parts[2].strip().startswith("Tenis ")):
            return False
    if len(parts) == 1:
        # Legacy titles carry only the ID. Require the complete visible heading too.
        heading, sep, _ = row.inner_text().partition("|")
        return bool(sep) and _norm_ci(heading) == market and _title_teams_match(heading, event_name)
    if len(parts) == 2:
        return _norm_ci(parts[0]) == market and _title_teams_match(parts[0], event_name)
    if len(parts) != 6:
        return False
    # In the portal title the fourth field is two lines: event, then complete market.
    lines = parts[3].strip().splitlines()
    teams = re.split(r" (?:-|–|—|vs\.?) ", _norm_ci(event_name))
    return (len(lines) == 2 and len(teams) == 2 and all(teams)
            and _norm_ci(lines[0]) == " vs ".join(teams) and _norm_ci(lines[1]) == market)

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
        '.empty-state._guestTicketsEmptyState_mhk1k_104',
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
    betslip_wrapper=(".infocentre-ticket", '[data-atid="te-slip"]', ".te-betslip"),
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
    # Use the configured URLs, never a generic navigation button without a hit check.
    open_tickets_nav=(),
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
    ledger_nav=(),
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
    _submit_label_shows_stake = True
    submit_leg = with_submit_evidence(BaseBrowserExecutionAdapter.submit_leg)

    def _odds_policy(self) -> Optional[str]:
        # No verified NikeSK control proves lower odds are refused. Base
        # interprets "" as unreadable and None as an inapplicable choice.
        # Neither a browser nor a supervised submit may take the latter path.
        if (getattr(self, "_submit_trace", None) is not None
                or isinstance(self._driver, (ActiveCdpPageDriver, PlaywrightPageDriver))):
            return ""
        # Legacy untraced drivers: even an apparent safe label is only a veto.
        try:
            _, slips = self._query_visible(self._selectors.betslip_wrapper)
            if len(slips) != 1:
                return ""
            text = slips[0].inner_text()
            if type(text) is not str or not text.strip() or re.search(r"\b(?:kurz\w*|odds)\b", text, re.I):
                return ""
        except (BrowserDriverError, TimeoutError):
            return ""
        return None

    def _default_selector_map(self) -> ActiveSelectorMap:
        return NIKE_ACTIVE_SELECTORS

    def _detect_2fa_challenge(self, body_low: str) -> Optional[str]:
        if any(el.is_visible() for el in self._driver.query_all(
            'input[name="otp" i], input[name="smsCode" i], input[autocomplete~="one-time-code"]'
        )):
            return "2fa_selector:nike_code"
        return super()._detect_2fa_challenge(body_low)

    def _prepare_click_target(self, el: BrowserElement) -> tuple[Optional[tuple[int, int]], Optional[str]]:
        if isinstance(el, (ActiveCdpElement, PlaywrightElement)) and not callable(getattr(el, "assert_hit_target", None)):
            return None, "hit_target_unverifiable"
        return super()._prepare_click_target(el)

    _opening_match = False
    _market_seen = True
    _pick_evidence = None
    _requested_match_url: Optional[str] = None

    def _url_matches_requested(self) -> bool:
        return _nike_url_matches(self._requested_match_url, self._driver.url)

    def prepare_leg(self, *args, **kwargs):
        self._opening_match = True
        req_url = args[0] if args else kwargs.get("match_url")
        prev_url = self._requested_match_url
        self._requested_match_url = req_url if isinstance(req_url, str) and req_url else None
        try:
            return super().prepare_leg(*args, **kwargs)
        finally:
            self._requested_match_url = prev_url
            self._opening_match = False
            self._pick_evidence = None

    def recheck_prepared_leg(self, prepared, *args, **kwargs):
        req_url = getattr(prepared, "match_url", None)
        prev_url = self._requested_match_url
        self._requested_match_url = req_url if isinstance(req_url, str) and req_url else None
        try:
            return super().recheck_prepared_leg(prepared, *args, **kwargs)
        finally:
            self._requested_match_url = prev_url

    def check_session_health(self, **kwargs):
        health = super().check_session_health(**kwargs)
        if not self._opening_match or kwargs.get("response_meta") is None or not health.healthy:
            return health
        self._opening_match = False
        banners = [el for el in self._driver.query_all("#cookie-veil") if el.is_visible()]
        if not banners:
            return health
        buttons = [el for el in self._driver.query_all(_COOKIE_DENY) if el.is_visible()]
        before = xy = None
        if len(banners) == len(buttons) == 1:
            before, xy = self._click_refusal(buttons[0], audit=kwargs.get("audit") is not None)
        seq = self._record_audit(audit=kwargs.get("audit"), leg=kwargs.get("leg"), state="COOKIE_OVERLAY",
                                 action="open_match", selector=_COOKIE_DENY, click_xy=xy,
                                 before_screenshot=before, mark_click=bool(xy),
                                 after_screenshot=self._safe_screenshot() if before is not None else None,
                                 outcome="cookie_refused" if xy else "cookie_blocked")
        # Return the new session to prepare_leg before checking balance or touching a pick.
        current = super().check_session_health(**{**kwargs, "response_meta": None, "observed_at": None})
        if not current.healthy or (xy and not any(b.is_visible() for b in self._driver.query_all("#cookie-veil"))):
            return current
        return replace(current, healthy=False, status=SessionHealthStatus.NEEDS_ATTENTION,
                       needs_attention=True, attention_reason="cookie_blocked", detail="cookie_blocked",
                       anomaly_code=AnomalyCode.DOM_SELECTOR_MISSING, audit_step_seq=seq)

    def _click_refusal(self, button, *, audit):
        if not isinstance(button, (PlaywrightElement, ActiveCdpElement)):
            return None, None
        before = None
        try:
            # The driver binds its proof to this wrapper, including across the audit screenshot.
            xy, error = self._prepare_click_target(button)
            if (error or xy is None or _norm_text(button.inner_text()) != "Len nevyhnutné"
                    or _norm_text(button.get_attribute("aria-label")) not in ("", "Len nevyhnutné")
                    or _is_unsafe_control(button)):
                return None, None
            if audit:
                before = self._safe_screenshot()
                if not before:
                    return None, None
            button.click(timeout_ms=500)
            return before, xy
        except (BrowserDriverError, TimeoutError):
            return before, None

    def _read_logged_in_and_balance(self) -> tuple[bool, Optional[int], Optional[str], Optional[str]]:
        """Verify POSITIVE NikeSK logged-in evidence, scoping through ``NIKE_HEADER_CONTAINER`` first."""
        headers = self._driver.query_all(NIKE_HEADER_CONTAINER)
        if headers:
            vis_headers = [h for h in headers if h.is_visible()]
            if len(vis_headers) != 1:
                # Do not combine identity and balance from different headers.
                return False, None, None, None

            header = vis_headers[0]
            if (header.get_attribute("data-logged-in") or "").strip().lower() == "false":
                return False, None, None, None
            amount, text, sel = read_session_balance(header.query_all, self._selectors.balance_display, scope=header)
            if amount is not None:
                return True, amount, sanitize_text(_norm_text(text)), f"{NIKE_HEADER_CONTAINER} {sel}"
            if (header.get_attribute("data-logged-in") or "").strip().lower() == "true":
                return True, None, None, f'{NIKE_HEADER_CONTAINER}[data-logged-in="true"]'
            sel, users = self._query_visible(self._selectors.logged_in_indicators, container=header)
            if len(users) == 1:
                return True, None, None, f"{NIKE_HEADER_CONTAINER} {sel}"
            return False, None, None, None

        return super()._read_logged_in_and_balance()

    def _locate_stake_input(self) -> tuple[Optional[str], Optional[BrowserElement], Optional[str]]:
        sel, field, error = super()._locate_stake_input()
        if field is not None:
            field_type, readonly = _pick_attributes(field, "type", "readonly")
            if (field_type or "text").lower() not in ("text", "number", "tel") or readonly is not None:
                return sel, None, "unsafe_stake_input"
        return sel, field, error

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
        selectors = self._selectors
        clocks, controls = selectors.storno_countdown, selectors.storno_button
        if isinstance(ticket_row, (PlaywrightElement, ActiveCdpElement)):
            # One query per group detects duplicates even across different selectors.
            clocks = (", ".join(clocks),)
            controls = (f"button:is({', '.join(controls)})",)
        _, timers = self._query_visible(clocks, container=ticket_row)
        if len(timers) != 1:
            return None, []
        remaining = parse_countdown_seconds(timers[0].inner_text())
        if remaining is None or not 0 < remaining <= NIKE_STORNO_WINDOW_SECONDS:
            return None, []
        sel, buttons = self._query_visible(controls, container=ticket_row)
        if len(buttons) != 1:
            return sel, buttons
        button = buttons[0]
        label = _norm_text(button.inner_text())
        aria = _norm_text(button.get_attribute("aria-label"))
        if (not _NIKE_STORNO_LABEL_RE.fullmatch(label)
                or (aria and not _NIKE_STORNO_LABEL_RE.fullmatch(aria))
                or (button.get_attribute("type") or "").lower() != "button"
                or button.get_attribute("data-harness-trap") is not None
                or button.get_attribute("data-unsafe-action") is not None):
            return None, []
        return sel, buttons

    def _audit_market_selectors(self, market, market_id, selection_id):
        if market_id and re.fullmatch(r"[0-9]+(?:/double)?", market_id):
            rows = _bet_rows(market_id.removesuffix("/double"))
            return (rows + f":not(:has({_NESTED_MARKET}))", rows)
        return ()

    def _open_match_section(self, row_selector):
        # Never toggle a period by its position, or use a tab/submit control as an accordion.
        unsafe = ",".join(self._selectors.unsafe_action_selectors)
        selector = ('.market-accordion > button.market-accordion-btn[aria-expanded="false"]'
                    f':not([form], form *, {unsafe}):not(:has({unsafe}))')
        buttons = [el for el in self._driver.query_all(selector)
                   if el.is_visible() and _norm_ci(el.inner_text()) == "zápas"]
        if len(buttons) != 1 or _is_unsafe_control(buttons[0]):
            return []
        button = buttons[0]
        xy, error = self._prepare_click_target(button)
        if (error or not xy or not self._url_matches_requested() or _is_unsafe_control(button)
                or _norm_ci(button.inner_text()) != "zápas" or button.get_attribute("aria-expanded") != "false"):
            return []
        button.click(timeout_ms=500)
        for _ in range(12):
            rows = self._driver.query_all(row_selector)
            if any(row.is_visible() for row in rows):
                return rows
            self._driver.wait_ms(25)
        return []

    def _leg_identity(self, el, info, *, market, selection, market_id, selection_id):
        native = _native_bet(market_id, market, selection_id, selection)
        if not native:
            return None
        identity = super()._leg_identity(el, info, market=market, selection=selection,
                                         market_id=native[0], selection_id=selection_id)
        if identity and native[0] != market_id:
            return replace(identity, request=(market, selection, market_id, selection_id))
        return identity

    def _find_selection_candidates(
        self,
        *,
        market: str,
        selection: str,
        selection_id: Optional[str] = None,
        market_id: Optional[str] = None,
        event_name: Optional[str] = None,
    ) -> tuple[Optional[str], list[BrowserElement]]:
        native = _native_bet(market_id, market, selection_id, selection)
        if not native:
            return None, []
        bet_id, target_mkt = native
        target_sel = _norm_ci(selection)
        if not target_mkt or not target_sel:
            return None, []
        if not self._url_matches_requested():
            return None, []
        row_selector = _PREMATCH
        if isinstance(self._driver, (PlaywrightPageDriver, ActiveCdpPageDriver)):
            # Filter in Chromium, not one CDP round trip per attribute of every market.
            row_selector = _bet_rows(bet_id)
        rows = self._driver.query_all(row_selector)
        if bet_id != market_id and not any(row.is_visible() for row in rows):
            rows = self._open_match_section(row_selector)
        if isinstance(self._driver, ActiveCdpPageDriver):
            # An already open double-chance section can still be loading.
            # The compact header alone cannot supply an owned box.
            for _ in range(15):
                if any(row.is_visible() and not row.query_all(_NESTED_MARKET) for row in rows):
                    break
                self._driver.wait_ms(50)
                rows = self._driver.query_all(row_selector)
        self._market_seen = bool(rows)
        matched: list[BrowserElement] = []
        seen_nodes: set[Any] = set()
        for row in rows:
            title = row.get_attribute("title") or ""
            if not _title_matches(row, title, bet_id, target_mkt, event_name, self._requested_match_url):
                continue
            if not row.is_visible():
                continue
            if row.query_all(_NESTED_MARKET):
                continue  # Never take a different nested market's box from its ancestor.
            boxes = row.query_all('a[data-atid="n1-bet-box"]') or row.query_all('[data-atid="n1-bet-box"]')
            for box in boxes:
                key = getattr(box, "_node_id", None)
                if key is not None and key in seen_nodes:
                    continue
                ids = _pick_attributes(box, "data-selection-id", "data-id")
                if any(value is not None and value != selection_id for value in ids):
                    continue
                if not box.is_visible():
                    continue
                if _norm_ci(_first_element_text(box, self._selectors.selection_label_subselectors)) != target_sel:
                    continue
                if not _is_unsafe_control(box):
                    self._pick_evidence = box, row, title, ids
                    matched.append(box)
                    if key is not None:
                        seen_nodes.add(key)
        if not self._url_matches_requested():
            return None, []
        return row_selector, matched

    def _is_requested_leg(self, info, *, market, selection, market_id, selection_id, event_name):
        # The row ID names the bet and the tip. A malformed or foreign one is never ours, suspended or not.
        native = _native_bet(market_id, market, selection_id, selection)
        return bool(native and info.get("market_id") == native[0] and info["selection_id"] == selection_id
                    and self._leg_labels_match(info, market=market, selection=selection, event_name=event_name))

    def _selection_miss_reason(self):
        return "selection_not_found" if self._market_seen else "market_not_found"

    def _pick_matches_request(self, el, *, market, selection, market_id, selection_id, event_name):
        native = _native_bet(market_id, market, selection_id, selection)
        if not native or not self._pick_evidence or not self._url_matches_requested():
            return False
        box, row, title, ids = self._pick_evidence
        try:
            if (el is not box or not row.is_visible() or not box.is_visible()
                    or row.get_attribute("data-game-state") != "PREMATCH"
                    or row.get_attribute("title") != title
                    or not _title_matches(row, title, native[0], native[1], event_name, self._requested_match_url)
                    or row.query_all(_NESTED_MARKET)):
                return False
            # Playwright's locator is row-scoped. CDP keeps the node even if it moves.
            if isinstance(box, ActiveCdpElement) and not any(
                child._node_id == box._node_id for child in row.query_all('[data-atid="n1-bet-box"]')
            ):
                return False
            return (super()._pick_matches_request(
                        el, market=market, selection=selection, market_id=native[0],
                        selection_id=selection_id, event_name=event_name)
                    and _pick_attributes(box, "data-selection-id", "data-id") == ids
                    and _norm_ci(_first_element_text(box, self._selectors.selection_label_subselectors))
                    == _norm_ci(selection))
        except BrowserDriverError:
            # This hook runs only before dispatch; never reclassify a failed click.
            return False

    def _leg_labels_match(self, leg_info, *, market, selection, event_name):
        event, label = _norm_ci(leg_info["match_text"]), _norm_ci(leg_info["selection_text"])
        header, tip = _norm_ci(market), _norm_ci(selection)
        if not event or not label or not header or not tip:
            return False
        headers = [header]
        if header == "zápas – dvojtip" and tip in _MATCH_DOUBLE.values():
            headers.append("zápas")
        if event_name:
            requested = _norm_ci(event_name)
            teams = re.split(r" (?:-|–|—|vs\.?) ", requested)
            if len(teams) == 2 and all(teams):
                home, away = teams
                if event not in {home + sep + away for sep in (" - ", " – ", " — ", " vs ", " vs. ", "vs")}:
                    return False
                for prefix in (f"{home} - {away}", f"{home}-{away}", f"{home} – {away}", f"{home}–{away}"):
                    for sep in (" ", ": ", ":"):
                        if header.startswith(prefix + sep):
                            stripped = header[len(prefix) + len(sep):].strip()
                            if stripped and stripped not in headers:
                                headers.append(stripped)
                for h in list(headers):
                    for team, suffixes in (
                        (home, (" domaci", " domáci", " domácich", " domacich")),
                        (away, (" hosti", " hostí", " hostia")),
                    ):
                        if h.startswith(team + " "):
                            for suffix in suffixes:
                                if h.endswith(suffix):
                                    stripped = h[:-len(suffix)].strip()
                                    if stripped and stripped not in headers:
                                        headers.append(stripped)
                                    break
                if "počet gólov" in headers and "počet gólov v zápase" not in headers:
                    headers.append("počet gólov v zápase")
            elif event != requested:
                return False
        return label == tip or any(label in (h + tip, h + " " + tip) for h in headers)

    def _read_betslip_leg_info(self, leg_el: BrowserElement) -> dict[str, Any]:
        info = super()._read_betslip_leg_info(leg_el)
        lines = [ln.strip() for ln in info["raw_text"].splitlines() if ln.strip()]
        if info["live_odds"] is None and lines:
            info["live_odds"] = _extract_odds_from_text("\n".join(lines))
        if not info["match_text"] and lines:
            info["match_text"] = lines[0]
        if not info["selection_text"] and len(lines) >= 2:
            info["selection_text"] = lines[1]
        native = re.fullmatch(r"te-pick-simple-([0-9]+)-([0-9]+)", leg_el.get_attribute("id") or "")
        if not native:
            info["suspended"] = True
            return info
        bet, tip = native.groups()
        if (info["selection_id"] not in (None, tip) or info.get("market_id") not in (None, bet)
                or info.get("identity_conflict")):
            info["suspended"] = True
        info.update(market_id=bet, selection_id=tip, slip_key=[bet, tip])
        return info

    def _confirmed_empty(self) -> tuple[bool, str]:
        empty, reason = self._is_betslip_clean_empty()
        if not empty:
            return False, reason
        _, markers = self._query_visible(self._selectors.betslip_empty_markers)
        for marker in markers:
            txt = _norm_ci(marker.inner_text())
            if any(_norm_ci(s) in txt for s in self._selectors.betslip_empty_texts):
                return True, "ok"
        return False, "empty_marker_missing"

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
