"""Fail-closed WAF, Cloudflare, CAPTCHA, login-wall, and HTTP access-gate detection.

Strictly READ-ONLY inspection using Playwright/CDP Locator read APIs only.
ZERO clicks, ZERO form interactions, ZERO JS evaluation, ZERO CAPTCHA solving or WAF bypass.
When any access gate is detected, readers MUST immediately stop and return the blocked verdict.
"""
from __future__ import annotations

import re
import time
from collections.abc import Mapping, Sequence
from typing import Any, Optional
from urllib.parse import urlsplit

from ..storno import canonical_bookmaker
from .models import AccessGateKind, AccessGateSignals, AccessGateVerdict, sanitize_text
from .selectors import get_selector_spec

_SAFE_DIAGNOSTIC_HEADERS: frozenset[str] = frozenset(
    {
        "cf-mitigated",
        "cf-ray",
        "server",
        "retry-after",
        "content-type",
        "location",
        "x-waf-action",
        "x-amzn-errortype",
        "x-cache",
    }
)

_CLOUDFLARE_TITLE_MARKERS: tuple[str, ...] = (
    "just a moment",
    "attention required! | cloudflare",
    "attention required",
    "checking your browser",
    "ddos-guard",
    "verify you are human",
)

_CLOUDFLARE_DOM_SELECTORS: tuple[str, ...] = (
    "#challenge-running",
    "#challenge-stage",
    "#challenge-form",
    "#cf-challenge-running",
    ".cf-browser-verification",
    "[data-cf-challenge]",
    "[data-gate='cloudflare']",
    'iframe[src*="challenges.cloudflare.com"]:not([src*="turnstile"])',
)

_CAPTCHA_DOM_SELECTORS: tuple[str, ...] = (
    ".cf-turnstile",
    "[data-turnstile-sitekey]",
    'input[name="cf-turnstile-response"]',
    'iframe[src*="challenges.cloudflare.com/turnstile"]',
    'iframe[src*="recaptcha"]',
    'iframe[src*="hcaptcha"]',
    ".g-recaptcha",
    ".h-captcha",
    '[data-gate="captcha"]',
    "#captcha",
    ".captcha-container",
)

_EXPLICIT_LOGIN_WALL_SELECTORS: tuple[str, ...] = (
    '[data-gate="login"]',
    '[data-test="login-wall"]',
    '[data-testid="login-wall"]',
    ".login-wall",
    ".login-required",
    ".auth-gate",
    ".login-interstitial",
    ".auth-wall",
)

_BLOCKING_LOGIN_MODAL_SELECTORS: tuple[str, ...] = (
    '[aria-modal="true"] input[type="password"]',
    '[role="dialog"] input[type="password"]',
    '[role="alertdialog"] input[type="password"]',
    '.login-modal input[type="password"]',
    '.auth-modal input[type="password"]',
    '.modal-dialog input[type="password"]',
    '.modal input[type="password"]',
    '.modal-overlay input[type="password"]',
    '.modal-backdrop input[type="password"]',
    '.login-overlay input[type="password"]',
    '.auth-overlay input[type="password"]',
    '.overlay input[type="password"]',
    '.popup input[type="password"]',
    '.login-popup input[type="password"]',
    '.drawer input[type="password"]',
    '.cdk-overlay-container input[type="password"]',
    '.cdk-overlay-pane input[type="password"]',
)

_PASSWORD_INPUT_SELECTOR: str = 'input[type="password"]'

_CONTENT_AREA_PASSWORD_INPUT_SELECTOR: str = (
    'main input[type="password"], '
    '[role="main"] input[type="password"], '
    'article input[type="password"], '
    '#content input[type="password"], '
    '.content input[type="password"], '
    '#main-content input[type="password"], '
    '.main-content input[type="password"], '
    '.auth-panel input[type="password"], '
    '.auth-container input[type="password"], '
    '.auth-card input[type="password"], '
    '.login-page input[type="password"], '
    '.login-card input[type="password"], '
    '.login-screen input[type="password"]'
)

_HEADER_PASSWORD_INPUT_COMBINED_SELECTOR: str = (
    'header input[type="password"], '
    'nav input[type="password"], '
    '[role="banner"] input[type="password"], '
    '[class*="header" i] input[type="password"], '
    '[id*="header" i] input[type="password"], '
    '[class*="topbar" i] input[type="password"], '
    '[class*="top-bar" i] input[type="password"], '
    '[id*="topbar" i] input[type="password"], '
    '[class*="toolbar" i] input[type="password"], '
    '[class*="navbar" i] input[type="password"], '
    '[class*="nav-bar" i] input[type="password"]'
)

_HEADER_PASSWORD_FALLBACK_SELECTORS: tuple[str, ...] = (
    'header input[type="password"]',
    'nav input[type="password"]',
    '[role="banner"] input[type="password"]',
)

_PUBLIC_CONTENT_LANDMARK_SELECTORS: tuple[str, ...] = (
    "main",
    '[role="main"]',
    "article",
    "#content",
    ".content",
    '[class*="sport" i]',
    '[class*="offer" i]',
    '[class*="event" i]',
    '[class*="match" i]',
    '[class*="odds" i]',
    '[class*="ticket" i]',
    '[class*="betslip" i]',
    "table",
)

_MAINTENANCE_DOM_SELECTORS: tuple[str, ...] = (
    '[data-gate="maintenance"]',
    '[data-test="maintenance"]',
    '[data-testid="maintenance"]',
    ".maintenance-page",
    ".maintenance-mode",
    ".maintenance-wall",
    "#maintenance-page",
)

_GEO_BLOCK_DOM_SELECTORS: tuple[str, ...] = (
    '[data-gate="geo-block"]',
    '[data-gate="geoblock"]',
    '[data-test="geo-block"]',
    '[data-testid="geo-block"]',
    ".geo-block",
    ".geoblock",
    ".geo-blocked",
    ".region-blocked",
    ".country-blocked",
)

_LOGIN_PATH_RE = re.compile(
    r"(?:^|/)(?:(?:sk|en|cs|cz)/)?(?:login|prihlasenie|signin|sign-in|auth(?:/login)?|sso|oauth|account/login|ucet/prihlasenie)(?:/|$|\?)",
    re.IGNORECASE,
)
_CHALLENGE_PATH_RE = re.compile(
    r"(?:^|/)(?:(?:sk|en|cs|cz)/)?(?:cdn-cgi/challenge(?:-platform)?|challenge|captcha|waf-block)(?:/|$|\?)",
    re.IGNORECASE,
)
_MAINTENANCE_PATH_RE = re.compile(
    r"(?:^|/)(?:(?:sk|en|cs|cz)/)?(?:maintenance|udrzba|odstavka|offline)(?:/|$|\?)",
    re.IGNORECASE,
)
_GEO_BLOCK_PATH_RE = re.compile(
    r"(?:^|/)(?:(?:sk|en|cs|cz)/)?(?:geo-?block(?:ed)?|geo-?restrict(?:ed)?|region-?block(?:ed)?|country-?block(?:ed)?|restricted-?(?:country|region|jurisdiction))(?:/|$|\?)",
    re.IGNORECASE,
)
_ERROR_PATH_RE = re.compile(
    r"(?:^|/)(?:(?:sk|en|cs|cz)/)?(?:error|chyba|blocked|access-denied|denied)(?:/|$|\?)",
    re.IGNORECASE,
)
_OFFLINE_SUBDOMAIN_RE = re.compile(
    r"^(?:offline|maintenance|udrzba)\.",
    re.IGNORECASE,
)
_ERROR_SUBDOMAIN_RE = re.compile(
    r"^error\.",
    re.IGNORECASE,
)
_LOGIN_TITLE_RE = re.compile(
    r"^\s*(?:sign\s*in|log\s*in|login|prihl[aá]senie|prihl[aá]si[tť]\s+sa)\b",
    re.IGNORECASE,
)

_LOGIN_WALL_BODY_MARKERS: tuple[str, ...] = (
    "pre pokračovanie sa prosím prihláste",
    "pre pokracovanie sa prosim prihlaste",
    "pre pokračovanie sa prihláste",
    "pre pokracovanie sa prihlaste",
    "prihláste sa pre pokračovanie",
    "prihlaste sa pre pokracovanie",
    "musíte byť prihlásený",
    "musite byt prihlaseny",
    "prístup len pre prihlásených",
    "pristup len pre prihlasenych",
    "please log in to continue",
    "please sign in to continue",
    "you must be logged in",
    "you must sign in to continue",
    "login required",
    "authentication required",
)

_MAINTENANCE_TITLE_MARKERS: tuple[str, ...] = (
    "maintenance",
    "údržba",
    "udrzba",
    "plánovaná odstávka",
    "planovana odstavka",
    "technická odstávka",
    "technicka odstavka",
    "temporarily unavailable",
)

_MAINTENANCE_BODY_MARKERS: tuple[str, ...] = (
    "site is under maintenance",
    "currently under maintenance",
    "scheduled maintenance",
    "undergoing maintenance",
    "temporarily unavailable for maintenance",
    "prebieha údržba",
    "prebieha udrzba",
    "technická údržba",
    "technicka udrzba",
    "plánovaná údržba",
    "planovana udrzba",
    "stránka je v údržbe",
    "stranka je v udrzbe",
    "prebieha plánovaná odstávka",
    "prebieha planovana odstavka",
    "technická odstávka",
    "technicka odstavka",
)

_GEO_BLOCK_MARKERS: tuple[str, ...] = (
    "not available in your country",
    "not available in your region",
    "not available in your jurisdiction",
    "not available in your location",
    "access from your country is restricted",
    "access from your region is restricted",
    "restricted jurisdiction",
    "restricted territory",
    "service is unavailable in your country",
    "geo-restricted",
    "nie je dostupná vo vašej krajine",
    "nie je dostupna vo vasej krajine",
    "nie je dostupné vo vašej krajine",
    "nie je dostupne vo vasej krajine",
    "prístup z vašej krajiny je obmedzený",
    "pristup z vasej krajiny je obmedzeny",
    "prístup z vašej krajiny nie je možný",
    "pristup z vasej krajiny nie je mozny",
    "služba nie je dostupná vo vašej lokalite",
    "sluzba nie je dostupna vo vasej lokalite",
)

_CLOUDFLARE_BODY_MARKERS: tuple[str, ...] = (
    "error 1020",
    "error 1015",
    "sorry, you have been blocked",
    "cloudflare ray id",
    "checking if the site connection is secure",
    "enable javascript and cookies to continue",
)

_WAF_DENIED_BODY_MARKERS: tuple[str, ...] = (
    "access denied",
    "request blocked",
    "403 forbidden",
    "you do not have permission to access",
)


def _normalize_headers(raw_headers: Any) -> dict[str, str]:
    if not isinstance(raw_headers, Mapping):
        return {}
    out: dict[str, str] = {}
    for k, v in raw_headers.items():
        if k is None or v is None:
            continue
        out[str(k).strip().lower()] = str(v).strip()
    return out


def _extract_safe_header_hints(headers: Mapping[str, str]) -> dict[str, str]:
    hints: dict[str, str] = {}
    for k, v in headers.items():
        lk = k.strip().lower()
        if lk in _SAFE_DIAGNOSTIC_HEADERS:
            hints[lk] = sanitize_text(v)
    return hints


def _extract_response_meta(response_meta: Any) -> dict[str, Any]:
    """Normalize dict or Playwright Response-like metadata into a plain dict."""
    if response_meta is None:
        return {}
    if isinstance(response_meta, Mapping):
        status = response_meta.get("status", response_meta.get("http_status"))
        headers = _normalize_headers(response_meta.get("headers"))
        url = response_meta.get("url")
        redirect_chain = list(response_meta.get("redirect_chain") or ())
        is_subresource = bool(response_meta.get("is_subresource", False))
        resource_type = str(response_meta.get("resource_type") or "").lower()
        if resource_type and resource_type != "document":
            is_subresource = True
        content_type = str(
            response_meta.get("content_type") or headers.get("content-type") or ""
        ).lower()
        error_text = str(
            response_meta.get("error_text") or response_meta.get("errorText") or ""
        ).strip()
        return {
            "status": int(status) if isinstance(status, int) and not isinstance(status, bool) else None,
            "headers": headers,
            "url": str(url) if url else None,
            "redirect_chain": redirect_chain,
            "is_subresource": is_subresource,
            "content_type": content_type,
            "error_text": error_text,
        }

    # Duck-typed Playwright Response object
    status_val = getattr(response_meta, "status", None)
    raw_headers = getattr(response_meta, "headers", None)
    if callable(raw_headers):
        try:
            raw_headers = raw_headers()
        except Exception:
            raw_headers = {}
    headers = _normalize_headers(raw_headers)
    url = getattr(response_meta, "url", None)
    redirect_chain: list[dict[str, Any]] = []
    is_subresource = False
    req = getattr(response_meta, "request", None)
    if req is not None:
        rtype = str(getattr(req, "resource_type", "") or "").lower()
        if rtype and rtype != "document":
            is_subresource = True
        prev = getattr(req, "redirected_from", None)
        depth = 0
        while prev is not None and depth < 10:
            prev_url = getattr(prev, "url", None)
            prev_status = None
            try:
                prev_resp = prev.response() if callable(getattr(prev, "response", None)) else None
                prev_status = getattr(prev_resp, "status", None) if prev_resp is not None else None
            except Exception:
                prev_status = None
            redirect_chain.append({"url": str(prev_url or ""), "status": prev_status})
            prev = getattr(prev, "redirected_from", None)
            depth += 1
        redirect_chain.reverse()

    return {
        "status": int(status_val) if isinstance(status_val, int) and not isinstance(status_val, bool) else None,
        "headers": headers,
        "url": str(url) if url else None,
        "redirect_chain": redirect_chain,
        "is_subresource": is_subresource,
        "content_type": headers.get("content-type", "").lower(),
        "error_text": "",
    }


def _safe_page_url(page: Any) -> str:
    try:
        u = getattr(page, "url", "")
        return str(u or "")
    except Exception:
        return ""


def _safe_page_title(page: Any) -> str:
    try:
        title_fn = getattr(page, "title", None)
        if callable(title_fn):
            return str(title_fn() or "")
    except Exception:
        return ""
    return ""


def _safe_locator_count(page: Any, selector: str) -> int:
    try:
        loc = page.locator(selector)
        return int(loc.count())
    except Exception:
        return 0


def _safe_count_visible(page: Any, selector: str, *, limit: int = 10) -> int:
    try:
        loc = page.locator(selector)
        cnt = int(loc.count())
        if cnt <= 0:
            return 0
        visible = 0
        for i in range(min(cnt, limit)):
            item = loc.nth(i)
            try:
                if bool(item.is_visible()):
                    visible += 1
            except Exception:
                continue
        return visible
    except Exception:
        return 0


def _safe_locator_visible(page: Any, selector: str) -> bool:
    return _safe_count_visible(page, selector, limit=5) > 0


def _safe_locator_text(locator: Any, max_chars: int = 4000) -> str:
    try:
        try:
            txt = locator.inner_text(timeout=1500)
        except TypeError:
            txt = locator.inner_text()
        if txt:
            return str(txt)[:max_chars]
    except Exception:
        pass
    try:
        try:
            txt = locator.text_content(timeout=1500)
        except TypeError:
            txt = locator.text_content()
        return str(txt or "")[:max_chars]
    except Exception:
        return ""


def _safe_body_text(page: Any, max_chars: int = 4000) -> str:
    try:
        loc = page.locator("body")
        if int(loc.count()) <= 0:
            return ""
        return _safe_locator_text(loc.first, max_chars=max_chars)
    except Exception:
        return ""


def _is_benign_subresource_status(
    canonical_book: str,
    status: int,
    url: Optional[str],
    is_subresource: bool,
) -> bool:
    if not is_subresource or not url:
        return False
    try:
        spec = get_selector_spec(canonical_book)
    except KeyError:
        return False
    path = urlsplit(url).path
    if status == 401 and spec.benign_401_subresources:
        return any(marker in path for marker in spec.benign_401_subresources)
    if status == 403 and spec.benign_403_subresources:
        return any(marker in path for marker in spec.benign_403_subresources)
    return False


def _has_cloudflare_dom(page: Any, title_low: str, body_low: str) -> Optional[str]:
    for marker in _CLOUDFLARE_TITLE_MARKERS:
        if marker in title_low:
            return f"cloudflare_title:{marker}"
    if page is not None:
        for sel in _CLOUDFLARE_DOM_SELECTORS:
            if _safe_locator_count(page, sel) > 0:
                return f"cloudflare_dom:{sel}"
    for marker in _CLOUDFLARE_BODY_MARKERS:
        if marker in body_low:
            return f"cloudflare_body:{marker}"
    return None


def _has_captcha_dom(page: Any) -> Optional[str]:
    if page is None:
        return None
    for sel in _CAPTCHA_DOM_SELECTORS:
        if _safe_locator_count(page, sel) > 0:
            return f"captcha_dom:{sel}"
    return None


def _has_maintenance_gate(
    page: Any,
    page_url: str,
    title_low: str,
    body_low: str,
) -> Optional[str]:
    if page_url:
        path = urlsplit(page_url).path
        if _MAINTENANCE_PATH_RE.search(path):
            return f"maintenance_url_path:{sanitize_text(path)}"
    if page is not None:
        for sel in _MAINTENANCE_DOM_SELECTORS:
            if _safe_locator_visible(page, sel):
                return f"maintenance_dom:{sel}"
    for marker in _MAINTENANCE_TITLE_MARKERS:
        if marker in title_low:
            return f"maintenance_title:{marker}"
    for marker in _MAINTENANCE_BODY_MARKERS:
        if marker in body_low:
            return f"maintenance_body:{marker}"
    return None


def _has_geo_block_gate(
    page: Any,
    page_url: str,
    title_low: str,
    body_low: str,
) -> Optional[str]:
    if page_url:
        path = urlsplit(page_url).path
        if _GEO_BLOCK_PATH_RE.search(path):
            return f"geo_block_url_path:{sanitize_text(path)}"
    if page is not None:
        for sel in _GEO_BLOCK_DOM_SELECTORS:
            if _safe_locator_visible(page, sel):
                return f"geo_block_dom:{sel}"
    for marker in _GEO_BLOCK_MARKERS:
        if marker in title_low or marker in body_low:
            return f"geo_block_text:{marker}"
    return None


def _classify_redirect_target(target: str) -> Optional[tuple[str, str]]:
    """Classify a redirect target URL/path per R14 ``synottip-document.mjs`` target kinds."""
    if not target:
        return None
    parts = urlsplit(target)
    path = parts.path
    host = (parts.hostname or "").lower()
    if _LOGIN_PATH_RE.search(path):
        return ("login", f"redirect_to_login:{sanitize_text(target)}")
    if _CHALLENGE_PATH_RE.search(path):
        return ("challenge", f"redirect_to_challenge:{sanitize_text(target)}")
    if _MAINTENANCE_PATH_RE.search(path) or (host and _OFFLINE_SUBDOMAIN_RE.match(host)):
        return ("maintenance", f"redirect_to_maintenance:{sanitize_text(target)}")
    if _GEO_BLOCK_PATH_RE.search(path):
        return ("geo_block", f"redirect_to_geo_block:{sanitize_text(target)}")
    if _ERROR_PATH_RE.search(path) or (host and _ERROR_SUBDOMAIN_RE.match(host)):
        return ("error", f"redirect_to_error:{sanitize_text(target)}")
    return None


def _redirect_targets_gate(
    redirect_chain: list[Any],
    final_url: str,
    location_header: str,
) -> Optional[tuple[str, str]]:
    candidates: list[str] = []
    if location_header:
        candidates.append(location_header)
    for hop in redirect_chain:
        if isinstance(hop, Mapping):
            hop_status = hop.get("status")
            hop_url = str(hop.get("url") or "")
            hop_loc = str(hop.get("location") or "")
            if hop_status in (301, 302, 303, 307, 308):
                candidates.append(hop_loc or final_url)
            if hop_url and _classify_redirect_target(hop_url) is not None:
                candidates.append(hop_url)
        elif isinstance(hop, str):
            candidates.append(hop)
    if redirect_chain and final_url:
        candidates.append(final_url)

    for target in candidates:
        classified = _classify_redirect_target(target)
        if classified is not None:
            return classified
    return None


def _count_header_visible_password_inputs(page: Any) -> int:
    combined = _safe_count_visible(page, _HEADER_PASSWORD_INPUT_COMBINED_SELECTOR, limit=10)
    if combined > 0:
        return combined
    best = 0
    for sel in _HEADER_PASSWORD_FALLBACK_SELECTORS:
        cnt = _safe_count_visible(page, sel, limit=10)
        if cnt > best:
            best = cnt
    return best


def _normalize_origin_str(url: Optional[str]) -> Optional[str]:
    if not isinstance(url, str) or not url.strip():
        return None
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return None
    host = (parts.hostname or "").lower()
    if not host:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    if port is None or (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def _has_visible_allowed_iframe(page: Any, allowed_origins: Sequence[str]) -> bool:
    """Return True ONLY if a visible ``<iframe>`` has ``src`` matching an exact allowed origin."""
    allowed_set = {
        norm
        for orig in allowed_origins
        if (norm := _normalize_origin_str(orig)) is not None
    }
    if not allowed_set:
        return False
    try:
        loc = page.locator("iframe")
        cnt = int(loc.count())
        if cnt <= 0:
            return False
        for i in range(min(cnt, 10)):
            item = loc.nth(i)
            try:
                if not bool(item.is_visible()):
                    continue
                try:
                    src = item.get_attribute("src", timeout=1500)
                except TypeError:
                    src = item.get_attribute("src")
            except Exception:
                continue
            src_origin = _normalize_origin_str(src)
            if src_origin is not None and src_origin in allowed_set:
                return True
    except Exception:
        return False
    return False


def _has_visible_bookmaker_content(
    page: Any,
    canonical_book: str,
    body_low: str,
    *,
    allowed_frame_origins: Optional[Sequence[str]] = None,
) -> bool:
    try:
        spec = get_selector_spec(canonical_book)
    except KeyError:
        return False

    for sel_group in (
        spec.betslip_wrapper,
        spec.betslip_leg,
        spec.betslip_empty_markers,
        spec.betslip_stake_input,
        spec.open_ticket_row,
        spec.ticket_receipt,
    ):
        for sel in sel_group:
            if _safe_locator_visible(page, sel):
                return True

    if spec.betslip_empty_texts:
        for marker in spec.betslip_empty_texts:
            if marker.lower() in body_low:
                return True

    if spec.requires_iframe:
        effective_origins = (
            allowed_frame_origins
            if allowed_frame_origins is not None
            else spec.allowed_frame_origins
        )
        if _has_visible_allowed_iframe(page, effective_origins):
            return True

    return False


def _has_substantive_public_content(page: Any, body_raw: str) -> bool:
    """Return True when visible non-header public content WITHOUT a password input is rendered."""
    if len(body_raw.strip()) < 120:
        return False
    for sel in _PUBLIC_CONTENT_LANDMARK_SELECTORS:
        try:
            loc = page.locator(sel)
            cnt = int(loc.count())
            if cnt <= 0:
                continue
            for i in range(min(cnt, 3)):
                item = loc.nth(i)
                try:
                    if not bool(item.is_visible()):
                        continue
                except Exception:
                    continue
                # Exclude any landmark that contains a password input so a login box cannot certify itself.
                if _safe_locator_count(item, _PASSWORD_INPUT_SELECTOR) > 0:
                    continue
                txt = _safe_locator_text(item, max_chars=500).strip()
                if len(txt) >= 40:
                    return True
        except Exception:
            continue
    return False


def _detect_login_wall_blocking_content(
    page: Any,
    canonical_book: str,
    page_url: str,
    title_raw: str,
    body_raw: str,
    body_low: str,
    *,
    total_visible_pw: int,
    allowed_frame_origins: Optional[Sequence[str]] = None,
) -> Optional[str]:
    """Disaggregate blocking login walls from non-blocking site-header login inputs.

    Returns a blocking reason string iff a login wall actually blocks page content;
    returns ``None`` when only a non-blocking header/inline login input is present on
    a public page with real sportsbook content.
    """
    # 1. Dedicated login URL path always fails closed.
    if page_url and _LOGIN_PATH_RE.search(urlsplit(page_url).path):
        return f"login_url_path:{sanitize_text(urlsplit(page_url).path)}"

    # 2. Explicit login-wall container selectors always fail closed.
    if page is not None:
        for sel in _EXPLICIT_LOGIN_WALL_SELECTORS:
            if _safe_locator_visible(page, sel):
                return f"login_wall_dom:{sel}"

        # 3. Active modal/overlay/popup/drawer containing a visible password input blocks content.
        for sel in _BLOCKING_LOGIN_MODAL_SELECTORS:
            if _safe_locator_visible(page, sel):
                return f"login_wall_modal:{sel}"

    # 4. Login page <title> (matches R14 checkLanding pattern) always fails closed.
    if title_raw and _LOGIN_TITLE_RE.search(title_raw):
        return f"login_title:{sanitize_text(title_raw.strip())}"

    # 5. Explicit blocking login-wall body copy always fails closed (never suppressed by
    #    header login inputs, background betslip DOM, or absence of password inputs).
    for marker in _LOGIN_WALL_BODY_MARKERS:
        if marker in body_low:
            return f"login_wall_copy:{marker}"

    # 6. No visible password input -> not a DOM login wall.
    if page is None or total_visible_pw <= 0:
        return None

    # 7. Visible password input inside main/content/auth container always fails closed.
    if _safe_locator_visible(page, _CONTENT_AREA_PASSWORD_INPUT_SELECTOR):
        return "login_wall_blocking_content:password_in_content_area"

    # 8. Require ALL visible password inputs to reside inside site header/nav/topbar chrome.
    #    Non-header password inputs (e.g. arbitrary overlays or body login forms) MUST NEVER
    #    clear solely because background betslip DOM or sportsbook text is present.
    header_visible_pw = _count_header_visible_password_inputs(page)
    all_pw_in_header = header_visible_pw >= total_visible_pw
    if not all_pw_in_header:
        return "login_wall_blocking_content:non_header_password_input"

    # 9. Header-only password input passes ONLY when genuine public sportsbook content is rendered.
    has_bookmaker_dom = _has_visible_bookmaker_content(
        page,
        canonical_book,
        body_low,
        allowed_frame_origins=allowed_frame_origins,
    )
    if has_bookmaker_dom:
        return None

    if _has_substantive_public_content(page, body_raw):
        return None

    return "login_wall_blocking_content:password_form_without_public_content"


def detect_access_gate(
    page: Any,
    bookmaker: str,
    response_meta: Any = None,
    *,
    observed_at: Optional[float] = None,
    allowed_frame_origins: Optional[Sequence[str]] = None,
) -> AccessGateVerdict:
    """Inspect HTTP response metadata and DOM read-only for WAF, CAPTCHA, login, or HTTP gates.

    Uses R14-style disaggregated gate detection: reports ``signals.has_login_input``
    separately from genuine blockers (``has_captcha``, ``has_challenge``,
    ``has_maintenance``, ``has_geo_block``, ``login_wall_blocking_content``).

    Fail-closed: returns ``AccessGateVerdict(blocked=True, ...)`` on any real gate.
    Never clicks, submits, fills, or attempts to bypass any challenge.
    """
    now = float(observed_at) if observed_at is not None else time.time()
    canonical_book = canonical_bookmaker(bookmaker)
    meta = _extract_response_meta(response_meta)
    status: Optional[int] = meta.get("status")
    headers: dict[str, str] = meta.get("headers") or {}
    hints = _extract_safe_header_hints(headers)
    is_subresource: bool = bool(meta.get("is_subresource", False))
    content_type: str = str(meta.get("content_type") or "")
    error_text: str = str(meta.get("error_text") or "")
    redirect_chain: list[Any] = list(meta.get("redirect_chain") or ())

    page_url = _safe_page_url(page) or str(meta.get("url") or "")
    sanitized_url = sanitize_text(page_url) if page_url else None
    meta_url = str(meta.get("url") or page_url)

    # 1. Cloudflare WAF mitigation header (highest priority; immediate STOP).
    cf_mitigated = headers.get("cf-mitigated", "").strip().lower()
    if "challenge" in cf_mitigated or "block" in cf_mitigated:
        return AccessGateVerdict(
            blocked=True,
            kind=AccessGateKind.CLOUDFLARE_WAF,
            reason=f"cf-mitigated:{cf_mitigated}",
            http_status=status,
            url=sanitized_url,
            header_hints=hints,
            observed_at=now,
            signals=AccessGateSignals(has_challenge=True),
        )

    # 2. HTTP 407 Proxy Auth & HTTP 429 Rate Limit.
    if status == 407:
        return AccessGateVerdict(
            blocked=True,
            kind=AccessGateKind.HTTP_407_PROXY_AUTH,
            reason="http_407_proxy_authentication_required",
            http_status=407,
            url=sanitized_url,
            header_hints=hints,
            observed_at=now,
        )
    if status == 429:
        retry_after = hints.get("retry-after", "")
        reason = f"http_429_rate_limit(retry_after={retry_after})" if retry_after else "http_429_rate_limit"
        return AccessGateVerdict(
            blocked=True,
            kind=AccessGateKind.HTTP_429_RATE_LIMIT,
            reason=reason,
            http_status=429,
            url=sanitized_url,
            header_hints=hints,
            observed_at=now,
        )

    # 3. HTTP 401 Unauthorized (respecting Fortuna benign guest subresource 401 ONLY if subresource).
    if status == 401 and not _is_benign_subresource_status(canonical_book, 401, meta_url, is_subresource):
        return AccessGateVerdict(
            blocked=True,
            kind=AccessGateKind.HTTP_401_UNAUTHORIZED,
            reason="http_401_unauthorized",
            http_status=401,
            url=sanitized_url,
            header_hints=hints,
            observed_at=now,
        )

    # Read-only DOM title & body excerpt (used for 403/451/503 classification and DOM gates).
    title_raw = _safe_page_title(page) if page is not None else ""
    title_low = title_raw.strip().lower()
    body_raw = _safe_body_text(page) if page is not None else ""
    body_low = body_raw.strip().lower()

    # 4. HTTP 403 Forbidden (distinguishing Cloudflare WAF vs plain 403; ignoring Tipsport /imgproxy/ subresource).
    if status == 403 and not _is_benign_subresource_status(canonical_book, 403, meta_url, is_subresource):
        if page is not None:
            cf_hit = _has_cloudflare_dom(page, title_low, body_low)
            if cf_hit:
                return AccessGateVerdict(
                    blocked=True,
                    kind=AccessGateKind.CLOUDFLARE_WAF,
                    reason=f"http_403_{cf_hit}",
                    http_status=403,
                    url=sanitized_url,
                    header_hints=hints,
                    observed_at=now,
                    signals=AccessGateSignals(has_challenge=True),
                )
        geo_hit_403 = _has_geo_block_gate(page, page_url, title_low, body_low)
        return AccessGateVerdict(
            blocked=True,
            kind=AccessGateKind.HTTP_403_FORBIDDEN,
            reason="http_403_forbidden",
            http_status=403,
            url=sanitized_url,
            header_hints=hints,
            observed_at=now,
            signals=AccessGateSignals(has_geo_block=geo_hit_403 is not None),
        )

    # 4a. HTTP 451 Unavailable For Legal Reasons (fail-closed geo/jurisdiction block).
    if status == 451 and not is_subresource:
        return AccessGateVerdict(
            blocked=True,
            kind=AccessGateKind.GEO_BLOCK,
            reason="http_451_unavailable_for_legal_reasons",
            http_status=451,
            url=sanitized_url,
            header_hints=hints,
            observed_at=now,
            signals=AccessGateSignals(has_geo_block=True),
        )

    # 4b. Browser error page or transport/navigation failure (fail-closed immediately).
    if error_text:
        err_up = error_text.upper()
        if any(
            tok in err_up
            for tok in ("PROXY_AUTH", "PROXY_CONNECTION_FAILED", "TUNNEL_CONNECTION_FAILED", "407")
        ):
            return AccessGateVerdict(
                blocked=True,
                kind=AccessGateKind.HTTP_407_PROXY_AUTH,
                reason=f"navigation_proxy_error:{sanitize_text(error_text)}",
                http_status=status or 407,
                url=sanitized_url,
                header_hints=hints,
                observed_at=now,
            )
        return AccessGateVerdict(
            blocked=True,
            kind=AccessGateKind.UNEXPECTED_HTML,
            reason=f"navigation_error:{sanitize_text(error_text)}",
            http_status=status,
            url=sanitized_url,
            header_hints=hints,
            observed_at=now,
        )
    if page_url.lower().startswith(("chrome-error://", "about:neterror", "edge-error://")):
        return AccessGateVerdict(
            blocked=True,
            kind=AccessGateKind.UNEXPECTED_HTML,
            reason=f"browser_error_page:{sanitized_url}",
            http_status=status,
            url=sanitized_url,
            header_hints=hints,
            observed_at=now,
        )
    if page is not None and (
        _safe_locator_count(page, "#main-frame-error") > 0
        or _safe_locator_count(page, "body.neterror") > 0
    ):
        return AccessGateVerdict(
            blocked=True,
            kind=AccessGateKind.UNEXPECTED_HTML,
            reason="browser_error_page_dom:neterror",
            http_status=status,
            url=sanitized_url,
            header_hints=hints,
            observed_at=now,
        )

    # 4c. Any other main-document HTTP error (>= 400, e.g. 404/500/502/503/504) fails closed.
    if status is not None and status >= 400 and not is_subresource:
        maint_hit = _has_maintenance_gate(page, page_url, title_low, body_low) if status == 503 else None
        if maint_hit is not None:
            return AccessGateVerdict(
                blocked=True,
                kind=AccessGateKind.MAINTENANCE,
                reason=f"http_503_{maint_hit}",
                http_status=503,
                url=sanitized_url,
                header_hints=hints,
                observed_at=now,
                signals=AccessGateSignals(has_maintenance=True),
            )
        return AccessGateVerdict(
            blocked=True,
            kind=AccessGateKind.UNEXPECTED_HTML,
            reason=f"http_{status}_error",
            http_status=status,
            url=sanitized_url,
            header_hints=hints,
            observed_at=now,
        )

    # 5. Disaggregated passive DOM signal probe (header login input vs real blockers).
    total_visible_pw = _safe_count_visible(page, _PASSWORD_INPUT_SELECTOR, limit=10) if page is not None else 0
    has_login_input = total_visible_pw > 0

    # 5b. HTTP 301/302/303/307/308 redirect (direct status or captured redirect chain to gate).
    location_hdr = headers.get("location", "")
    if status in (301, 302, 303, 307, 308):
        loc_class = _classify_redirect_target(location_hdr)
        loc_tag = loc_class[0] if loc_class is not None else ""
        loc_reason = f"http_{status}_redirect:{sanitize_text(location_hdr)}" if location_hdr else f"http_{status}_redirect"
        return AccessGateVerdict(
            blocked=True,
            kind=AccessGateKind.HTTP_REDIRECT_302,
            reason=loc_reason,
            http_status=status,
            url=sanitized_url,
            header_hints=hints,
            observed_at=now,
            signals=AccessGateSignals(
                has_login_input=has_login_input,
                has_challenge=(loc_tag == "challenge"),
                has_maintenance=(loc_tag == "maintenance"),
                has_geo_block=(loc_tag == "geo_block"),
                login_wall_blocking_content=(loc_tag == "login"),
            ),
        )
    redir_hit = _redirect_targets_gate(redirect_chain, page_url, location_hdr)
    if redir_hit is not None:
        redir_tag, redir_reason = redir_hit
        return AccessGateVerdict(
            blocked=True,
            kind=AccessGateKind.HTTP_REDIRECT_302,
            reason=redir_reason,
            http_status=302,
            url=sanitized_url,
            header_hints=hints,
            observed_at=now,
            signals=AccessGateSignals(
                has_login_input=has_login_input,
                has_challenge=(redir_tag == "challenge"),
                has_maintenance=(redir_tag == "maintenance"),
                has_geo_block=(redir_tag == "geo_block"),
                login_wall_blocking_content=(redir_tag == "login"),
            ),
        )

    # Compute all disaggregated DOM/URL blocker hits cleanly so signals stay complete.
    cf_hit = _has_cloudflare_dom(page, title_low, body_low) if page is not None else None
    if cf_hit is None and page_url and _CHALLENGE_PATH_RE.search(urlsplit(page_url).path):
        cf_hit = f"challenge_url_path:{sanitize_text(urlsplit(page_url).path)}"
    captcha_hit = _has_captcha_dom(page)
    maint_hit = _has_maintenance_gate(page, page_url, title_low, body_low)
    geo_hit = _has_geo_block_gate(page, page_url, title_low, body_low)
    login_wall_hit = _detect_login_wall_blocking_content(
        page,
        canonical_book,
        page_url,
        title_raw,
        body_raw,
        body_low,
        total_visible_pw=total_visible_pw,
        allowed_frame_origins=allowed_frame_origins,
    )

    signals = AccessGateSignals(
        has_login_input=has_login_input,
        has_captcha=(captcha_hit is not None),
        has_challenge=(cf_hit is not None),
        has_maintenance=(maint_hit is not None),
        has_geo_block=(geo_hit is not None),
        login_wall_blocking_content=(login_wall_hit is not None),
    )

    # 6. DOM / URL Cloudflare challenge interstitial.
    if cf_hit is not None:
        return AccessGateVerdict(
            blocked=True,
            kind=AccessGateKind.CLOUDFLARE_WAF,
            reason=cf_hit,
            http_status=status,
            url=sanitized_url,
            header_hints=hints,
            observed_at=now,
            signals=signals,
        )

    # 7. DOM CAPTCHA / Turnstile / reCAPTCHA / hCaptcha.
    if captcha_hit is not None:
        return AccessGateVerdict(
            blocked=True,
            kind=AccessGateKind.CAPTCHA,
            reason=captcha_hit,
            http_status=status,
            url=sanitized_url,
            header_hints=hints,
            observed_at=now,
            signals=signals,
        )

    # 7b. Maintenance interstitial / URL path.
    if maint_hit is not None:
        return AccessGateVerdict(
            blocked=True,
            kind=AccessGateKind.MAINTENANCE,
            reason=maint_hit,
            http_status=status,
            url=sanitized_url,
            header_hints=hints,
            observed_at=now,
            signals=signals,
        )

    # 7c. Geo-restriction / jurisdiction block.
    if geo_hit is not None:
        return AccessGateVerdict(
            blocked=True,
            kind=AccessGateKind.GEO_BLOCK,
            reason=geo_hit,
            http_status=status,
            url=sanitized_url,
            header_hints=hints,
            observed_at=now,
            signals=signals,
        )

    # 8. Session-expired application denial (e.g. Tipsport SESSION_DOES_NOT_EXIST).
    if "session_does_not_exist" in body_low:
        return AccessGateVerdict(
            blocked=True,
            kind=AccessGateKind.HTTP_401_UNAUTHORIZED,
            reason="session_does_not_exist",
            http_status=status,
            url=sanitized_url,
            header_hints=hints,
            observed_at=now,
            signals=signals,
        )

    # 9. Generic WAF / Access Denied HTML banners.
    for marker in _WAF_DENIED_BODY_MARKERS:
        if marker in title_low or marker in body_low:
            return AccessGateVerdict(
                blocked=True,
                kind=AccessGateKind.HTTP_403_FORBIDDEN,
                reason=f"waf_banner:{marker}",
                http_status=status,
                url=sanitized_url,
                header_hints=hints,
                observed_at=now,
                signals=signals,
            )

    # 10. Genuine login wall blocking content (non-blocking header login inputs pass cleanly).
    if login_wall_hit is not None:
        return AccessGateVerdict(
            blocked=True,
            kind=AccessGateKind.LOGIN_REQUIRED,
            reason=login_wall_hit,
            http_status=status,
            url=sanitized_url,
            header_hints=hints,
            observed_at=now,
            signals=signals,
        )

    # 11. Unexpected non-HTML document on main-document 200 (e.g., raw JSON error or empty error stub).
    if (
        status == 200
        and not is_subresource
        and content_type
        and "html" not in content_type
        and "xhtml" not in content_type
    ):
        return AccessGateVerdict(
            blocked=True,
            kind=AccessGateKind.UNEXPECTED_HTML,
            reason=f"unexpected_content_type:{content_type}",
            http_status=200,
            url=sanitized_url,
            header_hints=hints,
            observed_at=now,
            signals=signals,
        )

    return AccessGateVerdict.clear(
        url=sanitized_url,
        http_status=status,
        header_hints=hints,
        observed_at=now,
        signals=signals,
    )


__all__ = [
    "detect_access_gate",
]
