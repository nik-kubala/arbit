"""Active browser execution adapter for FortunaSK (R16 Rank 1 — 10 min / 600s online storno).

Selector provenance (bound to ``/tmp/ag-main-r21-logged-in-dom.md``, 2026-12-16 live
read-only DOM capture on ``proxmox2``, plus verified R18 ``tools/prefill.js``):
- **Verified live R21:** Header guest/auth mount points (``button#login-btn``,
  ``button#login-btn-mobile``, ``a[href="/registracia"]``, ``div#my-account-app.w-0``,
  ``div#notification-hub-app.hidden``, ``.info-card__text`` ``"Nie ste prihlásený."``,
  ``div#my-account-app``, ``div#uwpLoginTimeCounter[aria-label="Trvanie relácie"]``,
  ``a[href="/my-account/deposit"]``, ``a[href="/user/betslips"]``), match odds buttons
  (``button.odds-button[data-id]``, ``span.odds-button__name``,
  ``span.odds-button__value-current``), betslip clear/slots
  (``button[data-test="betslip-clear-open-button"]``, ``[data-test="betslip-slot-selector-0..3"]``),
  and ``/user/betslips`` MFE shell (``mfe-wc#betslip-history-overview-app``,
  ``div#betslip-history-detail-wrapper``, ``[data-test="betslip-history-overview_no-tickets"]``).
- **Verified R18:** Betslip leg/stake/payout/submit (``[data-test="betslip"]``,
  ``[data-test="betslip-leg"]``, ``[data-selection-id]``, ``input[data-test="betslip-payin-input"]``,
  ``[data-test="betslip-potential-win"]``, ``[data-test="betslip-submit"]``).
- **Provisional (not yet observed authenticated — fail-closed ``DOM_SELECTOR_MISSING`` / ``STORNO_FAILED``):**
  Inner authenticated balance amount, open ticket row internals, post-submit receipt modal,
  storno trigger/confirm modal, and ledger credit rows.
"""
from __future__ import annotations

import json
import re
import time
from collections.abc import Mapping
from contextlib import nullcontext
from contextvars import ContextVar
from copy import copy
from dataclasses import replace
from datetime import date
from functools import wraps
from types import MappingProxyType
from typing import Any, Optional
from urllib.parse import urlsplit

from ...session_balance import read_session_balance, resolve_session_balance
from ..audit import AuditRecorder, VALID_AUDIT_ACTIONS
from ..readers.models import AccessGateKind, AccessGateVerdict, parse_eur_cents, parse_odds_decimal, sanitize_text
from ..readers.selectors import UNSAFE_ACTION_SELECTORS
from .base import (
    ActiveSelectorMap,
    AdapterPrepareStatus,
    BaseBrowserExecutionAdapter,
    SELECTOR_STATUS_HYBRID_LIVE_R21,
    _CDP_CLICK_TARGET_PRECHECK_JS,
    _CDP_STAKE_FIELD_SNAPSHOT_JS,
    _CDP_TICKET_VISIBILITY,
    _CONTROL_ATTRS,
    _GATE_GROUPS,
    _GUARD_ERRORS,
    _LegMark,
    _SESSION_BALANCE_ROWS_JS,
    _TWO_FA_TEXT_MARKERS,
    _extract_odds_from_text,
    _first_element_text,
    _hit_proof_scope,
    _is_unsafe_control,
    _norm_ci,
    _norm_text,
    _payout_matches_expected,
    _pick_attributes,
    _ticket_visible,
    _unsafe_control_values,
)
from .submit_evidence import with_submit_evidence
from .driver import (
    ActiveCdpElement, ActiveCdpPageDriver, BrowserDriverError, BrowserElement, PlaywrightElement,
    _CDP_HIT_TEST,
)

_MODAL = ('.bonus-manager-popup-root .bonus-popup-toast, #CybotCookiebotDialog, '
          '#notification-hub-app[role="dialog"]')
_CLOSE = (f':is({_MODAL}) button[type="button"]:is([aria-label="Zavrieť" i], '
          '[aria-label="Close" i])')
# Only the dialog actually covering the blocked point may be dismissed. No DOM writes.
_BLOCKER_CLOSE = r"""(button, [scope, selector, x, y]) => {
    const modal = button.closest(scope);
    const hit = document.elementFromPoint(x, y);
    if (!button.isConnected || !button.matches(selector) || !modal || !hit) return 'unverified';
    if (hit.closest(scope) !== modal) return 'same_blocker_false';
    if (button.form || button.disabled ||
        button.closest('a, #login-modal, [inert], [aria-hidden=true], [aria-disabled=true], [data-harness-trap], [data-unsafe-action]'))
        return 'unsafe_button';
    if (modal.getRootNode() !== document || modal.shadowRoot || modal.localName.includes('-'))
        return 'shadow_or_custom_el';
    if (modal.querySelector('iframe, input, textarea, form, [data-sitekey], #login-modal'))
        return 'embedded_form_or_auth';
    if ([...modal.querySelectorAll('*')].some(n => n.shadowRoot || n.localName.includes('-')))
        return 'shadow_or_custom_el';
    if (/prihlás|prihlas|relácia vypršala|overovací|login|sign in|session expired|\b(sms|otp|2fa|captcha)\b/i.test(modal.innerText))
        return 'embedded_form_or_auth';
    for (let n = button; n; n = n.parentElement)
        if (Number(getComputedStyle(n).opacity) === 0) return 'invisible';
    return /^(×|x|zavrieť|close)?$/i.test(button.innerText.trim()) &&
        (!button.title || /^(zavrieť|close)$/i.test(button.title.trim())) ? true : 'button_text_or_title';
}"""


# These shared input paths have no audit argument. Keep the calling leg scoped to this call only.
_dismiss_context: ContextVar = ContextVar("fortuna_dismiss", default=None)


def _parse_url_identity(raw: Any) -> Optional[tuple[str, str, str]]:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    parts = urlsplit(text)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if scheme not in ("http", "https") or not host:
        return None
    if parts.username or parts.password:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    default_port = 443 if scheme == "https" else 80
    if port not in (None, default_port):
        return None
    path = parts.path.rstrip("/") or "/"
    return scheme, host, path


def _fortuna_url_matches(requested_url: Optional[str], current_url: Optional[str]) -> bool:
    if not requested_url:
        return True
    req = _parse_url_identity(requested_url)
    if req is None or req[0] != "https" or not (req[1] == "ifortuna.sk" or req[1].endswith(".ifortuna.sk")):
        return True
    if not isinstance(current_url, str):
        return False
    raw_cur = current_url.strip()
    if raw_cur.lower() == "about:blank":
        return True
    cur = _parse_url_identity(raw_cur)
    return cur is not None and cur == req


def _with_dismiss_context(method, state):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        unhealthy = []
        prev_url = getattr(self, "_requested_match_url", None)
        prev_wait = getattr(self, "_await_ticket", False)
        self._await_ticket = False
        if state == "PREPARE":
            req_url = args[0] if args else kwargs.get("match_url")
            self._requested_match_url = req_url if isinstance(req_url, str) and req_url else None
        elif state == "RECHECK":
            prepared = args[0] if args else kwargs.get("prepared")
            req_url = getattr(prepared, "match_url", None)
            self._requested_match_url = req_url if isinstance(req_url, str) and req_url else None
        token = _dismiss_context.set((self, self._resolve_audit(kwargs.get("audit")), kwargs.get("leg"), state, unhealthy))
        try:
            result = method(self, *args, **kwargs)
            if state in ("PREPARE", "RECHECK") and result.ready and not unhealthy:
                enriched = replace(result, storno_available=self._storno_evidence(result))
                self._last_owned_prepared = enriched
                return enriched
            if not unhealthy or state == "CLEANUP":
                return result
            # A failed session check takes precedence over the generic blocked-input result.
            self._last_owned_prepared = None
            health = unhealthy[-1]
            return replace(result, ready=False, status=AdapterPrepareStatus.SESSION_UNHEALTHY,
                           anomaly_code=health.anomaly_code, session_health=health,
                           reason=f"session_unhealthy:{health.status.value}:{health.detail}",
                           audit_step_seq=health.audit_step_seq or result.audit_step_seq)
        finally:
            self._requested_match_url = prev_url
            self._await_ticket = prev_wait
            _dismiss_context.reset(token)
    return wrapped


def _close_allowed(result, meta):
    # Only literal true authorizes a close. Never copy arbitrary renderer data to the audit.
    if result is True:
        meta["same_blocker"] = True
        return True
    if result in ("unsafe_button", "shadow_or_custom_el", "embedded_form_or_auth", "invisible", "button_text_or_title"):
        meta.update(same_blocker=True, dismiss_veto=result)
    elif result == "same_blocker_false":
        meta.update(same_blocker=False, dismiss_veto="same_blocker_false")
    else:
        meta.pop("same_blocker", None)
        meta["dismiss_veto"] = "unverified"
    return False


class _CloseHandle:
    """Use the shared Playwright guard on one ElementHandle, not a re-resolving nth locator."""

    def __init__(self, handle, args, meta):
        self.handle = handle
        self.args = args
        self.meta = meta

    def __getattr__(self, key):
        return getattr(self.handle, key)

    def bounding_box(self, *, timeout):
        return self.handle.bounding_box()

    def get_attribute(self, name, *, timeout):
        return self.handle.get_attribute(name)

    def evaluate(self, script, arg, *, timeout):
        # The driver rechecks after hover; also recheck the meaning of this very button.
        if not _close_allowed(self.handle.evaluate(_BLOCKER_CLOSE, self.args), self.meta):
            return {"ok": False, "reason": "close_changed"}
        return self.handle.evaluate(script, arg)


_INITIAL_HIT_JS = """function(pt) {
    const s = (""" + _CDP_CLICK_TARGET_PRECHECK_JS + """).call(this);
    if (!s.visible || !s.enabled) return {ok:false, reason:s.visible?'disabled':'invisible'};
    if (!s.in_viewport) return {ok:false, reason:'scroll-required'};
    if (Math.abs(s.x+s.width/2-pt[0]) > 0.5 || Math.abs(s.y+s.height/2-pt[1]) > 0.5)
        return {ok:false, reason:'target-changed'};
    return (""" + _CDP_HIT_TEST + """).call(this, pt);
}"""

_STICKY_STAKE_COVER = """(field, [x, y, wrapper, modal]) => {
    const root = field.closest(wrapper);
    const hit = document.elementFromPoint(x, y);
    // The label itself can cover the input. Only the known placement button
    // may own that span; it is never a click target for this recovery.
    const label = hit?.matches('button[data-test="betslip-placement-button"] > div > span');
    const button = label ? hit.parentElement.parentElement : hit;
    const selector = 'input[data-test="betslip-payin-input"]';
    if (!field.isConnected || !field.matches(selector) || document.querySelectorAll(selector).length !== 1 ||
        !root || document.querySelectorAll(wrapper).length !== 1 ||
        !button || button.localName !== 'button' || !root.contains(button) || hit.closest(modal) ||
        (label && (getComputedStyle(button).position !== 'static' ||
                   getComputedStyle(hit.parentElement).position !== 'static')) ||
        getComputedStyle(hit).position !== 'static') return false;
    const r = field.getBoundingClientRect();
    if (Math.abs(r.left + r.width / 2 - x) > .5 || Math.abs(r.top + r.height / 2 - y) > .5) return false;
    for (let p = button.parentElement; p && p !== root; p = p.parentElement) {
        const style = getComputedStyle(p);
        if (style.position === 'fixed' || p.contains(field)) return false;
        if (style.position === 'sticky') return p.localName === 'div' && style.bottom !== 'auto';
    }
    return false;
}"""


_SINGLE_PAYIN_JS = """function(wrapper) {
    const field = 'input[data-test="betslip-payin-input"]';
    return this.isConnected && this.matches(field) && document.querySelectorAll(field).length === 1 &&
           document.querySelectorAll(wrapper).length === 1 && !!this.closest(wrapper);
}"""


class _InitialHit(ActiveCdpElement):
    """Batch preflight only. The driver creates and checks its normal proof on this exact node."""

    def __init__(self, target, wrapper):
        super().__init__(target._driver, target._node_id)
        self.target = target
        self.wrapper = wrapper

    def _settled_payin_point(self, cx, cy):
        previous = (cx, cy)
        for _ in range(6):
            self._driver.wait_ms(40)
            point = self._center_xy()
            if point == previous:
                return point
            previous = point
        self._raise_intercepted("Unstable pay-in", {"reason": "target-changed"}, cx, cy)

    def _validate_hit(self):
        cx, cy = self._center_xy()
        result = self._call_on_remote(_INITIAL_HIT_JS, [{"value": [cx, cy]}])
        # The slip can slide under its sticky footer between box, hit and footer checks.
        # Remeasure only a moving, unique pay-in *before* a proof or an input exists.
        reason = result.get("reason")
        covered = (reason == "occluded" and result.get("portal") == {"present": False}
                   and result.get("close") == {"present": False}
                   and (result.get("occluder") or {}).get("tag") in ("button", "span"))
        if (reason == "target-changed" or covered) and self._call_on_remote(
                _SINGLE_PAYIN_JS, [{"value": self.wrapper}]) is True:
            point = self._settled_payin_point(cx, cy)
            if (reason == "target-changed" or point != (cx, cy)) and self._call_on_remote(
                    _SINGLE_PAYIN_JS, [{"value": self.wrapper}]) is True:
                cx, cy = point
                result = self._call_on_remote(_INITIAL_HIT_JS, [{"value": [cx, cy]}])
        if result.get("ok") is not True:
            self._raise_intercepted("Hit-target validation failed", result, cx, cy)
        return cx, cy

    def assert_hit_target(self):
        super().assert_hit_target()
        # Click/fill must revalidate this same fence, never bind a new leaf.
        self.target._point, self.target._proof = self._point, self._proof
        self._proof = None

    def dispose_hit_proof(self):
        self.target.dispose_hit_proof()


class _CdpClose(ActiveCdpElement):
    def __init__(self, button, args, meta):
        super().__init__(button._driver, button._node_id)
        self.args = args
        self.meta = meta

    def safe(self):
        result = self._call_on_remote(
            f"function(args) {{return ({_BLOCKER_CLOSE})(this, args);}}", [{"value": self.args}])
        return _close_allowed(result, self.meta)

    def _hit_result(self, cx, cy):
        if not self.safe():
            return {"ok": False, "reason": "close_changed"}
        return super()._hit_result(cx, cy)


FORTUNA_STORNO_WINDOW_SECONDS: int = 600
FORTUNA_TICKETS_URL: str = "/user/betslips"
FORTUNA_HISTORY_MFE_ROOT: str = "mfe-wc#betslip-history-overview-app"
FORTUNA_HISTORY_DETAIL_WRAPPER: str = "div#betslip-history-detail-wrapper"
FORTUNA_HISTORY_NO_TICKETS_SELECTOR: str = '[data-test="betslip-history-overview_no-tickets"]'
FORTUNA_BETSLIP_SLOT_SELECTORS: tuple[str, ...] = tuple(
    f'[data-test="betslip-slot-selector-{idx}"]' for idx in range(4)
)

_FORTUNA_STORNO_LABEL_RE = re.compile(r"^\s*(?:storno(?:va[tť])?|zru[sš]i[tť]\s+tiket)\b", re.IGNORECASE)
_FORTUNA_DORMANT_PW_REASONS: frozenset[str] = frozenset(
    {
        "login_wall_blocking_content:password_in_content_area",
        "login_wall_blocking_content:non_header_password_input",
    }
)

FORTUNA_SELECTOR_PROVENANCE = MappingProxyType(
    {
        "logged_out_indicators": "verified_live_r21_2",
        "logged_in_mount_points": "verified_live_r21_2",
        "selection_candidates": "verified_live_r21",
        "betslip_clear_and_empty": "verified_live_r21",
        "betslip_core": "verified_r18",
        "tickets_mfe_shell": "verified_live_r21",
        "balance_display": "verified_live_r21_2",
        "ticket_receipt": "provisional_unobserved_authenticated",
        "open_ticket_row": "provisional_unobserved_authenticated",
        "storno_controls": "provisional_unobserved_authenticated",
        "ledger_credit_row": "provisional_unobserved_authenticated",
    }
)

FORTUNA_ACTIVE_SELECTORS = ActiveSelectorMap(
    bookmaker="FortunaSK",
    selector_status=SELECTOR_STATUS_HYBRID_LIVE_R21,
    dom_source="/tmp/ag-main-r21-logged-in-dom.md + R21.2 live logged-in proxmox2 capture + verified_r18 tools/prefill.js",
    default_tickets_url=FORTUNA_TICKETS_URL,
    default_ledger_url="/my-account/transactions",
    # Session health — verified live R21.2 authenticated header + R21 mount points
    logged_in_indicators=(
        "div#user-box-view",
        "button#my-account-button",
        "div#user-box",
        "div#user-box-view-mobile",
        'header#header a[href="/my-account/deposit"]',
        "div#my-account-app",
        'div#uwpLoginTimeCounter[aria-label="Trvanie relácie"]',
        "div#notification-hub-app",
        '[data-test="user-menu"]',
        '[data-test="user-balance"]',
        '[data-test="account-balance"]',
        '[data-test="header-user"]',
        '[data-test="logout-button"]',
        '[data-logged-in="true"]',
    ),
    balance_display=(
        "#user-box .money",
        "#user-box .money-container",
        "#user-box-view .money",
        "button#my-account-button .money",
        "#user-box-view",
        'div#my-account-app [data-test="user-balance"]',
        '[data-test="user-balance"]',
        '[data-test="account-balance"]',
        '[data-test="header-balance"]',
        ".user-balance",
        ".account-balance",
    ),
    # Verified live R21/R21.1/R21.2 guest/logged-out markers (FAIL CLOSED if ANY visible!)
    # Note: BOTH div#notification-hub-app (.hidden) and div#my-account-app (.w-0) remain
    # collapsed in the DOM even when genuinely logged in (verified R21.1/R21.2 live capture),
    # so neither may be treated as a logged-out marker.
    logged_out_indicators=(
        "button#login-btn",
        "button#login-btn-mobile",
        'a[href="/registracia"]',
        '[data-test="login-button"]',
        '[data-test="header-login"]',
        '[data-test="login-form"]',
    ),
    guest_text_markers=("PRIHLÁSIŤ", "Prihlásiť", "Nie ste prihlásený.", "Nie ste prihlaseny."),
    # Match offer selection (verified live R21 + R18 tools/prefill.js)
    selection_candidates=(
        "button.odds-button",
        '[data-test="odds-button"]',
        '[data-test="selection-button"]',
    ),
    selection_label_subselectors=(
        "span.odds-button__name",
        '[data-test="odds-button-name"]',
        ".odds-name",
        ".selection-name",
    ),
    selection_odds_subselectors=(
        "span.odds-button__value-current",
        "span.odds-button__value",
        '[data-test="odds-button-value"]',
        ".odds-value",
    ),
    market_container_selectors=(
        '[data-test="market-group"]',
        '[data-test="market-box"]',
        ".market-group",
        "section[data-market]",
    ),
    market_heading_subselectors=(
        "h2",
        "h3",
        '[data-test="market-name"]',
        ".market-title",
    ),
    # Betslip (verified live R21 clear/empty + R18 core selectors)
    betslip_wrapper=(".betslip-container-root .betslip", '[data-test="betslip"]', ".betslip-container"),
    betslip_leg=('[data-test="betslip-leg"]',),
    betslip_selection_id=("[data-selection-id]",),
    betslip_match=(
        '[data-test="betslip-leg-event"]',
        '[data-test="betslip-event-name"]',
        ".event-name",
        ".match-name",
    ),
    betslip_selection=(
        '[data-test="betslip-leg-selection"]',
        '[data-test="betslip-selection-name"]',
        "[data-selection-id]",
        ".selection-name",
    ),
    betslip_odds=(
        '[data-test="betslip-leg-odds"]',
        '[data-test="betslip-odds"]',
        ".betslip-leg-odds",
        ".odds-value",
        "[data-odds]",
    ),
    betslip_suspended=(
        '[data-test="betslip-leg-suspended"]',
        ".suspended",
        ".is-suspended",
        '[data-suspended="true"]',
    ),
    betslip_empty_markers=('[data-test="betslip-empty"]', ".betslip-empty"),
    betslip_empty_texts=("Tiket je prázdny",),
    betslip_count=('[data-test="betslip-count"]',),
    betslip_remove_marker=('[data-test="betslip-leg-remove-button"]', '[data-test="betslip-leg-remove"]'),
    betslip_clear_button=(
        '[data-test="betslip-leg-remove-button"]',
        'button[data-test="betslip-clear-open-button"]',
        '[data-test="betslip-clear"]',
        '[data-test="betslip-remove-all"]',
    ),
    betslip_stake_input=('input[data-test="betslip-payin-input"]',),
    betslip_payout=(
        '[data-test="betslip-potential-win"]',
        '[data-test="betslip-payout"]',
        '[data-test="betslip-potential-payout"]',
        '[data-test="betslip-win"]',
        ".potential-payout",
        ".betslip-payout",
    ),
    stake_cap_banner=(
        '[data-test="stake-cap-banner"]',
        '[data-test="betslip-stake-cap"]',
        '[data-test="max-stake-banner"]',
        '[data-test="betslip-limit-warning"]',
        ".stake-cap-banner",
        ".max-stake-banner",
        "[data-stake-cap]",
    ),
    submit_button=('[data-test="betslip-placement-button"]', '[data-test="betslip-submit"]'),
    # Post-submit receipt & rejection (provisional authenticated)
    ticket_receipt=(
        '[data-test="ticket-receipt"]',
        '[data-test="betslip-receipt"]',
        ".ticket-receipt",
        "[data-ticket-receipt]",
    ),
    submit_error_banner=(
        '[data-test="betslip-error"]',
        '[data-test="submit-error"]',
        ".betslip-error",
        '[role="alert"][data-error]',
    ),
    # Open tickets (/user/betslips verified live R21 + provisional authenticated rows/storno)
    open_tickets_nav=(
        'a[href="/user/betslips"]',
        '[data-test="my-tickets-link"]',
        '[data-test="nav-my-tickets"]',
        'a[href*="betslips"]',
        'a[href*="tiket"]',
    ),
    open_ticket_row=(
        "div#betslip-history-detail-wrapper [data-ticket-id]",
        "mfe-wc#betslip-history-overview-app [data-ticket-id]",
        '[data-test="open-ticket-row"]',
        '[data-test="open-ticket"]',
        '[data-test="ticket-row"]',
        ".open-ticket-row",
        ".open-ticket",
        ".ticket-row[data-ticket-id]",
    ),
    storno_button=(
        '[data-test="storno-button"]',
        '[data-test="ticket-storno-btn"]',
        '[data-test="cancel-ticket"]',
        ".storno-button",
        ".storno-btn",
        "[data-storno-button]",
    ),
    storno_confirm_button=(
        '[data-test="confirm-storno"]',
        '[data-test="storno-confirm"]',
        "[data-confirm-storno]",
    ),
    storno_countdown=(
        '[data-test="storno-countdown"]',
        '[data-test="ticket-storno-countdown"]',
        ".storno-countdown",
        "[data-storno-countdown]",
    ),
    storno_error_banner=(
        '[data-test="storno-error"]',
        ".storno-error",
    ),
    # Ledger / transactions (provisional authenticated)
    ledger_nav=(
        'a[href*="/my-account/transactions"]',
        '[data-test="ledger-link"]',
        '[data-test="transactions-link"]',
        'a[href*="transakc"]',
        'a[href*="ledger"]',
    ),
    ledger_credit_row=(
        '[data-test="ledger-credit-row"]',
        '[data-test="ledger-entry"]',
        '[data-test="account-ledger-row"]',
        ".ledger-credit-row",
        ".ledger-entry",
        "[data-ledger-entry-id]",
    ),
    unsafe_action_selectors=UNSAFE_ACTION_SELECTORS["FortunaSK"],
    selector_provenance=FORTUNA_SELECTOR_PROVENANCE,
)


def _page_read(driver, body, arg, *, wait=False):
    """One read-only renderer snapshot. Never treat a failed evaluation as negative evidence."""
    expression = "((arg)=>{" + _CDP_TICKET_VISIBILITY + body + "})(" + json.dumps(arg) + ")"
    reply = driver._send("Runtime.evaluate", {"expression": expression, "returnByValue": True, "awaitPromise": wait})
    result = reply.get("result")
    if reply.get("exceptionDetails") or not isinstance(result, dict) or "value" not in result:
        raise BrowserDriverError("Incomplete Fortuna DOM snapshot")
    return result["value"]


class _ReadNode:
    """One read-only observation for the shared control, odds and native-ID parsers."""

    def __init__(self, data):
        self.data = data

    def inner_text(self):
        return self.data["text"]

    def get_attribute(self, name):
        return self.data["attrs"][name]

    def is_visible(self):
        return self.data["visible"]

    def is_enabled(self):
        return (self.get_attribute("disabled") is None
                and (self.get_attribute("aria-disabled") or "").strip().lower() != "true")

    def query_all(self, selector):
        return [_ReadNode(row) for row in self.data["children"][selector]]


class _HealthRead(ActiveCdpPageDriver):
    """Single check only. Delegate every positive selector and all audit I/O to the real driver."""

    def __init__(self, driver, selectors):
        self._source = driver
        groups = list(_GATE_GROUPS.values())
        for selector in ("#main-frame-error", "body.neterror", 'input[type="password"]', "iframe",
                         ",".join(selectors.logged_out_indicators), ",".join(selectors.extra_captcha_selectors),
                         ",".join(selectors.extra_waf_selectors)):
            if selector:
                groups.append(((selector,), selector))
        # The positive header must come from the same observation as the gate checks.
        absent, self._title, self._body, self.otp, self.guest, self.header = _page_read(driver, """
            const [groups, otp, guest, header] = arg;
            const title = document.querySelector('title');
            return [groups.map(s => !document.querySelector(s)), title?.innerText ?? title?.textContent ?? '',
                    document.body?.innerText ?? '', (arg => {""" + _OTP_JS + """})(otp),
                    (arg => {""" + _GUEST_JS + """})(guest),
                    header[1].length ? (arg => {""" + _HEADER_JS + """})(header) : null];
        """, ([joined for _, joined in groups], (_EXTRA_OTP, *selectors.two_fa_selectors), _GUEST_CONTROLS,
              (_HEADER_BOXES, selectors.balance_display, selectors.logged_in_indicators)))
        self._absent = {s for (members, _), empty in zip(groups, absent, strict=True)
                        if empty is True for s in members}

    @property
    def url(self):
        return self._source.url

    def title(self):
        return self._title

    def query_all(self, selector):
        if selector in self._absent:
            return []
        if selector == "body" and self._body:
            return [_ReadNode({"text": self._body})]
        return self._source.query_all(selector)


# The timer also bounds background tabs where RAF can be suspended. Only observe;
# never synthesize an input or assume that a mutation means a successful read.
_WAIT_READ_JS = """
    const [ms, ...params] = arg;
    const url = location.href;
    const initial = read(params);
    if (!ms || ready(initial)) return initial;
    return new Promise((resolve, reject) => {
        let frame;
        const observer = new MutationObserver(check);
        const timer = setTimeout(() => check(true), ms);
        function stop() {
            observer.disconnect();
            cancelAnimationFrame(frame);
            clearTimeout(timer);
        }
        function check(timeout) {
            try {
                const value = read(params);
                if (timeout === true || url !== location.href || ready(value)) {
                    stop();
                    resolve(value);
                }
            } catch (e) { stop(); reject(e); }
        }
        function tick() {
            frame = requestAnimationFrame(tick);
            check(false);
        }
        observer.observe(document, {subtree:true, childList:true, attributes:true, characterData:true});
        frame = requestAnimationFrame(tick);
    });
"""

_TICKET_JS = """
    const ready = rows => rows.length !== 0;
    function read([legs, children]) {
        const node = el => ({
            text:el.innerText ?? el.textContent ?? '', visible:isVis(el),
            attrs:Object.fromEntries(['data-event-id','data-market-id','data-selection-id',
                                      'data-odds','data-suspended'].map(k => [k, el.getAttribute(k)]))
        });
        return Array.from(document.querySelectorAll(legs)).filter(isVis).map(el => ({
            ...node(el), children:Object.fromEntries(children.map(s =>
                [s, Array.from(el.querySelectorAll(s), node)]))
        }));
    }
""" + _WAIT_READ_JS

_PAYOUT_JS = """
    const ready = text => text !== arg[2];
    function read([selector]) {
        const visible = Array.from(document.querySelectorAll(selector)).filter(isVis);
        return visible.length === 1 ? visible[0].innerText ?? visible[0].textContent : null;
    }
""" + _WAIT_READ_JS


_HEADER_BOXES = ("div#user-box-view", "button#my-account-button", "div#user-box", "div#user-box-view-mobile")
_GUEST_CONTROLS = ("#login-modal", "button#login-btn", "button#login-btn-mobile", 'a[href="/registracia"]')
_EXTRA_OTP = 'input[name*="sms" i], input[name*="otp" i], input[id*="otp" i]'
_OTP_JS = """
    const nodes = Array.from(document.querySelectorAll(arg.join(','))).filter(isVis);
    return arg.find(s => nodes.some(n => n.matches(s))) ?? null;
"""
_GUEST_JS = """
    const toasts = Array.from(document.querySelectorAll('.info-card__text'))
        .filter(isVis).map(n => n.innerText ?? n.textContent ?? '');
    return [toasts, arg.find(sel => Array.from(document.querySelectorAll(sel)).some(isVis)) ?? null];
"""

_HEADER_JS = _SESSION_BALANCE_ROWS_JS + """
    const [boxes, displays, indicators] = arg;
    const visible = sel => Array.from(document.querySelectorAll(sel)).some(isVis);
    let box = boxes.find(visible);
    if (!box) {
        // Preserve the more restrictive checks on partially mounted header apps.
        const app = 'div#my-account-app,div#uwpLoginTimeCounter,div#notification-hub-app';
        if (visible(app)) return null;
        box = ['header#header a[href="/my-account/deposit"]', 'header a[href="/my-account/deposit"]',
               ...indicators].find(visible);
        if (!box) return visible(displays.join(',')) ? null : [null, []];
    }
    return [box, balanceRows(displays)];
"""

_CARD_JS = """function([selector, header]) {
    """ + _CDP_TICKET_VISIBILITY + """
    const matches = [];
    const heads = document.querySelectorAll(selector + ' ' + header);
    for (const [index, head] of heads.entries()) {
        const card = head.closest('.match-detail-card');
        if (!card || !card.matches(selector) || !isVis(head) || !isVis(card)) continue;
        if (card.parentElement?.closest('.match-detail-card')) continue;
        if (Array.from(card.querySelectorAll('h2')).filter(isVis).length !== 1) continue;
        matches.push([index, card.getAttribute('aria-label'), head.innerText, head === this]);
    }
    return matches;
}"""

# A readiness hint only. Re-query the live document and bind native IDs after waking.
_WAIT_FOR_PICK_JS = """
    const [selector, ms] = arg;
    if (document.hidden) return false;
    const url = location.href;
    return new Promise(resolve => {
        let frame;
        const timer = setTimeout(finish, ms);
        function finish() {
            cancelAnimationFrame(frame);
            clearTimeout(timer);
            resolve(true);
        }
        function check() {
            if (document.hidden || location.href !== url ||
                Array.from(document.querySelectorAll(selector)).some(isVis)) finish();
            else frame = requestAnimationFrame(check);
        }
        check();
    });
"""


_PRICE_JS = """function(sels) {
    """ + _CDP_TICKET_VISIBILITY + """
    if (!this.isConnected || !isVis(this)) return null;
    const exact = 'button.odds-button[data-id="' + CSS.escape(this.getAttribute('data-id')) + '"]';
    if (this.matches(exact) && Array.from(document.querySelectorAll(exact)).filter(isVis).length !== 1)
        return null;
    for (const sel of sels) {
        const prices = this.querySelectorAll(sel);
        if (prices.length > 1) return null;
        const text = prices[0]?.innerText ?? prices[0]?.textContent;
        if (text?.trim()) return [text, null, null, null];
    }
    return [null, this.getAttribute('data-outcome'), this.getAttribute('data-odds'), this.innerText];
}"""


def _unique_outcome_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("ambiguous Fortuna outcome")
    return fields


def _market_label(text):
    return re.sub(r"^([12])\.\s*(?=polčas\b)", r"\1. ", _norm_text(text), flags=re.I)


_TEAM_GOALS = re.compile(r"([^:]+):? počet gólov v zápase(?: ([0-9]+[.,][0-9]+))?", re.I)


def _goal_headings(market, selection, event_name):
    """Only the team separator and a line repeated on the option may be omitted."""
    match = _TEAM_GOALS.fullmatch(_norm_ci(market))
    if not match:
        return None
    team, line = match.groups()
    teams = re.split(r" (?:-|–|—|vs\.?) ", _norm_ci(event_name))
    tip = re.fullmatch(r"(?:menej|viac) ako ([0-9]+[.,][0-9]+)", _norm_ci(selection))
    if (len(teams) != 2 or not all(teams) or teams.count(team) != 1
            or not tip or (line and line != tip[1])):
        return ()
    return tuple(f"{team}{sep} počet gólov v zápase{suffix}"
                 for sep in (":", "") for suffix in ("", " " + tip[1]))


_GOAL_CARD = """el => {
    const card = el.closest('.match-detail-card');
    if (!card || card.parentElement?.closest('.match-detail-card')) return null;
    const heads = card.querySelectorAll('h2');
    const names = el.querySelectorAll('.odds-button__name,[data-test="odds-button-name"],.odds-name,.selection-name');
    if (heads.length > 1 || names.length !== 1 || !names[0].getClientRects().length) return null;
    return [card.getAttribute('aria-label'), heads[0]?.innerText, names[0].innerText];
}"""


def _goal_pick_matches(el, headings, selection):
    if headings is None:
        return True
    if isinstance(el, _ReadNode):
        snap = el.data["card"]
    elif isinstance(el, ActiveCdpElement):
        snap = el._call_on_remote(f"function(){{return ({_GOAL_CARD})(this);}}")
    elif isinstance(el, PlaywrightElement):
        snap = el._locator.evaluate(_GOAL_CARD, timeout=500)
    else:
        return False
    if not snap or _norm_ci(snap[2]) != _norm_ci(selection):
        return False
    labels = [_norm_ci(value) for value in snap[:2] if value]
    return bool(labels) and all(label in headings for label in labels)


def _pick_read(el, headings):
    # Read the same bound button each time; never reuse an observation across the hit proof.
    names = (*_CONTROL_ATTRS, "data-id", "data-selection-id", "data-outcome-id", "data-market-id",
             "aria-pressed", "data-outcome", "data-suspended", "disabled", "aria-disabled")
    row = el._call_on_remote("""function([names, goal]) {
        """ + _CDP_TICKET_VISIBILITY + """
        const control = (""" + _CDP_STAKE_FIELD_SNAPSHOT_JS + """).call(this, names);
        return {attrs:control.attrs, text:control.inner_text, visible:this.isConnected && isVis(this),
                card:goal ? (""" + _GOAL_CARD + """)(this) : null};
    }""", [{"value": [names, bool(headings)]}])
    return _ReadNode(row)


def _leg_labels(raw: str) -> Optional[tuple[str, str, str]]:
    # Observed leg: optional kickoff, event, market : selection, odds, optional competition.
    lines = [text for line in raw.splitlines() if (text := _norm_text(line))]
    if lines and re.fullmatch(r"(?:dnes|zajtra) (?:[01]?[0-9]|2[0-3]):[0-5][0-9]", lines[0], re.I):
        lines.pop(0)
    elif len(lines) == 5:
        # Only a separate calendar line in the event / choice / odds / competition layout.
        kickoff = re.fullmatch(
            r"(\w{2}) ([0-9]{2})\. ([0-9]{2})\. ([0-9]{4}) (?:[01][0-9]|2[0-3]):[0-5][0-9]",
            lines[0],
        )
        if not kickoff or lines[1].count(" - ") != 1 or lines[4].count(" / ") != 1:
            return None
        weekday, day, month, year = kickoff.groups()
        try:
            index = date(int(year), int(month), int(day)).weekday()
        except ValueError:
            return None
        if weekday.casefold() != ("po", "ut", "st", "št", "pi", "so", "ne")[index]:
            return None
        lines.pop(0)
    if (len(lines) == 5 and re.fullmatch(r"(?:40|48|60|90):00", lines[-1])
            and " / " in lines[3] and ":" not in lines[3] and re.fullmatch(r"\d+[.,]\d{1,4}", lines[2])):
        lines.pop()
    if len(lines) == 4 and " / " in lines[-1] and ":" not in lines[-1]:
        lines.pop()
    if len(lines) != 3 or not re.fullmatch(r"\d+[.,]\d{1,4}", lines[2]):
        return None
    event, label, _ = lines
    market, sep, selection = label.rpartition(":")
    if (":" in event or not sep or
            (":" in market and not re.fullmatch(r"[12]\.\s*polčas:\s*[^:]+", market, re.I)
             and not _TEAM_GOALS.fullmatch(market.strip()))):
        return None
    market, selection = market.strip(), selection.strip()
    return (event, market, selection) if market and selection else None


def _has_css_class(el: BrowserElement, class_name: str) -> bool:
    cls = el.get_attribute("class") or ""
    return class_name in cls.split()


class FortunaSKAdapter(BaseBrowserExecutionAdapter):
    """Active browser execution adapter for FortunaSK (600s / 10 min online storno)."""

    BOOKMAKER = "FortunaSK"
    _submit_label_shows_stake = True
    _dry_submit_amount_re = re.compile(r"ZAPLATIŤ A STAVIŤ ([1-9][0-9]*,[0-9]{2} €)")
    _payout_may_blur = True
    _requested_match_url: Optional[str] = None
    prepare_leg = _with_dismiss_context(BaseBrowserExecutionAdapter.prepare_leg, "PREPARE")
    recheck_prepared_leg = _with_dismiss_context(BaseBrowserExecutionAdapter.recheck_prepared_leg, "RECHECK")
    # The sticky-header retry in _prepare_click_target needs the context for removals too.
    clear_prepared_leg = _with_dismiss_context(BaseBrowserExecutionAdapter.clear_prepared_leg, "CLEANUP")
    clear_owned_leg = _with_dismiss_context(BaseBrowserExecutionAdapter.clear_owned_leg, "CLEANUP")

    # No captured page proves what this choice looks like when lower odds are refused, and the visible
    # text equals the element's own default label. Until the owner captures it, LIVE stops here.
    submit_leg = with_submit_evidence(BaseBrowserExecutionAdapter.submit_leg)

    def _read_odds_policy(self) -> Optional[str]:
        """A missing, ambiguous or unreadable choice never proves a refusal of lower odds."""
        try:
            labels = self._driver.query_all("#combine-betslip-odds-policy .fortuna-smart-dropdown__trigger-label")
            if len(labels) != 1 or labels[0].is_visible() is not True:
                return None
            text = labels[0].inner_text()
            return text if type(text) is str and text.strip() else None
        except _GUARD_ERRORS:
            return None

    def _odds_policy(self) -> str:
        # Base treats None as "no such control" and skips the check. Translate
        # unknown to its mandatory veto and never send a page label to audit.
        return "" if self._read_odds_policy() is None else "unverified"

    def _storno_evidence(self, prepared):
        # Never infer current ticket eligibility from the operator's general time window.
        if not isinstance(self._driver, ActiveCdpPageDriver) or not prepared._leg_identity:
            return None
        try:
            proved = _page_read(self._driver, r"""
                const [wrap, leg, market, selection] = arg;
                const slips = document.querySelectorAll(wrap), rows = document.querySelectorAll(leg);
                if (slips.length !== 1 || rows.length !== 1 || !isVis(rows[0]) ||
                    !slips[0].contains(rows[0]) || !market || !selection ||
                    rows[0].dataset.selectionId !== selection || rows[0].dataset.marketId !== market)
                    return false;
                const lines = slips[0].innerText.split(/\n/).map(x => x.trim())
                    .filter(x => /storn|zruš|cancel/i.test(x));
                if (lines.length !== 1 || lines[0] !== 'Online storno tiketu je dostupné') return false;
                return Array.from(slips[0].children).some(el => el.tagName === 'P' &&
                    isVis(el) && !el.contains(rows[0]) && !el.childElementCount && el.innerText.trim() === lines[0]);
            """, [",".join(self._selectors.betslip_wrapper), ",".join(self._selectors.betslip_leg),
                  prepared.market_id, prepared.selection_id])
            if proved is True and self._still_valid(prepared._leg_identity, prepared.min_acceptable_odds,
                                                     observed_odds=prepared.observed_odds):
                return True
        except BrowserDriverError:
            pass
        return None

    def _preparing_cdp(self):
        context = _dismiss_context.get()
        return (isinstance(self._driver, ActiveCdpPageDriver) and context
                and context[0] is self and context[3] == "PREPARE")

    def check_session_health(self, **kwargs):
        if not self._preparing_cdp() or type(self._driver).query_all is not ActiveCdpPageDriver.query_all:
            return super().check_session_health(**kwargs)
        # Keep the original driver (including its navigation and input guards) untouched.
        reader = copy(self)
        reader._driver = _HealthRead(self._driver, self._selectors)
        reader._capture_dom_html = self._capture_dom_html
        reader._safe_screenshot = self._safe_screenshot
        reader._record_audit = self._record_audit
        return BaseBrowserExecutionAdapter.check_session_health(reader, **kwargs)

    def _capture_dom_html(self, selectors=()):
        if self._preparing_cdp() and selectors:
            paired = self._audit_market and selectors in (
                self._selectors.betslip_wrapper, self._selectors.market_container_selectors)
            groups = (self._selectors.betslip_wrapper, self._audit_market) if paired else (selectors,)
            try:
                parts = _page_read(self._driver, """
                    return arg.map(group => {
                        for (const sel of group) {
                            const html = document.querySelector(sel)?.outerHTML;
                            if (html) return html;
                        }
                        return '';
                    });
                """, groups)
                if any(parts):
                    return "\n".join(parts)
            except BrowserDriverError:
                pass  # Preserve the original selector and whole-document fallbacks.
        return super()._capture_dom_html(selectors)

    def _betslip_leg_elements(self):
        if not self._preparing_cdp():
            return super()._betslip_leg_elements()
        s = self._selectors
        children = tuple(dict.fromkeys(("[data-event-id]", "[data-market-id]", "[data-selection-id]",
                                       *s.betslip_selection_id, *s.betslip_match, *s.betslip_selection,
                                       *s.betslip_odds, *s.betslip_suspended)))
        # Spend the observation budget once. Subsequent reads, including post-blur, must be immediate.
        wait_ms = min(750, int(1000 * self._action_timeout_s)) if self._await_ticket else 0
        self._await_ticket = False
        rows = _page_read(self._driver, _TICKET_JS, [wait_ms, ",".join(s.betslip_leg), children], wait=bool(wait_ms))
        return [_ReadNode(row) for row in rows]

    def _leg_identity(self, el, info, **kwargs):
        if isinstance(el, _ReadNode):
            # The odds audit can run between the first observation and identity binding.
            fresh = self._betslip_leg_elements()
            if len(fresh) != 1 or fresh[0].data != el.data:
                return None
        return super()._leg_identity(el, info, **kwargs)

    def _url_matches_requested(self) -> bool:
        return _fortuna_url_matches(self._requested_match_url, self._driver.url)

    def _default_selector_map(self) -> ActiveSelectorMap:
        return FORTUNA_ACTIVE_SELECTORS

    def _occlusion_meta(self, *, selector, exc=None):
        meta = super()._occlusion_meta(selector=selector, exc=exc)
        error = exc if exc is not None else getattr(self, "_last_hit_error", None)
        evidence = getattr(error, "_fortuna_dismiss", None)
        if evidence:
            meta.update(evidence)
        elif meta.get("hit_reason") == "occluded" and selector == self._selectors.betslip_clear_button[0]:
            meta.update(dismiss_target="remove", dismiss_phase="remove", close_count="unknown",
                        dismiss_veto="not_attempted")
        return meta

    def _scroll_element_center(self, el: BrowserElement) -> None:
        try:
            if isinstance(el, ActiveCdpElement):
                el._call_on_remote("function(){this.scrollIntoView({block:'center',inline:'nearest'});return true;}")
            elif isinstance(el, PlaywrightElement):
                el._locator.evaluate("e => { e.scrollIntoView({block:'center',inline:'nearest'}); return true; }", timeout=500)
            else:
                el.scroll_into_view()
        except _GUARD_ERRORS:
            return
        self._driver.wait_ms(40)

    def _stake_behind_footer(self, el, blocked, context):
        """Only select a scroll strategy. The normal hit proof is mandatory afterwards."""
        if (not context or context[0] is not self or context[3] != "PREPARE"
                or not isinstance(blocked.portal, Mapping) or blocked.portal.get("present") is not False
                or not isinstance(blocked.close, Mapping) or blocked.close.get("present") is not False):
            return False
        args = [blocked.cx, blocked.cy, ",".join(self._selectors.betslip_wrapper),
                _MODAL + ', dialog, [role="dialog"], [aria-modal="true"]']
        if isinstance(el, ActiveCdpElement):
            return el._call_on_remote("function(a){return (" + _STICKY_STAKE_COVER + ")(this,a)}",
                                      [{"value": args}]) is True
        if isinstance(el, PlaywrightElement) and el._pinned:
            return el._locator.evaluate(_STICKY_STAKE_COVER, args) is True
        return False

    def _scroll_odds_button(self, el: BrowserElement) -> None:
        # One scroll to a non-centre viewport slot, so a fixed cover at the old centre misses.
        move = ("const r = %s.getBoundingClientRect(); const vh = window.innerHeight || 1;"
                " const c = r.top + r.height / 2;"
                " window.scrollBy(0, c - (c < vh / 2 ? vh * 0.75 : vh * 0.25)); return true;")
        try:
            if isinstance(el, ActiveCdpElement):
                el._call_on_remote("function(){" + move % "this" + "}")
            elif isinstance(el, PlaywrightElement):
                el._locator.evaluate("e => {" + move % "e" + "}", timeout=500)
            else:
                el.scroll_into_view()
        except _GUARD_ERRORS:
            return

    def _wait_scroll_settle(self, el: BrowserElement) -> None:
        # Smooth scrolling can animate; re-read the box until it stops moving, bounded.
        previous = None
        for _ in range(6):
            box = el.bounding_box()
            current = (box.x, box.y) if box is not None and box.is_valid else None
            if current is not None and current == previous:
                return
            previous = current
            self._driver.wait_ms(50)

    def _prepare_click_target(self, el: BrowserElement) -> tuple[Optional[tuple[int, int]], Optional[str]]:
        # This adapter must not activate on an older, coordinate-only browser driver.
        if isinstance(el, (ActiveCdpElement, PlaywrightElement)) and not callable(getattr(el, "assert_hit_target", None)):
            return None, "hit_target_unverifiable"
        context = _dismiss_context.get()
        if (type(el) is ActiveCdpElement and el._point is None and el._proof is None
                and context and context[0] is self and context[3] == "PREPARE"
                and "assert_hit_target" not in vars(el)):
            self._last_prepare_click_scrolled = False
            try:
                initial = _InitialHit(el, ",".join(self._selectors.betslip_wrapper))
            except BrowserDriverError as exc:
                self._last_hit_error = exc
                return None, "hit_target_unverifiable"
            err = self._assert_hit_target_safe(initial)
            if not err:
                return el._point, None
            if getattr(self._last_hit_error, "reason", None) == "scroll-required":
                xy, err = super()._prepare_click_target(el)
            else:
                xy, err = None, f"hit_target_blocked:{err}"
        else:
            xy, err = super()._prepare_click_target(el)
        blocked = getattr(self, "_last_hit_error", None)
        if not err or getattr(blocked, "reason", None) != "occluded":
            return xy, err
        meta = dict(dismiss_target="other", dismiss_phase="lookup", close_count="unknown", dismiss_veto="not_eligible")
        blocked._fortuna_dismiss = meta
        try:
            if not self._dismiss_blocker(el, blocked, meta):
                # Fixed sticky top-header occlusion (no modal/portal, no close button):
                # center-scroll stake input / remove button once instead of leaving it under <header>.
                detail = getattr(blocked, "detail", None)
                portal = detail.get("portal") if isinstance(detail, Mapping) else None
                portal_present = isinstance(portal, Mapping) and portal.get("present") is True
                cy = getattr(blocked, "cy", None)
                data_test = el.get_attribute("data-test")
                odds_button = data_test == "odds-button" or "odds-button" in (el.get_attribute("class") or "").split()
                if context and context[3] == "PREPARE" and odds_button and not portal_present:
                    # Market groups slide open under the odds. Nothing was pressed, so test the same element again.
                    for _ in range(5):
                        dispose = getattr(el, "dispose_hit_proof", None)
                        if callable(dispose):
                            dispose()
                        self._driver.wait_ms(100)
                        retry_xy, retry_err = super()._prepare_click_target(el)
                        if not retry_err and retry_xy is not None:
                            return retry_xy, None
                    # Exactly one scroll moves the button out from under a fixed cover;
                    # the complete existing hit check then decides. Never click through.
                    dispose = getattr(el, "dispose_hit_proof", None)
                    if callable(dispose):
                        dispose()
                    self._scroll_odds_button(el)
                    self._wait_scroll_settle(el)
                    retry_xy, retry_err = super()._prepare_click_target(el)
                    if not retry_err and retry_xy is not None:
                        return retry_xy, None
                    self._last_hit_error = blocked
                    return None, err
                if (
                    data_test in ("betslip-payin-input", "betslip-leg-remove-button")
                    and meta.get("close_count") == "0"
                    and not portal_present
                    and isinstance(cy, (int, float))
                    and not isinstance(cy, bool)
                    and (cy < 220 or (cy >= 220 and data_test == "betslip-payin-input"))
                ):
                    pin = cy >= 220 and isinstance(el, PlaywrightElement)
                    with (el._pin(500) if pin else nullcontext(el)) as original:
                        if cy >= 220 and not self._stake_behind_footer(original, blocked, context):
                            self._last_hit_error = blocked
                            return xy, err
                        dispose = getattr(el, "dispose_hit_proof", None)
                        if callable(dispose):
                            dispose()
                        self._scroll_element_center(el)
                        retry_xy, retry_err = super()._prepare_click_target(el)
                        if pin and not retry_err and el._locator.evaluate(
                                "(el, old) => el === old", original._locator, timeout=500) is not True:
                            el.dispose_hit_proof()
                            meta["dismiss_veto"] = "target_replaced"
                            self._last_hit_error = blocked
                            return None, err
                    if not retry_err and retry_xy is not None:
                        return retry_xy, None
                    retry_blocked = getattr(self, "_last_hit_error", None)
                    if retry_blocked is not None:
                        meta["dismiss_veto"] = "sticky_scroll_retry_failed"
                        retry_blocked._fortuna_dismiss = meta
                    else:
                        self._last_hit_error = blocked
                    return retry_xy, retry_err
                self._last_hit_error = blocked
                return xy, err
            return super()._prepare_click_target(el)
        except _GUARD_ERRORS as exc:
            if meta["dismiss_phase"] == "close" and str(exc) == "Click delivery uncertain":
                meta["dismiss_veto"] = "delivery_uncertain"
            self._last_hit_error = exc if isinstance(exc, type(blocked)) else BrowserDriverError(
                "Dismiss target could not be verified")
            self._last_hit_error._fortuna_dismiss = meta
            return None, "hit_target_unverifiable"

    def _dismiss_blocker(self, el: BrowserElement, blocked: Any, meta: dict) -> bool:
        target = el.get_attribute("data-test")
        meta["dismiss_target"] = {"betslip-leg-remove-button": "remove", "betslip-payin-input": "stake"}.get(target, "other")
        if target not in ("betslip-leg-remove-button", "betslip-payin-input") and (
            "odds-button" not in (el.get_attribute("class") or "").split() or not el.get_attribute("data-id")
        ):
            return False
        if meta["dismiss_target"] == "other":
            meta["dismiss_target"] = "pick"
        context = _dismiss_context.get()
        if not context or context[0] is not self or blocked.cx is None or blocked.cy is None:
            return False
        _, audit, leg, state, unhealthy = context
        if isinstance(audit, AuditRecorder) and "dismiss_overlay" not in VALID_AUDIT_ACTIONS:
            return False
        meta["dismiss_veto"] = "unverified"
        buttons = [b for b in self._driver.query_all(_CLOSE) if b.is_visible()]
        meta["close_count"] = ("0", "1", "2+")[min(len(buttons), 2)]
        if len(buttons) != 1:
            meta["dismiss_veto"] = "close_count_multi" if buttons else "close_count_0"
            return False
        meta["dismiss_phase"] = "guard"
        if _is_unsafe_control(buttons[0]):
            meta["dismiss_veto"] = "unsafe_button"
            return False
        button = buttons[0]
        args = [_MODAL, _CLOSE, blocked.cx, blocked.cy]
        pin = handle = None
        try:
            # Establish the obstruction before any driver call that can scroll the page.
            if isinstance(button, PlaywrightElement) and isinstance(el, PlaywrightElement):
                pin = el._locator.element_handle(timeout=500)
                handle = button._locator.element_handle(timeout=500)
                if not pin or not handle or not _close_allowed(handle.evaluate(_BLOCKER_CLOSE, args), meta):
                    return False
                close = PlaywrightElement(_CloseHandle(handle, args, meta))
            elif isinstance(button, ActiveCdpElement):
                close = _CdpClose(button, args, meta)
                if not close.safe():
                    return False
            else:
                return False
            health = self.check_session_health(record_audit=False)
            if not health.healthy:
                meta["dismiss_veto"] = "session_unhealthy"
                unhealthy.append(health)
                return False
            meta.update(dismiss_phase="close", dismiss_veto="close_unclickable")
            close_xy, close_err = super()._prepare_click_target(close)
            if close_err or not close_xy:
                return False
            before = self._safe_screenshot() if audit is not None else None
            close.click(timeout_ms=600)
            meta.pop("dismiss_veto")
            self._record_audit(audit=audit, leg=leg, state=state, action="dismiss_overlay", click_xy=close_xy,
                               meta=meta.copy(),
                               selector=_CLOSE, outcome="clicked", mark_click=True, before_screenshot=before,
                               after_screenshot=self._safe_screenshot() if audit is not None else None)
            meta.update(dismiss_phase="after_close", dismiss_veto="unverified")
            health = self.check_session_health(audit=audit, leg=leg, state=state)
            if not health.healthy:
                meta["dismiss_veto"] = "session_unhealthy"
                unhealthy.append(health)
                raise type(blocked)("Session changed after dismiss", reason="session_unhealthy")
            if pin is not None and not el._locator.evaluate("(el, old) => el === old", pin, timeout=500):
                meta["dismiss_veto"] = "target_replaced"
                raise type(blocked)("Target replaced after dismiss", reason="detached")
            return True
        finally:
            if handle is not None:
                handle.dispose()
            if pin is not None:
                pin.dispose()

    def _confirmed_empty(self) -> tuple[bool, str]:
        empty, reason = self._is_betslip_clean_empty()
        if not empty:
            return False, reason
        # An unmounted slip during hydration is not proof of removal.
        _, markers = self._query_visible(self._selectors.betslip_empty_markers)
        if not markers:
            wrapper, markers = self._query_visible(self._selectors.betslip_wrapper)
            if wrapper == ".betslip-container-root .betslip" and len(markers) == 1:
                markers = [p for p in markers[0].query_all("p.text-content-primary")
                           if p.is_visible() and _norm_ci(p.inner_text()) == "tiket je prázdny"]
        if len(markers) == 1 and any(
            _norm_ci(s) == _norm_ci(markers[0].inner_text()) for s in self._selectors.betslip_empty_texts
        ):
            return True, "ok"
        return False, "empty_marker_missing"

    def clear_betslip(
        self,
        *,
        prepared: Any = None,
        mark: Optional[_LegMark] = None,
        audit: Any = None,
        leg: Optional[str] = None,
        dry_run: Optional[bool] = None,
    ) -> bool:
        """Ownership-verified guarded removal; never clears unowned or foreign picks."""
        if isinstance(self._resolve_audit(audit), AuditRecorder) and "clear_betslip" not in VALID_AUDIT_ACTIONS:
            return False
        return BaseBrowserExecutionAdapter.clear_betslip(
            self,
            prepared=prepared,
            mark=mark,
            audit=audit,
            leg=leg,
            dry_run=dry_run,
        )

    clear_betslip = _with_dismiss_context(clear_betslip, "CLEANUP")

    @staticmethod
    def _is_password_input_dormant(el: BrowserElement) -> bool:
        """Return True ONLY when a password input is genuinely dormant/non-interactive.

        Detects hidden, disabled, aria-hidden/inert, 0x0/1x1 collapsed, offscreen,
        zero-opacity, and overflow-clipped-ancestor inputs while returning False
        (fail-closed) for any genuinely visible interactive login password field.
        """
        if not el.is_visible() or not el.is_enabled():
            return True
        if el.get_attribute("hidden") is not None or el.get_attribute("inert") is not None:
            return True
        if (el.get_attribute("aria-hidden") or "").strip().lower() == "true":
            return True
        if (el.get_attribute("data-dormant") or "").strip().lower() == "true":
            return True
        if (el.get_attribute("data-clipped-ancestor") or "").strip().lower() == "true":
            return True

        cls_tokens = set((el.get_attribute("class") or "").split())
        if cls_tokens & {"hidden", "sr-only", "visually-hidden", "opacity-0", "w-0", "h-0"}:
            return True

        style_compact = re.sub(r"\s+", "", (el.get_attribute("style") or "").lower())
        if any(
            tok in style_compact
            for tok in (
                "display:none",
                "visibility:hidden",
                "visibility:collapse",
                "opacity:0;",
                "clip:rect(0",
                "clip-path:inset(100%",
                "clip-path:inset(50%",
            )
        ) or style_compact.endswith("opacity:0"):
            return True

        box = el.bounding_box()
        if box is not None:
            if box.width <= 1.0 or box.height <= 1.0:
                return True
            if box.x + box.width <= 0.0 or box.y + box.height <= 0.0:
                return True

        # Real Playwright Locator: read-only ancestor & viewport clipping inspection.
        locator = getattr(el, "_locator", None)
        eval_fn = getattr(locator, "evaluate", None)
        if callable(eval_fn):
            try:
                is_dormant_js = eval_fn(
                    """el => {
                        const r = el.getBoundingClientRect();
                        const vw = window.innerWidth || document.documentElement.clientWidth || 0;
                        const vh = window.innerHeight || document.documentElement.clientHeight || 0;
                        if (!r || r.width <= 1 || r.height <= 1) return true;
                        if (r.right <= 0 || r.bottom <= 0) return true;
                        if (vw > 0 && r.left >= vw) return true;
                        if (vh > 0 && r.top >= vh) return true;
                        let cur = el;
                        while (cur && cur.nodeType === 1) {
                            if (
                                cur.hasAttribute('hidden') ||
                                cur.hasAttribute('inert') ||
                                (cur.getAttribute('aria-hidden') || '').toLowerCase() === 'true'
                            ) {
                                return true;
                            }
                            const cs = window.getComputedStyle(cur);
                            if (!cs) break;
                            if (cs.display === 'none' || cs.visibility === 'hidden' || cs.visibility === 'collapse') {
                                return true;
                            }
                            if (parseFloat(cs.opacity) === 0) return true;
                            if (cs.clip === 'rect(0px, 0px, 0px, 0px)') return true;
                            if (cs.clipPath && /inset\\(\\s*(?:50|100)%/.test(cs.clipPath)) return true;
                            if (cur !== el) {
                                const cr = cur.getBoundingClientRect();
                                const ov = (cs.overflow || '') + ' ' + (cs.overflowX || '') + ' ' + (cs.overflowY || '');
                                if (/(?:hidden|clip)/.test(ov)) {
                                    if (cr.width <= 1 || cr.height <= 1) return true;
                                    if (r.right <= cr.left || r.left >= cr.right || r.bottom <= cr.top || r.top >= cr.bottom) {
                                        return true;
                                    }
                                }
                            }
                            cur = cur.parentElement;
                        }
                        return false;
                    }""",
                    timeout=2000,
                )
                if bool(is_dormant_js):
                    return True
            except Exception:
                pass

        # Real ActiveCdpElement: read-only computed style inspection.
        cdp_drv = getattr(el, "_driver", None)
        node_id = getattr(el, "_node_id", None)
        if cdp_drv is not None and isinstance(node_id, int) and callable(getattr(cdp_drv, "_send", None)):
            try:
                style_res = cdp_drv._send("CSS.getComputedStyleForNode", {"nodeId": node_id})
                styles = {
                    str(e.get("name", "")).lower(): str(e.get("value", "")).strip().lower()
                    for e in (style_res.get("computedStyle") or ())
                    if isinstance(e, dict)
                }
                if styles.get("display") == "none" or styles.get("visibility") in ("hidden", "collapse"):
                    return True
                if styles.get("opacity") in ("0", "0.0"):
                    return True
                if styles.get("clip") == "rect(0px, 0px, 0px, 0px)":
                    return True
                if "inset(100%" in styles.get("clip-path", "") or "inset(50%" in styles.get("clip-path", ""):
                    return True
            except Exception:
                pass

        return False

    def _should_ignore_dormant_password_gate(self, gate: AccessGateVerdict) -> bool:
        """Handle live FortunaSK false-positive dormant hidden ``<input type="password">``.

        Per ``/tmp/ag-main-r21-logged-in-dom.md`` L57-58, normal browsable ``ifortuna.sk``
        pages embed a hidden/modal password input in the DOM. Return ``True`` ONLY when
        every ``input[type="password"]`` element is genuinely dormant (hidden, disabled,
        0x0/1x1, offscreen, zero-opacity, or clipped by an ancestor) — ALWAYS fail closed
        on any genuinely visible interactive login password input or explicit login URL/
        title/copy/wall gate!
        """
        if gate.kind == AccessGateKind.LOGIN_REQUIRED:
            if gate.reason not in _FORTUNA_DORMANT_PW_REASONS and not gate.reason.startswith("login_wall_modal:"):
                return False
            pw_els = self._driver.query_all('input[type="password"]')
            if not pw_els:
                return False
            return all(self._is_password_input_dormant(el) for el in pw_els)
        if gate.kind == AccessGateKind.NONE and gate.signals.has_login_input:
            pw_els = self._driver.query_all('input[type="password"]')
            return all(self._is_password_input_dormant(el) for el in pw_els)
        return False

    def _detect_2fa_challenge(self, body_low: str) -> Optional[str]:
        # The second step need not use autocomplete=one-time-code.
        if isinstance(self._driver, ActiveCdpPageDriver):
            match = (self._driver.otp if isinstance(self._driver, _HealthRead) else
                     _page_read(self._driver, _OTP_JS, (_EXTRA_OTP, *self._selectors.two_fa_selectors)))
            if match == _EXTRA_OTP:
                return "fortuna_verification_input"
            if match:
                return f"2fa_selector:{match}"
            return next((f"2fa_text:{m}" for m in _TWO_FA_TEXT_MARKERS if m in body_low), None)
        if any(el.is_visible() for el in self._driver.query_all(_EXTRA_OTP)):
            return "fortuna_verification_input"
        return super()._detect_2fa_challenge(body_low)

    def _detect_bookmaker_logged_out(self, body_raw: str) -> Optional[str]:
        if isinstance(self._driver, ActiveCdpPageDriver):
            toasts, guest = (self._driver.guest if isinstance(self._driver, _HealthRead) else
                             _page_read(self._driver, _GUEST_JS, _GUEST_CONTROLS))
        else:
            toasts = [el.inner_text() for el in self._driver.query_all(".info-card__text") if el.is_visible()]
            guest = next((sel for sel in _GUEST_CONTROLS
                          if any(el.is_visible() for el in self._driver.query_all(sel))), None)
        for text in toasts:
            txt = _norm_ci(text)
            if "nie ste prihlásený" in txt or "nie ste prihlaseny" in txt:
                return "fortuna_toast:nie_ste_prihlaseny"
        if guest:
            return f"fortuna_guest_marker:{guest}"

        # 3. Fallback body-text toast match
        low_body = _norm_ci(body_raw)
        if "nie ste prihlásený." in low_body or "nie ste prihlaseny." in low_body:
            return "fortuna_body:nie_ste_prihlaseny"
        return None

    def _read_logged_in_and_balance(self) -> tuple[bool, Optional[int], Optional[str], Optional[str]]:
        """Verify POSITIVE FortunaSK logged-in header evidence (fail-closed on empty shells!)."""
        matched_sel: Optional[str] = None

        # 0. Verified live R21.2 authenticated header box (#user-box-view / #my-account-button / #user-box)
        displays = self._selectors.balance_display
        if isinstance(self._driver, ActiveCdpPageDriver) and displays:
            snap = (self._driver.header if isinstance(self._driver, _HealthRead) else
                    _page_read(self._driver, _HEADER_JS, (_HEADER_BOXES, displays, self._selectors.logged_in_indicators)))
            if snap is not None:
                matched_sel, rows = snap
                if not matched_sel:
                    return False, None, None, None
                parsed, text, _ = resolve_session_balance(rows)
                return True, parsed, sanitize_text(_norm_text(text)) if text else None, matched_sel
        else:
            for sel in _HEADER_BOXES:
                if any(el.is_visible() for el in self._driver.query_all(sel)):
                    matched_sel = sel
                    break

        # 1. Verified live mount point: div#my-account-app populated and NOT .w-0
        if matched_sel is None:
            for el in self._driver.query_all("div#my-account-app"):
                if not el.is_visible() or _has_css_class(el, "w-0"):
                    continue
                if _norm_text(el.inner_text()) or any(c.is_visible() for c in el.query_all("a, button, [data-test]")):
                    matched_sel = "div#my-account-app"
                    break

        # 2. Verified live URHH session timer: div#uwpLoginTimeCounter[aria-label="Trvanie relácie"] populated
        if matched_sel is None:
            for sel in ('div#uwpLoginTimeCounter[aria-label="Trvanie relácie"]', "div#uwpLoginTimeCounter"):
                for el in self._driver.query_all(sel):
                    if el.is_visible() and _norm_text(el.inner_text()):
                        matched_sel = sel
                        break
                if matched_sel is not None:
                    break

        # 3. Verified live notification hub: div#notification-hub-app visible and NOT .hidden
        if matched_sel is None:
            for el in self._driver.query_all("div#notification-hub-app"):
                if el.is_visible() and not _has_css_class(el, "hidden"):
                    matched_sel = "div#notification-hub-app"
                    break

        # 3b. Header-scoped deposit link ONLY (NEVER match the 17 footer payment icons linking to /my-account/deposit!)
        if matched_sel is None:
            for sel in ('header#header a[href="/my-account/deposit"]', 'header a[href="/my-account/deposit"]'):
                if any(el.is_visible() for el in self._driver.query_all(sel)):
                    matched_sel = sel
                    break

        # 4. Provisional inner authenticated selectors (also usable in mocks / overrides)
        if matched_sel is None:
            for sel in self._selectors.logged_in_indicators:
                if sel in (
                    "div#user-box-view",
                    "button#my-account-button",
                    "div#user-box",
                    "div#user-box-view-mobile",
                    'header#header a[href="/my-account/deposit"]',
                    "div#my-account-app",
                    'div#uwpLoginTimeCounter[aria-label="Trvanie relácie"]',
                    "div#notification-hub-app",
                ):
                    continue
                if any(el.is_visible() for el in self._driver.query_all(sel)):
                    matched_sel = sel
                    break

        balance_minor, text, balance_sel = read_session_balance(self._driver.query_all, displays)
        balance_text = sanitize_text(_norm_text(text)) if text else None
        is_logged_in = bool(matched_sel is not None or balance_minor is not None)
        return is_logged_in, balance_minor, balance_text, (matched_sel or balance_sel)

    def _find_scoped_storno_button(self, ticket_row: BrowserElement) -> tuple[Optional[str], list[BrowserElement]]:
        sel, btns = super()._find_scoped_storno_button(ticket_row)
        if btns:
            return sel, btns
        # Scoped fallback strictly INSIDE the matched ticket row / detail container:
        # match explicit "Storno" / "Stornovať" button text/aria-label (NEVER page-wide!).
        text_matches: list[BrowserElement] = []
        for el in ticket_row.query_all("button"):
            if not el.is_visible():
                continue
            label = _norm_text(el.inner_text())
            aria = _norm_text(el.get_attribute("aria-label"))
            if (label and _FORTUNA_STORNO_LABEL_RE.match(label)) or (aria and _FORTUNA_STORNO_LABEL_RE.match(aria)):
                text_matches.append(el)
        if text_matches:
            return "button[text~=Storno]", text_matches
        return None, []

    def _read_betslip_leg_info(self, leg_el: BrowserElement) -> dict[str, Any]:
        info = super()._read_betslip_leg_info(leg_el)
        if "raw_text" not in info:
            # Older base lacks the single-read identity snapshot and the pre-click veto.
            info["suspended"] = True
            return info
        labels = _leg_labels(info["raw_text"])
        if not labels:
            info["identity_conflict"] = True
            return info
        event, market, selection = labels
        explicit = _norm_text(info["selection_text"])
        if ":" in explicit:
            name, explicit = explicit.rsplit(":", 1)
            if _market_label(name).casefold() != _market_label(market).casefold():
                info["identity_conflict"] = True
        if ((info["match_text"] and _norm_ci(info["match_text"]) != _norm_ci(event))
                or (info["selection_text"] and _norm_ci(explicit) != _norm_ci(selection))):
            info["identity_conflict"] = True
        info.update(match_text=event, market_text=market, selection_text=selection)
        if info["selection_id"]:  # The labels alone are the same in a rematch.
            info["slip_key"] = [event, market, selection]
        return info

    def _leg_labels_match(self, leg_info, *, market, selection, event_name):
        headings = _goal_headings(market, selection, event_name)
        if headings is not None:
            if _norm_ci(leg_info.get("market_text")) not in headings or not leg_info.get("match_text"):
                return False
            market = leg_info["market_text"]
        return super()._leg_labels_match(
            {**leg_info, "market_text": _market_label(leg_info.get("market_text"))},
            market=_market_label(market), selection=selection, event_name=event_name)

    def _audit_market_selectors(self, market, market_id, selection_id):
        if not selection_id or not re.fullmatch(r"[\w:.-]+", selection_id):
            return ()
        button = f'button.odds-button[data-id="{selection_id}"]'
        label = _market_label(market).replace("\\", "\\\\").replace('"', '\\"')
        return (f'.match-detail-card:has({button})', button, f'.match-detail-card[aria-label="{label}"]')

    @staticmethod
    def _native_pick_matches(el: BrowserElement, selection_id: Optional[str], market_id: Optional[str]) -> bool:
        # UFO identifiers are opaque. An option suffix is neither a market nor an event ID.
        native, sid, oid, mid, pressed, raw = _pick_attributes(
            el, "data-id", "data-selection-id", "data-outcome-id", "data-market-id", "aria-pressed", "data-outcome"
        )
        if not selection_id or native != selection_id or sid not in (None, selection_id) or oid not in (None, selection_id):
            return False
        if mid is not None and (not mid.strip() or (market_id and mid != market_id)):
            return False
        if (pressed or "").strip().lower() == "true":
            return False
        if raw is None:
            return True
        try:
            outcome = json.loads(raw, object_pairs_hook=_unique_outcome_fields)
        except (ValueError, RecursionError):
            return False
        if not isinstance(outcome, dict) or ("id" in outcome and outcome["id"] != selection_id):
            return False
        if "marketId" in outcome:
            native_mid = outcome["marketId"]
            if not isinstance(native_mid, str) or not native_mid.strip():
                return False
            if (market_id or mid) and native_mid != (market_id or mid):
                return False
        return str(outcome.get("displayType", "OPEN")).upper() == "OPEN"

    def _pick_matches_request(
        self, el: BrowserElement, *, market: str, selection: str, market_id: Optional[str],
        selection_id: Optional[str], event_name: Optional[str],
    ) -> bool:
        headings = _goal_headings(market, selection, event_name)
        if not self._url_matches_requested():
            return False
        if type(el) is ActiveCdpElement and self._preparing_cdp():
            el = _pick_read(el, headings)
            if not el.is_visible():
                return False
        return (
            super()._pick_matches_request(
                el, market=market, selection=selection, market_id=market_id,
                selection_id=selection_id, event_name=event_name,
            )
            and self._native_pick_matches(el, selection_id, market_id)
            and _goal_pick_matches(el, headings, selection)
        )

    def _expand_collapsed_market_card(self, *, market: str, headings=None) -> Optional[bool]:
        """Expand a collapsed live FortunaSK ``div.match-detail-card[aria-expanded="false"]`` accordion."""
        target = _market_label(market).casefold()
        if not target:
            return False
        # Strip trailing numeric line from market name (e.g. "Počet gólov 2.5" -> "počet gólov")
        base_target = re.sub(r"\s+[+-]?\d+(?:[.,]\d+)?\s*$", "", target).strip()
        allowed = headings if headings is not None else (target, base_target)
        selector = 'div.match-detail-card[aria-expanded="false"]'
        if headings:
            selector += ':is([aria-label*="počet gólov" i], :not([aria-label]))'
        unsafe = ",".join(self._selectors.unsafe_action_selectors)
        header = f"h2:not({unsafe}, form *, a *, button *):not(:has({unsafe}, a, button))"
        cdp = isinstance(self._driver, ActiveCdpPageDriver)
        if cdp:
            nodes = self._driver.query_all(f"{selector} {header}")
            if not nodes:
                return None

            def matching_heads(anchor):
                rows = anchor._call_on_remote(_CARD_JS, [{"value": [selector, header]}])
                return [(i, same) for i, label, title, same in rows
                        if (not _norm_ci(label) or _market_label(_norm_ci(label)) in allowed)
                        and _market_label(_norm_ci(title)) in allowed]

            matches = matching_heads(nodes[0])
            if not matches:
                return None
            if len(matches) != 1 or matches[0][0] >= len(nodes):
                return False
            index = matches[0][0]
            chosen = nodes[index]
        else:
            chosen = None
            for card in self._driver.query_all(selector):
                label = _norm_ci(card.get_attribute("aria-label"))
                if label and _market_label(label) not in allowed:
                    continue
                if not card.is_visible():
                    continue
                css = header if isinstance(card, PlaywrightElement) else "h2"
                hdrs = [el for el in card.query_all(css) if el.is_visible()]
                if len(hdrs) != 1 or _market_label(_norm_ci(hdrs[0].inner_text())) not in allowed:
                    continue
                if chosen is not None:
                    return False
                chosen = hdrs[0]
        if chosen is None:
            return None  # The card may still be mounting. Never retry a dispatched click.
        if _is_unsafe_control(chosen):
            return False
        try:
            xy, err = self._prepare_click_target(chosen)
            if not xy or err or not self._url_matches_requested() or _is_unsafe_control(chosen):
                return False
            if cdp:
                if matching_heads(chosen) != [(index, True)]:
                    return False
            elif _market_label(_norm_ci(chosen.inner_text())) not in allowed:
                return False
            chosen.click()
            return True
        except _GUARD_ERRORS:
            return False

    def _find_selection_candidates(
        self,
        *,
        market: str,
        selection: str,
        selection_id: Optional[str] = None,
        market_id: Optional[str] = None,
        event_name: Optional[str] = None,
    ) -> tuple[Optional[str], list[BrowserElement]]:
        headings = _goal_headings(market, selection, event_name)
        if not selection_id or headings == ():
            return None, []
        remaining_polls = 20
        safe_id = selection_id.replace("\\", "\\\\").replace('"', '\\"')
        css = f'button.odds-button[data-id="{safe_id}"]'
        expanded = None
        first_poll = True
        while True:
            if not self._url_matches_requested():
                if not first_poll or not remaining_polls:
                    return None, []
                self._driver.wait_ms(30)
                remaining_polls -= 1
                continue
            buttons = self._driver.query_all(css)
            if len(buttons) == 1 and type(buttons[0]) is ActiveCdpElement and self._preparing_cdp():
                pick = _pick_read(buttons[0], headings)
                if pick.is_visible():
                    if (not self._url_matches_requested() or _is_unsafe_control(pick)
                            or not self._native_pick_matches(pick, selection_id, market_id)
                            or not _goal_pick_matches(pick, headings, selection)):
                        return css, []
                    self._await_ticket = True
                    return css, buttons
                visible = []
            else:
                visible = [el for el in buttons if _ticket_visible(el)]
            if visible:
                break
            if expanded is None and (first_poll or (remaining_polls and remaining_polls % 5 == 0)):
                first_poll = False
                expanded = self._expand_collapsed_market_card(market=market, headings=headings)
                if expanded is True:
                    continue
                if expanded is False:
                    return None, []
            if not remaining_polls or (not expanded and self._requested_match_url is None):
                break
            if isinstance(self._driver, ActiveCdpPageDriver):
                ticks = min(5, remaining_polls)
                if _page_read(self._driver, _WAIT_FOR_PICK_JS, [css, ticks * 30], wait=True) is True:
                    remaining_polls -= ticks
                    continue
            self._driver.wait_ms(30)
            remaining_polls -= 1
        if not visible and not buttons and headings is None:
            css, visible = super()._find_selection_candidates(
                market=market, selection=selection, selection_id=selection_id,
                market_id=market_id, event_name=event_name,
            )
        if not self._url_matches_requested():
            return None, []
        if self._preparing_cdp():
            self._await_ticket = True
        return css, [
            el for el in visible if not _is_unsafe_control(el)
            and self._native_pick_matches(el, selection_id, market_id)
            and _goal_pick_matches(el, headings, selection)
        ]

    def _single_ticket_control(self, selectors, *, stake):
        # A first-selector fallback would hide a competing submit control or ticket.
        nodes = self._driver.query_all(",".join(selectors))
        kind = "stake_input" if stake else "submit_button"
        if not nodes:
            return None, None, kind + "_not_found"
        if len(nodes) != 1:
            return None, None, f"{kind}_ambiguous:{len(nodes)}"
        el = nodes[0]
        names = (*_CONTROL_ATTRS, "disabled", "aria-disabled")
        snap = el._call_on_remote("""function([wrapper, selectors, attrs]) {
            """ + _CDP_TICKET_VISIBILITY + """
            const roots = document.querySelectorAll(wrapper);
            if (!this.isConnected || !isVis(this) || roots.length !== 1 || !roots[0].contains(this)) return null;
            if (document.querySelectorAll(selectors.join(',')).length !== 1) return null;
            const sel = selectors.find(s => this.matches(s));
            if (!sel) return null;
            return [sel, (""" + _CDP_STAKE_FIELD_SNAPSHOT_JS + """).call(this, attrs)];
        }""", [{"value": [",".join(self._selectors.betslip_wrapper), selectors, names]}])
        if snap is None:
            return None, None, kind + "_unverified"
        sel, control = snap
        attrs = control["attrs"]
        if stake and _unsafe_control_values(attrs, control["inner_text"]):
            return sel, None, "stake_input_unsafe_control"
        if attrs["disabled"] is not None or (attrs["aria-disabled"] or "").strip().lower() == "true":
            return (sel, None, "stake_input_disabled") if stake else (sel, el, "submit_button_disabled")
        return sel, el, None

    def _locate_stake_input(self):
        if isinstance(self._driver, ActiveCdpPageDriver):
            return self._single_ticket_control(self._selectors.betslip_stake_input, stake=True)
        return super()._locate_stake_input()

    def _locate_submit_button(self):
        if isinstance(self._driver, ActiveCdpPageDriver):
            return self._single_ticket_control(self._selectors.submit_button, stake=False)
        return super()._locate_submit_button()

    def _read_betslip_payout_cents(self) -> Optional[int]:
        # A CSS union returns one node for overlapping selectors, not one per match.
        selector = ",".join((*self._selectors.betslip_payout, ".betslip-financial"))
        if self._preparing_cdp():
            text = _page_read(self._driver, _PAYOUT_JS, [0, selector])
        else:
            nodes = self._driver.query_all(selector)
            if not nodes:
                root = self._betslip_root()
                if root is not None:
                    nodes = root.query_all(selector)
            visible = [node for node in nodes if _ticket_visible(node)]
            if len(visible) != 1:
                return None
            text = visible[0].inner_text()

        return self._parse_payout(text)

    @staticmethod
    def _parse_payout(text):
        # R21.3 includes total odds before the labelled payout. Never extract the
        # first number or a stray bold stake from a malformed financial summary.
        match = re.fullmatch(
            r"(?:(?:celkový kurz *: *[0-9]+[.,][0-9]+ )?"
            r"(?:(?:možn[aá]|potenci[aá]ln[aá]) )?v[yý]hra *:? *)?"
            r"((?:[0-9]+|[0-9]{1,3}(?: [0-9]{3})+)(?:[.,][0-9]{1,2})?) *(?:€|EUR)",
            _norm_text(text),
            re.IGNORECASE,
        )
        return parse_eur_cents(match[1]) if match else None

    def _retry_betslip_payout_recalc(
        self,
        *,
        stake_el: BrowserElement,
        stake_sel: Optional[str],
        stake_cents: int,
        floor_pay: int,
        round_pay: int,
        initial_payout: Optional[int],
    ) -> Optional[int]:
        # Live FortunaSK Vue betslip can leave Možná výhra stale on default 5 €
        # until txt/payin input blurs and recalculates. Zero overhead when first read matches.
        if not isinstance(stake_el, ActiveCdpElement) or not self._stake_field_matches(stake_el, stake_sel):
            return initial_payout
        try:
            stake_el._call_on_remote("function(){if (document.activeElement === this) this.blur();}")
        except Exception:
            pass
        selector = ",".join((*self._selectors.betslip_payout, ".betslip-financial"))
        deadline = time.monotonic() + 0.450
        text = _page_read(self._driver, _PAYOUT_JS, [0, selector])
        while True:
            payout = self._parse_payout(text)
            remaining = int((deadline - time.monotonic()) * 1000)
            if remaining <= 0 or _payout_matches_expected(payout, stake_cents, floor_pay, round_pay):
                return payout
            text = _page_read(self._driver, _PAYOUT_JS, [remaining, selector, text], wait=True)

    def _read_candidate_odds(self, el: BrowserElement) -> Optional[Any]:
        # Prefer verified live span.odds-button__value-current first, then data-outcome JSON.
        if type(el) is ActiveCdpElement:
            price = el._call_on_remote(_PRICE_JS, [{"value": self._selectors.selection_odds_subselectors}])
            if not price:
                return None
            sub_txt, raw_outcome, attr_odds, text = price
            if sub_txt:
                return parse_odds_decimal(_norm_text(sub_txt))
        else:
            sub_txt = _first_element_text(el, self._selectors.selection_odds_subselectors)
            if sub_txt:
                parsed = parse_odds_decimal(sub_txt)
                if parsed is not None:
                    return parsed
            raw_outcome = el.get_attribute("data-outcome")
        if raw_outcome:
            try:
                outcome = json.loads(raw_outcome, object_pairs_hook=_unique_outcome_fields)
            except (ValueError, RecursionError):
                return None
            if isinstance(outcome, dict) and outcome.get("odds") is not None:
                parsed = parse_odds_decimal(str(outcome["odds"]))
                if parsed is not None:
                    return parsed
        if type(el) is ActiveCdpElement:
            return (parse_odds_decimal(attr_odds) if attr_odds else None) or _extract_odds_from_text(text)
        return super()._read_candidate_odds(el)


__all__ = [
    "FORTUNA_ACTIVE_SELECTORS",
    "FORTUNA_BETSLIP_SLOT_SELECTORS",
    "FORTUNA_HISTORY_DETAIL_WRAPPER",
    "FORTUNA_HISTORY_MFE_ROOT",
    "FORTUNA_HISTORY_NO_TICKETS_SELECTOR",
    "FORTUNA_SELECTOR_PROVENANCE",
    "FORTUNA_STORNO_WINDOW_SECONDS",
    "FORTUNA_TICKETS_URL",
    "FortunaSKAdapter",
]
