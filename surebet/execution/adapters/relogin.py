"""Isolated session keep-alive & safe 1-attempt Chrome-autofill relogin (R22 Fix #2).

NON-NEGOTIABLE SECURITY INVARIANTS:
- ZERO credential exposure: NEVER opens, queries, reads, prints, or logs Chromium
  ``Login Data`` or ``Cookies`` SQLite DBs; NEVER reads or transmits password
  ``input.value`` over CDP into Python, logs, DOM dumps, or screenshots.
- Password presence is verified EXCLUSIVELY via an in-browser boolean check
  ``Boolean(el.value && el.value.length > 0)`` returning ONLY booleans over CDP.
- STRICTLY AT MOST ONE submit click per relogin invocation (ZERO retry loops).
- Instant fail-closed abort to ``manual_vnc_required`` on 2FA, SMS, CAPTCHA, WAF,
  empty autofill, missing form, or failed authentication.
- NEVER places bets, clicks odds, or touches betslips (``PHASE_B_LIVE_EXECUTION=0``).
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import re
import time
from typing import Any
from urllib.parse import urlsplit

from ..pilot_contracts import PILOT_BOOKMAKERS_SET, sanitize_pilot_text

RELOGIN_SCHEMA_VERSION = "surebet.phase_b.session_relogin.v1"
KEEPALIVE_SCHEMA_VERSION = "surebet.phase_b.session_keepalive.v1"

DEFAULT_BOOKMAKER_SESSION_URLS: dict[str, str] = {
    "FortunaSK": "https://www.ifortuna.sk/stavkovanie",
    "NikeSK": "https://www.nike.sk/tipovanie",
}

EUR_AMOUNT_RE = re.compile(
    r"(?<!\d)(\d{1,3}(?:[\s\u00a0]\d{3})+|\d+)(?:[.,](\d{1,2}))?\s*(?:€|EUR\b)",
    re.IGNORECASE,
)
EUR_PREFIX_RE = re.compile(
    r"(?:€|\bEUR)\s*(\d{1,3}(?:[\s\u00a0]\d{3})+|\d+)(?:[.,](\d{1,2}))?(?!\d)",
    re.IGNORECASE,
)

# Verified live R21.2 FortunaSK & NikeSK DOM selectors
FORTUNA_VISIBLE_GUEST_SELECTORS: tuple[str, ...] = (
    "button#login-btn",
    "button#login-btn-mobile",
    'a[href="/registracia"]',
)
FORTUNA_LOGIN_TRIGGER_SELECTORS: tuple[str, ...] = (
    "button#login-btn",
    "button#login-btn-mobile",
)
FORTUNA_POSITIVE_AUTH_SELECTORS: tuple[str, ...] = (
    "div#user-box-view",
    "button#my-account-button",
    "div#user-box",
    "div#user-box-view-mobile",
    'header#header a[href="/my-account/deposit"]',
    'header a[href="/my-account/deposit"]',
)
FORTUNA_BALANCE_SELECTORS: tuple[str, ...] = (
    "#user-box .money",
    "#user-box .money-container",
    "#user-box-view .money",
    "button#my-account-button .money",
    "#user-box-view",
    '#my-account-app [data-test*="balance" i]',
    '#my-account-app [class*="balance" i]',
    '[data-test="header-balance"]',
    '[data-test="user-balance"]',
)

NIKE_HEADER_CONTAINER = 'header[data-atid="header-container"]'
NIKE_VISIBLE_GUEST_SELECTORS: tuple[str, ...] = (
    'button[data-atid="header-login-button"]',
    'button[data-atid="registracia"]',
    'div[data-atid="tiket-header-ico-nonregistered"]',
    'div[class*="guestTicketsEmptyState"]',
)
NIKE_LOGIN_TRIGGER_SELECTORS: tuple[str, ...] = (
    'button[data-atid="header-login-button"]',
)
NIKE_POSITIVE_AUTH_SELECTORS: tuple[str, ...] = (
    'header[data-atid="header-container"] [data-atid="infobox-username"]',
    'header[data-atid="header-container"] [data-atid="infobox-deposit-value"]',
    'header[data-atid="header-container"] [data-atid="infobox-avatar"]',
    'header[data-atid="header-container"] [data-atid*="balance" i]',
    'header[data-atid="header-container"] [data-atid*="credit" i]',
    'header[data-atid="header-container"] [data-atid*="account" i]',
    'header[data-atid="header-container"] [data-atid*="user" i]',
    'header[data-atid="header-container"] [data-atid*="deposit" i]',
    'header[data-atid="header-container"] [data-atid*="logout" i]',
    'header[data-atid="header-container"] [data-atid*="profile" i]',
    'header[data-atid="header-container"] [class*="balance" i]',
    '[data-atid="tiket-header-ico-registered"]',
    'button[data-atid="nav-my-tickets-btn-all"]',
)
NIKE_BALANCE_SELECTORS: tuple[str, ...] = (
    'header[data-atid="header-container"] [data-atid="infobox-deposit-value"]',
    'header[data-atid="header-container"] [data-atid="infobox-deposit"]',
    'header[data-atid="header-container"] .infobox-user-wallet .infobox-value',
    'header[data-atid="header-container"] [data-atid*="balance" i]',
    'header[data-atid="header-container"] [data-atid*="credit" i]',
    'header[data-atid="header-container"] [class*="balance" i]',
    '[data-atid="infobox-deposit-value"]',
    '[data-atid="infobox-deposit"]',
    '[data-atid="header-balance"]',
    '[data-atid="user-balance"]',
)

WAF_SELECTORS: tuple[str, ...] = (
    "#challenge-form",
    "#cf-challenge-running",
    ".cf-browser-verification",
    'iframe[src*="challenges.cloudflare.com"]',
)
WAF_TEXT_MARKERS: tuple[str, ...] = (
    "just a moment",
    "attention required! | cloudflare",
    "checking your browser",
    "verify you are human",
    "access denied",
)
CAPTCHA_SELECTORS: tuple[str, ...] = (
    'iframe[src*="recaptcha"]',
    'iframe[src*="hcaptcha"]',
    'iframe[src*="turnstile"]',
    ".g-recaptcha",
    ".h-captcha",
    ".cf-turnstile",
    "[data-sitekey]",
)
TWOFA_SELECTORS: tuple[str, ...] = (
    'input[autocomplete="one-time-code"]',
    'input[name*="otp" i]',
    'input[name*="totp" i]',
    'input[name*="2fa" i]',
    'input[name*="sms" i]',
    '[data-test*="2fa" i]',
    '[data-atid*="2fa" i]',
)
TWOFA_TEXT_MARKERS: tuple[str, ...] = (
    "dvojfaktorové overenie",
    "dvojfaktorove overenie",
    "overovací kód",
    "overovaci kod",
    "sms kód",
    "sms kod",
    "zadajte overovací",
    "zadajte overovaci",
    "two-factor authentication",
    "2fa verification",
    "enter verification code",
    "one-time code",
)
MAINTENANCE_TEXT_MARKERS: tuple[str, ...] = (
    "prebieha údržba",
    "prebieha udrzba",
    "plánovaná odstávka",
    "planovana odstavka",
    "under maintenance",
    "temporarily unavailable",
)
GEOBLOCK_TEXT_MARKERS: tuple[str, ...] = (
    "not available in your country",
    "not available in your region",
    "nie je dostupná vo vašej krajine",
    "nie je dostupna vo vasej krajine",
    "geo-blocked",
)
LOGIN_REDIRECT_PATH_MARKERS: tuple[str, ...] = (
    "/login",
    "/prihlasenie",
    "/auth/login",
    "/signin",
    "/sign-in",
)
LOGIN_REDIRECT_HOST_PREFIXES: tuple[str, ...] = (
    "login.ifortuna.sk",
    "login.nike.sk",
)
LOGIN_ERROR_SELECTORS: tuple[str, ...] = (
    '[data-test*="login-error" i]',
    '[data-atid*="login-error" i]',
    ".login-error",
    ".auth-error",
    'form [role="alert"]',
)
LOGIN_ERROR_TEXT_MARKERS: tuple[str, ...] = (
    "nesprávne prihlasovacie",
    "nespravne prihlasovacie",
    "nesprávne heslo",
    "nespravne heslo",
    "neplatné heslo",
    "neplatne heslo",
    "neplatné meno",
    "neplatne meno",
    "účet je zablokovaný",
    "ucet je zablokovany",
    "invalid credentials",
    "incorrect password",
    "account locked",
)

# Strictly forbidden keywords on submit button candidates (never click register/deposit/bet/forgot)
_FORBIDDEN_SUBMIT_WORDS: tuple[str, ...] = (
    "registr",
    "zabudnut",
    "forgot",
    "vklad",
    "deposit",
    "staviť",
    "stavit",
    "podať",
    "podat",
    "bet",
    "tiket",
    "storno",
    "cancel",
    "zrušiť",
    "zrusit",
)

# In-browser boolean-only autofill verification JS.
# SECURITY INVARIANT: evaluates el.value strictly inside V8 and returns ONLY 4 booleans.
# Password or username string values NEVER leave V8 and NEVER cross CDP into Python!
_BOOLEAN_AUTOFILL_CHECK_JS: str = """(() => {
  const isVis = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    const s = window.getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0';
  };
  const pws = Array.from(document.querySelectorAll('input[type="password"]')).filter(isVis);
  if (pws.length === 0) {
    return { hasForm: false, userFilled: false, passFilled: false, passAutofillPseudo: false };
  }
  const pw = pws[0];
  const container = pw.closest('form') || pw.closest('[role="dialog"], .modal, [class*="login" i], [id*="login" i]') || pw.parentElement || document;
  const userCandidates = Array.from(container.querySelectorAll('input')).filter((el) => {
    if (el === pw || !isVis(el)) return false;
    const t = (el.getAttribute('type') || 'text').toLowerCase();
    return t === 'text' || t === 'email' || t === 'tel' || t === '';
  });
  const user = userCandidates.length > 0 ? userCandidates[0] : null;
  const passFilled = Boolean(pw.value && pw.value.length > 0);
  const userFilled = Boolean(user && user.value && user.value.length > 0);
  let passAutofillPseudo = false;
  try {
    passAutofillPseudo = Boolean(pw.matches(':-webkit-autofill') || pw.matches(':autofill'));
  } catch (_e) {
    passAutofillPseudo = false;
  }
  return {
    hasForm: Boolean(user && pw),
    userFilled: Boolean(userFilled),
    passFilled: Boolean(passFilled),
    passAutofillPseudo: Boolean(passAutofillPseudo)
  };
})()"""

# Locate visible username input viewport center coordinates (returns ONLY numbers/bool, NEVER .value!)
_LOCATE_USERNAME_XY_JS: str = """(() => {
  const isVis = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    const s = window.getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0';
  };
  const pws = Array.from(document.querySelectorAll('input[type="password"]')).filter(isVis);
  if (pws.length === 0) return { found: false };
  const pw = pws[0];
  const container = pw.closest('form') || pw.closest('[role="dialog"], .modal, [class*="login" i], [id*="login" i]') || pw.parentElement || document;
  const users = Array.from(container.querySelectorAll('input')).filter((el) => {
    if (el === pw || !isVis(el)) return false;
    const t = (el.getAttribute('type') || 'text').toLowerCase();
    return t === 'text' || t === 'email' || t === 'tel' || t === '';
  });
  if (users.length === 0) return { found: false };
  const r = users[0].getBoundingClientRect();
  return { found: true, x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2) };
})()"""

# Locate safe visible login submit button strictly inside the container holding the visible password input.
# Returns ONLY coordinates and short button label (NEVER reads any input .value!).
_LOCATE_SUBMIT_BTN_JS: str = """((forbiddenWords) => {
  const isVis = (el) => {
    if (!el) return false;
    if (el.disabled) return false;
    const r = el.getBoundingClientRect();
    const s = window.getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0';
  };
  const pws = Array.from(document.querySelectorAll('input[type="password"]')).filter(isVis);
  if (pws.length === 0) return { found: false };
  const pw = pws[0];
  const container = pw.closest('form') || pw.closest('[role="dialog"], .modal, [class*="login" i], [id*="login" i]') || pw.parentElement;
  if (!container) return { found: false };
  const isSafe = (el) => {
    const label = ((el.innerText || el.value || el.getAttribute('aria-label') || '') + '').trim().toLowerCase();
    for (const w of forbiddenWords) {
      if (label.includes(w)) return false;
    }
    return true;
  };
  const prioritySelectors = [
    'button[data-atid*="login-submit" i]',
    'button[data-test*="login-submit" i]',
    'button[data-atid*="submit" i]',
    'button[data-test*="login" i]',
    'button[type="submit"]',
    'input[type="submit"]',
    'button'
  ];
  for (const sel of prioritySelectors) {
    const els = Array.from(container.querySelectorAll(sel)).filter((el) => isVis(el) && isSafe(el));
    if (sel === 'button') {
      const named = els.filter((el) => {
        const txt = ((el.innerText || el.getAttribute('aria-label') || '') + '').trim().toLowerCase();
        return txt.includes('prihl') || txt.includes('log in') || txt.includes('login') || txt.includes('sign in');
      });
      if (named.length > 0) {
        const r = named[0].getBoundingClientRect();
        return { found: true, x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2), selector: sel };
      }
      continue;
    }
    if (els.length > 0) {
      const r = els[0].getBoundingClientRect();
      return { found: true, x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2), selector: sel };
    }
  }
  return { found: false };
})"""


@dataclass(frozen=True)
class AutofillState:
    """Boolean-only autofill verification result (NEVER holds string values)."""

    has_form: bool
    user_filled: bool
    pass_filled: bool
    pass_autofill_pseudo: bool = False

    @property
    def ready_to_submit(self) -> bool:
        return self.has_form and self.user_filled and self.pass_filled


def _parse_eur_balance_from_text(text: str) -> tuple[int | None, str | None, str | None]:
    if not text:
        return None, None, None
    cleaned = " ".join(text.split())
    for pat in (EUR_AMOUNT_RE, EUR_PREFIX_RE):
        m = pat.search(cleaned)
        if m:
            whole = re.sub(r"[\s\u00a0]", "", m.group(1))
            frac = m.group(2) or "00"
            if len(frac) == 1:
                frac = frac + "0"
            try:
                dec = Decimal(f"{whole}.{frac}").quantize(Decimal("0.01"))
            except InvalidOperation:
                continue
            eur_str = f"{dec:.2f}"
            return int(dec * 100), eur_str, f"{eur_str} €"
    return None, None, None


def _any_visible(driver: Any, selector: str, *, max_nodes: int = 8) -> bool:
    for el in driver.query_all(selector)[:max_nodes]:
        try:
            if el.is_visible():
                return True
        except Exception:
            continue
    return False


def _extract_balance(driver: Any, selectors: tuple[str, ...]) -> tuple[int | None, str | None, str | None]:
    for sel in selectors:
        for el in driver.query_all(sel)[:4]:
            try:
                if not el.is_visible():
                    continue
                minor, eur, disp = _parse_eur_balance_from_text(el.inner_text())
                if minor is not None:
                    return minor, eur, disp
            except Exception:
                continue
    return None, None, None


def _eval_runtime_json(driver: Any, expression: str) -> dict[str, Any]:
    """Evaluate a strictly non-secret JS expression returning a small JSON object."""
    custom_fn = getattr(driver, "eval_json_readonly", None)
    if callable(custom_fn):
        res = custom_fn(expression)
        return dict(res) if isinstance(res, Mapping) else {}
    send_fn = getattr(driver, "_send", None)
    if not callable(send_fn):
        return {}
    res = send_fn(
        "Runtime.evaluate",
        {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": False,
        },
    )
    if not isinstance(res, Mapping):
        return {}
    val = (res.get("result") or {}).get("value")
    return dict(val) if isinstance(val, Mapping) else {}


def _dispatch_mouse_click_xy(driver: Any, x: int, y: int) -> None:
    """Dispatch a single genuine user-gesture mouse click at viewport (x, y)."""
    click_xy_fn = getattr(driver, "click_xy", None)
    if callable(click_xy_fn):
        click_xy_fn(int(x), int(y))
        return
    send_fn = getattr(driver, "_send", None)
    if not callable(send_fn):
        raise RuntimeError("Driver does not support CDP mouse dispatch")
    send_fn("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": int(x), "y": int(y)})
    send_fn(
        "Input.dispatchMouseEvent",
        {"type": "mousePressed", "x": int(x), "y": int(y), "button": "left", "clickCount": 1},
    )
    send_fn(
        "Input.dispatchMouseEvent",
        {"type": "mouseReleased", "x": int(x), "y": int(y), "button": "left", "clickCount": 1},
    )
    inv_fn = getattr(driver, "_invalidate_doc_cache", None)
    if callable(inv_fn):
        inv_fn()


def check_autofill_booleans(driver: Any) -> AutofillState:
    """Verify BOTH username & password inputs are non-empty using ONLY a boolean DOM check.

    NEVER transmits or reads ``el.value`` into Python — only strict booleans cross CDP!
    """
    custom_bool = getattr(driver, "check_autofill_booleans", None)
    if callable(custom_bool):
        raw = custom_bool()
        if isinstance(raw, AutofillState):
            return raw
        if isinstance(raw, Mapping):
            return AutofillState(
                has_form=bool(raw.get("hasForm", raw.get("has_form", False))),
                user_filled=bool(raw.get("userFilled", raw.get("user_filled", False))),
                pass_filled=bool(raw.get("passFilled", raw.get("pass_filled", False))),
                pass_autofill_pseudo=bool(raw.get("passAutofillPseudo", raw.get("pass_autofill_pseudo", False))),
            )
    raw = _eval_runtime_json(driver, _BOOLEAN_AUTOFILL_CHECK_JS)
    return AutofillState(
        has_form=raw.get("hasForm") is True,
        user_filled=raw.get("userFilled") is True,
        pass_filled=raw.get("passFilled") is True,
        pass_autofill_pseudo=raw.get("passAutofillPseudo") is True,
    )


# In-browser blocking-gate text check (NEVER transmits <body> HTML/text or input values over CDP!).
_DETECT_GATE_TEXT_JS: str = """((cfg) => {
  const titleLow = (document.title || '').toLowerCase();
  const bodySample = ((document.body && document.body.innerText) || '').slice(0, 4000).toLowerCase();
  const combined = titleLow + '\\n' + bodySample;
  for (const m of cfg.waf) {
    if (titleLow.includes(m) || (bodySample.includes(m) && bodySample.length < 1500)) {
      return { gateKind: 'waf_blocked', gateReason: 'waf_text:' + m };
    }
  }
  for (const m of cfg.twofa) {
    if (combined.includes(m)) {
      return { gateKind: 'challenge_2fa', gateReason: '2fa_text:' + m };
    }
  }
  for (const m of cfg.maint) {
    if (titleLow.includes(m) || (bodySample.includes(m) && bodySample.length < 1200)) {
      return { gateKind: 'maintenance', gateReason: 'maintenance:' + m };
    }
  }
  for (const m of cfg.geo) {
    if (combined.includes(m)) {
      return { gateKind: 'geo_block', gateReason: 'geo_block:' + m };
    }
  }
  return { gateKind: null, gateReason: 'ok' };
})"""

# In-browser visible login error check (returns ONLY boolean {hasError}, NEVER raw DOM HTML/text!).
_CHECK_LOGIN_ERROR_JS: str = """((cfg) => {
  const isVis = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    const s = window.getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0';
  };
  for (const sel of cfg.selectors) {
    for (const el of Array.from(document.querySelectorAll(sel)).slice(0, 4)) {
      if (isVis(el) && ((el.innerText || '').trim().length > 0)) {
        return { hasError: true };
      }
    }
  }
  const bodyLow = ((document.body && document.body.innerText) || '').slice(0, 3000).toLowerCase();
  for (const m of cfg.markers) {
    if (bodyLow.includes(m)) return { hasError: true };
  }
  return { hasError: false };
})"""


def detect_blocking_gate(
    driver: Any,
    nav_meta: Mapping[str, Any] | None = None,
) -> tuple[str | None, str]:
    """Return ``(gate_kind, reason)`` if 2FA / SMS / CAPTCHA / WAF / HTTP block is present, else ``(None, 'ok')``."""
    meta = nav_meta or {}
    http_status = meta.get("status")
    if isinstance(http_status, int):
        status_map = {
            401: "http_401_unauthorized",
            403: "http_403_forbidden",
            407: "http_407_proxy_auth",
            429: "http_429_rate_limit",
        }
        if http_status in status_map:
            return status_map[http_status], f"http_{http_status}"
        if http_status >= 500:
            return "unexpected_html", f"http_{http_status}"
    err_text = str(meta.get("error_text") or "").strip()
    if err_text:
        return "unexpected_html", "main_document_load_failed"

    for sel in WAF_SELECTORS:
        if len(driver.query_all(sel)) > 0:
            return "waf_blocked", f"waf_selector:{sel}"
    for sel in CAPTCHA_SELECTORS:
        if _any_visible(driver, sel):
            return "captcha", f"captcha_selector:{sel}"
    for sel in TWOFA_SELECTORS:
        if _any_visible(driver, sel):
            return "challenge_2fa", f"2fa_selector:{sel}"

    # Evaluate text markers strictly inside V8 so <body> outerHTML NEVER crosses CDP!
    if callable(getattr(driver, "_send", None)) or callable(getattr(driver, "eval_json_readonly", None)):
        import json

        cfg_json = json.dumps(
            {
                "waf": list(WAF_TEXT_MARKERS),
                "twofa": list(TWOFA_TEXT_MARKERS),
                "maint": list(MAINTENANCE_TEXT_MARKERS),
                "geo": list(GEOBLOCK_TEXT_MARKERS),
            }
        )
        res = _eval_runtime_json(driver, f"({_DETECT_GATE_TEXT_JS})({cfg_json})")
        gk = res.get("gateKind")
        if isinstance(gk, str) and gk:
            return gk, str(res.get("gateReason") or gk)
        return None, "ok"

    # Fallback ONLY for non-CDP in-memory fake drivers in unit tests.
    title_low = (driver.title() or "").lower()
    body_els = driver.query_all("body")
    body_sample = ""
    if body_els:
        try:
            body_sample = (body_els[0].inner_text() or "")[:4000].lower()
        except Exception:
            body_sample = ""
    combined = f"{title_low}\n{body_sample}"

    for marker in WAF_TEXT_MARKERS:
        if marker in title_low or (marker in body_sample and len(body_sample) < 1500):
            return "waf_blocked", f"waf_text:{marker}"
    for marker in TWOFA_TEXT_MARKERS:
        if marker in combined:
            return "challenge_2fa", f"2fa_text:{marker}"
    for marker in MAINTENANCE_TEXT_MARKERS:
        if marker in title_low or (marker in body_sample and len(body_sample) < 1200):
            return "maintenance", f"maintenance:{marker}"
    for marker in GEOBLOCK_TEXT_MARKERS:
        if marker in combined:
            return "geo_block", f"geo_block:{marker}"
    return None, "ok"


def _has_visible_login_error(driver: Any) -> bool:
    if callable(getattr(driver, "_send", None)) or callable(getattr(driver, "eval_json_readonly", None)):
        import json

        cfg_json = json.dumps(
            {
                "selectors": list(LOGIN_ERROR_SELECTORS),
                "markers": list(LOGIN_ERROR_TEXT_MARKERS),
            }
        )
        res = _eval_runtime_json(driver, f"({_CHECK_LOGIN_ERROR_JS})({cfg_json})")
        return res.get("hasError") is True
    for sel in LOGIN_ERROR_SELECTORS:
        for el in driver.query_all(sel)[:4]:
            try:
                if not el.is_visible():
                    continue
                txt = (el.inner_text() or "").strip().lower()
                if txt:
                    return True
            except Exception:
                continue
    body_els = driver.query_all("body")
    if body_els:
        try:
            txt = (body_els[0].inner_text() or "")[:3000].lower()
            for marker in LOGIN_ERROR_TEXT_MARKERS:
                if marker in txt:
                    return True
        except Exception:
            pass
    return False


def inspect_session_dom(
    driver: Any,
    bookmaker: str,
    nav_meta: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Inspect current page DOM for FortunaSK / NikeSK session state & display balance."""
    if bookmaker not in PILOT_BOOKMAKERS_SET:
        raise ValueError(f"Unsupported pilot bookmaker: {bookmaker!r}")
    meta = nav_meta or {}
    observed_at = round(time.time(), 3)

    gate_kind, gate_reason = detect_blocking_gate(driver, meta)
    if gate_kind is not None:
        return {
            "bookmaker": bookmaker,
            "observed_at": observed_at,
            "checked_at": observed_at,
            "status": "needs_attention",
            "logged_in": False,
            "guest_detected": False,
            "needs_attention": True,
            "attention_reason": gate_kind,
            "gate_blocked": True,
            "gate_kind": gate_kind,
            "reason": gate_reason,
            "balance_minor": None,
            "balance_eur": None,
            "balance_display": None,
            "auth_markers": [],
            "guest_markers": [],
        }

    # Explicit redirect to login path/host counts as logged_out (NOT blocking WAF gate)
    final_url = str(meta.get("url") or getattr(driver, "url", "") or "")
    redirect_urls = [final_url]
    for hop in (meta.get("redirect_chain") or ()):
        if isinstance(hop, Mapping) and isinstance(hop.get("location"), str) and hop["location"]:
            redirect_urls.append(hop["location"])
    for cand_url in redirect_urls:
        parsed = urlsplit(cand_url)
        host_low = (parsed.hostname or "").lower()
        path_low = (parsed.path or "").lower()
        if host_low in LOGIN_REDIRECT_HOST_PREFIXES or any(path_low.startswith(m) for m in LOGIN_REDIRECT_PATH_MARKERS):
            return {
                "bookmaker": bookmaker,
                "observed_at": observed_at,
                "checked_at": observed_at,
                "status": "logged_out",
                "logged_in": False,
                "guest_detected": True,
                "needs_attention": False,
                "attention_reason": None,
                "gate_blocked": False,
                "gate_kind": "none",
                "reason": "session_expired_or_logged_out",
                "balance_minor": None,
                "balance_eur": None,
                "balance_display": None,
                "auth_markers": [],
                "guest_markers": ["redirect:login"],
            }

    visible_pw = _any_visible(driver, 'input[type="password"]', max_nodes=12)
    guest_markers: list[str] = []
    auth_markers: list[str] = []
    if visible_pw:
        guest_markers.append("visible:input[type=password]")

    if bookmaker == "FortunaSK":
        for sel in FORTUNA_VISIBLE_GUEST_SELECTORS:
            if _any_visible(driver, sel):
                guest_markers.append(sel)
        for el in driver.query_all(".info-card__text")[:6]:
            try:
                if el.is_visible():
                    txt = (el.inner_text() or "").lower()
                    if "nie ste prihlásený" in txt or "nie ste prihlaseny" in txt:
                        guest_markers.append(".info-card__text:nie_ste_prihlaseny")
                        break
            except Exception:
                continue
        if guest_markers:
            return {
                "bookmaker": bookmaker,
                "observed_at": observed_at,
                "checked_at": observed_at,
                "status": "logged_out",
                "logged_in": False,
                "guest_detected": True,
                "needs_attention": False,
                "attention_reason": None,
                "gate_blocked": False,
                "gate_kind": "none",
                "reason": "session_expired_or_logged_out",
                "balance_minor": None,
                "balance_eur": None,
                "balance_display": None,
                "auth_markers": [],
                "guest_markers": guest_markers,
            }
        for sel in FORTUNA_POSITIVE_AUTH_SELECTORS:
            if _any_visible(driver, sel):
                auth_markers.append(sel)
        acct_els = driver.query_all("div#my-account-app")
        if acct_els:
            try:
                cls = (acct_els[0].get_attribute("class") or "").split()
                if "w-0" not in cls and acct_els[0].is_visible():
                    if len(driver.query_all("div#my-account-app *")) > 0 or (acct_els[0].inner_text() or "").strip():
                        auth_markers.append("div#my-account-app")
            except Exception:
                pass
        timer_els = driver.query_all('div#uwpLoginTimeCounter[aria-label="Trvanie relácie"], div#uwpLoginTimeCounter')
        if timer_els:
            try:
                if timer_els[0].is_visible() and (timer_els[0].inner_text() or "").strip():
                    auth_markers.append("div#uwpLoginTimeCounter")
            except Exception:
                pass
        if auth_markers:
            b_minor, b_eur, b_disp = _extract_balance(driver, FORTUNA_BALANCE_SELECTORS)
            return {
                "bookmaker": bookmaker,
                "observed_at": observed_at,
                "checked_at": observed_at,
                "status": "logged_in",
                "logged_in": True,
                "guest_detected": False,
                "needs_attention": False,
                "attention_reason": None,
                "gate_blocked": False,
                "gate_kind": "none",
                "reason": "authenticated",
                "balance_minor": b_minor,
                "balance_eur": b_eur,
                "balance_display": b_disp,
                "auth_markers": auth_markers,
                "guest_markers": [],
            }
    else:
        # NikeSK
        for sel in NIKE_VISIBLE_GUEST_SELECTORS:
            if _any_visible(driver, sel):
                guest_markers.append(sel)
        if guest_markers:
            return {
                "bookmaker": bookmaker,
                "observed_at": observed_at,
                "checked_at": observed_at,
                "status": "logged_out",
                "logged_in": False,
                "guest_detected": True,
                "needs_attention": False,
                "attention_reason": None,
                "gate_blocked": False,
                "gate_kind": "none",
                "reason": "session_expired_or_logged_out",
                "balance_minor": None,
                "balance_eur": None,
                "balance_display": None,
                "auth_markers": [],
                "guest_markers": guest_markers,
            }
        header_present = len(driver.query_all(NIKE_HEADER_CONTAINER)) > 0
        if header_present:
            for sel in NIKE_POSITIVE_AUTH_SELECTORS:
                if _any_visible(driver, sel):
                    auth_markers.append(sel)
        if header_present and auth_markers:
            b_minor, b_eur, b_disp = _extract_balance(driver, NIKE_BALANCE_SELECTORS)
            return {
                "bookmaker": bookmaker,
                "observed_at": observed_at,
                "checked_at": observed_at,
                "status": "logged_in",
                "logged_in": True,
                "guest_detected": False,
                "needs_attention": False,
                "attention_reason": None,
                "gate_blocked": False,
                "gate_kind": "none",
                "reason": "authenticated",
                "balance_minor": b_minor,
                "balance_eur": b_eur,
                "balance_display": b_disp,
                "auth_markers": auth_markers,
                "guest_markers": [],
            }

    return {
        "bookmaker": bookmaker,
        "observed_at": observed_at,
        "checked_at": observed_at,
        "status": "needs_attention",
        "logged_in": False,
        "guest_detected": False,
        "needs_attention": True,
        "attention_reason": "probe_inconclusive",
        "gate_blocked": False,
        "gate_kind": "none",
        "reason": "probe_inconclusive",
        "balance_minor": None,
        "balance_eur": None,
        "balance_display": None,
        "auth_markers": [],
        "guest_markers": [],
    }


def wait_for_header_hydration(driver: Any, bookmaker: str, *, max_wait_sec: float = 6.0) -> None:
    """Wait boundedly for header auth/guest hydration (returns immediately once settled)."""
    deadline = time.monotonic() + max(0.2, float(max_wait_sec))
    while time.monotonic() < deadline:
        if bookmaker == "FortunaSK":
            spinner = len(driver.query_all("header#header svg.spinner")) > 0
            auth_ok = any(_any_visible(driver, s, max_nodes=2) for s in ("div#user-box-view", "button#my-account-button"))
            guest_ok = any(_any_visible(driver, s, max_nodes=2) for s in FORTUNA_VISIBLE_GUEST_SELECTORS)
            if (auth_ok or guest_ok) and not spinner:
                return
        else:
            auth_ok = any(
                _any_visible(driver, s, max_nodes=2)
                for s in (
                    'header[data-atid="header-container"] [data-atid="infobox-username"]',
                    'header[data-atid="header-container"] [data-atid="infobox-deposit-value"]',
                )
            )
            guest_ok = any(_any_visible(driver, s, max_nodes=2) for s in NIKE_VISIBLE_GUEST_SELECTORS)
            if auth_ok or guest_ok:
                return
        driver.wait_ms(200)


def run_session_keepalive(
    driver: Any,
    bookmaker: str,
    *,
    target_url: str | None = None,
    timeout_ms: int = 25000,
    settle_sec: float = 6.0,
    tab_count: int = 1,
) -> dict[str, Any]:
    """Layer A — strictly zero-click keep-alive visit refreshing cookies & display balance."""
    if bookmaker not in PILOT_BOOKMAKERS_SET:
        raise ValueError(f"Unsupported pilot bookmaker: {bookmaker!r}")
    url = target_url or DEFAULT_BOOKMAKER_SESSION_URLS[bookmaker]
    nav = driver.goto(url, timeout_ms=timeout_ms)
    nav_meta = nav.to_response_meta() if hasattr(nav, "to_response_meta") else (dict(nav) if isinstance(nav, Mapping) else {})
    wait_for_header_hydration(driver, bookmaker, max_wait_sec=settle_sec)
    snap = inspect_session_dom(driver, bookmaker, nav_meta)
    return {
        "schema": KEEPALIVE_SCHEMA_VERSION,
        "ok": True,
        "action": "keepalive",
        "bookmaker": bookmaker,
        "status": snap["status"],
        "logged_in": bool(snap["logged_in"]),
        "guest_detected": bool(snap["guest_detected"]),
        "needs_attention": bool(snap["needs_attention"]),
        "attention_reason": snap["attention_reason"],
        "gate_blocked": bool(snap["gate_blocked"]),
        "gate_kind": snap["gate_kind"],
        "reason": sanitize_pilot_text(str(snap["reason"] or "")),
        "checked_at": snap["checked_at"],
        "observed_at": snap["observed_at"],
        "balance_minor": snap["balance_minor"],
        "balance_eur": snap["balance_eur"],
        "balance_display": snap["balance_display"],
        "currency": "EUR",
        "tab_count": int(tab_count),
    }


def _click_first_visible(driver: Any, selectors: tuple[str, ...]) -> bool:
    for sel in selectors:
        for el in driver.query_all(sel)[:4]:
            try:
                if el.is_visible() and el.is_enabled():
                    el.click(timeout_ms=5000)
                    return True
            except Exception:
                continue
    return False


def _click_login_submit_once(driver: Any) -> bool:
    """Click the safe visible login submit button inside the login form STRICTLY ONCE."""
    custom_submit = getattr(driver, "click_login_submit", None)
    if callable(custom_submit):
        return bool(custom_submit())
    import json

    expr = f"({_LOCATE_SUBMIT_BTN_JS})({json.dumps(list(_FORBIDDEN_SUBMIT_WORDS))})"
    loc = _eval_runtime_json(driver, expr)
    if loc.get("found") is True and isinstance(loc.get("x"), (int, float)) and isinstance(loc.get("y"), (int, float)):
        _dispatch_mouse_click_xy(driver, int(loc["x"]), int(loc["y"]))
        return True
    # Fallback for mock drivers without Runtime.evaluate: find visible submit button via query_all
    for sel in (
        'button[data-atid*="login-submit" i]',
        'button[data-test*="login-submit" i]',
        'button[data-atid*="submit" i]',
        'button[type="submit"]',
        'input[type="submit"]',
    ):
        for el in driver.query_all(sel)[:4]:
            try:
                if not (el.is_visible() and el.is_enabled()):
                    continue
                txt = (el.inner_text() or "").strip().lower()
                if any(w in txt for w in _FORBIDDEN_SUBMIT_WORDS):
                    continue
                el.click(timeout_ms=5000)
                return True
            except Exception:
                continue
    return False


def _focus_username_once(driver: Any) -> None:
    """Optional single neutral user-gesture click on username field to commit Chromium autofill preview."""
    loc = _eval_runtime_json(driver, _LOCATE_USERNAME_XY_JS)
    if loc.get("found") is True and isinstance(loc.get("x"), (int, float)) and isinstance(loc.get("y"), (int, float)):
        try:
            _dispatch_mouse_click_xy(driver, int(loc["x"]), int(loc["y"]))
        except Exception:
            pass


def _disable_network_capture_fail_closed(driver: Any) -> bool:
    """Disable CDP Network domain & drain buffered events BEFORE any login form interaction.

    CRITICAL P0 SECURITY INVARIANT: prevents Chromium from streaming ``Network.requestWillBeSent``
    (containing URL-encoded/JSON login POST ``postData`` with cleartext password) or
    ``Network.responseReceivedExtraInfo`` (containing ``Set-Cookie`` session tokens) over CDP
    into Python memory. Fails closed if ``Network.disable`` raises on a CDP driver.
    """
    send_fn = getattr(driver, "_send", None)
    if callable(send_fn):
        try:
            send_fn("Network.disable")
        except Exception:
            return False
    client = getattr(driver, "_client", None)
    drain_fn = getattr(client, "drain_events", None)
    if callable(drain_fn):
        try:
            drain_fn()
        except Exception:
            pass
    return True


def run_autofill_relogin(
    driver: Any,
    bookmaker: str,
    *,
    target_url: str | None = None,
    timeout_ms: int = 25000,
    settle_sec: float = 6.0,
    autofill_wait_sec: float = 5.0,
    post_submit_wait_sec: float = 10.0,
    tab_count: int = 1,
) -> dict[str, Any]:
    """Layer B — Strictly 1-attempt Chrome-autofill auto-relogin (ZERO credential reads, ZERO retries)."""
    if bookmaker not in PILOT_BOOKMAKERS_SET:
        raise ValueError(f"Unsupported pilot bookmaker: {bookmaker!r}")
    url = target_url or DEFAULT_BOOKMAKER_SESSION_URLS[bookmaker]
    nav = driver.goto(url, timeout_ms=timeout_ms)
    nav_meta = nav.to_response_meta() if hasattr(nav, "to_response_meta") else (dict(nav) if isinstance(nav, Mapping) else {})
    wait_for_header_hydration(driver, bookmaker, max_wait_sec=settle_sec)

    # 1. Inspect initial page before clicking anything.
    initial = inspect_session_dom(driver, bookmaker, nav_meta)
    if initial["logged_in"]:
        return {
            "schema": RELOGIN_SCHEMA_VERSION,
            "ok": True,
            "action": "relogin",
            "bookmaker": bookmaker,
            "status": "logged_in",
            "logged_in": True,
            "needs_attention": False,
            "attention_reason": None,
            "manual_vnc_required": False,
            "relogin_attempted": False,
            "submit_clicks": 0,
            "auto_relogin_status": "idle",
            "auto_relogin_reason": "already_logged_in",
            "reason": "already_logged_in",
            "checked_at": initial["checked_at"],
            "observed_at": initial["observed_at"],
            "balance_minor": initial["balance_minor"],
            "balance_eur": initial["balance_eur"],
            "balance_display": initial["balance_display"],
            "currency": "EUR",
            "tab_count": int(tab_count),
        }

    def _fail_closed(reason_code: str, *, attempted: bool, submit_clicks: int = 0) -> dict[str, Any]:
        now_ts = round(time.time(), 3)
        clean_r = sanitize_pilot_text(str(reason_code or "login_failed"))[:128] or "login_failed"
        return {
            "schema": RELOGIN_SCHEMA_VERSION,
            "ok": True,
            "action": "relogin",
            "bookmaker": bookmaker,
            "status": "needs_attention",
            "logged_in": False,
            "needs_attention": True,
            "attention_reason": clean_r,
            "manual_vnc_required": True,
            "relogin_attempted": bool(attempted),
            "submit_clicks": int(submit_clicks),
            "auto_relogin_status": "manual_vnc_required",
            "auto_relogin_reason": clean_r,
            "reason": clean_r,
            "checked_at": now_ts,
            "observed_at": now_ts,
            "balance_minor": None,
            "balance_eur": None,
            "balance_display": None,
            "currency": "EUR",
            "tab_count": int(tab_count),
        }

    if initial["gate_blocked"] or initial["status"] == "needs_attention":
        return _fail_closed(initial["gate_kind"] if initial["gate_blocked"] else (initial["attention_reason"] or "needs_attention"), attempted=False)

    # CRITICAL P0 SECURITY GATE: disable CDP Network capture & purge buffered events
    # BEFORE revealing, polling, or submitting the login form so password POST bodies and
    # Set-Cookie headers NEVER cross the CDP WebSocket into Python memory!
    if not _disable_network_capture_fail_closed(driver):
        return _fail_closed("network_disable_failed", attempted=False)

    # 2. Reveal login form/modal (unless visible password form is already displayed on the page).
    if not _any_visible(driver, 'input[type="password"]', max_nodes=8):
        trigger_sels = FORTUNA_LOGIN_TRIGGER_SELECTORS if bookmaker == "FortunaSK" else NIKE_LOGIN_TRIGGER_SELECTORS
        if not _click_first_visible(driver, trigger_sels):
            return _fail_closed("login_form_not_found", attempted=True)
        driver.wait_ms(350)

    # 3. Poll briefly for Chromium Password Manager autofill using ONLY boolean DOM checks.
    autofill_deadline = time.monotonic() + max(0.5, float(autofill_wait_sec))
    af = AutofillState(has_form=False, user_filled=False, pass_filled=False)
    focused_once = False
    focus_trigger_at = time.monotonic() + min(1.2, max(0.25, float(autofill_wait_sec) * 0.3))
    while True:
        gate_kind, _ = detect_blocking_gate(driver)
        if gate_kind is not None:
            return _fail_closed(gate_kind, attempted=True)
        af = check_autofill_booleans(driver)
        if af.ready_to_submit:
            break
        if time.monotonic() >= autofill_deadline:
            break
        if af.has_form and not focused_once and time.monotonic() >= focus_trigger_at:
            focused_once = True
            _focus_username_once(driver)
        driver.wait_ms(250)

    # Re-check blocking gate immediately prior to submit.
    gate_kind, _ = detect_blocking_gate(driver)
    if gate_kind is not None:
        return _fail_closed(gate_kind, attempted=True)

    if not af.has_form:
        return _fail_closed("login_form_not_found", attempted=True)
    if not af.ready_to_submit:
        return _fail_closed("autofill_empty", attempted=True)

    # 4. STRICTLY ONE submit click (ZERO retry loops!).
    if not _click_login_submit_once(driver):
        return _fail_closed("login_form_not_found", attempted=True)
    submit_clicks = 1

    # 5. Wait boundedly for positive authenticated header OR immediate fail-closed on 2FA/CAPTCHA/WAF/error.
    post_deadline = time.monotonic() + max(1.0, float(post_submit_wait_sec))
    while True:
        driver.wait_ms(300)
        gate_kind, _ = detect_blocking_gate(driver)
        if gate_kind is not None:
            return _fail_closed(gate_kind, attempted=True, submit_clicks=submit_clicks)

        post = inspect_session_dom(driver, bookmaker)
        if post["logged_in"]:
            # Brief settle so Chromium commits Set-Cookie / storage before SIGINT flush.
            driver.wait_ms(500)
            final_check = inspect_session_dom(driver, bookmaker)
            if final_check["logged_in"]:
                return {
                    "schema": RELOGIN_SCHEMA_VERSION,
                    "ok": True,
                    "action": "relogin",
                    "bookmaker": bookmaker,
                    "status": "logged_in",
                    "logged_in": True,
                    "needs_attention": False,
                    "attention_reason": None,
                    "manual_vnc_required": False,
                    "relogin_attempted": True,
                    "submit_clicks": submit_clicks,
                    "auto_relogin_status": "ok",
                    "auto_relogin_reason": "ok",
                    "reason": "auto_relogin_succeeded",
                    "checked_at": final_check["checked_at"],
                    "observed_at": final_check["observed_at"],
                    "balance_minor": final_check["balance_minor"],
                    "balance_eur": final_check["balance_eur"],
                    "balance_display": final_check["balance_display"],
                    "currency": "EUR",
                    "tab_count": int(tab_count),
                }
            if final_check["gate_blocked"]:
                return _fail_closed(final_check["gate_kind"], attempted=True, submit_clicks=submit_clicks)

        if _has_visible_login_error(driver):
            return _fail_closed("login_failed", attempted=True, submit_clicks=submit_clicks)

        if time.monotonic() >= post_deadline:
            return _fail_closed("login_failed", attempted=True, submit_clicks=submit_clicks)


__all__ = [
    "AutofillState",
    "DEFAULT_BOOKMAKER_SESSION_URLS",
    "KEEPALIVE_SCHEMA_VERSION",
    "RELOGIN_SCHEMA_VERSION",
    "check_autofill_booleans",
    "detect_blocking_gate",
    "inspect_session_dom",
    "run_autofill_relogin",
    "run_session_keepalive",
    "wait_for_header_hydration",
]
