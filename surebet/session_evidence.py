"""Pure decisions shared by the read-only CLI, browser adapters and pilot."""
from __future__ import annotations

from collections.abc import Mapping
import re
from urllib.parse import unquote, urljoin, urlsplit

from .bookmaker_registry import PROBE_URLS, TOP_ORIGIN_HOSTS


def marker_problem(authenticated: bool, guest: bool) -> str | None:
    """Only one unambiguous kind of evidence can establish a session state."""
    if authenticated and guest:
        return "conflicting_session"
    if not authenticated and not guest:
        return "probe_inconclusive"
    return None


def http_problem(status: object) -> str | None:
    if type(status) is not int or not 100 <= status <= 599:
        return "invalid_http_status"
    return None if 200 <= status < 300 else f"http_{status}"


_LOGIN = re.compile(r"/(?:login|prihlasenie|signin|sign-in)(?:/|$)", re.I)
_STOP_PATHS = (
    ("logout_rg", re.compile(r"logout-rg", re.I)),
    ("cloudflare_waf", re.compile(r"/(?:cdn-cgi/challenge-platform|challenge|captcha|waf-block)(?:/|$)", re.I)),
    ("challenge_2fa", re.compile(r"/(?:otp|2fa|mfa)(?:/|$)", re.I)),
    ("maintenance", re.compile(r"/(?:maintenance|udrzba|odstavka|offline)(?:/|$)", re.I)),
    ("geo_block", re.compile(r"/(?:geo-?block(?:ed)?|region-?block(?:ed)?|country-?block(?:ed)?)(?:/|$)", re.I)),
)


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
