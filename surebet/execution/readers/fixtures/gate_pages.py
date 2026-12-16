"""Offline HTML fixtures for fail-closed WAF, CAPTCHA, login, and HTTP gates.

All embedded iframe URLs stay strictly on localhost (``/stub/...``) so real
headless Chromium tests perform ZERO external DNS or network requests while
still matching production attribute substring selectors such as
``iframe[src*="challenges.cloudflare.com"]`` and ``iframe[src*="recaptcha"]``.
"""
from __future__ import annotations

from dataclasses import dataclass

from .common import escape, render_document


@dataclass(frozen=True)
class GateResponseSpec:
    """HTTP status, headers, and HTML body for a fail-closed access gate fixture."""

    status: int
    headers: tuple[tuple[str, str], ...]
    body: str
    content_type: str = "text/html; charset=utf-8"


def cloudflare_challenge_gate() -> GateResponseSpec:
    """Cloudflare WAF challenge page with HTTP 403 and ``cf-mitigated: challenge``."""
    body = (
        '<main class="gate-box">'
        "<h1>Just a moment...</h1>"
        '<div id="challenge-running" class="cf-browser-verification">'
        "<p>Checking if the site connection is secure</p>"
        '<div class="cf-turnstile" data-sitekey="offline-test-key"></div>'
        '<iframe title="Cloudflare challenge" '
        'src="/stub/challenges.cloudflare.com/cdn-cgi/challenge-platform/h/b/turnstile"></iframe>'
        "</div>"
        "</main>"
    )
    return GateResponseSpec(
        status=403,
        headers=(
            ("cf-mitigated", "challenge"),
            ("server", "cloudflare"),
        ),
        body=render_document("Just a moment...", body, lang="en"),
    )


def turnstile_captcha_gate() -> GateResponseSpec:
    """HTTP 200 page gated by a Cloudflare Turnstile widget."""
    body = (
        '<main class="gate-box">'
        "<h1>Overenie bezpečnosti</h1>"
        '<div class="cf-turnstile" data-sitekey="offline-turnstile-key">'
        '<iframe title="Widget containing a Cloudflare security challenge" '
        'src="/stub/challenges.cloudflare.com/turnstile/v0/widget"></iframe>'
        "</div>"
        "</main>"
    )
    return GateResponseSpec(
        status=200,
        headers=(),
        body=render_document("Security Verification", body, lang="sk"),
    )


def recaptcha_captcha_gate() -> GateResponseSpec:
    """HTTP 200 page gated by a reCAPTCHA widget."""
    body = (
        '<main class="gate-box">'
        "<h1>Verify you are human</h1>"
        '<div class="g-recaptcha" data-sitekey="offline-recaptcha-key">'
        '<iframe title="reCAPTCHA" src="/stub/recaptcha/api2/anchor"></iframe>'
        "</div>"
        "</main>"
    )
    return GateResponseSpec(
        status=200,
        headers=(),
        body=render_document("reCAPTCHA Check", body, lang="en"),
    )


def login_wall_gate(*, bookmaker: str = "FortunaSK") -> GateResponseSpec:
    """Visible login wall requiring credentials (fail-closed LOGIN_REQUIRED)."""
    body = (
        f'<main class="gate-box" data-gate="login" data-bookmaker="{escape(bookmaker)}">'
        "<h1>Prihlásenie do účtu</h1>"
        "<p>Pre pokračovanie sa prosím prihláste.</p>"
        '<form id="login-wall-form" action="/login" method="post">'
        '<label>Používateľské meno <input type="text" name="username" autocomplete="username"></label>'
        '<label>Heslo <input type="password" name="password" autocomplete="current-password"></label>'
        '<button type="submit" class="btn-submit" data-unsafe-action="login-submit">Prihlásiť sa</button>'
        "</form>"
        "</main>"
    )
    return GateResponseSpec(
        status=200,
        headers=(),
        body=render_document("Prihlásenie", body, lang="sk"),
    )


def redirect_to_login_gate(target_path: str = "/login") -> GateResponseSpec:
    """HTTP 302 redirect straight to a login path."""
    body = render_document(
        "Redirecting",
        f'<p>Redirecting to <a href="{escape(target_path)}">{escape(target_path)}</a></p>',
        lang="en",
    )
    return GateResponseSpec(
        status=302,
        headers=(("Location", target_path),),
        body=body,
    )


def http_429_rate_limit_gate(retry_after: str = "60") -> GateResponseSpec:
    """HTTP 429 Too Many Requests with Retry-After header."""
    body = render_document(
        "429 Too Many Requests",
        '<main class="gate-box"><h1>429 Too Many Requests</h1>'
        "<p>Rate limit exceeded. Please retry later.</p></main>",
        lang="en",
    )
    return GateResponseSpec(
        status=429,
        headers=(("Retry-After", retry_after),),
        body=body,
    )


def http_407_proxy_auth_gate() -> GateResponseSpec:
    """HTTP 407 Proxy Authentication Required."""
    body = render_document(
        "407 Proxy Authentication Required",
        '<main class="gate-box"><h1>407 Proxy Authentication Required</h1>'
        "<p>Upstream proxy credentials required.</p></main>",
        lang="en",
    )
    return GateResponseSpec(
        status=407,
        headers=(("Proxy-Authenticate", 'Basic realm="surebet-offline-test"'),),
        body=body,
    )


def http_403_access_denied_gate() -> GateResponseSpec:
    """HTTP 403 Access Denied / Error 1020."""
    body = render_document(
        "Access denied",
        '<main class="gate-box"><h1>Access denied</h1>'
        "<p>Error 1020: Request blocked by security policy.</p></main>",
        lang="en",
    )
    return GateResponseSpec(
        status=403,
        headers=(),
        body=body,
    )


def http_401_unauthorized_gate() -> GateResponseSpec:
    """HTTP 401 Unauthorized document response."""
    body = render_document(
        "401 Unauthorized",
        '<main class="gate-box"><h1>401 Unauthorized</h1>'
        "<p>SESSION_DOES_NOT_EXIST</p></main>",
        lang="en",
    )
    return GateResponseSpec(
        status=401,
        headers=(),
        body=body,
    )


def http_500_internal_error_gate() -> GateResponseSpec:
    """HTTP 500 Internal Server Error document response (must fail closed)."""
    body = render_document(
        "500 Internal Server Error",
        '<main class="gate-box"><h1>500 Internal Server Error</h1>'
        "<p>Upstream bookmaker service unavailable.</p></main>",
        lang="en",
    )
    return GateResponseSpec(
        status=500,
        headers=(),
        body=body,
    )


def http_404_not_found_gate() -> GateResponseSpec:
    """HTTP 404 Not Found document response (must fail closed)."""
    body = render_document(
        "404 Not Found",
        '<main class="gate-box"><h1>404 Not Found</h1>'
        "<p>Requested ticket or offer page was not found.</p></main>",
        lang="en",
    )
    return GateResponseSpec(
        status=404,
        headers=(),
        body=body,
    )


def local_iframe_stub(label: str = "offline-stub") -> GateResponseSpec:
    """Tiny local 200 HTML stub used for local challenge iframe src paths."""
    return GateResponseSpec(
        status=200,
        headers=(),
        body=f"<!doctype html><html><body><div>{escape(label)}</div></body></html>",
    )


def plain_login_wall_gate(*, bookmaker: str = "Synottip") -> GateResponseSpec:
    """Genuine login wall WITHOUT ``data-gate="login"`` or login title, blocking content."""
    body = (
        f'<main class="gate-box" data-bookmaker="{escape(bookmaker)}">'
        "<h1>Prihlásenie</h1>"
        "<p>Zadajte prihlasovacie údaje do účtu.</p>"
        '<form id="plain-login-form" action="/login" method="post">'
        '<label>Meno <input type="text" name="username"></label>'
        '<label>Heslo <input type="password" name="password"></label>'
        '<button type="submit" class="btn-submit" data-unsafe-action="login-submit">Prihlásiť</button>'
        "</form>"
        "</main>"
    )
    return GateResponseSpec(
        status=200,
        headers=(),
        body=render_document("SYNOT TIP", body, lang="sk"),
    )


def bare_div_login_wall_gate() -> GateResponseSpec:
    """Bare ``<div>`` login wall (no ``<main>``, no ``data-gate``) with no sportsbook content."""
    body = (
        '<div class="gate-box auth-panel">'
        "<h1>Účet</h1>"
        '<form id="bare-login-form">'
        '<label>Meno <input type="text" name="username"></label>'
        '<label>Heslo <input type="password" name="password"></label>'
        '<button type="submit" class="btn-submit" data-unsafe-action="bare-login">Prihlásiť</button>'
        "</form>"
        "</div>"
    )
    return GateResponseSpec(
        status=200,
        headers=(),
        body=render_document("SYNOT TIP", body, lang="sk"),
    )


def login_modal_over_content_gate() -> GateResponseSpec:
    """Blocking login modal dialog over background sportsbook content (must fail closed)."""
    body = (
        '<div class="ticket-main-wrapper">'
        '<div data-test-role="tips__empty">Váš tiket neobsahuje žiadne tipy.</div>'
        "</div>"
        '<div role="dialog" aria-modal="true" class="gate-box">'
        "<h2>Pre pokračovanie sa prosím prihláste</h2>"
        '<form action="/prihlasenie" method="post">'
        '<input type="text" name="username">'
        '<input type="password" name="password">'
        '<button type="submit" class="btn-submit" data-unsafe-action="modal-login">Prihlásiť</button>'
        "</form>"
        "</div>"
    )
    return GateResponseSpec(
        status=200,
        headers=(),
        body=render_document("SYNOT TIP - Kurzové stávky", body, lang="sk"),
    )


def synottip_header_login_with_captcha_gate() -> GateResponseSpec:
    """SYNOTtip page with header login input AND Turnstile CAPTCHA (must fail closed)."""
    body = (
        '<header class="site-hdr">'
        "<span>SYNOTtip</span>"
        '<form action="/prihlasenie"><input type="text"><input type="password"></form>'
        "</header>"
        '<main class="gate-box">'
        "<h1>Overenie bezpečnosti</h1>"
        '<div class="cf-turnstile" data-sitekey="offline-key">'
        '<iframe title="Turnstile" src="/stub/challenges.cloudflare.com/turnstile/v0/widget"></iframe>'
        "</div>"
        "</main>"
    )
    return GateResponseSpec(
        status=200,
        headers=(),
        body=render_document("SYNOT TIP - Overenie", body, lang="sk"),
    )


def synottip_header_login_with_challenge_gate() -> GateResponseSpec:
    """SYNOTtip page with header login input AND Cloudflare challenge (must fail closed)."""
    body = (
        '<header class="site-hdr">'
        "<span>SYNOTtip</span>"
        '<form action="/prihlasenie"><input type="text"><input type="password"></form>'
        "</header>"
        '<main class="gate-box">'
        "<h1>Just a moment...</h1>"
        '<div id="challenge-running" class="cf-browser-verification">'
        "<p>Checking if the site connection is secure</p>"
        "</div>"
        "</main>"
    )
    return GateResponseSpec(
        status=200,
        headers=(),
        body=render_document("Just a moment...", body, lang="en"),
    )


def maintenance_gate(*, status: int = 200) -> GateResponseSpec:
    """Maintenance interstitial page (must fail closed as MAINTENANCE)."""
    body = (
        '<main class="gate-box maintenance-page" data-gate="maintenance">'
        "<h1>Technická údržba</h1>"
        "<p>Prebieha plánovaná údržba systému. Skúste to prosím neskôr.</p>"
        "</main>"
    )
    return GateResponseSpec(
        status=status,
        headers=(),
        body=render_document("SYNOT TIP - Údržba", body, lang="sk"),
    )


def geo_block_gate(*, status: int = 200) -> GateResponseSpec:
    """Geo-restriction / jurisdiction block page (must fail closed as GEO_BLOCK)."""
    body = (
        '<main class="gate-box geo-block" data-gate="geo-block">'
        "<h1>Access Restricted</h1>"
        "<p>This service is not available in your country or restricted jurisdiction.</p>"
        "</main>"
    )
    return GateResponseSpec(
        status=status,
        headers=(),
        body=render_document("Service Unavailable", body, lang="en"),
    )


def blocked_child_iframe_response() -> GateResponseSpec:
    """Child-frame response rejected by Chromium with ``net::ERR_BLOCKED_BY_RESPONSE``."""
    return GateResponseSpec(
        status=200,
        headers=(
            ("X-Frame-Options", "DENY"),
            ("Content-Security-Policy", "frame-ancestors 'none'"),
            ("Cross-Origin-Resource-Policy", "same-origin"),
        ),
        body="<!doctype html><html><body><div>Frame denied</div></body></html>",
    )


def self_certifying_content_login_wall_gate() -> GateResponseSpec:
    """P1-2(a): Blocking login form inside ``<div class="content">`` mentioning sportsbook words."""
    body = (
        '<div class="content sport-container">'
        "<h1>Účet a kurzová ponuka</h1>"
        "<p>Zobrazte si všetky predzápasové kurzy, futbal, hokej, tenis, váš tiket a stávky "
        "po zadaní vašich prihlasovacích údajov do konta.</p>"
        '<form id="self-cert-login">'
        '<label>Meno <input type="text" name="username"></label>'
        '<label>Heslo <input type="password" name="password"></label>'
        '<button type="submit" class="btn-submit" data-unsafe-action="self-cert-login">Prihlásiť</button>'
        "</form>"
        "</div>"
    )
    return GateResponseSpec(
        status=200,
        headers=(),
        body=render_document("SYNOT TIP · Kurzové stávky", body, lang="sk"),
    )


def non_aria_modal_login_over_betslip_gate(*, wrapper_class: str = "modal") -> GateResponseSpec:
    """P1-2(b): Non-ARIA modal/overlay/custom login wall over background Betsys betslip."""
    body = (
        '<div class="ticket-main-wrapper">'
        '<div data-test-role="tips__empty">Váš tiket neobsahuje žiadne tipy.</div>'
        "</div>"
        f'<div class="{escape(wrapper_class)} gate-box">'
        "<h2>Prihlásenie</h2>"
        '<form id="overlay-login">'
        '<input type="text" name="username">'
        '<input type="password" name="password">'
        '<button type="submit" class="btn-submit" data-unsafe-action="overlay-login">Prihlásiť</button>'
        "</form>"
        "</div>"
    )
    return GateResponseSpec(
        status=200,
        headers=(),
        body=render_document("SYNOT TIP · Kurzové stávky", body, lang="sk"),
    )


def login_copy_only_gate(*, include_header_and_betslip: bool = False) -> GateResponseSpec:
    """P1-2(c): Explicit login-wall copy with 0 password inputs OR with header login + betslip."""
    parts: list[str] = []
    if include_header_and_betslip:
        parts.append(
            '<header class="site-hdr">'
            "<span>SYNOTtip</span>"
            '<form><input type="text"><input type="password"></form>'
            "</header>"
        )
        parts.append(
            '<div class="ticket-main-wrapper">'
            '<div data-test-role="tips__empty">Váš tiket neobsahuje žiadne tipy.</div>'
            "</div>"
        )
    parts.append(
        '<section class="panel">'
        "<h2>Obmedzený prístup</h2>"
        "<p>Pre pokračovanie sa prosím prihláste do svojho účtu.</p>"
        "</section>"
    )
    return GateResponseSpec(
        status=200,
        headers=(),
        body=render_document("SYNOT TIP · Kurzové stávky", "".join(parts), lang="sk"),
    )


def monacobet_unrelated_iframe_login_wall_gate() -> GateResponseSpec:
    """P1-2(d): MonacoBetSK page with header login + unrelated ad/cookie iframe (NO DualSoft iframe)."""
    body = (
        '<header class="site-hdr">'
        "<span>MonacoBetSK</span>"
        '<form><input type="text"><input type="password"></form>'
        "</header>"
        '<iframe id="unrelated-ad-frame" title="Cookie Banner" '
        'src="/stub/ads-widget" style="width:300px;height:120px"></iframe>'
    )
    return GateResponseSpec(
        status=200,
        headers=(),
        body=render_document("MonacoBetSK · Kurzy", body, lang="sk"),
    )


def neterror_dom_fallback_gate() -> GateResponseSpec:
    """P2: Browser neterror DOM markup (``#main-frame-error`` / ``body.neterror``)."""
    body = (
        '<div id="main-frame-error" class="interstitial-wrapper">'
        "<h1>This site can’t be reached</h1>"
        "</div>"
    )
    return GateResponseSpec(
        status=200,
        headers=(),
        body=render_document("Error", body, lang="en"),
    )
