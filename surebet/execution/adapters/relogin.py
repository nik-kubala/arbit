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

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import json
import re
import time
from typing import Any
from urllib.parse import urljoin, urlsplit

from ..pilot_contracts import AUTO_RELOGIN_BOOKMAKERS_SET, PILOT_BOOKMAKERS_SET, sanitize_pilot_text
from .driver import BrowserDriverError

RELOGIN_SCHEMA_VERSION = "surebet.phase_b.session_relogin.v1"
KEEPALIVE_SCHEMA_VERSION = "surebet.phase_b.session_keepalive.v1"

DEFAULT_BOOKMAKER_SESSION_URLS: dict[str, str] = {
    "FortunaSK": "https://www.ifortuna.sk/stavkovanie",
    "NikeSK": "https://www.nike.sk/tipovanie",
    "Tipos": "https://tipkurz.etipos.sk/",
    "Synottip": "https://sport.synottip.sk/",
    "MonacoBetSK": "https://kurzy.monacobet.sk/kurzy",
    "TipsportSK": "https://www.tipsport.sk/",
}

BOOKMAKER_ALLOWED_ORIGINS: dict[str, frozenset[str]] = {
    "FortunaSK": frozenset({"https://www.ifortuna.sk"}),
    "NikeSK": frozenset({"https://www.nike.sk"}),
    "Tipos": frozenset({"https://tipkurz.etipos.sk", "https://www.etipos.sk"}),
    "Synottip": frozenset({"https://sport.synottip.sk", "https://www.synottip.sk"}),
    "MonacoBetSK": frozenset({"https://kurzy.monacobet.sk"}),
    "TipsportSK": frozenset({"https://www.tipsport.sk", "https://tipsport.sk"}),
}

EUR_AMOUNT_RE = re.compile(
    r"(?<![\d.,\-\u2212])(\d{1,3}(?:[\s\u00a0]\d{3})+|\d+)(?:[.,](\d{1,2}))?\s*(?:€|EUR\b)(?!\s*b\.)",
    re.IGNORECASE,
)
EUR_PREFIX_RE = re.compile(
    r"(?<![\-\u2212])(?:€|\bEUR)\s*(\d{1,3}(?:[\s\u00a0]\d{3})+|\d+)(?:[.,](\d{1,2}))?(?!\d)(?!\s*b\.)",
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

# Verified live guest/auth selectors for the 4 additional SK bookmakers (R32b)
TIPOS_VISIBLE_GUEST_SELECTORS: tuple[str, ...] = (
    'a.top-row__login-btn[data-target="header__login-form__container"]',
    'a[data-target="header__login-form__container"]',
)
TIPOS_BALANCE_SELECTORS: tuple[str, ...] = (
    'header.header .top-row__desktop-buttons [class*="balance" i]',
    'header.header .top-row__desktop-buttons [class*="money" i]',
    'header.header .top-row__desktop-buttons [class*="credit" i]',
    'header.header .top-row__desktop-buttons [class*="kredit" i]',
    'header.header [data-test-role="user-balance"]',
    'header.header .user-information__balance',
    '[data-test-role="user-balance"]',
)

SYNOTTIP_VISIBLE_GUEST_SELECTORS: tuple[str, ...] = (
    '#loginForm input[type="password"]',
    'a[data-test-role*="login" i]',
    'button[data-test-role="login__submit"]',
)
SYNOTTIP_BALANCE_SELECTORS: tuple[str, ...] = (
    'header .info-panel__i-konto span[data-test-role~="player-account__balance--money"]',
    'span[data-test-role="player-account__balance player-account__balance--money"]',
    'header .info-panel__money .info-panel__i-konto .value',
)

MONACOBET_VISIBLE_GUEST_SELECTORS: tuple[str, ...] = (
    'a[data-test-role="menu__toggle menu__toggle--login"]',
)
MONACOBET_BALANCE_SELECTORS: tuple[str, ...] = (
    'a.shf-button[data-test-role="menu__toggle menu__toggle--player"] [class*="balance" i]',
    'a.shf-button[data-test-role="menu__toggle menu__toggle--player"] [class*="money" i]',
    'header [data-test-role~="player-account__balance--money"]',
    'a.shf-button[data-test-role="menu__toggle menu__toggle--player"]',
)

TIPSPORT_VISIBLE_GUEST_SELECTORS: tuple[str, ...] = (
    'button[data-atid="headerLogin"]',
)
TIPSPORT_BALANCE_SELECTORS: tuple[str, ...] = (
    'span[class*="ClientMenu-styled__AccountState"]',
    'div[class*="ClientMenu-styled__MoneyRow"] span[class*="AccountState"]',
    'header [data-atid="account-balance"]',
)

_LOGIN_FORM_SPECS: dict[str, dict[str, Any]] = {
    "FortunaSK": {
        "triggers": list(FORTUNA_LOGIN_TRIGGER_SELECTORS),
        "allowedMethods": ["get", "post"],
        "userSel": None,
        "pwSel": None,
        "userAutocomplete": None,
        "pwAutocomplete": None,
        "submitSel": 'button[data-test*="login-submit" i],button#login-dialog-sign-in[data-test-id="login-dialog-sign-in-btn"]',
        "allowImplicitSubmit": True,
        "submitLabels": ["prihlásiť", "prihlásiť sa", "log in", "login", "sign in"],
    },
    "NikeSK": {
        "triggers": list(NIKE_LOGIN_TRIGGER_SELECTORS),
        "allowedMethods": ["get", "post"],
        "userSel": None,
        "pwSel": None,
        "userAutocomplete": ["username"],
        "pwAutocomplete": ["current-password"],
        "submitSel": 'button[data-atid*="login-submit" i],button[data-test*="login-submit" i]',
        "allowImplicitSubmit": False,
        "submitLabels": ["prihlásiť", "prihlásiť sa", "log in", "login", "sign in"],
    },
    "Tipos": {
        "triggers": list(TIPOS_VISIBLE_GUEST_SELECTORS),
        "allowedMethods": ["post"],
        "userSel": 'input[data-test-role="login__user-name"]',
        "pwSel": 'input[type="password"][data-test-role="login__password"]',
        "userAutocomplete": None,
        "pwAutocomplete": None,
        "submitSel": 'button[data-test-role="login__submit"]',
        "allowImplicitSubmit": True,
        "submitLabels": ["prihlásiť", "prihlásiť sa", "log in", "login", "sign in"],
    },
    "Synottip": {
        "triggers": ['a[data-test-role*="login" i]'],
        "allowedMethods": ["post"],
        "userSel": 'input[data-test-role="login__user-name"]',
        "pwSel": 'input[type="password"][data-test-role="login__password"]',
        "userAutocomplete": None,
        "pwAutocomplete": None,
        "submitSel": 'button[type="submit"][data-test-role="login__submit"]',
        "allowImplicitSubmit": False,
        "submitLabels": ["prihlásiť", "prihlásiť sa", "log in", "login", "sign in"],
    },
    "MonacoBetSK": {
        "triggers": ['a[data-test-role="menu__toggle menu__toggle--login"]'],
        "allowedMethods": ["post"],
        "userSel": 'input[data-test-role="login__user-name"]',
        "pwSel": 'input[type="password"][data-test-role="login__password"]',
        "userAutocomplete": ["username"],
        "pwAutocomplete": ["current-password"],
        "submitSel": 'button[type="submit"][data-test-role="login__submit"]',
        "allowImplicitSubmit": False,
        "submitLabels": ["prihlásiť", "prihlásiť sa", "log in", "login", "sign in"],
    },
    "TipsportSK": {
        "triggers": ['button[data-atid="headerLogin"]'],
        "allowedMethods": ["get", "post"],
        "userSel": 'input[data-atid="txt-username"]',
        "pwSel": 'input[type="password"][data-atid="txt-password"]',
        "userAutocomplete": None,
        "pwAutocomplete": None,
        "submitSel": 'button[type="submit"][data-atid="btn-submit"]',
        "allowImplicitSubmit": False,
        "submitLabels": ["prihlásiť", "prihlásiť sa", "log in", "login", "sign in"],
    },
}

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
# Tipsport's own "Chyba" page behind HTTP 200 without any gate. Checked only after every gate.
SITE_ERROR_TITLE_MARKERS: tuple[str, ...] = ("tipsport.sk | chyba",)
URHH_TEXT_MARKERS: tuple[str, ...] = (
    "povinná prestávka",
    "povinna prestavka",
    "prestávka v hre",
    "prestavka v hre",
)
_POST_SUBMIT_TRANSIENT_REASONS: frozenset[str] = frozenset({
    "ambiguous_header",
    "probe_inconclusive",
    "conflicting_session",
})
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

# Only a unique, same-origin login form may reach the existing one-shot submit.
# The references below stay in the renderer; no input value crosses CDP.
_LOGIN_FORM_JS = """() => {
  const visible = el => el.getClientRects().length && getComputedStyle(el).visibility === 'visible';
  const passwords = Array.from(document.querySelectorAll('input[type="password"]')).filter(visible);
  if (passwords.length !== 1) return null;
  const pw = passwords[0], form = pw.form;
  if (!form || !form.contains(pw) || !['post', 'get'].includes((form.method || '').toLowerCase()) ||
      new URL(form.action).origin !== location.origin ||
      (form.target && form.target !== '_self') || document.querySelector('base[target]') ||
      pw.autocomplete !== 'current-password') return null;
  const users = Array.from(form.elements).filter(el =>
    el.matches('input') && ['text','email','tel'].includes(el.type) && visible(el));
  if (users.length !== 1 || !form.contains(users[0]) || users[0].autocomplete !== 'username') return null;
  const user = users[0];
  if ([user, pw].some(el => el.readOnly || el.matches(':disabled'))) return null;
  return {form, user, pw};
}"""

_BOOLEAN_AUTOFILL_CHECK_JS = """(() => {
  const fields = (""" + _LOGIN_FORM_JS + """)();
  if (!fields) return {hasForm:false, userFilled:false, passFilled:false, passAutofillPseudo:false};
  const {user, pw} = fields;
  return {hasForm:true, userFilled:Boolean(user.value), passFilled:Boolean(pw.value),
          passAutofillPseudo:pw.matches(':-webkit-autofill')};
})()"""

_LOGIN_FORM_PARAM_JS = """(spec) => {
  const visible = el => el.getClientRects().length && getComputedStyle(el).visibility === 'visible';
  const pwSelector = (spec && spec.pwSel) || 'input[type="password"]';
  const passwords = Array.from(document.querySelectorAll(pwSelector)).filter(visible);
  if (passwords.length !== 1) return null;
  const pw = passwords[0], form = pw.form;
  const allowedMethods = (spec && spec.allowedMethods) || ['post'];
  if (!form || !form.contains(pw) || !allowedMethods.includes((form.method || '').toLowerCase()) ||
      new URL(form.action, location.href).origin !== location.origin ||
      (form.target && form.target !== '_self') || document.querySelector('base[target]')) return null;
  if (spec && Array.isArray(spec.pwAutocomplete) && !spec.pwAutocomplete.includes(pw.autocomplete)) return null;
  const users = Array.from(form.elements).filter(el => {
    if (!el.matches('input') || !['text','email','tel'].includes(el.type) || !visible(el)) return false;
    if (spec && spec.userSel && !el.matches(spec.userSel)) return false;
    return true;
  });
  if (users.length !== 1 || !form.contains(users[0])) return null;
  const user = users[0];
  if (spec && Array.isArray(spec.userAutocomplete) && !spec.userAutocomplete.includes(user.autocomplete)) return null;
  if ([user, pw].some(el => el.readOnly || el.matches(':disabled'))) return null;
  return {form, user, pw};
}"""

_BOOLEAN_AUTOFILL_CHECK_PARAM_JS = """((spec) => {
  const fields = (""" + _LOGIN_FORM_PARAM_JS + """)(spec);
  if (!fields) return {hasForm:false, userFilled:false, passFilled:false, passAutofillPseudo:false};
  const {user, pw} = fields;
  return {hasForm:true, userFilled:Boolean(user.value), passFilled:Boolean(pw.value),
          passAutofillPseudo:pw.matches(':-webkit-autofill')};
})"""

# Pin the DOM identities across mouseMoved. Re-querying just the selector or
# coordinates would accept a replacement control at the exact same position.
_GUARDED_TARGET_JS = """((cfg) => {
  const loginForm = """ + _LOGIN_FORM_PARAM_JS + """;
  const point = el => {
    if (!el.isConnected || el.matches(':disabled') || el.closest('[inert],[aria-disabled="true"]')) return null;
    for (let node = el; node; node = node.parentElement) {
      const s = getComputedStyle(node);
      if (s.visibility !== 'visible' || s.opacity === '0' || s.pointerEvents === 'none') return null;
    }
    const r = el.getBoundingClientRect();
    const x = Math.round(r.left+r.width/2), y = Math.round(r.top+r.height/2);
    const hit = document.elementFromPoint(x, y);
    if (!hit || !r.width || !r.height || !el.contains(hit) ||
        (hit !== el && hit.closest('button,a,input,select,textarea,[role="button"],[tabindex]') !== el)) return null;
    return {x, y};
  };
  const find = () => {
    if (location.origin !== cfg.origin || window !== window.top) return null;
    if (cfg.trigger) {
      const triggers = Array.from(document.querySelectorAll(cfg.trigger)).filter(el => el.getClientRects().length);
      if (triggers.length !== 1 || triggers[0].form ||
          Array.from(document.querySelectorAll('input[type="password"]')).some(el =>
            el.getClientRects().length && getComputedStyle(el).visibility === 'visible')) return null;
      return {button:triggers[0]};
    }
    const fields = loginForm(cfg.spec);
    if (!fields) return null;
    const {form, user, pw} = fields;
    if (!user.value || !pw.value || !point(user) || !point(pw)) return null;
    if (form.querySelector('input[type="image"]')) return null;
    const submitSel = (cfg.spec && cfg.spec.submitSel) || 'button[data-atid*="login-submit" i],button[data-test*="login-submit" i]';
    const allowImplicit = Boolean(cfg.spec && cfg.spec.allowImplicitSubmit);
    const buttons = Array.from(form.elements).filter(el => {
      if (el.type === 'image') return true;
      if (allowImplicit && el.tagName === 'BUTTON') {
        const rawType = (el.getAttribute('type') || '').toLowerCase();
        return (rawType === '' || rawType === 'submit') && el.matches(submitSel);
      }
      return el.type === 'submit';
    });
    if (buttons.length !== 1) return null;
    const button = buttons[0];
    const rawBtnType = (button.getAttribute('type') || '').toLowerCase();
    const btnTagOk = button.matches('button[type="submit"]') || (allowImplicit && button.tagName === 'BUTTON' && rawBtnType === '');
    if (!form.contains(button) || !btnTagOk || !button.matches(submitSel) ||
        button.hasAttribute('formaction') || button.hasAttribute('formtarget') ||
        button.hasAttribute('formmethod') || button.hasAttribute('formnovalidate')) return null;
    const allowedLabels = (cfg.spec && cfg.spec.submitLabels) || ['prihlásiť','prihlásiť sa','log in','login','sign in'];
    const label = (button.innerText || button.getAttribute('aria-label') || '').trim().toLowerCase();
    if (!allowedLabels.includes(label) ||
        cfg.forbidden.some(w => (button.getAttribute('aria-label') || '').toLowerCase().includes(w))) return null;
    return {button, form, user, pw, action:form.action};
  };
  const pinned = find();
  if (!pinned) return null;
  return () => {
    const current = find();
    if (!current || Object.keys(pinned).some(k => current[k] !== pinned[k])) return null;
    return point(pinned.button);
  };
})"""

# One trusted gesture into the username field: Chromium can withhold autofilled values
# from page script until a real user interaction. Pins the same form/field identities
# across mouseMoved; the hit test targets the input itself, so an overlapping submit
# control fails the point test and the click refuses before the press.
_GUARDED_FIELD_TARGET_JS = """((cfg) => {
  const loginForm = """ + _LOGIN_FORM_PARAM_JS + """;
  const point = el => {
    if (!el.isConnected || el.matches(':disabled') || el.closest('[inert],[aria-disabled="true"]')) return null;
    for (let node = el; node; node = node.parentElement) {
      const s = getComputedStyle(node);
      if (s.visibility !== 'visible' || s.opacity === '0' || s.pointerEvents === 'none') return null;
    }
    const r = el.getBoundingClientRect();
    const x = Math.round(r.left+r.width/2), y = Math.round(r.top+r.height/2);
    const hit = document.elementFromPoint(x, y);
    if (!hit || !r.width || !r.height || !el.contains(hit) ||
        (hit !== el && hit.closest('button,a,input,select,textarea,[role="button"],[tabindex]') !== el)) return null;
    return {x, y};
  };
  const find = () => {
    if (location.origin !== cfg.origin || window !== window.top) return null;
    const fields = loginForm(cfg.spec);
    if (!fields) return null;
    const {form, user, pw} = fields;
    if (['submit', 'button', 'image', 'reset'].includes(user.type)) return null;
    return {form, user, pw};
  };
  const pinned = find();
  if (!pinned) return null;
  return () => {
    const current = find();
    if (!current || Object.keys(pinned).some(k => current[k] !== pinned[k])) return null;
    return point(pinned.user);
  };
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
    try:
        custom_fn = getattr(driver, "eval_json_readonly", None)
        if callable(custom_fn):
            val = custom_fn(expression)
        else:
            res = driver._send("Runtime.evaluate", {
                "expression": expression, "returnByValue": True, "awaitPromise": False,
            })
            if "exceptionDetails" in res:
                return {}
            val = res["result"]["value"]
    except (AttributeError, KeyError, TypeError, RuntimeError, BrowserDriverError, OSError, ValueError):
        return {}
    return dict(val) if isinstance(val, Mapping) else {}


def check_autofill_booleans(driver: Any, bookmaker: str = "NikeSK") -> AutofillState:
    """Verify BOTH username & password inputs are non-empty using ONLY a boolean DOM check.

    NEVER transmits or reads ``el.value`` into Python — only strict booleans cross CDP!
    """
    if bookmaker == "NikeSK":
        expr = _BOOLEAN_AUTOFILL_CHECK_JS
    else:
        spec = _LOGIN_FORM_SPECS.get(bookmaker)
        if spec is None:
            raise ValueError(f"Unsupported auto-relogin bookmaker: {bookmaker!r}")
        expr = f"({_BOOLEAN_AUTOFILL_CHECK_PARAM_JS})({json.dumps(spec)})"
    raw = _eval_runtime_json(driver, expr)
    if any(type(raw.get(k)) is not bool for k in ("hasForm", "userFilled", "passFilled", "passAutofillPseudo")):
        raise ValueError("invalid_autofill_state")
    return AutofillState(raw["hasForm"], raw["userFilled"], raw["passFilled"], raw["passAutofillPseudo"])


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
  for (const m of (cfg.urhh || [])) {
    if (combined.includes(m)) {
      return { gateKind: 'urhh_blocking_modal', gateReason: 'urhh:' + m };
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
  // Last on purpose: any real gate on the same page wins and stops hard.
  if (cfg.siteError.some(m => titleLow.includes(m))) {
    return { gateKind: 'site_error_page', gateReason: 'site_error_page' };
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
    if nav_meta is not None and type(http_status) is not int:
        return "unexpected_html", "missing_http_status"
    if isinstance(http_status, int):
        status_map = {
            401: "http_401_unauthorized",
            403: "http_403_forbidden",
            407: "http_407_proxy_auth",
            429: "http_429_rate_limit",
        }
        if http_status in status_map:
            return status_map[http_status], f"http_{http_status}"
        if not 200 <= http_status < 300:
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

    cfg = {"waf": WAF_TEXT_MARKERS, "twofa": TWOFA_TEXT_MARKERS, "siteError": SITE_ERROR_TITLE_MARKERS,
           "urhh": URHH_TEXT_MARKERS,
           "maint": MAINTENANCE_TEXT_MARKERS, "geo": GEOBLOCK_TEXT_MARKERS}
    res = _eval_runtime_json(driver, f"({_DETECT_GATE_TEXT_JS})({json.dumps(cfg)})")
    if res == {"gateKind": None, "gateReason": "ok"}:
        return None, "ok"
    kind = res.get("gateKind")
    if kind in ("waf_blocked", "challenge_2fa", "urhh_blocking_modal", "maintenance", "geo_block", "site_error_page"):
        return kind, kind
    return "invalid_runtime", "invalid_runtime"


def _has_visible_login_error(driver: Any) -> bool:
    cfg = {"selectors": LOGIN_ERROR_SELECTORS, "markers": LOGIN_ERROR_TEXT_MARKERS}
    res = _eval_runtime_json(driver, f"({_CHECK_LOGIN_ERROR_JS})({json.dumps(cfg)})")
    return res.get("hasError") is not False


def _origin(url: str) -> str:
    parsed = urlsplit(url)
    return f"{parsed.scheme}://{parsed.netloc}"


def _session_origin(bookmaker: str, url: str) -> str:
    parsed = urlsplit(url)
    origin = _origin(url)
    allowed = BOOKMAKER_ALLOWED_ORIGINS.get(bookmaker)
    if allowed is not None and origin in allowed:
        return origin
    # Existing isolated loopback fixtures, never a redirect from a bookmaker.
    if parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost", "::1") and parsed.username is None:
        return origin
    return ""


def _tipos_auth_visible(driver: Any) -> bool:
    header = "header.header .top-row__desktop-buttons"
    accounts = [el for el in driver.query_all(header + ' a.header__btn--secondary[href="#"]') if _safe_visible(el)]
    timers = [el for el in driver.query_all(header + " .user-information__logged-in-time") if _safe_visible(el)]
    if len(accounts) != 1 or len(timers) != 1:
        return False
    try:
        acct_txt = " ".join((accounts[0].inner_text() or "").strip().lower().split())
        timer_txt = " ".join((timers[0].inner_text() or "").strip().lower().split())
    except Exception:
        return False
    acct_ok = acct_txt in ("môj účet", "moj ucet")
    timer_ok = timer_txt.startswith(("doba prihlásenia:", "doba prihlasenia:"))
    return acct_ok and timer_ok


def _safe_visible(el: Any) -> bool:
    try:
        return bool(el.is_visible())
    except Exception:
        return False


def inspect_session_dom(
    driver: Any,
    bookmaker: str,
    nav_meta: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Inspect current page DOM for any of the 6 SK auto-relogin bookmakers & display balance."""
    if bookmaker not in AUTO_RELOGIN_BOOKMAKERS_SET:
        raise ValueError(f"Unsupported auto-relogin bookmaker: {bookmaker!r}")
    meta = nav_meta or {}
    observed_at = round(time.time(), 3)

    gate_kind, gate_reason = detect_blocking_gate(driver, nav_meta)

    def attention(reason: str, *, blocked: bool = False) -> dict[str, Any]:
        return {
            "bookmaker": bookmaker, "observed_at": observed_at, "checked_at": observed_at,
            "status": "needs_attention", "logged_in": False, "guest_detected": False,
            "needs_attention": True, "attention_reason": reason, "gate_blocked": blocked,
            "gate_kind": reason if blocked else "none", "reason": gate_reason if blocked else reason,
            "balance_minor": None, "balance_eur": None, "balance_display": None,
            "auth_markers": [], "guest_markers": [],
        }

    if gate_kind is not None:
        return attention(gate_kind, blocked=True)

    final_url = str(meta.get("url") or getattr(driver, "url", "") or "")
    origin = _session_origin(bookmaker, final_url)
    if not origin or _origin(driver.url) != origin:
        return attention("unexpected_origin")
    redirect_urls = [final_url]
    for hop in meta.get("redirect_chain") or ():
        if not isinstance(hop, Mapping) or not hop.get("location"):
            return attention("invalid_redirect")
        source = hop.get("url") or final_url
        dest = urljoin(source, hop["location"])
        src_origin = _session_origin(bookmaker, source)
        dst_origin = _session_origin(bookmaker, dest)
        origin_is_loopback = urlsplit(origin).hostname in ("127.0.0.1", "localhost", "::1")
        if (
            not src_origin
            or not dst_origin
            or (not origin_is_loopback and (
                urlsplit(src_origin).hostname in ("127.0.0.1", "localhost", "::1")
                or urlsplit(dst_origin).hostname in ("127.0.0.1", "localhost", "::1")
            ))
        ):
            return attention("unexpected_origin")
        redirect_urls.append(dest)
    guest_markers: list[str] = []
    auth_markers: list[str] = []
    if any(urlsplit(url).path.lower().startswith(LOGIN_REDIRECT_PATH_MARKERS) for url in redirect_urls):
        guest_markers.append("redirect:login")
    if _any_visible(driver, 'input[type="password"]', max_nodes=12):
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
        balances = FORTUNA_BALANCE_SELECTORS
    elif bookmaker == "NikeSK":
        headers = [el for el in driver.query_all(NIKE_HEADER_CONTAINER) if _safe_visible(el)]
        if len(headers) != 1:
            return attention("ambiguous_header")
        guest_markers.extend(sel for sel in NIKE_VISIBLE_GUEST_SELECTORS if _any_visible(driver, sel))
        auth_markers.extend(sel for sel in NIKE_POSITIVE_AUTH_SELECTORS if _any_visible(driver, sel))
        balances = NIKE_BALANCE_SELECTORS
    elif bookmaker == "Tipos":
        guest_markers.extend(sel for sel in TIPOS_VISIBLE_GUEST_SELECTORS if _any_visible(driver, sel))
        if _tipos_auth_visible(driver):
            auth_markers.append("tipos_header_account_timer")
        balances = TIPOS_BALANCE_SELECTORS
    elif bookmaker == "Synottip":
        guest_markers.extend(sel for sel in SYNOTTIP_VISIBLE_GUEST_SELECTORS if _any_visible(driver, sel))
        if (
            _any_visible(driver, 'a[data-test-role="menu__toggle menu__toggle--player"]')
            and _any_visible(driver, 'a[data-test-role="header--deposit"]')
        ):
            auth_markers.append("synottip_player_deposit")
        balances = SYNOTTIP_BALANCE_SELECTORS
    elif bookmaker == "MonacoBetSK":
        guest_markers.extend(sel for sel in MONACOBET_VISIBLE_GUEST_SELECTORS if _any_visible(driver, sel))
        # Never call inner_text() on the MonacoBetSK account toggle into auth_markers (balance/PII).
        if _any_visible(driver, 'a.shf-button[data-test-role="menu__toggle menu__toggle--player"] .monacobet-icon--user'):
            auth_markers.append("monacobet_user_icon")
        balances = MONACOBET_BALANCE_SELECTORS
    else:  # TipsportSK
        guest_markers.extend(sel for sel in TIPSPORT_VISIBLE_GUEST_SELECTORS if _any_visible(driver, sel))
        if (
            _any_visible(driver, 'div[class*="ClientMenu-styled__Avatar"]')
            and _any_visible(driver, 'a[href="/moj-ucet/vlozit-peniaze"]')
        ):
            auth_markers.append("tipsport_client_menu")
        balances = TIPSPORT_BALANCE_SELECTORS

    if guest_markers and auth_markers:
        return attention("conflicting_session")
    if not guest_markers and not auth_markers:
        return attention("probe_inconclusive")
    logged_in = bool(auth_markers)
    minor, eur, display = _extract_balance(driver, balances) if logged_in else (None, None, None)
    return {
        "bookmaker": bookmaker, "observed_at": observed_at, "checked_at": observed_at,
        "status": "logged_in" if logged_in else "logged_out", "logged_in": logged_in,
        "guest_detected": not logged_in, "needs_attention": False, "attention_reason": None,
        "gate_blocked": False, "gate_kind": "none",
        "reason": "authenticated" if logged_in else "session_expired_or_logged_out",
        "balance_minor": minor, "balance_eur": eur, "balance_display": display,
        "auth_markers": auth_markers, "guest_markers": guest_markers,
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
        elif bookmaker == "NikeSK":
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
        elif bookmaker == "Tipos":
            if _tipos_auth_visible(driver) or any(_any_visible(driver, s, max_nodes=2) for s in TIPOS_VISIBLE_GUEST_SELECTORS):
                return
        elif bookmaker == "Synottip":
            auth_ok = (
                _any_visible(driver, 'a[data-test-role="menu__toggle menu__toggle--player"]', max_nodes=2)
                and _any_visible(driver, 'a[data-test-role="header--deposit"]', max_nodes=2)
            )
            guest_ok = any(_any_visible(driver, s, max_nodes=2) for s in SYNOTTIP_VISIBLE_GUEST_SELECTORS)
            if auth_ok or guest_ok:
                return
        elif bookmaker == "MonacoBetSK":
            auth_ok = _any_visible(
                driver,
                'a.shf-button[data-test-role="menu__toggle menu__toggle--player"] .monacobet-icon--user',
                max_nodes=2,
            )
            guest_ok = any(_any_visible(driver, s, max_nodes=2) for s in MONACOBET_VISIBLE_GUEST_SELECTORS)
            if auth_ok or guest_ok:
                return
        else:  # TipsportSK
            auth_ok = (
                _any_visible(driver, 'div[class*="ClientMenu-styled__Avatar"]', max_nodes=2)
                and _any_visible(driver, 'a[href="/moj-ucet/vlozit-peniaze"]', max_nodes=2)
            )
            guest_ok = any(_any_visible(driver, s, max_nodes=2) for s in TIPSPORT_VISIBLE_GUEST_SELECTORS)
            if auth_ok or guest_ok:
                return
        driver.wait_ms(200)


def wait_for_nike_account(driver: Any, *, deadline: float) -> None:
    """The guest header can render first. Never decide login from this wait alone."""
    for _ in range(30):
        remaining = int((deadline - time.monotonic()) * 1000)
        if remaining <= 0:
            return
        if any(_any_visible(driver, sel) for sel in NIKE_POSITIVE_AUTH_SELECTORS[:2]):
            return
        driver.wait_ms(min(200, remaining))


def _initial_session(driver: Any, bookmaker: str, url: str, timeout_ms: int,
                     settle_sec: float, tab_count: int, *, keepalive: bool = False) -> dict[str, Any]:
    origin = _session_origin(bookmaker, url)
    if not origin or tab_count != 1:
        return inspect_session_dom(driver, bookmaker, {"status": None})
    nav = driver.goto(url, timeout_ms=timeout_ms)
    meta = nav.to_response_meta() if hasattr(nav, "to_response_meta") else dict(nav or {})
    if not _session_origin(bookmaker, meta.get("url") or ""):
        meta["error_text"] = "unexpected_origin"
    deadline = time.monotonic() + settle_sec
    if meta.get("status") == 200 and not meta.get("error_text"):
        wait_for_header_hydration(driver, bookmaker, max_wait_sec=settle_sec)
    snap = inspect_session_dom(driver, bookmaker, meta)
    if (keepalive and bookmaker == "NikeSK" and snap["guest_detected"]
            and meta.get("status") == 200 and set(snap["guest_markers"]) <= set(NIKE_VISIBLE_GUEST_SELECTORS)):
        wait_for_nike_account(driver, deadline=deadline)
        snap = inspect_session_dom(driver, bookmaker, meta)
    return snap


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
    if bookmaker not in AUTO_RELOGIN_BOOKMAKERS_SET:
        raise ValueError(f"Unsupported auto-relogin bookmaker: {bookmaker!r}")
    url = target_url or DEFAULT_BOOKMAKER_SESSION_URLS[bookmaker]
    snap = _initial_session(driver, bookmaker, url, timeout_ms, settle_sec, tab_count, keepalive=True)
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


# Every one of these is returned before the mouse button goes down.
# Chrome fills most forms on its own within this time; only then does the page need a gesture.
_FIELD_CLICK_DELAY_SEC = 1.5
_UNPRESSED_TARGET_REFUSALS = frozenset({"unverified_login_target", "blocked_login_target", "login_target_changed"})


def _guarded_click(driver: Any, bookmaker: str, origin: str, *, submit: bool,
                  prior_handle: str | None = None) -> str | None:
    """Refuse before press on any ambiguity. A dispatch error is never retryable.

    ``prior_handle`` is the pinned username-field closure from the autofill gesture: before
    the submit press it is re-verified, so a form replaced after the gesture is never
    submitted. The handle is released by that re-verify; on earlier refusals it dies with
    the browser context at teardown.
    """
    spec = _LOGIN_FORM_SPECS[bookmaker]
    triggers = spec["triggers"]
    cfg = {"origin": origin, "trigger": None if submit else ",".join(triggers),
           "forbidden": _FORBIDDEN_SUBMIT_WORDS, "spec": spec}
    handle = None
    pressed = False

    def point() -> dict[str, int] | None:
        reply = driver._send("Runtime.callFunctionOn", {
            "objectId": handle, "functionDeclaration": "function(){return this()}",
            "returnByValue": True,
        })
        if "exceptionDetails" in reply:
            return None
        xy = reply["result"]["value"]
        if (isinstance(xy, dict) and xy.keys() == {"x", "y"}
                and all(type(v) is int and v >= 0 for v in xy.values())):
            return xy
        return None

    try:
        reply = driver._send("Runtime.evaluate", {
            "expression": f"({_GUARDED_TARGET_JS})({json.dumps(cfg)})",
            "returnByValue": False,
        })
        result = reply["result"]
        if "exceptionDetails" in reply or result.get("type") != "function":
            return "unverified_login_target"
        handle = result.get("objectId")
        if not isinstance(handle, str) or not handle:
            return "invalid_runtime"
        xy = point()
        if not xy:
            return "blocked_login_target"
        driver._send("Input.dispatchMouseEvent", {"type": "mouseMoved", **xy})
        state = inspect_session_dom(driver, bookmaker)
        if not state["guest_detected"]:
            return state["attention_reason"] or "session_changed"
        if point() != xy:
            return "login_target_changed"
        if prior_handle is not None and not _field_target_unchanged(driver, prior_handle):
            return "login_target_changed"
        pressed = True
        for event in ("mousePressed", "mouseReleased"):
            driver._send("Input.dispatchMouseEvent", {"type": event, **xy, "button": "left", "clickCount": 1})
        return None
    except (BrowserDriverError, RuntimeError, OSError, KeyError, TypeError, ValueError, AttributeError):
        return "dispatch_uncertain" if pressed else "invalid_runtime"
    finally:
        if handle:
            try:
                driver._send("Runtime.releaseObject", {"objectId": handle})
            except (BrowserDriverError, RuntimeError, OSError):
                # Successful navigation destroys the execution context and the pinned object.
                pass


def _guarded_field_click(driver: Any, bookmaker: str, origin: str) -> tuple[str | None, str | None]:
    """ONE trusted click into the username field so Chromium may release autofill values.

    Returns ``(refusal, handle)``. A clean press returns ``(None, handle)`` and keeps the
    pinned form identity alive so the submit can re-verify the SAME form (the caller
    releases it); any refusal returns ``(reason, None)``. Same refuse-before-press
    discipline as _guarded_click: the pinned hit test targets the input itself, so a
    covered field or an overlapping submit control refuses the click. Never types, never
    presses keys, never reads a value; only booleans may leave the page.
    """
    spec = _LOGIN_FORM_SPECS[bookmaker]
    cfg = {"origin": origin, "forbidden": _FORBIDDEN_SUBMIT_WORDS, "spec": spec}
    handle = None
    pressed = False
    keep = False

    def point() -> dict[str, int] | None:
        reply = driver._send("Runtime.callFunctionOn", {
            "objectId": handle, "functionDeclaration": "function(){return this()}",
            "returnByValue": True,
        })
        if "exceptionDetails" in reply:
            return None
        xy = reply["result"]["value"]
        if (isinstance(xy, dict) and xy.keys() == {"x", "y"}
                and all(type(v) is int and v >= 0 for v in xy.values())):
            return xy
        return None

    try:
        reply = driver._send("Runtime.evaluate", {
            "expression": f"({_GUARDED_FIELD_TARGET_JS})({json.dumps(cfg)})",
            "returnByValue": False,
        })
        result = reply["result"]
        if "exceptionDetails" in reply or result.get("type") != "function":
            return "unverified_login_target", None
        handle = result.get("objectId")
        if not isinstance(handle, str) or not handle:
            return "invalid_runtime", None
        xy = point()
        if not xy:
            return "blocked_login_target", None
        driver._send("Input.dispatchMouseEvent", {"type": "mouseMoved", **xy})
        if _origin(getattr(driver, "url", "") or "") != origin:
            return "unexpected_origin", None
        if point() != xy:
            return "login_target_changed", None
        pressed = True
        for event in ("mousePressed", "mouseReleased"):
            driver._send("Input.dispatchMouseEvent", {"type": event, **xy, "button": "left", "clickCount": 1})
        keep = True
        return None, handle
    except (BrowserDriverError, RuntimeError, OSError, KeyError, TypeError, ValueError, AttributeError):
        return ("dispatch_uncertain" if pressed else "invalid_runtime"), None
    finally:
        if handle and not keep:
            try:
                driver._send("Runtime.releaseObject", {"objectId": handle})
            except (BrowserDriverError, RuntimeError, OSError):
                pass


def _field_target_unchanged(driver: Any, handle: str) -> bool:
    """Re-verify the pinned form/field identity before the submit; always releases the handle.

    Fail-closed: a CDP error or a replaced/covered form returns False, so a form that
    changed between the gesture and the submit is never submitted.
    """
    try:
        reply = driver._send("Runtime.callFunctionOn", {
            "objectId": handle, "functionDeclaration": "function(){return this()}",
            "returnByValue": True,
        })
        xy = reply["result"]["value"] if "exceptionDetails" not in reply else None
        return bool(isinstance(xy, dict) and xy.keys() == {"x", "y"})
    except (BrowserDriverError, RuntimeError, OSError, KeyError, TypeError, ValueError, AttributeError):
        return False
    finally:
        try:
            driver._send("Runtime.releaseObject", {"objectId": handle})
        except (BrowserDriverError, RuntimeError, OSError, KeyError, TypeError, AttributeError):
            pass


def _disable_network_capture_fail_closed(driver: Any) -> bool:
    """Disable CDP Network domain & drain buffered events BEFORE any login form interaction.

    CRITICAL P0 SECURITY INVARIANT: prevents Chromium from streaming ``Network.requestWillBeSent``
    (containing URL-encoded/JSON login POST ``postData`` with cleartext password) or
    ``Network.responseReceivedExtraInfo`` (containing ``Set-Cookie`` session tokens) over CDP
    into Python memory. Fails closed if ``Network.disable`` raises on a CDP driver.
    """
    try:
        if driver._send("Network.disable") != {}:
            return False
        driver._client.drain_events()
    except (AttributeError, BrowserDriverError, RuntimeError, OSError):
        return False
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
    on_submit: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Layer B — Strictly 1-attempt Chrome-autofill auto-relogin (ZERO credential reads, ZERO retries).

    ``on_submit`` runs right before the only submit click, so a crash can be told apart from a login attempt.
    """
    if bookmaker not in AUTO_RELOGIN_BOOKMAKERS_SET:
        raise ValueError(f"Unsupported auto-relogin bookmaker: {bookmaker!r}")
    url = target_url or DEFAULT_BOOKMAKER_SESSION_URLS[bookmaker]
    initial = _initial_session(driver, bookmaker, url, timeout_ms, settle_sec, tab_count)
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

    last_af: AutofillState | None = None
    field_click_done = False
    # Held until the pre-submit re-verify; otherwise it dies with the browser context at teardown.
    field_handle: str | None = None

    def _diag() -> dict[str, bool]:
        """Boolean-only autofill diagnostics for the reply; never a value or a length."""
        return {
            "autofill_has_form": bool(last_af is not None and last_af.has_form),
            "autofill_user_filled": bool(last_af is not None and last_af.user_filled),
            "autofill_pass_filled": bool(last_af is not None and last_af.pass_filled),
            "autofill_pass_pseudo": bool(last_af is not None and last_af.pass_autofill_pseudo),
            "autofill_field_click_done": field_click_done,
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
            **_diag(),
        }

    if initial["gate_kind"] == "unexpected_html" and re.fullmatch(r"http_5\d\d|main_document_load_failed", initial["reason"]):
        # Challenges are also served as HTTP 503. Any gate in the body is a hard stop, not an outage.
        body_gate, _ = detect_blocking_gate(driver)
        if body_gate is not None:
            return _fail_closed(body_gate, attempted=False)
        # The site itself failed before any login step. Nothing was tried, so the caller may come back later.
        return {
            "schema": RELOGIN_SCHEMA_VERSION, "ok": True, "action": "relogin", "bookmaker": bookmaker,
            "deferred": True, "keepalive_status": "deferred_busy", "relogin_attempted": False, "submit_clicks": 0,
            "defer_reason": "http_5xx" if initial["reason"].startswith("http_5") else "main_document_load_failed",
        }
    if initial["gate_blocked"] or initial["status"] == "needs_attention":
        return _fail_closed(initial["gate_kind"] if initial["gate_blocked"] else (initial["attention_reason"] or "needs_attention"), attempted=False)

    # CRITICAL P0 SECURITY GATE: disable CDP Network capture & purge buffered events
    # BEFORE revealing, polling, or submitting the login form so password POST bodies and
    # Set-Cookie headers NEVER cross the CDP WebSocket into Python memory!
    if not _disable_network_capture_fail_closed(driver):
        return _fail_closed("network_disable_failed", attempted=False)

    # 2. Reveal login form/modal (unless visible password form is already displayed on the page).
    origin = _session_origin(bookmaker, getattr(driver, "url", "") or url)
    if not origin:
        return _fail_closed("unexpected_origin", attempted=False)
    form_wait = max(0.5, float(autofill_wait_sec))
    if not _any_visible(driver, 'input[type="password"]', max_nodes=8):
        reveal_deadline = time.monotonic() + form_wait
        while True:
            refusal = _guarded_click(driver, bookmaker, origin, submit=False)
            if refusal not in _UNPRESSED_TARGET_REFUSALS or time.monotonic() >= reveal_deadline:
                break
            # Nothing was pressed: the login button may still be rendering.
            driver.wait_ms(250)
            gate_kind, _ = detect_blocking_gate(driver)
            if gate_kind is not None:
                return _fail_closed(gate_kind, attempted=True)
            if _origin(driver.url) != origin:
                return _fail_closed("unexpected_origin", attempted=True)
        if refusal in _UNPRESSED_TARGET_REFUSALS:
            return _fail_closed(f"relogin_not_submitted:{refusal}", attempted=False)
        if refusal:
            return _fail_closed(refusal, attempted=True)
        driver.wait_ms(350)

    # 3. Poll briefly for the form, then for Chromium Password Manager autofill, using ONLY boolean DOM checks.
    autofill_deadline = time.monotonic() + form_wait
    form_seen = False
    field_refusal: str | None = None
    while True:
        gate_kind, _ = detect_blocking_gate(driver)
        if gate_kind is not None:
            return _fail_closed(gate_kind, attempted=True)
        if _origin(driver.url) != origin:
            return _fail_closed("unexpected_origin", attempted=True)
        try:
            af = check_autofill_booleans(driver, bookmaker)
        except ValueError:
            return _fail_closed("invalid_runtime", attempted=True)
        last_af = af
        if af.has_form and not form_seen:
            form_seen = True
            form_seen_at = time.monotonic()
            autofill_deadline = form_seen_at + form_wait  # A late form still gets its full autofill time.
        if (af.has_form and not af.ready_to_submit and not field_click_done
                and form_seen_at + _FIELD_CLICK_DELAY_SEC <= time.monotonic() < autofill_deadline):
            # Chromium can withhold autofilled values from page script until a trusted gesture.
            # At most ONE press into the username field; never type, never choose an entry.
            field_refusal, field_handle = _guarded_field_click(driver, bookmaker, origin)
            if field_refusal is None:
                field_click_done = True
                continue  # Re-check gates, origin and the boolean values after the gesture.
            if field_refusal not in _UNPRESSED_TARGET_REFUSALS:
                return _fail_closed(field_refusal, attempted=field_refusal == "dispatch_uncertain")
            # Nothing was pressed (the form may still be moving in), so the loop may look again.
        if (form_seen and not af.has_form) or af.ready_to_submit or time.monotonic() >= autofill_deadline:
            break
        driver.wait_ms(250)

    # Re-check blocking gate immediately prior to submit.
    gate_kind, _ = detect_blocking_gate(driver)
    if gate_kind is not None:
        return _fail_closed(gate_kind, attempted=True)

    if not af.has_form:
        return _fail_closed("relogin_not_submitted:login_form_not_found", attempted=False)
    if not af.ready_to_submit:
        if field_refusal is not None:
            return _fail_closed(f"relogin_not_submitted:{field_refusal}", attempted=False)
        return _fail_closed("autofill_empty", attempted=True)

    # 4. STRICTLY ONE submit click (ZERO retry loops!).
    handle, field_handle = field_handle, None
    if on_submit is not None:
        on_submit()
    refusal = _guarded_click(driver, bookmaker, origin, submit=True, prior_handle=handle)
    if refusal:
        return _fail_closed(refusal, attempted=True, submit_clicks=int(refusal == "dispatch_uncertain"))
    submit_clicks = 1

    # 5. Wait boundedly for positive authenticated header OR immediate fail-closed on 2FA/CAPTCHA/WAF/error.
    post_deadline = time.monotonic() + max(1.0, float(post_submit_wait_sec))
    while True:
        driver.wait_ms(300)
        post = inspect_session_dom(driver, bookmaker)
        if _origin(driver.url) != origin:
            return _fail_closed("unexpected_origin", attempted=True, submit_clicks=submit_clicks)
        if post.get("gate_blocked"):
            return _fail_closed(
                post["attention_reason"] or post.get("gate_kind") or "access_gate",
                attempted=True,
                submit_clicks=submit_clicks,
            )
        if _has_visible_login_error(driver):
            return _fail_closed("login_failed", attempted=True, submit_clicks=submit_clicks)
        if post["needs_attention"]:
            if (
                post["attention_reason"] not in _POST_SUBMIT_TRANSIENT_REASONS
                or time.monotonic() >= post_deadline
            ):
                return _fail_closed(post["attention_reason"], attempted=True, submit_clicks=submit_clicks)
            continue
        if post["logged_in"]:
            # Brief settle so Chromium commits Set-Cookie / storage before SIGINT flush.
            driver.wait_ms(500)
            final_check = inspect_session_dom(driver, bookmaker)
            if final_check["logged_in"] and _origin(driver.url) == origin and not _has_visible_login_error(driver):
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
                    **_diag(),
                }
            return _fail_closed(final_check["attention_reason"] or "session_changed",
                                attempted=True, submit_clicks=submit_clicks)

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
    "wait_for_nike_account",
]
