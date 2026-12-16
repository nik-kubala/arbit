"""Fail-closed WAF, Cloudflare, CAPTCHA, login-wall, and HTTP access-gate detection.

Strictly READ-ONLY inspection using Playwright/CDP Locator read APIs only.
ZERO clicks, ZERO form interactions, ZERO JS evaluation, ZERO CAPTCHA solving or WAF bypass.
When any access gate is detected, readers MUST immediately stop and return the blocked verdict.
"""
from __future__ import annotations

import re
import time
from collections.abc import Mapping
from typing import Any, Optional
from urllib.parse import urlsplit

from ..storno import canonical_bookmaker
from .models import AccessGateKind, AccessGateVerdict, sanitize_text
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

_LOGIN_WALL_SELECTORS: tuple[str, ...] = (
    '[data-gate="login"]',
    '[data-test="login-wall"]',
    '[data-testid="login-wall"]',
    ".login-wall",
    ".login-required",
    ".auth-gate",
    'form[action*="login" i] input[type="password"]',
    'form[action*="prihlas" i] input[type="password"]',
    'input[type="password"]',
)

_LOGIN_PATH_RE = re.compile(
    r"(?:^|/)(?:login|prihlasenie|signin|sign-in|auth/login|account/login|ucet/prihlasenie)(?:/|$|\?)",
    re.IGNORECASE,
)
_CHALLENGE_PATH_RE = re.compile(
    r"(?:/cdn-cgi/challenge|/challenge|/captcha|/waf-block)",
    re.IGNORECASE,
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


def _safe_locator_visible(page: Any, selector: str) -> bool:
    try:
        loc = page.locator(selector)
        cnt = int(loc.count())
        if cnt <= 0:
            return False
        for i in range(min(cnt, 5)):
            item = loc.nth(i)
            try:
                if bool(item.is_visible()):
                    return True
            except Exception:
                continue
        return False
    except Exception:
        return False


def _safe_body_text(page: Any, max_chars: int = 4000) -> str:
    try:
        loc = page.locator("body")
        if int(loc.count()) <= 0:
            return ""
        first = loc.first
        try:
            txt = first.inner_text(timeout=1500)
        except TypeError:
            txt = first.inner_text()
        if txt:
            return str(txt)[:max_chars]
    except Exception:
        pass
    try:
        loc = page.locator("body")
        if int(loc.count()) > 0:
            first = loc.first
            try:
                txt = first.text_content(timeout=1500)
            except TypeError:
                txt = first.text_content()
            return str(txt or "")[:max_chars]
    except Exception:
        return ""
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
    for sel in _CLOUDFLARE_DOM_SELECTORS:
        if _safe_locator_count(page, sel) > 0:
            return f"cloudflare_dom:{sel}"
    for marker in _CLOUDFLARE_BODY_MARKERS:
        if marker in body_low:
            return f"cloudflare_body:{marker}"
    return None


def _has_captcha_dom(page: Any) -> Optional[str]:
    for sel in _CAPTCHA_DOM_SELECTORS:
        if _safe_locator_count(page, sel) > 0:
            return f"captcha_dom:{sel}"
    return None


def _redirect_targets_gate(redirect_chain: list[Any], final_url: str, location_header: str) -> Optional[str]:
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
            if hop_url and (_LOGIN_PATH_RE.search(urlsplit(hop_url).path) or _CHALLENGE_PATH_RE.search(urlsplit(hop_url).path)):
                candidates.append(hop_url)
        elif isinstance(hop, str):
            candidates.append(hop)
    if redirect_chain and final_url:
        candidates.append(final_url)

    for target in candidates:
        path = urlsplit(target).path
        if _LOGIN_PATH_RE.search(path):
            return f"redirect_to_login:{sanitize_text(target)}"
        if _CHALLENGE_PATH_RE.search(path):
            return f"redirect_to_challenge:{sanitize_text(target)}"
    return None


def detect_access_gate(
    page: Any,
    bookmaker: str,
    response_meta: Any = None,
    *,
    observed_at: Optional[float] = None,
) -> AccessGateVerdict:
    """Inspect HTTP response metadata and DOM read-only for WAF, CAPTCHA, login, or HTTP gates.

    Fail-closed: returns ``AccessGateVerdict(blocked=True, ...)`` on any detected gate.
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
    cf_mitigated = headers.get("cf-mitigated", "").lower()
    if "challenge" in cf_mitigated or "block" in cf_mitigated:
        return AccessGateVerdict(
            blocked=True,
            kind=AccessGateKind.CLOUDFLARE_WAF,
            reason=f"cf-mitigated:{cf_mitigated}",
            http_status=status,
            url=sanitized_url,
            header_hints=hints,
            observed_at=now,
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

    # Read-only DOM title & body excerpt (used for 403 classification and DOM gates).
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
                )
        return AccessGateVerdict(
            blocked=True,
            kind=AccessGateKind.HTTP_403_FORBIDDEN,
            reason="http_403_forbidden",
            http_status=403,
            url=sanitized_url,
            header_hints=hints,
            observed_at=now,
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

    # 4c. Any other main-document HTTP error (>= 400, e.g. 404/500/502/503/504) fails closed.
    if status is not None and status >= 400 and not is_subresource:
        return AccessGateVerdict(
            blocked=True,
            kind=AccessGateKind.UNEXPECTED_HTML,
            reason=f"http_{status}_error",
            http_status=status,
            url=sanitized_url,
            header_hints=hints,
            observed_at=now,
        )

    # 5. HTTP 301/302/303/307/308 redirect (direct status or captured redirect chain to login/challenge).
    location_hdr = headers.get("location", "")
    if status in (301, 302, 303, 307, 308):
        loc_reason = f"http_{status}_redirect:{sanitize_text(location_hdr)}" if location_hdr else f"http_{status}_redirect"
        return AccessGateVerdict(
            blocked=True,
            kind=AccessGateKind.HTTP_REDIRECT_302,
            reason=loc_reason,
            http_status=status,
            url=sanitized_url,
            header_hints=hints,
            observed_at=now,
        )
    redir_reason = _redirect_targets_gate(redirect_chain, page_url, location_hdr)
    if redir_reason is not None:
        return AccessGateVerdict(
            blocked=True,
            kind=AccessGateKind.HTTP_REDIRECT_302,
            reason=redir_reason,
            http_status=302,
            url=sanitized_url,
            header_hints=hints,
            observed_at=now,
        )

    # 6. DOM Cloudflare challenge interstitial.
    if page is not None:
        cf_hit = _has_cloudflare_dom(page, title_low, body_low)
        if cf_hit is not None:
            return AccessGateVerdict(
                blocked=True,
                kind=AccessGateKind.CLOUDFLARE_WAF,
                reason=cf_hit,
                http_status=status,
                url=sanitized_url,
                header_hints=hints,
                observed_at=now,
            )

        # 7. DOM CAPTCHA / Turnstile / reCAPTCHA / hCaptcha.
        captcha_hit = _has_captcha_dom(page)
        if captcha_hit is not None:
            return AccessGateVerdict(
                blocked=True,
                kind=AccessGateKind.CAPTCHA,
                reason=captcha_hit,
                http_status=status,
                url=sanitized_url,
                header_hints=hints,
                observed_at=now,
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
            )

    # 10. Login wall (URL path or visible login gate / password form).
    if page_url and _LOGIN_PATH_RE.search(urlsplit(page_url).path):
        return AccessGateVerdict(
            blocked=True,
            kind=AccessGateKind.LOGIN_REQUIRED,
            reason=f"login_url_path:{sanitize_text(urlsplit(page_url).path)}",
            http_status=status,
            url=sanitized_url,
            header_hints=hints,
            observed_at=now,
        )
    if page is not None:
        for sel in _LOGIN_WALL_SELECTORS:
            if _safe_locator_visible(page, sel):
                return AccessGateVerdict(
                    blocked=True,
                    kind=AccessGateKind.LOGIN_REQUIRED,
                    reason=f"login_wall_dom:{sel}",
                    http_status=status,
                    url=sanitized_url,
                    header_hints=hints,
                    observed_at=now,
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
        )

    return AccessGateVerdict.clear(
        url=sanitized_url,
        http_status=status,
        header_hints=hints,
        observed_at=now,
    )


__all__ = [
    "detect_access_gate",
]
