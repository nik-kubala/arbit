"""Offline localhost HTTP mock sites for Phase B FortunaSK & NikeSK browser E2E tests.

Strictly 100% local & offline:
- Every mock bookmaker server binds strictly to ``('127.0.0.1', 0)``.
- ``PhaseBOfflineRouteBridge`` intercepts every Playwright browser request, bridges
  ONLY allowlisted mock hostnames (``www.ifortuna.sk``, ``api.ifortuna.sk``,
  ``www.nike.sk``) to their local ``127.0.0.1:<port>`` HTTP servers via
  ``http.client.HTTPConnection``, and aborts every other request
  (``route.continue_`` is NEVER called).
- Chromium is always launched with
  ``--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1``.

DOM structure fidelity:
- Bound directly to verified live selectors from ``/tmp/ag-main-r21-logged-in-dom.md``
  and R18 ``tools/prefill.js``:
  - FortunaSK: ``#my-account-app``, ``#uwpLoginTimeCounter[aria-label="Trvanie relácie"]``,
    ``#notification-hub-app``, ``#login-btn``, ``#login-btn-mobile``,
    ``a[href="/registracia"]``, ``.info-card__text`` (``"Nie ste prihlásený."``),
    ``button.odds-button[data-id]`` (``span.odds-button__name``,
    ``span.odds-button__value-current``), ``[data-test="betslip-clear-open-button"]``,
    ``/user/betslips`` (``mfe-wc#betslip-history-overview-app``,
    ``#betslip-history-detail-wrapper``), plus optional hidden login-modal password input
    for testing false-positive resistance.
  - NikeSK: ``header[data-atid="header-container"]``,
    ``button[data-atid="header-login-button"]``, ``button[data-atid="registracia"]``,
    ``div[data-atid="tiket-header-ico-nonregistered"]``,
    ``div.empty-state._guestTicketsEmptyState_mhk1k_104``,
    ``[data-atid="bet-group-view"]``, ``a[data-atid="n1-bet-box"]`` /
    ``[data-atid="n1-bet-box-locked"]``, ``[data-atid="n1-bet-odd"]``,
    ``button[data-atid="tiket-tab-right-column"]``, ``div#TeStickySubmit``,
    ``/moje-tikety`` with ``button[data-atid="nav-my-tickets-btn-*"]``.
- Thread-safe server-side counters (``submit_hits``, ``storno_hits``, ``requests``)
  prove ``submit_hits == 0`` on ``dry_run=True`` / aborts and ``submit_hits == 1``
  strictly on ``UNCERTAIN`` timeout / dropped response.
"""
from __future__ import annotations

import html as _html
import http.client
import io
import json
import os
import shutil
import threading
import time
from dataclasses import dataclass, field
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from PIL import Image


FORTUNA_HOST = "www.ifortuna.sk"
FORTUNA_API_HOST = "api.ifortuna.sk"
NIKE_HOST = "www.nike.sk"

DEFAULT_FORTUNA_MATCH_URL = (
    "https://www.ifortuna.sk/stavkovanie/futbal/slovensko/nike-liga/"
    "slovan-bratislava-spartak-trnava?filter=all&tab=offer"
)
DEFAULT_FORTUNA_TICKETS_URL = "https://www.ifortuna.sk/user/betslips"
DEFAULT_FORTUNA_LEDGER_URL = "https://www.ifortuna.sk/my-account/transactions"

DEFAULT_NIKE_MATCH_URL = "https://www.nike.sk/tipovanie/zapas/12345"
DEFAULT_NIKE_TICKETS_URL = "https://www.nike.sk/moje-tikety"
DEFAULT_NIKE_LEDGER_URL = "https://www.nike.sk/moj-ucet/transakcie"

# Synthetic canary secrets for redaction verification (NEVER real credentials).
SECRET_CANARIES: dict[str, str] = {
    "password": "SuperSecretPilotPass_9981!",
    "jwt": (
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
        "eyJzdWIiOiJwaWxvdF91c2VyXzk5Iiwicm9sZSI6InBpbG90In0."
        "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    ),
    "basic_auth": "cGlsb3Q6c2VjcmV0==",
    "jsessionid": "SECRET_JSESS_88776655",
    "sessionid": "SECRET_SESS_55443322",
    "auth_token": "TOK_PRIVATE_99112233",
    "proxy_user": "proxyuser_secret99",
    "proxy_pass": "ProxyP@ss_7744!",
    "colonless_proxy_token": "secret_proxy_token_8844",
    "telegram_bot_token_url": "AAH_FakeTelegramSecretToken_1234567890xyz",
    "telegram_bot_token_raw": "987654321:AAH_RawTelegramSecretToken_9876543210abc",
    "telegram_bot_token_env": "AAH_EnvTelegramSecretToken_5555555555def",
    "vnc_password": "VncSecretPass_4433!",
    "data_test_password": "LeakPass1",
    "data_atid_csrf": "LeakCsrf1",
    "email": "operator.secret99@example.sk",
    "iban": "SK8975000000000012345678",
}

ALL_SECRET_CANARY_VALUES: tuple[str, ...] = tuple(SECRET_CANARIES.values())


@dataclass(frozen=True)
class BookmakerDomProfile:
    """Parameterized DOM attribute profile for a mock bookmaker site."""

    bookmaker: str
    host: str
    attr_name: str  # "data-test" for FortunaSK, "data-atid" for NikeSK
    match_url: str
    tickets_url: str
    ledger_url: str
    # Logged-in / guest header
    user_balance_attr: str
    user_menu_attr: str
    guest_login_text: str
    # Match offer selection
    selection_attr: str
    # Betslip container & controls
    betslip_wrapper_attr: str
    betslip_leg_attr: str
    betslip_match_attr: str
    betslip_selection_attr: str
    betslip_odds_attr: str
    betslip_empty_attr: str
    betslip_empty_text: str
    betslip_count_attr: str
    betslip_remove_attr: str
    betslip_stake_input_attr: str
    betslip_payout_attr: str
    betslip_submit_attr: str
    betslip_submit_label: str
    submit_error_attr: str
    stake_cap_banner_attr: str
    # Receipt modal
    ticket_receipt_attr: str
    # Open tickets & storno
    open_ticket_row_attr: str
    storno_button_attr: str
    storno_confirm_attr: str
    storno_countdown_attr: str
    storno_error_attr: str
    # Ledger
    ledger_credit_row_attr: str


FORTUNA_DOM_PROFILE = BookmakerDomProfile(
    bookmaker="FortunaSK",
    host=FORTUNA_HOST,
    attr_name="data-test",
    match_url=DEFAULT_FORTUNA_MATCH_URL,
    tickets_url=DEFAULT_FORTUNA_TICKETS_URL,
    ledger_url=DEFAULT_FORTUNA_LEDGER_URL,
    user_balance_attr="user-balance",
    user_menu_attr="user-menu",
    guest_login_text="Prihlásiť",
    selection_attr="odds-button",
    betslip_wrapper_attr="betslip",
    betslip_leg_attr="betslip-leg",
    betslip_match_attr="betslip-leg-event",
    betslip_selection_attr="betslip-leg-selection",
    betslip_odds_attr="betslip-leg-odds",
    betslip_empty_attr="betslip-empty",
    betslip_empty_text="Tiket je prázdny",
    betslip_count_attr="betslip-count",
    betslip_remove_attr="betslip-leg-remove-button",
    betslip_stake_input_attr="betslip-payin-input",
    betslip_payout_attr="betslip-potential-win",
    betslip_submit_attr="betslip-submit",
    betslip_submit_label="Staviť",
    submit_error_attr="betslip-error",
    stake_cap_banner_attr="stake-cap-banner",
    ticket_receipt_attr="ticket-receipt",
    open_ticket_row_attr="open-ticket-row",
    storno_button_attr="storno-button",
    storno_confirm_attr="confirm-storno",
    storno_countdown_attr="storno-countdown",
    storno_error_attr="storno-error",
    ledger_credit_row_attr="ledger-credit-row",
)

NIKE_DOM_PROFILE = BookmakerDomProfile(
    bookmaker="NikeSK",
    host=NIKE_HOST,
    attr_name="data-atid",
    match_url=DEFAULT_NIKE_MATCH_URL,
    tickets_url=DEFAULT_NIKE_TICKETS_URL,
    ledger_url=DEFAULT_NIKE_LEDGER_URL,
    user_balance_attr="user-balance",
    user_menu_attr="header-user",
    guest_login_text="Prihlásiť sa",
    selection_attr="n1-bet-box",
    betslip_wrapper_attr="te-slip",
    betslip_leg_attr="ts-pick-view",
    betslip_match_attr="ts-pick-match",
    betslip_selection_attr="ts-pick-selection",
    betslip_odds_attr="ts-pick-odd",
    betslip_empty_attr="te-empty",
    betslip_empty_text="Váš tiket je prázdny",
    betslip_count_attr="te-slip-count",
    betslip_remove_attr="ts-pick-remove",
    betslip_stake_input_attr="te-simple-stake-input",
    betslip_payout_attr="te-simple-possible-win",
    betslip_submit_attr="te-submit",
    betslip_submit_label="Podať tiket",
    submit_error_attr="te-error",
    stake_cap_banner_attr="te-stake-cap",
    ticket_receipt_attr="ticket-receipt",
    open_ticket_row_attr="open-ticket-row",
    storno_button_attr="ticket-storno-btn",
    storno_confirm_attr="confirm-storno",
    storno_countdown_attr="ticket-storno-countdown",
    storno_error_attr="storno-error",
    ledger_credit_row_attr="ledger-credit-row",
)


def chromium_executable(pw: Any) -> str:
    """Resolve local Chromium/Chrome binary without touching private config paths."""
    env = os.environ.get("CHROME_FOR_TESTING")
    candidates = [
        env,
        pw.chromium.executable_path,
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        shutil.which("google-chrome"),
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    raise RuntimeError("No local Chromium executable found for Playwright")


def launch_offline_chromium(pw: Any, *, exe: str | None = None) -> Any:
    """Launch headless Chromium with repo-standard reject-all host resolver rules."""
    binary = exe or chromium_executable(pw)
    return pw.chromium.launch(
        executable_path=binary,
        headless=True,
        args=[
            "--no-first-run",
            "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
        ],
    )


def _format_eur_sk(cents: int) -> str:
    eur = Decimal(cents) / Decimal(100)
    return f"{eur:.2f}".replace(".", ",") + " €"


def _base_css() -> str:
    return (
        "<style>"
        "*{box-sizing:border-box}"
        "body{font-family:system-ui,-apple-system,sans-serif;margin:0;padding:16px;"
        "background:#f8fafc;color:#0f172a;font-size:14px}"
        "header{display:flex;justify-content:space-between;align-items:center;padding:12px 16px;"
        "background:#1e293b;color:#f8fafc;border-radius:8px;margin-bottom:16px;gap:12px}"
        "header a{color:#cbd5e1;text-decoration:none;margin-right:12px;font-weight:600}"
        ".w-0{width:0;overflow:hidden;display:inline-block}"
        ".hidden{display:none!important}"
        ".layout{display:grid;grid-template-columns:1fr 360px;gap:16px;align-items:start}"
        ".card{background:#fff;border:1px solid #cbd5e1;border-radius:8px;padding:16px;margin-bottom:12px}"
        ".offer-grid{display:flex;flex-wrap:wrap;gap:10px;margin-top:10px}"
        ".odds-button,.odds-btn{display:inline-flex;flex-direction:column;align-items:center;min-width:130px;"
        "padding:10px 14px;border:1px solid #94a3b8;border-radius:6px;background:#fff;"
        "color:#0f172a;cursor:pointer;text-decoration:none}"
        ".odds-button[aria-pressed='true'],.odds-btn[aria-pressed='true']{border-color:#2563eb;background:#eff6ff}"
        ".odds-button[aria-disabled='true'],.odds-btn[aria-disabled='true'],button:disabled{opacity:0.45;cursor:not-allowed}"
        ".submit-btn{width:100%;padding:12px 16px;margin-top:12px;border:none;border-radius:6px;"
        "background:#16a34a;color:#fff;font-weight:700;font-size:15px;cursor:pointer}"
        ".submit-btn:disabled{background:#94a3b8}"
        ".storno-btn{padding:8px 14px;border:1px solid #dc2626;border-radius:6px;"
        "background:#fef2f2;color:#b91c1c;font-weight:700;cursor:pointer}"
        ".confirm-btn{padding:8px 14px;border:none;border-radius:6px;"
        "background:#dc2626;color:#fff;font-weight:700;cursor:pointer}"
        ".chip{display:inline-block;padding:4px 10px;border-radius:999px;background:#e2e8f0;margin-right:6px;font-size:12px}"
        ".banner-warn{padding:10px 12px;margin:8px 0;border-radius:6px;background:#fef3c7;"
        "border:1px solid #f59e0b;color:#92400e;font-weight:600}"
        ".banner-err{padding:10px 12px;margin:8px 0;border-radius:6px;background:#fee2e2;"
        "border:1px solid #ef4444;color:#991b1b;font-weight:600}"
        ".banner-ok{padding:10px 12px;margin:8px 0;border-radius:6px;background:#dcfce7;"
        "border:1px solid #22c55e;color:#166534;font-weight:600}"
        ".modal-backdrop{position:fixed;inset:0;background:rgba(15,23,42,0.55);"
        "display:flex;align-items:center;justify-content:center;z-index:200}"
        ".modal-box{background:#fff;border-radius:10px;padding:20px;min-width:340px;max-width:480px;"
        "box-shadow:0 10px 30px rgba(0,0,0,0.25)}"
        "input.stake-input{width:100%;padding:8px 10px;border:1px solid #94a3b8;border-radius:6px;"
        "font-size:15px;margin-top:6px}"
        ".row-item{display:flex;justify-content:space-between;align-items:center;gap:12px;"
        "padding:12px;border:1px solid #cbd5e1;border-radius:6px;margin-bottom:8px;background:#fff}"
        ".tabs-bar{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:12px}"
        "</style>"
    )


@dataclass
class MockTicketRecord:
    """Server-side authoritative ticket state inside a mock bookmaker server."""

    ticket_id: str
    event_name: str
    market_name: str
    selection_name: str
    selection_id: str
    odds: str
    stake_cents: int
    status: str = "open"  # open | cancelled | rejected
    placed_at: float = field(default_factory=time.time)
    storno_deadline_at: float = field(default_factory=lambda: time.time() + 600.0)
    cancellation_ref: str | None = None
    cancelled_at: float | None = None


@dataclass
class MockLedgerEntry:
    """Server-side authoritative account ledger transaction row."""

    ledger_entry_id: str
    ticket_id: str
    amount_cents: int
    entry_type: str  # "bet_placed" | "storno_refund"
    description: str
    created_at: float = field(default_factory=time.time)


class MockBookmakerSiteServer:
    """Single logged-in mock bookmaker HTTP server bound strictly to ``127.0.0.1:0``."""

    def __init__(self, profile: BookmakerDomProfile) -> None:
        self.profile = profile
        self._lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []
        self.submit_hits: int = 0
        self.submit_requests: list[dict[str, Any]] = []
        self.storno_hits: int = 0
        self.storno_requests: list[dict[str, Any]] = []
        self.tickets: dict[str, MockTicketRecord] = {}
        self.ledger: list[MockLedgerEntry] = []
        self.balance_cents: int = 25000
        self.last_balance_delta_cents: int | None = None
        self._ticket_seq: int = 1000
        self._ledger_seq: int = 5000
        self.cfg: dict[str, Any] = {}
        self.reset()

        owner = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                owner._handle(self)

            def do_POST(self) -> None:
                owner._handle(self)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.daemon_threads = True
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
            name=f"phaseb-mock-{profile.bookmaker}",
        )
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)

    def reset(self, **overrides: Any) -> None:
        with self._lock:
            self.requests.clear()
            self.submit_hits = 0
            self.submit_requests.clear()
            self.storno_hits = 0
            self.storno_requests.clear()
            self.tickets.clear()
            self.ledger.clear()
            self.balance_cents = int(overrides.pop("balance_cents", 25000))
            self.last_balance_delta_cents = None
            self._ticket_seq = 1000
            self._ledger_seq = 5000
            is_fortuna = self.profile.bookmaker == "FortunaSK"
            self.cfg = dict(
                event_name="Slovan Bratislava - Spartak Trnava",
                competition="Niké liga",
                market_name="Zápas",
                market_id="ufo:mkt:slovan-spartak-00" if is_fortuna else "678",
                selection_id="ufo:opt:slovan-spartak-1" if is_fortuna else "49",
                selection_name="Slovan Bratislava" if is_fortuna else "Spartak Trnava",
                other_selection_id="ufo:opt:slovan-spartak-2" if is_fortuna else "50",
                other_selection_name="Spartak Trnava" if is_fortuna else "Slovan Bratislava",
                odds_initial="2.15",
                odds_other="1.95",
                odds_after_select=None,  # Optional immediate drop when added to betslip
                odds_drop_on_stake=None,  # Optional drop right after stake fill / before submit
                duplicate_selection=False,
                selection_suspended=False,
                pre_existing_betslip_leg=False,
                max_stake_cap_eur=None,  # e.g. 5 -> renders max-stake cap banner
                stake_cap_rewrite_eur=None,  # optional JS rewrite of stake input
                submit_disabled=False,
                # Auth / WAF / challenge modes:
                # "logged_in" | "logged_out" | "2fa" | "captcha" | "waf" | "maintenance"
                auth_mode="logged_in",
                # Optional switch of auth_mode dynamically when selection is clicked
                auth_mode_after_select=None,
                # Realistic Fortuna hidden login modal password input on normal logged-in pages
                fortuna_hidden_password_modal=False,
                # Static Slovak "Prijať zmenu kurzu" checkbox inside betslip (P1-1 regression fixture)
                static_accept_odds_change_checkbox=False,
                # Submit modes:
                # "accept" | "reject" | "timeout" | "dropped_response"
                submit_mode="accept",
                submit_reject_reason="Kurz sa zmenil — tiket bol zamietnutý",
                # Storno modes:
                # "accept" | "balance_delta_only" | "missing_cancel_proof" |
                # "partial_refund" | "reject" | "disabled" | "window_expired" | "timeout"
                storno_mode="accept",
                partial_refund_cents=400,
                omit_ticket_stake_dom=False,
                storno_window_seconds=600 if is_fortuna else 300,
                # Inject synthetic secret canaries into DOM for redaction tests
                inject_secrets=False,
                # Custom extra HTTP status override for main page
                http_status=200,
            )
            self.cfg.update(overrides)

    def configure(self, **overrides: Any) -> None:
        with self._lock:
            if "balance_cents" in overrides:
                self.balance_cents = int(overrides.pop("balance_cents"))
            self.cfg.update(overrides)

    def seed_ticket(
        self,
        *,
        ticket_id: str | None = None,
        stake_cents: int = 1000,
        odds: str = "2.15",
        status: str = "open",
        storno_window_seconds: int | None = None,
        placed_at: float | None = None,
    ) -> MockTicketRecord:
        """Seed a ticket directly on the mock server (e.g. for isolated storno E2E tests)."""
        with self._lock:
            now = time.time() if placed_at is None else float(placed_at)
            if ticket_id is None:
                self._ticket_seq += 1
                prefix = "FRT" if self.profile.bookmaker == "FortunaSK" else "NKE"
                ticket_id = f"{prefix}-{self._ticket_seq}"
            win_sec = (
                int(storno_window_seconds)
                if storno_window_seconds is not None
                else int(self.cfg["storno_window_seconds"])
            )
            rec = MockTicketRecord(
                ticket_id=ticket_id,
                event_name=str(self.cfg["event_name"]),
                market_name=str(self.cfg["market_name"]),
                selection_name=str(self.cfg["selection_name"]),
                selection_id=str(self.cfg["selection_id"]),
                odds=str(odds),
                stake_cents=int(stake_cents),
                status=status,
                placed_at=now,
                storno_deadline_at=now + win_sec,
            )
            self.tickets[ticket_id] = rec
            self._ledger_seq += 1
            self.ledger.append(
                MockLedgerEntry(
                    ledger_entry_id=f"LDG-BET-{self._ledger_seq}",
                    ticket_id=ticket_id,
                    amount_cents=-int(stake_cents),
                    entry_type="bet_placed",
                    description=f"Podanie tiketu {ticket_id}",
                    created_at=now,
                )
            )
            return rec

    def snapshot_counters(self) -> dict[str, Any]:
        with self._lock:
            return {
                "bookmaker": self.profile.bookmaker,
                "submit_hits": self.submit_hits,
                "storno_hits": self.storno_hits,
                "balance_cents": self.balance_cents,
                "ticket_ids": list(self.tickets.keys()),
                "ledger_count": len(self.ledger),
                "request_count": len(self.requests),
            }

    def _send(
        self,
        handler: BaseHTTPRequestHandler,
        status: int,
        body: bytes | str,
        content_type: str = "text/html; charset=utf-8",
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        payload = body.encode("utf-8") if isinstance(body, str) else body
        handler.send_response(status)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(len(payload)))
        handler.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                handler.send_header(k, v)
        handler.end_headers()
        handler.wfile.write(payload)

    def _read_json_body(self, handler: BaseHTTPRequestHandler) -> dict[str, Any]:
        raw_len = handler.headers.get("Content-Length") or "0"
        try:
            n = int(raw_len)
        except ValueError:
            n = 0
        if n <= 0:
            return {}
        raw = handler.rfile.read(n)
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _handle(self, handler: BaseHTTPRequestHandler) -> None:
        parsed = urlsplit(handler.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        method = handler.command.upper()
        body_json = self._read_json_body(handler) if method == "POST" else {}
        status, ctype, body, extra = self._route(method, path, qs, body_json)
        with self._lock:
            self.requests.append({"method": method, "path": handler.path, "status": status})
        self._send(handler, status, body, ctype, extra)

    def _secret_canary_html(self, cfg: dict[str, Any]) -> str:
        if not cfg.get("inject_secrets"):
            return ""
        c = SECRET_CANARIES
        # Keep password input hidden so it does NOT simulate a blocking login wall while
        # still appearing in sanitized DOM snapshots for strict redaction verification!
        return (
            '<div id="secret-canary-fixture" style="font-size:11px;color:#475569;margin-top:8px">'
            '<div style="display:none" hidden>'
            f'<input type="password" name="password" value="{_html.escape(c["password"])}" aria-label="Heslo">'
            f'<input type="hidden" name="auth_token" value="{_html.escape(c["auth_token"])}">'
            f'<input type="text" data-test="user-password" value="{_html.escape(c["data_test_password"])}">'
            f'<input type="hidden" data-atid="csrf-token" value="{_html.escape(c["data_atid_csrf"])}">'
            "</div>"
            f'<div data-debug-auth="Authorization: Bearer {_html.escape(c["jwt"])} Basic {_html.escape(c["basic_auth"])}">'
            f'Cookie: JSESSIONID={_html.escape(c["jsessionid"])}; sessionid={_html.escape(c["sessionid"])} '
            f'Proxy: http://{_html.escape(c["proxy_user"])}:{_html.escape(c["proxy_pass"])}@10.99.0.5:8080 '
            f'TokenProxy: http://{_html.escape(c["colonless_proxy_token"])}@10.0.0.1:8080/path '
            f'TgUrl: https://api.telegram.org/bot987654321:{_html.escape(c["telegram_bot_token_url"])}/sendMessage '
            f'TgRaw: {_html.escape(c["telegram_bot_token_raw"])} '
            f'TELEGRAM_BOT_TOKEN=987654321:{_html.escape(c["telegram_bot_token_env"])} '
            f'vnc_password={_html.escape(c["vnc_password"])} '
            f'Email: {_html.escape(c["email"])} IBAN: {_html.escape(c["iban"])}'
            "</div>"
            "</div>"
        )

    def _render_gate_page(
        self, auth_mode: str, path: str, cfg: dict[str, Any]
    ) -> tuple[int, str, str, dict[str, str]]:
        del cfg
        p = self.profile
        is_fortuna = p.bookmaker == "FortunaSK"

        if auth_mode == "waf":
            html = (
                "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
                "<title>Just a moment...</title></head><body>"
                "<div id='challenge-running' data-gate='cloudflare'>"
                "<h1>Checking your browser before accessing the site</h1>"
                "<p>Attention Required! | Cloudflare</p>"
                "</div></body></html>"
            )
            return 403, "text/html; charset=utf-8", html, {"cf-mitigated": "challenge"}

        if auth_mode == "captcha":
            html = (
                f"<!doctype html><html lang='sk'><head><meta charset='utf-8'>"
                f"<title>{_html.escape(p.bookmaker)} — Overenie</title>{_base_css()}</head><body>"
                "<main><div class='card' data-gate='captcha' id='captcha'>"
                "<div class='cf-turnstile' data-turnstile-sitekey='0x4AAAAAA_MOCK'></div>"
                "<h2>Overenie, že nie ste robot (CAPTCHA)</h2>"
                "<p>Prosím dokončite bezpečnostné overenie.</p>"
                "</div></main></body></html>"
            )
            return 200, "text/html; charset=utf-8", html, {}

        if auth_mode == "2fa":
            html = (
                f"<!doctype html><html lang='sk'><head><meta charset='utf-8'>"
                f"<title>{_html.escape(p.bookmaker)} — 2FA overenie</title>{_base_css()}</head><body>"
                "<main><div class='card' data-gate='2fa' data-test='two-factor-modal' role='dialog' aria-modal='true'>"
                "<h2>Dvojfaktorové overenie (2FA)</h2>"
                "<p>Zadajte overovací SMS kód pre pokračovanie.</p>"
                "<input type='text' name='otp_code' autocomplete='one-time-code' placeholder='SMS kód'>"
                "</div></main></body></html>"
            )
            return 200, "text/html; charset=utf-8", html, {}

        if auth_mode == "maintenance":
            html = (
                f"<!doctype html><html lang='sk'><head><meta charset='utf-8'>"
                "<title>Údržba</title></head><body>"
                "<div data-gate='maintenance' class='maintenance-page'>"
                "<h1>Prebieha plánovaná údržba</h1>"
                "</div></body></html>"
            )
            return 503, "text/html; charset=utf-8", html, {}

        if auth_mode == "guest_header_only":
            # Exact live expired-session sportsbook page with ZERO login-wall form/password input,
            # exercising strictly the verified /tmp/ag-main-r21-logged-in-dom.md guest header markers!
            if is_fortuna:
                html = (
                    f"<!doctype html><html lang='sk'><head><meta charset='utf-8'>"
                    f"<title>Stávkovanie — FortunaSK</title>{_base_css()}</head><body>"
                    "<header>"
                    "<div><strong>FortunaSK</strong></div>"
                    "<div style='display:flex;gap:8px;align-items:center'>"
                    "<div id='my-account-app' class='w-0'></div>"
                    "<div id='notification-hub-app' class='hidden'></div>"
                    "<button id='login-btn' type='button'>Prihlásiť</button>"
                    "<a href='/registracia'>Registrácia</a>"
                    "</div></header>"
                    "<main class='card'><h1>Slovan Bratislava - Spartak Trnava</h1>"
                    "<div data-test='betslip'><div data-test='betslip-empty'>Tiket je prázdny</div></div>"
                    "</main></body></html>"
                )
                return 200, "text/html; charset=utf-8", html, {}
            html = (
                f"<!doctype html><html lang='sk'><head><meta charset='utf-8'>"
                f"<title>Tipovanie — NikeSK</title>{_base_css()}</head><body>"
                '<header data-atid="header-container">'
                "<div><strong>NikeSK</strong></div>"
                "<div style='display:flex;gap:8px;align-items:center'>"
                '<div data-atid="tiket-header-ico-nonregistered">Tiket</div>'
                '<button type="button" data-atid="header-login-button">Prihlásiť sa</button>'
                '<button type="button" data-atid="registracia">Registrovať</button>'
                "</div></header>"
                "<main class='card'><h1>Slovan Bratislava - Spartak Trnava</h1>"
                '<div data-atid="te-slip"><div class="te-empty"><span class="te-empty-text">Váš tiket je prázdny</span></div></div>'
                "</main></body></html>"
            )
            return 200, "text/html; charset=utf-8", html, {}

        # Exact verified live logged-out / expired-session DOM from /tmp/ag-main-r21-logged-in-dom.md
        if is_fortuna:
            toast_html = (
                '<div class="info-card__text f-text-xs">Nie ste prihlásený.</div>'
                if path in ("/user/betslips", "/moje-tikety", "/moj-ucet/prehlad-tiketov")
                else '<div class="info-card__text f-text-xs">Nie ste prihlásený.</div>'
            )
            html = (
                f"<!doctype html><html lang='sk'><head><meta charset='utf-8'>"
                f"<title>Prihlásenie — FortunaSK</title>{_base_css()}</head><body>"
                "<header>"
                "<div><strong>FortunaSK</strong></div>"
                "<div style='display:flex;gap:8px;align-items:center'>"
                "<div id='my-account-app' class='w-0'></div>"
                "<div id='notification-hub-app' class='hidden'></div>"
                "<button id='login-btn' type='button'>Prihlásiť</button>"
                "<button id='login-btn-mobile' type='button' style='display:none'>Prihlásiť</button>"
                "<a href='/registracia'>Registrácia</a>"
                "</div></header>"
                "<main><div class='card login-wall' data-gate='login' data-test='login-wall'>"
                f"{toast_html}"
                "<h2>Pre pokračovanie sa prosím prihláste</h2>"
                "<form id='login-form'>"
                "<input type='text' name='username' placeholder='Prihlasovacie meno'>"
                "<input type='password' name='password' placeholder='Heslo'>"
                "<button type='submit'>Prihlásiť</button>"
                "</form></div></main></body></html>"
            )
            return 200, "text/html; charset=utf-8", html, {}

        # NikeSK exact verified live guest DOM
        guest_tickets_html = (
            '<div class="empty-state _guestTicketsEmptyState_mhk1k_104">'
            "<p>Pre zobrazenie tiketov sa prihláste.</p>"
            "<button type='button'>Prihlásiť sa</button>"
            "</div>"
            if path in ("/moje-tikety", "/tikety", "/ucet/tikety")
            else (
                "<div class='card login-wall' data-gate='login'>"
                "<h2>Pre pokračovanie sa prosím prihláste</h2>"
                "<form id='login-form'>"
                "<input type='text' name='username' placeholder='Prihlasovacie meno'>"
                "<input type='password' name='password' placeholder='Heslo'>"
                "<button type='submit'>Prihlásiť sa</button>"
                "</form></div>"
            )
        )
        html = (
            f"<!doctype html><html lang='sk'><head><meta charset='utf-8'>"
            f"<title>Prihlásenie — NikeSK</title>{_base_css()}</head><body>"
            '<header data-atid="header-container">'
            "<div><strong>NikeSK</strong></div>"
            "<div style='display:flex;gap:8px;align-items:center'>"
            '<div data-atid="tiket-header-ico-nonregistered">Tiket (neprihlásený)</div>'
            '<button type="button" data-atid="header-login-button">Prihlásiť sa</button>'
            '<button type="button" data-atid="registracia">Registrovať</button>'
            "</div></header>"
            f"<main>{guest_tickets_html}</main></body></html>"
        )
        return 200, "text/html; charset=utf-8", html, {}

    def _render_header(self, balance_cents: int, cfg: dict[str, Any]) -> str:
        p = self.profile
        bal_text = _format_eur_sk(balance_cents)
        if p.bookmaker == "FortunaSK":
            hidden_pw = (
                '<div class="hidden-login-modal" hidden style="display:none">'
                '<input type="password" name="hidden_modal_password" value="">'
                "</div>"
                if cfg.get("fortuna_hidden_password_modal")
                else ""
            )
            return (
                "<header>"
                f"<div><strong>FortunaSK</strong> &nbsp;"
                f"<a href='{_html.escape(p.match_url)}'>Stávkovanie</a>"
                f"<a href='/user/betslips' aria-label='Tikety' data-test='my-tickets-link'>Tikety</a>"
                f"<a href='/my-account/deposit'>Vklad</a>"
                f"<a href='/my-account/transactions' data-test='transactions-link'>Transakcie</a></div>"
                "<div style='display:flex;gap:12px;align-items:center'>"
                "<div id='uwpLoginTimeCounter' aria-label='Trvanie relácie'>00:05:12</div>"
                "<div id='notification-hub-app'>Notifikácie</div>"
                "<div id='my-account-app' data-logged-in='true'>"
                "<span data-test='user-menu'>pilot_sk</span> &nbsp; "
                f"<strong id='header-balance' data-test='user-balance' "
                f"data-balance-cents='{balance_cents}'>{_html.escape(bal_text)}</strong>"
                "</div>"
                "</div>"
                f"{hidden_pw}"
                "</header>"
            )

        # NikeSK exact verified header container
        return (
            '<header data-atid="header-container">'
            f"<div><strong>NikeSK</strong> &nbsp;"
            f"<a href='{_html.escape(p.match_url)}'>Tipovanie</a>"
            f"<a href='/moje-tikety' data-atid='my-tickets-link'>Moje tikety</a>"
            f"<a href='/moj-ucet/transakcie' data-atid='transactions-link'>Transakcie</a></div>"
            "<div data-atid='header-user' data-logged-in='true'>"
            "<span>pilot_sk</span> &nbsp; "
            f"<strong id='header-balance' data-atid='user-balance' "
            f"data-balance-cents='{balance_cents}'>{_html.escape(bal_text)}</strong>"
            "</div></header>"
        )

    def _route(
        self,
        method: str,
        path: str,
        qs: dict[str, list[str]],
        body_json: dict[str, Any],
    ) -> tuple[int, str, str, dict[str, str]]:
        del qs
        with self._lock:
            cfg = dict(self.cfg)
            balance_cents = self.balance_cents

        # ---------------- API endpoints ----------------
        if method == "POST" and path == "/api/betslip/submit":
            return self._handle_submit_api(body_json)

        if method == "POST" and path == "/api/tickets/storno":
            return self._handle_storno_api(body_json)

        if method == "POST" and path == "/api/state/trigger-auth":
            next_mode = str(body_json.get("auth_mode") or "")
            if next_mode:
                with self._lock:
                    self.cfg["auth_mode"] = next_mode
            return 200, "application/json", json.dumps({"ok": True, "auth_mode": next_mode}), {}

        # ---------------- HTTP status / gate checks ----------------
        if cfg["http_status"] != 200:
            return (
                int(cfg["http_status"]),
                "text/html; charset=utf-8",
                f"<!doctype html><html><body><h1>HTTP {cfg['http_status']}</h1></body></html>",
                {},
            )

        if cfg["auth_mode"] != "logged_in":
            return self._render_gate_page(str(cfg["auth_mode"]), path, cfg)

        # ---------------- Page routes ----------------
        if path in ("/user/betslips", "/moje-tikety", "/moj-ucet/prehlad-tiketov", "/tikety", "/ucet/tikety"):
            return self._render_tickets_page(cfg, balance_cents)

        if path in (
            "/my-account/transactions",
            "/moj-ucet/transakcie",
            "/transakcie",
            "/pohyby",
            "/ucet/transakcie",
            "/historia-transakcii",
        ):
            return self._render_ledger_page(cfg, balance_cents)

        return self._render_match_page(cfg, balance_cents)

    def _handle_submit_api(self, payload: dict[str, Any]) -> tuple[int, str, str, dict[str, str]]:
        with self._lock:
            self.submit_hits += 1
            mode = str(self.cfg["submit_mode"])
            odds = str(payload.get("odds") or self.cfg["odds_initial"])
            stake_raw = payload.get("stake_eur") or payload.get("stake") or "10"
            try:
                stake_dec = Decimal(str(stake_raw).replace(",", "."))
                stake_cents = int((stake_dec * 100).to_integral_value())
            except Exception:
                stake_cents = 1000
            now = time.time()

            if mode == "timeout":
                self.submit_requests.append(
                    {"ts": now, "mode": mode, "payload": payload, "status": 200, "outcome": "pending"}
                )
                return 200, "application/json", json.dumps({"status": "pending"}), {}

            if mode == "dropped_response":
                self.submit_requests.append(
                    {"ts": now, "mode": mode, "payload": payload, "status": 504, "outcome": "dropped"}
                )
                return 504, "application/json", json.dumps({"status": "gateway_timeout"}), {}

            if mode == "reject":
                reason = str(self.cfg["submit_reject_reason"])
                self.submit_requests.append(
                    {"ts": now, "mode": mode, "payload": payload, "status": 200, "outcome": "rejected"}
                )
                return 200, "application/json", json.dumps({"status": "rejected", "reason": reason}), {}

            # Default: accept
            self._ticket_seq += 1
            prefix = "FRT" if self.profile.bookmaker == "FortunaSK" else "NKE"
            ticket_id = f"{prefix}-{self._ticket_seq}"
            win_sec = int(self.cfg["storno_window_seconds"])
            rec = MockTicketRecord(
                ticket_id=ticket_id,
                event_name=str(self.cfg["event_name"]),
                market_name=str(self.cfg["market_name"]),
                selection_name=str(payload.get("selection_name") or self.cfg["selection_name"]),
                selection_id=str(payload.get("selection_id") or self.cfg["selection_id"]),
                odds=odds,
                stake_cents=stake_cents,
                status="open",
                placed_at=now,
                storno_deadline_at=now + win_sec,
            )
            self.tickets[ticket_id] = rec
            self.balance_cents = max(0, self.balance_cents - stake_cents)
            self._ledger_seq += 1
            self.ledger.append(
                MockLedgerEntry(
                    ledger_entry_id=f"LDG-BET-{self._ledger_seq}",
                    ticket_id=ticket_id,
                    amount_cents=-stake_cents,
                    entry_type="bet_placed",
                    description=f"Podanie tiketu {ticket_id}",
                    created_at=now,
                )
            )
            self.submit_requests.append(
                {
                    "ts": now,
                    "mode": mode,
                    "payload": payload,
                    "status": 200,
                    "outcome": "accepted",
                    "ticket_id": ticket_id,
                }
            )
            return (
                200,
                "application/json",
                json.dumps(
                    {
                        "status": "accepted",
                        "ticket_id": ticket_id,
                        "accepted_stake_cents": stake_cents,
                        "accepted_stake_eur": f"{Decimal(stake_cents) / Decimal(100):.2f}",
                        "accepted_odds": odds,
                        "accepted_at": now,
                        "balance_cents": self.balance_cents,
                        "balance_display": _format_eur_sk(self.balance_cents),
                        "storno_deadline_at": rec.storno_deadline_at,
                    }
                ),
                {},
            )

    def _handle_storno_api(self, payload: dict[str, Any]) -> tuple[int, str, str, dict[str, str]]:
        with self._lock:
            self.storno_hits += 1
            mode = str(self.cfg["storno_mode"])
            tid = str(payload.get("ticket_id") or "").strip()
            now = time.time()
            rec = self.tickets.get(tid)

            if rec is None:
                self.storno_requests.append(
                    {"ts": now, "ticket_id": tid, "mode": mode, "outcome": "not_found"}
                )
                return 404, "application/json", json.dumps({"status": "rejected", "reason": "Tiket nenájdený"}), {}

            if mode == "timeout":
                self.storno_requests.append(
                    {"ts": now, "ticket_id": tid, "mode": mode, "outcome": "pending"}
                )
                return 200, "application/json", json.dumps({"status": "pending"}), {}

            if mode in ("reject", "window_expired", "disabled"):
                reason = (
                    "Čas na storno vypršal"
                    if mode == "window_expired"
                    else "Storno tiketu bolo zamietnuté"
                )
                self.storno_requests.append(
                    {"ts": now, "ticket_id": tid, "mode": mode, "outcome": "rejected"}
                )
                return 200, "application/json", json.dumps({"status": "rejected", "reason": reason}), {}

            prefix = "FRT" if self.profile.bookmaker == "FortunaSK" else "NKE"
            cancel_ref = f"STN-{prefix}-{tid}"

            if mode == "balance_delta_only":
                # Balance goes up AND ticket shows cancelled, but NO explicit ledger credit entry!
                rec.status = "cancelled"
                rec.cancellation_ref = cancel_ref
                rec.cancelled_at = now
                self.balance_cents += rec.stake_cents
                self.last_balance_delta_cents = rec.stake_cents
                self.storno_requests.append(
                    {
                        "ts": now,
                        "ticket_id": tid,
                        "mode": mode,
                        "outcome": "balance_delta_only",
                        "cancellation_ref": cancel_ref,
                    }
                )
                return (
                    200,
                    "application/json",
                    json.dumps(
                        {
                            "status": "cancelled",
                            "ticket_id": tid,
                            "cancellation_ref": cancel_ref,
                            "balance_cents": self.balance_cents,
                            "balance_display": _format_eur_sk(self.balance_cents),
                            "balance_delta_cents": rec.stake_cents,
                        }
                    ),
                    {},
                )

            if mode == "missing_cancel_proof":
                # Ledger credit exists, but ticket row stays "open" (missing ticket cancellation proof)
                self._ledger_seq += 1
                ledger_id = f"LDG-REF-{prefix}-{self._ledger_seq}"
                self.balance_cents += rec.stake_cents
                self.ledger.append(
                    MockLedgerEntry(
                        ledger_entry_id=ledger_id,
                        ticket_id=tid,
                        amount_cents=rec.stake_cents,
                        entry_type="storno_refund",
                        description=f"Storno tiketu {tid} — vrátenie vkladu",
                        created_at=now,
                    )
                )
                self.storno_requests.append(
                    {
                        "ts": now,
                        "ticket_id": tid,
                        "mode": mode,
                        "outcome": "missing_cancel_proof",
                        "ledger_entry_id": ledger_id,
                    }
                )
                return (
                    200,
                    "application/json",
                    json.dumps(
                        {
                            "status": "open",
                            "ticket_id": tid,
                            "balance_cents": self.balance_cents,
                            "balance_display": _format_eur_sk(self.balance_cents),
                        }
                    ),
                    {},
                )

            if mode == "partial_refund":
                # P0-2 regression: ticket cancelled + ledger credit exists, but refunded cents
                # is strictly LESS than ticket stake (e.g. 400c refunded on a 500c ticket)!
                partial_cents = int(self.cfg.get("partial_refund_cents") or 400)
                rec.status = "cancelled"
                rec.cancellation_ref = cancel_ref
                rec.cancelled_at = now
                self.balance_cents += partial_cents
                self._ledger_seq += 1
                ledger_id = f"LDG-REF-{prefix}-{self._ledger_seq}"
                self.ledger.append(
                    MockLedgerEntry(
                        ledger_entry_id=ledger_id,
                        ticket_id=tid,
                        amount_cents=partial_cents,
                        entry_type="storno_refund",
                        description=f"Čiastočné vrátenie tiketu {tid}",
                        created_at=now,
                    )
                )
                self.storno_requests.append(
                    {
                        "ts": now,
                        "ticket_id": tid,
                        "mode": mode,
                        "outcome": "partial_refund",
                        "cancellation_ref": cancel_ref,
                        "ledger_entry_id": ledger_id,
                        "refunded_cents": partial_cents,
                    }
                )
                return (
                    200,
                    "application/json",
                    json.dumps(
                        {
                            "status": "cancelled",
                            "ticket_id": tid,
                            "cancellation_ref": cancel_ref,
                            "ledger_entry_id": ledger_id,
                            "refunded_cents": partial_cents,
                            "balance_cents": self.balance_cents,
                            "balance_display": _format_eur_sk(self.balance_cents),
                        }
                    ),
                    {},
                )

            # Default: full dual-proof storno acceptance
            rec.status = "cancelled"
            rec.cancellation_ref = cancel_ref
            rec.cancelled_at = now
            self.balance_cents += rec.stake_cents
            self._ledger_seq += 1
            ledger_id = f"LDG-REF-{prefix}-{self._ledger_seq}"
            self.ledger.append(
                MockLedgerEntry(
                    ledger_entry_id=ledger_id,
                    ticket_id=tid,
                    amount_cents=rec.stake_cents,
                    entry_type="storno_refund",
                    description=f"Storno tiketu {tid} — vrátenie vkladu",
                    created_at=now,
                )
            )
            self.storno_requests.append(
                {
                    "ts": now,
                    "ticket_id": tid,
                    "mode": mode,
                    "outcome": "cancelled",
                    "cancellation_ref": cancel_ref,
                    "ledger_entry_id": ledger_id,
                }
            )
            return (
                200,
                "application/json",
                json.dumps(
                    {
                        "status": "cancelled",
                        "ticket_id": tid,
                        "cancellation_ref": cancel_ref,
                        "ledger_entry_id": ledger_id,
                        "refunded_cents": rec.stake_cents,
                        "balance_cents": self.balance_cents,
                        "balance_display": _format_eur_sk(self.balance_cents),
                    }
                ),
                {},
            )

    def _render_match_page(
        self, cfg: dict[str, Any], balance_cents: int
    ) -> tuple[int, str, str, dict[str, str]]:
        p = self.profile
        a = p.attr_name
        sel_id = str(cfg["selection_id"])
        sel_name = str(cfg["selection_name"])
        other_id = str(cfg["other_selection_id"])
        other_name = str(cfg["other_selection_name"])
        event_name = str(cfg["event_name"])
        market_name = str(cfg["market_name"])
        market_id = str(cfg["market_id"])
        odds_init = str(cfg["odds_initial"])
        odds_other = str(cfg["odds_other"])

        disabled_attr = ' aria-disabled="true" disabled' if cfg["selection_suspended"] else ""
        is_nike = p.bookmaker == "NikeSK"

        def _make_selection_el(sid: str, sname: str, odds: str, *, is_target: bool) -> str:
            if is_nike:
                if is_target and cfg["selection_suspended"]:
                    return (
                        f'<a href="#" class="odds-btn" data-atid="n1-bet-box-locked" '
                        f'data-selection-id="{_html.escape(sid)}" '
                        f'data-selection-name="{_html.escape(sname)}" '
                        f'data-odds="{_html.escape(odds)}" aria-disabled="true">'
                        f'<span class="bet-left" title="{_html.escape(sname)}">{_html.escape(sname)}</span>'
                        f'<span data-atid="n1-bet-odd">{_html.escape(odds)}</span>'
                        "</a>"
                    )
                return (
                    f'<a href="#" class="odds-btn" data-atid="n1-bet-box" '
                    f'data-selection-id="{_html.escape(sid)}" '
                    f'data-market="{_html.escape(market_name)}" '
                    f'data-selection-name="{_html.escape(sname)}" '
                    f'data-odds="{_html.escape(odds)}">'
                    f'<span class="bet-left" title="{_html.escape(sname)}">{_html.escape(sname)}</span>'
                    f'<span data-atid="n1-bet-odd">{_html.escape(odds)}</span>'
                    "</a>"
                )
            dis = disabled_attr if is_target else ""
            outcome_json = _html.escape(
                json.dumps(
                    {
                        "id": sid,
                        "marketId": market_id,
                        "name": sname,
                        "longName": sname,
                        "odds": float(odds),
                        "displayType": "SUSPENDED" if (is_target and cfg["selection_suspended"]) else "OPEN",
                    }
                )
            )
            return (
                f'<button type="button" class="odds-button" data-test="odds-button" '
                f'data-id="{_html.escape(sid)}" data-selection-id="{_html.escape(sid)}" '
                f'data-market="{_html.escape(market_name)}" '
                f'data-selection-name="{_html.escape(sname)}" '
                f'data-odds="{_html.escape(odds)}" '
                f'aria-label="{_html.escape(sname)}: {_html.escape(odds)}" '
                f'data-outcome="{outcome_json}"{dis}>'
                f'<span class="odds-button__name">{_html.escape(sname)}</span>'
                f'<span class="odds-button__value">'
                f'<span class="odds-button__value-current">{_html.escape(odds)}</span>'
                "</span>"
                "</button>"
            )

        sel_buttons_html = _make_selection_el(sel_id, sel_name, odds_init, is_target=True)
        if cfg["duplicate_selection"]:
            sel_buttons_html += _make_selection_el(sel_id, sel_name, odds_init, is_target=True)
        sel_buttons_html += _make_selection_el(other_id, other_name, odds_other, is_target=False)

        if is_nike:
            offer_section_html = (
                f'<div data-atid="bet-group-view" data-match-id="12345" '
                f'data-participants="{_html.escape(event_name)}" '
                f'data-tournament="{_html.escape(str(cfg["competition"]))}">'
                f'<div data-atid="bets-opponents">{_html.escape(event_name)}</div>'
                '<div data-atid="bet-info-time">20:00</div>'
                f'<div data-game-state="PREMATCH" data-market="{_html.escape(market_name)}" '
                f'title="Futbal | Slovensko | {_html.escape(str(cfg["competition"]))} | '
                f'{_html.escape(event_name.replace(" - ", " vs "))}&#10;{_html.escape(market_name)} '
                f'| PREMATCH | Bet ID: {_html.escape(market_id)}">'
                f'<h2>{_html.escape(market_name)}</h2>'
                f'<div class="offer-grid">{sel_buttons_html}</div>'
                "</div></div>"
            )
        else:
            offer_section_html = (
                f'<section data-test="market-group" data-market="{_html.escape(market_name)}">'
                f"<h2>{_html.escape(market_name)}</h2>"
                f'<div class="offer-grid">{sel_buttons_html}</div>'
                "</section>"
            )

        remove_html = (
            f'<button type="button" {a}="{p.betslip_remove_attr}" aria-label="Odstrániť tip" '
            'style="width:32px;height:32px"></button>'
            if is_nike else
            f'<div {a}="{p.betslip_remove_attr}" class="betslip-leg__close" style="width:32px;height:32px">'
            '<svg class="f-icon-s" width="32" height="32"><defs><path id="cross" d="M6 6L26 26M6 26L26 6" '
            'stroke="currentColor" stroke-width="4"/></defs><use href="#cross"/></svg></div>'
        )
        pre_leg_html = ""
        empty_style = ""
        initial_count = "0"
        if cfg["pre_existing_betslip_leg"]:
            empty_style = ' style="display:none"'
            initial_count = "1"
            pre_leg_html = (
                f'<div {a}="{p.betslip_leg_attr}" data-selection-id="stale-foreign-leg">'
                f'<div {a}="{p.betslip_match_attr}">Gamma - Delta</div>'
                f'<div {a}="{p.betslip_selection_attr}">Stale Selection</div>'
                f'<div {a}="{p.betslip_odds_attr}">1.85</div>'
                f'{remove_html}'
                "</div>"
            )

        cap_html = ""
        if cfg["max_stake_cap_eur"] is not None:
            cap_val = int(cfg["max_stake_cap_eur"])
            cap_html = (
                f'<div class="banner-warn" {a}="{p.stake_cap_banner_attr}" '
                f'data-stake-cap="{cap_val}.00">'
                f"Maximálny vklad pre tento tip je {cap_val},00 €"
                "</div>"
            )

        submit_disabled_attr = ' disabled aria-disabled="true"' if cfg["submit_disabled"] else ""

        if is_nike:
            betslip_top_html = (
                '<div style="display:flex;justify-content:space-between;align-items:center">'
                '<button type="button" data-atid="tiket-tab-right-column">Tiket</button>'
                f'<span data-atid="te-slip-count" id="betslip-count-badge">{initial_count}</span>'
                "</div>"
            )
            empty_box_html = (
                f'<div id="betslip-empty-box" class="te-empty" data-atid="te-empty"{empty_style}>'
                f'<span class="te-empty-text">{_html.escape(p.betslip_empty_text)}</span></div>'
            )
            submit_btn_html = (
                '<div id="TeStickySubmit" class="ticket-editor-sticky">'
                f'<button type="button" class="submit-btn" data-atid="te-submit"{submit_disabled_attr}>'
                f"{_html.escape(p.betslip_submit_label)}</button>"
                "</div>"
            )
        else:
            betslip_top_html = (
                '<div style="display:flex;justify-content:space-between;align-items:center">'
                '<span data-test="betslip-slot-selector-0">Tiket 1</span>'
                f'<span data-test="betslip-count" id="betslip-count-badge">{initial_count}</span>'
                '<button type="button" data-test="betslip-clear-open-button" aria-label="Odstrániť tiket?">Vymazať</button>'
                "</div>"
            )
            empty_box_html = (
                f'<div id="betslip-empty-box" class="betslip-empty" data-test="betslip-empty"{empty_style}>'
                f"{_html.escape(p.betslip_empty_text)}</div>"
            )
            submit_btn_html = (
                f'<button type="button" class="submit-btn" data-test="betslip-submit"{submit_disabled_attr}>'
                f"{_html.escape(p.betslip_submit_label)}</button>"
            )

        js_cfg = json.dumps(
            {
                "attr": a,
                "bookmaker": p.bookmaker,
                "eventName": event_name.replace(" - ", "vs") if is_nike else event_name,
                "marketName": market_name,
                "marketId": market_id,
                "competition": cfg["competition"],
                "removeHtml": remove_html,
                "betslipLegAttr": p.betslip_leg_attr,
                "betslipMatchAttr": p.betslip_match_attr,
                "betslipSelectionAttr": p.betslip_selection_attr,
                "betslipOddsAttr": p.betslip_odds_attr,
                "betslipRemoveAttr": p.betslip_remove_attr,
                "betslipStakeInputAttr": p.betslip_stake_input_attr,
                "betslipPayoutAttr": p.betslip_payout_attr,
                "betslipSubmitAttr": p.betslip_submit_attr,
                "submitErrorAttr": p.submit_error_attr,
                "ticketReceiptAttr": p.ticket_receipt_attr,
                "oddsAfterSelect": cfg["odds_after_select"],
                "oddsDropOnStake": cfg["odds_drop_on_stake"],
                "stakeCapRewriteEur": cfg["stake_cap_rewrite_eur"],
                "authModeAfterSelect": cfg["auth_mode_after_select"],
                "submitDisabled": bool(cfg["submit_disabled"]),
            }
        )

        script = f"""
        <script>
        (() => {{
          const CFG = {js_cfg};
          window.__phasebMock = {{
            selectionClicks: 0,
            stakeInputs: 0,
            submitClicks: 0,
            stornoClicks: 0,
          }};
          let activeLeg = null;

          // Only the original, unchanged Fortuna remove icon belongs to the mock.
          function trackRemoveIcon() {{
            const button = document.querySelector('#betslip-legs-host [data-test="betslip-leg-remove-button"]');
            const icon = button?.querySelector(':scope > svg');
            const original = button?.outerHTML;
            window.__phasebMock.isRemoveIcon = el =>
              el === icon && el.parentElement === button && button.outerHTML === original;
          }}
          trackRemoveIcon();

          function fmtEur(num) {{
            return Number(num).toFixed(2).replace('.', ',') + ' €';
          }}

          function updatePayout() {{
            const inp = document.querySelector('input[' + CFG.attr + '="' + CFG.betslipStakeInputAttr + '"]');
            const out = document.querySelector('[' + CFG.attr + '="' + CFG.betslipPayoutAttr + '"]');
            if (!inp || !out || !activeLeg) return;
            const stake = Number(String(inp.value || '').replace(',', '.'));
            const odds = Number(String(activeLeg.odds).replace(',', '.'));
            if (Number.isFinite(stake) && stake > 0 && Number.isFinite(odds) && odds > 1) {{
              out.textContent = fmtEur(stake * odds);
            }} else {{
              out.textContent = '0,00 €';
            }}
          }}

          function renderSlip(leg) {{
            activeLeg = leg;
            const emptyEl = document.getElementById('betslip-empty-box');
            if (emptyEl) emptyEl.style.display = 'none';
            const badge = document.getElementById('betslip-count-badge');
            if (badge) badge.textContent = '1';
            const nike = CFG.bookmaker === 'NikeSK';
            const row = document.createElement('div');
            row.setAttribute(CFG.attr, CFG.betslipLegAttr);
            row.dataset.selectionId = leg.selectionId;
            if (nike) {{
              row.id = 'te-pick-simple-' + CFG.marketId + '-' + leg.selectionId;
              row.dataset.marketId = CFG.marketId;
            }}
            function line(text, attr) {{
              const el = document.createElement('div');
              if (attr) el.setAttribute(CFG.attr, attr);
              el.textContent = text;
              row.append(el);
              return el;
            }}
            if (!nike) line('Št 29. 02. 2024 23:59');
            line(CFG.eventName, CFG.betslipMatchAttr);
            line(CFG.marketName + (nike ? '' : ' : ') + leg.selectionName, CFG.betslipSelectionAttr);
            const odds = line(leg.odds, CFG.betslipOddsAttr);
            odds.id = 'active-slip-odds';
            odds.dataset.odds = leg.odds;
            if (!nike) line('Futbal / ' + CFG.competition);
            row.insertAdjacentHTML('beforeend', CFG.removeHtml);
            document.getElementById('betslip-legs-host').replaceChildren(row);
            trackRemoveIcon();
            const controls = document.getElementById('betslip-controls');
            controls.style.display = 'block';
            updatePayout();
          }}

          function clearSlip() {{
            activeLeg = null;
            document.getElementById('betslip-legs-host').replaceChildren();
            trackRemoveIcon();
            document.getElementById('betslip-empty-box').style.display = '';
            document.getElementById('betslip-count-badge').textContent = '0';
            document.getElementById('betslip-controls').style.display = 'none';
            stakeInput.value = '';
            document.querySelectorAll('.odds-button,.odds-btn').forEach(el => el.removeAttribute('aria-pressed'));
          }}
          document.querySelector('[data-test="betslip-clear-open-button"]')?.addEventListener('click', clearSlip);
          document.getElementById('betslip-legs-host').addEventListener('click', e => {{
            if (e.target.closest('[' + CFG.attr + '="' + CFG.betslipRemoveAttr + '"]')) clearSlip();
          }});

          for (const el of document.querySelectorAll('.odds-button, .odds-btn')) {{
            el.addEventListener('click', (e) => {{
              e.preventDefault();
              if (el.getAttribute('aria-disabled') === 'true' || el.disabled) return;
              window.__phasebMock.selectionClicks += 1;
              el.setAttribute('aria-pressed', 'true');
              const shownOdds = CFG.oddsAfterSelect != null ? String(CFG.oddsAfterSelect) : String(el.dataset.odds);
              renderSlip({{
                selectionId: el.dataset.selectionId || '',
                selectionName: el.dataset.selectionName || '',
                odds: shownOdds,
              }});
              if (CFG.authModeAfterSelect) {{
                fetch('/api/state/trigger-auth', {{
                  method: 'POST',
                  headers: {{'Content-Type': 'application/json'}},
                  body: JSON.stringify({{auth_mode: CFG.authModeAfterSelect}}),
                }}).catch(() => {{}});
              }}
            }});
          }}

          const stakeInput = document.querySelector('input[' + CFG.attr + '="' + CFG.betslipStakeInputAttr + '"]');
          if (stakeInput) {{
            const onStake = () => {{
              window.__phasebMock.stakeInputs += 1;
              if (CFG.stakeCapRewriteEur != null && String(stakeInput.value) !== String(CFG.stakeCapRewriteEur)) {{
                stakeInput.value = String(CFG.stakeCapRewriteEur);
              }}
              const stakeBtn = document.querySelector('button[' + CFG.attr + '="' + CFG.betslipSubmitAttr + '"]');
              if (stakeBtn) stakeBtn.textContent = 'Staviť ' + stakeInput.value + ' €';
              if (CFG.oddsDropOnStake != null && activeLeg) {{
                activeLeg.odds = String(CFG.oddsDropOnStake);
                const oddsEl = document.getElementById('active-slip-odds');
                if (oddsEl) {{
                  oddsEl.textContent = activeLeg.odds;
                  oddsEl.setAttribute('data-odds', activeLeg.odds);
                }}
              }}
              updatePayout();
            }};
            stakeInput.addEventListener('input', onStake);
            stakeInput.addEventListener('change', onStake);
          }}

          const submitBtn = document.querySelector('button[' + CFG.attr + '="' + CFG.betslipSubmitAttr + '"]');
          if (submitBtn) {{
            submitBtn.addEventListener('click', async () => {{
              if (submitBtn.disabled || submitBtn.getAttribute('aria-disabled') === 'true') return;
              window.__phasebMock.submitClicks += 1;
              const statusBox = document.getElementById('submit-status-box');
              statusBox.innerHTML = '<div class="banner-warn" data-submit-pending="true">Spracováva sa tiket...</div>';
              const stakeVal = stakeInput ? stakeInput.value : '';
              try {{
                const resp = await fetch('/api/betslip/submit', {{
                  method: 'POST',
                  headers: {{'Content-Type': 'application/json'}},
                  body: JSON.stringify({{
                    selection_id: activeLeg ? activeLeg.selectionId : '',
                    selection_name: activeLeg ? activeLeg.selectionName : '',
                    odds: activeLeg ? activeLeg.odds : '',
                    stake_eur: stakeVal,
                  }}),
                }});
                if (!resp.ok) {{
                  statusBox.innerHTML =
                    '<div class="banner-warn" data-submit-ambiguous="true">' +
                    'Spojenie bolo prerušené (HTTP ' + resp.status + ') — overte stav tiketu v sekcii Moje tikety' +
                    '</div>';
                  return;
                }}
                const data = await resp.json();
                if (data.status === 'pending') {{
                  // Keep pending spinner indefinitely -> receipt timeout -> UNCERTAIN
                  return;
                }}
                if (data.status === 'rejected') {{
                  statusBox.innerHTML =
                    '<div class="banner-err" role="alert" data-error="true" data-submit-rejected="true" ' +
                    CFG.attr + '="' + CFG.submitErrorAttr + '">' +
                    (data.reason || 'Tiket zamietnutý') +
                    '</div>';
                  return;
                }}
                if (data.status === 'accepted') {{
                  const balEl = document.getElementById('header-balance');
                  if (balEl && data.balance_display) {{
                    balEl.textContent = data.balance_display;
                    balEl.setAttribute('data-balance-cents', String(data.balance_cents));
                  }}
                  statusBox.innerHTML = '';
                  const modalHost = document.getElementById('receipt-modal-host');
                  modalHost.innerHTML =
                    '<div class="modal-backdrop"><div class="modal-box" ' +
                    CFG.attr + '="' + CFG.ticketReceiptAttr + '" data-ticket-receipt="true" ' +
                    'data-ticket-id="' + data.ticket_id + '" data-ticket-status="accepted" ' +
                    'data-stake-cents="' + data.accepted_stake_cents + '" data-odds="' + data.accepted_odds + '">' +
                      '<h3>Tiket prijatý</h3>' +
                      '<div>Číslo tiketu: <strong data-field="ticket-id" ' + CFG.attr + '="ticket-id">' + data.ticket_id + '</strong></div>' +
                      '<div>Stav: <span data-field="status" ' + CFG.attr + '="ticket-status">Prijatý</span></div>' +
                      '<div>Vklad: <span data-field="stake" ' + CFG.attr + '="ticket-stake">' + fmtEur(Number(data.accepted_stake_eur)) + '</span></div>' +
                      '<div>Kurz: <span data-field="odds" ' + CFG.attr + '="ticket-odds">' + data.accepted_odds + '</span></div>' +
                    '</div></div>';
                }}
              }} catch (err) {{
                statusBox.innerHTML =
                  '<div class="banner-warn" data-submit-ambiguous="true">Chyba siete pri odosielaní tiketu</div>';
              }}
            }});
          }}
        }})();
        </script>
        """

        accept_odds_change_html = (
            '<div class="betslip-options" style="margin-top:8px;font-size:12px">'
            '<label><input type="checkbox" checked> Prijať zmenu kurzu</label>'
            "</div>"
            if cfg.get("static_accept_odds_change_checkbox")
            else ""
        )

        html = (
            f"<!doctype html><html lang='sk'><head><meta charset='utf-8'>"
            f"<title>{_html.escape(event_name)} — {_html.escape(p.bookmaker)}</title>{_base_css()}</head><body>"
            f"{self._render_header(balance_cents, cfg)}"
            "<div class='layout'>"
            "<main class='card'>"
            f"<div class='competition'>{_html.escape(str(cfg['competition']))}</div>"
            f"<h1>{_html.escape(event_name)}</h1>"
            f"{offer_section_html}"
            f"{self._secret_canary_html(cfg)}"
            "</main>"
            f"<aside class='card' {a}='{p.betslip_wrapper_attr}'>"
            f"{betslip_top_html}"
            f"{empty_box_html}"
            f"<div id='betslip-legs-host'>{pre_leg_html}</div>"
            f"{cap_html}"
            "<div id='betslip-controls' style='display:none'>"
            "<label>Vklad (€): "
            f"<input type='text' class='stake-input' {a}='{p.betslip_stake_input_attr}' value=''>"
            "</label>"
            f"<div style='margin-top:8px'>Možná výhra: <strong {a}='{p.betslip_payout_attr}'>0,00 €</strong></div>"
            f"{accept_odds_change_html}"
            f"{submit_btn_html}"
            "</div>"
            "<div id='submit-status-box'></div>"
            f"{self._secret_canary_html(cfg)}"
            "</aside>"
            "</div>"
            "<div id='receipt-modal-host'></div>"
            f"{script}</body></html>"
        )
        return 200, "text/html; charset=utf-8", html, {}

    def _render_tickets_page(
        self, cfg: dict[str, Any], balance_cents: int
    ) -> tuple[int, str, str, dict[str, str]]:
        p = self.profile
        a = p.attr_name
        is_fortuna = p.bookmaker == "FortunaSK"
        storno_mode = str(cfg["storno_mode"])
        with self._lock:
            tickets = list(self.tickets.values())

        rows_html: list[str] = []
        for t in tickets:
            status_label = "Stornovaný" if t.status == "cancelled" else "Otvorený"
            countdown_text = "00:00" if storno_mode == "window_expired" else "04:50"
            cancel_ref_html = (
                f'<span data-field="cancellation-ref" data-cancellation-ref="{_html.escape(t.cancellation_ref)}" '
                f'{a}="cancellation-ref">{_html.escape(t.cancellation_ref)}</span>'
                if t.cancellation_ref
                else ""
            )
            if t.status == "cancelled":
                action_html = '<span class="banner-ok">Tiket bol stornovaný</span>'
            elif storno_mode == "window_expired":
                action_html = (
                    f'<span {a}="{p.storno_countdown_attr}">00:00</span> '
                    f'<span class="banner-err" {a}="{p.storno_error_attr}" data-storno-expired="true">'
                    "Čas na storno vypršal</span>"
                )
            elif storno_mode == "disabled":
                action_html = (
                    f'<span {a}="{p.storno_countdown_attr}">{countdown_text}</span> '
                    f'<button type="button" class="storno-btn" {a}="{p.storno_button_attr}" '
                    f'data-storno-ticket-id="{_html.escape(t.ticket_id)}" disabled aria-disabled="true">'
                    "Stornovať</button>"
                )
            else:
                action_html = (
                    f'<span {a}="{p.storno_countdown_attr}">{countdown_text}</span> '
                    f'<button type="button" class="storno-btn" {a}="{p.storno_button_attr}" '
                    f'data-storno-ticket-id="{_html.escape(t.ticket_id)}">Stornovať</button>'
                )

            stake_frag = (
                ""
                if cfg.get("omit_ticket_stake_dom")
                else f' · Vklad: <span data-field="stake" {a}="ticket-stake">{_html.escape(_format_eur_sk(t.stake_cents))}</span>'
            )
            rows_html.append(
                f'<div class="row-item" {a}="{p.open_ticket_row_attr}" '
                f'data-ticket-id="{_html.escape(t.ticket_id)}" data-status="{_html.escape(t.status)}">'
                "<div>"
                f'<div>Tiket: <strong data-field="ticket-id" {a}="ticket-id">{_html.escape(t.ticket_id)}</strong></div>'
                f'<div data-field="match" {a}="ticket-match">{_html.escape(t.event_name)}</div>'
                f'<div data-field="selection" {a}="ticket-selection">{_html.escape(t.selection_name)}</div>'
                f'<div>Kurz: <span data-field="odds" {a}="ticket-odds">{_html.escape(t.odds)}</span>{stake_frag}</div>'
                f'<div>Stav: <strong data-field="status" {a}="ticket-status">{status_label}</strong> {cancel_ref_html}</div>'
                "</div>"
                f'<div class="ticket-actions">{action_html}</div>'
                "</div>"
            )

        if is_fortuna:
            empty_markup = (
                '<div data-test="betslip-history-overview_no-tickets">Nenašli sme žiadne tikety</div>'
            )
            tickets_wrapper_html = (
                '<mfe-wc id="betslip-history-overview-app">'
                '<div class="betslip-history-overview-root"><div class="betslip-history-overview">'
                '<div data-test="betslip-history-filter-actions" class="tabs-bar">'
                '<button type="button" data-test="bho-filter-layout_trigger-open-btn">Filter</button>'
                '<span class="chip">Čakajúci</span>'
                "</div>"
                '<div id="storno-status-box"></div>'
                '<div id="betslip-history-detail-wrapper">'
                f"<div id='tickets-list'>{''.join(rows_html) or empty_markup}</div>"
                "</div>"
                "</div></div></mfe-wc>"
            )
        else:
            tickets_wrapper_html = (
                '<div class="tabs-bar">'
                '<button type="button" data-atid="nav-my-tickets-btn-all">Všetky</button>'
                '<button type="button" data-atid="nav-my-tickets-btn-onsale">Na predaj</button>'
                '<button type="button" data-atid="nav-my-tickets-btn-prematch">Kurzy</button>'
                '<button type="button" data-atid="nav-my-tickets-btn-ticket-check">Kontrola tiketu</button>'
                "</div>"
                '<div id="storno-status-box"></div>'
                f"<div id='tickets-list'>{''.join(rows_html) or '<p>Žiadne tikety</p>'}</div>"
            )

        js_cfg = json.dumps(
            {
                "attr": a,
                "stornoButtonAttr": p.storno_button_attr,
                "stornoConfirmAttr": p.storno_confirm_attr,
                "stornoErrorAttr": p.storno_error_attr,
                "openTicketRowAttr": p.open_ticket_row_attr,
            }
        )
        script = f"""
        <script>
        (() => {{
          const CFG = {js_cfg};
          window.__phasebMock = {{ stornoClicks: 0, stornoConfirmClicks: 0 }};

          function openConfirmModal(ticketId) {{
            const host = document.getElementById('storno-modal-host');
            host.innerHTML =
              '<div class="modal-backdrop"><div class="modal-box" role="dialog" aria-modal="true" data-storno-modal="true">' +
                '<h3>Potvrdenie storna</h3>' +
                '<p>Naozaj chcete stornovať tiket <strong>' + ticketId + '</strong>?</p>' +
                '<button type="button" class="confirm-btn" ' + CFG.attr + '="' + CFG.stornoConfirmAttr + '" data-confirm-ticket="' + ticketId + '">Potvrdiť storno</button>' +
              '</div></div>';
            const btn = host.querySelector('button[' + CFG.attr + '="' + CFG.stornoConfirmAttr + '"]');
            btn.addEventListener('click', async () => {{
              window.__phasebMock.stornoConfirmClicks += 1;
              btn.disabled = true;
              const statusBox = document.getElementById('storno-status-box');
              statusBox.innerHTML = '<div class="banner-warn" data-storno-pending="true">Spracováva sa storno...</div>';
              try {{
                const resp = await fetch('/api/tickets/storno', {{
                  method: 'POST',
                  headers: {{'Content-Type': 'application/json'}},
                  body: JSON.stringify({{ticket_id: ticketId}}),
                }});
                const data = await resp.json();
                if (data.status === 'pending') {{
                  return;
                }}
                host.innerHTML = '';
                if (data.status === 'rejected') {{
                  statusBox.innerHTML =
                    '<div class="banner-err" role="alert" data-error="true" data-storno-rejected="true" ' +
                    CFG.attr + '="' + CFG.stornoErrorAttr + '">' +
                    (data.reason || 'Storno zamietnuté') + '</div>';
                  return;
                }}
                const balEl = document.getElementById('header-balance');
                if (balEl && data.balance_display) {{
                  balEl.textContent = data.balance_display;
                  balEl.setAttribute('data-balance-cents', String(data.balance_cents));
                }}
                if (data.status === 'cancelled') {{
                  const row = document.querySelector('[' + CFG.attr + '="' + CFG.openTicketRowAttr + '"][data-ticket-id="' + ticketId + '"]');
                  if (row) {{
                    row.setAttribute('data-status', 'cancelled');
                    const st = row.querySelector('[data-field="status"]');
                    if (st) st.textContent = 'Stornovaný';
                    if (data.cancellation_ref) {{
                      row.setAttribute('data-cancellation-ref', data.cancellation_ref);
                      const refEl = document.createElement('span');
                      refEl.setAttribute('data-field', 'cancellation-ref');
                      refEl.setAttribute('data-cancellation-ref', data.cancellation_ref);
                      refEl.setAttribute(CFG.attr, 'cancellation-ref');
                      refEl.textContent = ' ' + data.cancellation_ref;
                      if (st && st.parentElement) st.parentElement.appendChild(refEl);
                    }}
                    const actions = row.querySelector('.ticket-actions');
                    if (actions) actions.innerHTML = '<span class="banner-ok">Tiket bol stornovaný</span>';
                  }}
                  statusBox.innerHTML =
                    '<div class="banner-ok" data-storno-confirmed="true">Tiket ' + ticketId + ' stornovaný (' + (data.cancellation_ref || '') + ')</div>';
                }} else {{
                  statusBox.innerHTML =
                    '<div class="banner-warn" data-storno-ambiguous="true">Stav tiketu zostal nezmenený</div>';
                }}
              }} catch (err) {{
                statusBox.innerHTML =
                  '<div class="banner-warn" data-storno-ambiguous="true">Chyba siete pri storne</div>';
              }}
            }});
          }}

          for (const btn of document.querySelectorAll('button[' + CFG.attr + '="' + CFG.stornoButtonAttr + '"]')) {{
            btn.addEventListener('click', () => {{
              if (btn.disabled || btn.getAttribute('aria-disabled') === 'true') return;
              window.__phasebMock.stornoClicks += 1;
              openConfirmModal(btn.dataset.stornoTicketId || '');
            }});
          }}
        }})();
        </script>
        """

        html = (
            f"<!doctype html><html lang='sk'><head><meta charset='utf-8'>"
            f"<title>Moje tikety — {_html.escape(p.bookmaker)}</title>{_base_css()}</head><body>"
            f"{self._render_header(balance_cents, cfg)}"
            "<main class='card'>"
            "<h1>Moje tikety</h1>"
            f"{tickets_wrapper_html}"
            f"{self._secret_canary_html(cfg)}"
            "</main>"
            "<div id='storno-modal-host'></div>"
            f"{script}</body></html>"
        )
        return 200, "text/html; charset=utf-8", html, {}

    def _render_ledger_page(
        self, cfg: dict[str, Any], balance_cents: int
    ) -> tuple[int, str, str, dict[str, str]]:
        p = self.profile
        a = p.attr_name
        with self._lock:
            entries = list(self.ledger)
            delta_cents = self.last_balance_delta_cents

        rows_html: list[str] = []
        for entry in entries:
            is_refund = entry.entry_type == "storno_refund" and entry.amount_cents > 0
            sign = "+" if entry.amount_cents > 0 else "-"
            amt_str = f"{sign}{_format_eur_sk(abs(entry.amount_cents))}"
            if is_refund:
                rows_html.append(
                    f'<div class="row-item" {a}="{p.ledger_credit_row_attr}" '
                    f'data-ledger-entry-id="{_html.escape(entry.ledger_entry_id)}" '
                    f'data-ticket-id="{_html.escape(entry.ticket_id)}" '
                    f'data-refunded-cents="{entry.amount_cents}" '
                    f'data-entry-type="storno_refund">'
                    "<div>"
                    f'<span data-field="ledger-entry-id" {a}="ledger-entry-id">{_html.escape(entry.ledger_entry_id)}</span> · '
                    f'<span data-field="ticket-id" {a}="ledger-ticket-id">{_html.escape(entry.ticket_id)}</span> · '
                    f'<span data-field="description" {a}="ledger-description">{_html.escape(entry.description)}</span>'
                    "</div>"
                    f'<strong data-field="amount" {a}="ledger-amount">{_html.escape(amt_str)}</strong>'
                    "</div>"
                )
            else:
                rows_html.append(
                    f'<div class="row-item" data-ledger-debit="true" '
                    f'data-debit-entry-id="{_html.escape(entry.ledger_entry_id)}" '
                    f'data-entry-type="bet_placed">'
                    "<div>"
                    f'<span>{_html.escape(entry.ledger_entry_id)}</span> · '
                    f'<span>{_html.escape(entry.ticket_id)}</span> · '
                    f'<span>{_html.escape(entry.description)}</span>'
                    "</div>"
                    f'<strong>{_html.escape(amt_str)}</strong>'
                    "</div>"
                )

        delta_banner = ""
        if delta_cents is not None:
            delta_banner = (
                f'<div class="banner-warn balance-delta" data-balance-delta-cents="{delta_cents}" '
                f'data-field="balance-delta">Zmena zostatku: +{_html.escape(_format_eur_sk(delta_cents))}</div>'
            )

        html = (
            f"<!doctype html><html lang='sk'><head><meta charset='utf-8'>"
            f"<title>Transakcie — {_html.escape(p.bookmaker)}</title>{_base_css()}</head><body>"
            f"{self._render_header(balance_cents, cfg)}"
            "<main class='card'>"
            "<h1>História transakcií</h1>"
            f"{delta_banner}"
            f"<div id='ledger-list'>{''.join(rows_html) or '<p>Žiadne transakcie</p>'}</div>"
            f"{self._secret_canary_html(cfg)}"
            "</main></body></html>"
        )
        return 200, "text/html; charset=utf-8", html, {}


class _FortunaSessionApiServer:
    """Tiny local mock for ``api.ifortuna.sk`` session probe (200 logged in / 401 guest)."""

    def __init__(self, fortuna: MockBookmakerSiteServer) -> None:
        self._fortuna = fortuna

        owner = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                with owner._fortuna._lock:
                    logged_in = owner._fortuna.cfg.get("auth_mode") == "logged_in"
                status = 200 if logged_in else 401
                body = json.dumps({"authenticated": logged_in}).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.daemon_threads = True
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
            name="phaseb-mock-fortuna-api",
        )
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)


class PhaseBFNMockCluster:
    """Owns local ``127.0.0.1:0`` mock HTTP servers for FortunaSK and NikeSK."""

    def __init__(
        self,
        *,
        fortuna_profile: BookmakerDomProfile = FORTUNA_DOM_PROFILE,
        nike_profile: BookmakerDomProfile = NIKE_DOM_PROFILE,
    ) -> None:
        self.fortuna = MockBookmakerSiteServer(fortuna_profile)
        self.nike = MockBookmakerSiteServer(nike_profile)
        self.fortuna_api = _FortunaSessionApiServer(self.fortuna)
        self.host_ports: dict[str, int] = {
            fortuna_profile.host: self.fortuna.port,
            FORTUNA_API_HOST: self.fortuna_api.port,
            nike_profile.host: self.nike.port,
        }

    def server(self, bookmaker: str) -> MockBookmakerSiteServer:
        if bookmaker == "FortunaSK":
            return self.fortuna
        if bookmaker == "NikeSK":
            return self.nike
        raise KeyError(f"Unsupported Phase B FN mock bookmaker: {bookmaker}")

    def reset_all(self) -> None:
        self.fortuna.reset()
        self.nike.reset()

    def close(self) -> None:
        self.fortuna.close()
        self.nike.close()
        self.fortuna_api.close()


class PhaseBOfflineRouteBridge:
    """Reject-all Playwright route bridge allowing ONLY local mock Fortuna/Nike hosts."""

    def __init__(self, cluster: PhaseBFNMockCluster) -> None:
        self.cluster = cluster
        self._lock = threading.Lock()
        self.fulfilled: list[tuple[str, int, int]] = []
        self.aborted: list[str] = []
        self.continued_count: int = 0

    def reset_logs(self) -> None:
        with self._lock:
            self.fulfilled.clear()
            self.aborted.clear()
            self.continued_count = 0

    def attach(self, context: Any) -> None:
        context.route("**/*", self._handle)

    def _handle(self, route: Any) -> None:
        req = route.request
        parsed = urlsplit(req.url)
        host = (parsed.hostname or "").lower()
        local_port = self.cluster.host_ports.get(host)
        if local_port is None:
            with self._lock:
                self.aborted.append(req.url)
            route.abort("blockedbyclient")
            return

        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query

        conn = http.client.HTTPConnection("127.0.0.1", local_port, timeout=5)
        try:
            body = req.post_data_buffer if req.post_data else None
            headers = {"Host": host, "X-Mock-Original-Url": req.url}
            if body is not None:
                headers["Content-Type"] = req.headers.get("content-type", "application/json")
            conn.request(req.method, path, body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            resp_headers = {
                k: v
                for k, v in resp.getheaders()
                if k.lower() not in ("transfer-encoding", "connection")
            }
            status = resp.status
        finally:
            conn.close()

        with self._lock:
            self.fulfilled.append((req.url, local_port, status))
        route.fulfill(status=status, headers=resp_headers, body=raw)


def count_red_ring_pixels(
    raw_png: bytes,
    marked_png: bytes,
    click_xy: tuple[int, int] | list[int] | dict[str, int],
    *,
    radius: int = 40,
) -> int:
    """Count newly red-dominant pixels near ``click_xy`` on the marked PNG copy."""
    img_raw = Image.open(io.BytesIO(raw_png)).convert("RGB")
    img_mark = Image.open(io.BytesIO(marked_png)).convert("RGB")
    if img_raw.size != img_mark.size:
        raise AssertionError(f"Marked PNG size {img_mark.size} != raw PNG size {img_raw.size}")

    if isinstance(click_xy, dict):
        raw_x, raw_y = click_xy["x"], click_xy["y"]
    else:
        raw_x, raw_y = click_xy[0], click_xy[1]

    w, h = img_raw.size
    cx = max(0, min(w - 1, int(round(raw_x))))
    cy = max(0, min(h - 1, int(round(raw_y))))
    x0 = max(0, cx - radius)
    x1 = min(w, cx + radius + 1)
    y0 = max(0, cy - radius)
    y1 = min(h, cy + radius + 1)

    px_raw = img_raw.load()
    px_mark = img_mark.load()
    red_diff = 0
    for y in range(y0, y1):
        for x in range(x0, x1):
            r0, g0, b0 = px_raw[x, y]
            r1, g1, b1 = px_mark[x, y]
            if (r1, g1, b1) != (r0, g0, b0) and r1 >= 180 and r1 > g1 + 60 and r1 > b1 + 60:
                red_diff += 1
    return red_diff


def check_page_dom_unmutated_for_markers(page: Any) -> list[str]:
    """Return any suspicious injected marker/overlay DOM elements (must be empty!)."""
    return list(
        page.evaluate(
            """() => {
              const bad = [];
              for (const el of document.querySelectorAll('canvas, svg, [id*="audit"], [class*="audit"], [id*="red-ring"], [class*="red-ring"], [data-surebet-marker]')) {
                if (window.__phasebMock?.isRemoveIcon?.(el)) continue;
                bad.push(el.tagName + '#' + (el.id || '') + '.' + (el.getAttribute('class') || ''));
              }
              return bad;
            }"""
        )
        or []
    )
