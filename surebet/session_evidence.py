"""Pure decisions shared by the read-only CLI, browser adapters and pilot."""
from __future__ import annotations

from collections.abc import Mapping
import re
from typing import TypeGuard
from urllib.parse import unquote, urljoin, urlsplit

from .bookmaker_registry import PROBE_URLS, TOP_ORIGIN_HOSTS


def marker_problem(authenticated: bool, guest: bool) -> str | None:
    """Only one unambiguous kind of evidence can establish a session state."""
    if authenticated and guest:
        return "conflicting_session"
    if not authenticated and not guest:
        return "probe_inconclusive"
    return None


def valid_http_status(status: object) -> TypeGuard[int]:
    return type(status) is int and 100 <= status <= 599


def http_problem(status: object) -> str | None:
    if not valid_http_status(status):
        return "invalid_http_status"
    return None if 200 <= status < 300 else f"http_{status}"


# Values emitted by read-only access gates and the session probe. A syntactically
# plausible identifier alone is not safe to copy out of an imported report.
_SESSION_GATES = frozenset({
    "cloudflare_waf", "captcha", "login_required", "maintenance", "geo_block",
    "http_redirect_302", "http_403_forbidden", "http_401_unauthorized", "http_407_proxy_auth",
    "http_429_rate_limit", "frame_ambiguous", "frame_missing", "unexpected_html",
    "logout_rg", "challenge_2fa", "unexpected_origin", "invalid_redirect", "session_page_changed",
    "session_expiry_unconfirmed",
    "http_5xx", "invalid_http_status", "invalid_probe_evidence", "main_document_load_failed", "site_error_page",
})


def is_session_gate_code(value: object) -> bool:
    return type(value) is str and (
        value in _SESSION_GATES or re.fullmatch(r"http_[1-5][0-9]{2}", value) is not None
    )


_LOGIN = re.compile(r"/(?:login|prihlasenie|signin|sign-in)(?:/|$)", re.I)
_STOP_PATHS = (
    ("logout_rg", re.compile(r"logout-rg", re.I)),
    ("cloudflare_waf", re.compile(r"/(?:cdn-cgi/challenge-platform|challenge|captcha|waf-block)(?:/|$)", re.I)),
    ("challenge_2fa", re.compile(r"/(?:otp|2fa|mfa)(?:/|$)", re.I)),
    ("maintenance", re.compile(r"/(?:maintenance|udrzba|odstavka|offline)(?:/|$)", re.I)),
    ("geo_block", re.compile(r"/(?:geo-?block(?:ed)?|region-?block(?:ed)?|country-?block(?:ed)?)(?:/|$)", re.I)),
)


def failed_navigation_block(bookmaker: str, current: str, reported: str, chain: object,
                            headers: object, *, offline: bool = False) -> str | None:
    """Only explicit blocks count on an incomplete load. A browser error page is not a foreign origin."""
    if isinstance(headers, Mapping) and any(
        str(key).lower() == "cf-mitigated" and re.search("challenge|block", str(value), re.I)
        for key, value in headers.items()
    ):
        return "cloudflare_waf"
    urls = [url for url in (current, reported) if isinstance(url, str) and url and not url.lower().startswith(
        ("about:blank", "chrome-error://", "about:neterror", "edge-error://"))]
    if not urls and not chain:
        return None
    base = urls[0] if urls else PROBE_URLS[bookmaker]
    issue, _ = check_navigation(bookmaker, base, urls[-1] if urls else base, chain, offline=offline)
    return issue if issue not in ("session_page_changed", "invalid_redirect") else None


def check_navigation(bookmaker: str, current: str, reported: str, chain: object,
                     *, offline: bool = False) -> tuple[str | None, bool]:
    """Validate all hops; only the trusted final page can supply login evidence."""
    if not isinstance(chain, (list, tuple)):
        return "invalid_redirect", False
    try:
        allowed = TOP_ORIGIN_HOSTS.get(bookmaker) or {urlsplit(PROBE_URLS[bookmaker]).hostname}
        urls = [current, reported or current]
        for hop in chain:
            if not isinstance(hop, Mapping) or not isinstance(hop.get("location"), str) or not hop["location"]:
                return "invalid_redirect", False
            src = hop.get("url") or reported or current
            urls.extend((src, urljoin(src, hop["location"])))
        for url in urls:
            parts = urlsplit(url)
            if parts.username is not None or not parts.hostname or "\\" in url:
                return "unexpected_origin", False
            if offline:
                if parts.hostname not in ("127.0.0.1", "localhost", "::1") or parts.netloc != urlsplit(current).netloc:
                    return "unexpected_origin", False
                if parts.scheme not in ("http", "https"):
                    return "unexpected_origin", False
            elif parts.scheme != "https" or parts.hostname not in allowed or parts.port not in (443, None):
                return "unexpected_origin", False
            for reason, pattern in _STOP_PATHS:
                if pattern.search(unquote(url if reason == "logout_rg" else parts.path)):
                    return reason, False
        login = bool(_LOGIN.search(urlsplit(current).path))
        if not login and any(_LOGIN.search(urlsplit(url).path) for url in urls[1:]):
            return "session_page_changed", False
        return None, login
    except (KeyError, TypeError, ValueError, AttributeError):
        return "unexpected_origin", False
