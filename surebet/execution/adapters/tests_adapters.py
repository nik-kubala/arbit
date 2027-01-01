"""Comprehensive unit tests for Phase B active browser execution adapters (FortunaSK & NikeSK).

Covers:
- Master ``PilotArmGuard`` fail-closed lock gate (default ``dry_run=True``, disarmed,
  ``PHASE_B_READONLY_ONLY=1``, ``KillSwitch``, expired token, lock file, stake cap).
- ``check_session_health()`` (logged-in + display-only balance, logout, 2FA, CAPTCHA,
  WAF/Cloudflare, HTTP 403/407/429, missing logged-in indicator fail-closed).
- ``prepare_leg()`` (FortunaSK & NikeSK happy paths, whole-EUR stake validation,
  empty betslip check + safe opt-in clear, missing/ambiguous/suspended selection,
  odds drop, max-stake cap banner, insufficient balance, payout mismatch, unsafe URL).
- ``submit_leg()`` (``dry_run=True`` = 0 submit clicks + marked PNG red-ring overlay
  via real ``AuditRecorder``, live ACCEPTED / CAPPED / REJECTED, pre-submit odds drop /
  cap / logout abort with 0 clicks, timeout / click error / post-click gate / incomplete
  receipt -> ``UNCERTAIN`` with strictly ZERO retry).
- ``cancel_leg_online()`` (FortunaSK 600s & NikeSK 300s storno windows, ``dry_run=True``
  = 0 clicks, exact ``ticket_id`` matching without substring collision, disabled/expired
  storno -> ``STORNO_FAILED``, dual-proof ``STORNO_CONFIRMED``, balance-delta-only ->
  ``STORNO_UNVERIFIED``, single-proof-only -> ``STORNO_UNVERIFIED``, amount/ref mismatch ->
  ``STORNO_UNVERIFIED``, click exception -> ``UNCERTAIN`` with ZERO retry).
- ``query_ticket_status()`` read-only reconciliation + delayed dual-proof check.
- ``CoreExecutionAdapterBridge`` compatibility with ``BookmakerExecutionAdapter`` Protocol.
- ``cleanup_stale_profile_locks()`` dead-PID vs live-PID vs foreign-host safety.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
import zlib
from collections.abc import Callable, Mapping
from decimal import Decimal
from html import escape
from pathlib import Path
from typing import Any, Optional
from unittest.mock import patch

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from surebet.chrome_flags import chrome_keychain_args
from surebet.execution.adapter import (
    BookmakerExecutionAdapter,
    CancelStatus,
    CancelTicketRequest,
    KillSwitch,
    KillSwitchEngagedError,
    LegRole,
    PrepareLegRequest,
    PrepareStatus,
    SubmitLegRequest,
    SubmitStatus,
    TicketStatus,
    TicketStatusRequest,
)
from surebet.execution.adapters import (
    ActiveCdpElement,
    ActiveCdpPageDriver,
    AdapterPrepareStatus,
    AdapterSubmitStatus,
    AnomalyCode,
    BoundingBox,
    BrowserDriverError,
    PlaywrightElement,
    CoreExecutionAdapterBridge,
    DEFAULT_PILOT_MAX_STAKE_EUR,
    FORTUNA_STORNO_WINDOW_SECONDS,
    FortunaSKAdapter,
    NIKE_HEADER_CONTAINER,
    NIKE_STORNO_WINDOW_SECONDS,
    NikeSKAdapter,
    NavigationResponse,
    PHASE_B_LIVE_EXECUTION_ENV,
    PilotArmGuard,
    PilotLockError,
    PrepareLegResult,
    ReadOnlyDriverPageView,
    SessionHealthStatus,
    StornoStatus,
    SubmitLegResult,
    UnsafeNavigationUrlError,
    assert_safe_http_url,
    cleanup_stale_profile_locks,
    get_execution_adapter,
)
from surebet.execution.adapters.driver import ElementClickInterceptedError
from surebet.execution.audit import AuditRecorder, read_attempt
from surebet.execution.readers.models import AccessGateKind


def setUpModule() -> None:
    unittest.enterModuleContext(patch("surebet.execution.state_machine._FINAL_CREDIT_STATUSES", frozenset(
        (book, "ledger_credit", "fixture_final") for book in ("FortunaSK", "NikeSK"))))
    # These cases are about the rest of the LIVE path; tests_r36_submit covers the odds-change stop.
    unittest.enterModuleContext(patch.object(FortunaSKAdapter, "_odds_policy", lambda self: None))


def _make_solid_png(width: int = 80, height: int = 60, rgb: tuple[int, int, int] = (240, 240, 240)) -> bytes:
    """Create a valid minimal 8-bit RGB PNG using pure stdlib (for real AuditRecorder tests)."""
    sig = b"\x89PNG\r\n\x1a\n"

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack("!I", len(data)) + ctype + data + struct.pack("!I", crc)

    ihdr = struct.pack("!IIBBBBB", width, height, 8, 2, 0, 0, 0)
    row = b"\x00" + bytes(rgb) * width
    raw = row * height
    idat = zlib.compress(raw)
    return sig + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


SAMPLE_PNG = _make_solid_png(120, 90, (245, 245, 245))


class FakeElement:
    """Deterministic in-memory ``BrowserElement`` for fast offline adapter unit tests."""

    def __init__(
        self,
        *,
        text: str = "",
        attrs: Optional[dict[str, str]] = None,
        visible: bool = True,
        enabled: bool = True,
        value: str = "",
        html: Optional[str] = None,
        bbox: Optional[BoundingBox] = None,
        children: Optional[dict[str, list[FakeElement]]] = None,
        on_click: Optional[Callable[[FakeElement], None]] = None,
        on_fill: Optional[Callable[[FakeElement, str], None]] = None,
    ) -> None:
        self.text = text
        self.attrs = dict(attrs or {})
        self.visible = visible
        self.enabled = enabled
        self.value = value
        self.html = html
        self.bbox = bbox if bbox is not None else BoundingBox(10.0, 10.0, 40.0, 20.0)
        self.children: dict[str, list[FakeElement]] = dict(children or {})
        self.on_click = on_click
        self.on_fill = on_fill
        self.click_count = 0
        self.fill_history: list[str] = []

    def is_visible(self) -> bool:
        return self.visible

    def is_enabled(self) -> bool:
        if "disabled" in self.attrs or self.attrs.get("aria-disabled") == "true":
            return False
        return self.enabled

    def inner_text(self) -> str:
        return self.text

    def text_content(self) -> Optional[str]:
        return self.text

    def input_value(self) -> str:
        return self.value

    def get_attribute(self, name: str) -> Optional[str]:
        return self.attrs.get(name)

    def outer_html(self) -> str:
        if self.html is not None:
            return self.html
        # Match the browser's current attributes, including changes after confirmation.
        attrs = "".join(f' {name}="{escape(value)}"' for name, value in self.attrs.items())
        return f"<div{attrs}>{escape(self.text)}</div>"

    def bounding_box(self) -> Optional[BoundingBox]:
        return self.bbox

    def scroll_into_view(self) -> None:
        pass

    def click(self, *, timeout_ms: int = 5000) -> None:
        del timeout_ms
        self.click_count += 1
        if self.on_click is not None:
            self.on_click(self)

    def assert_hit_target(self) -> None:
        return None

    def fill(self, value: str, *, timeout_ms: int = 5000) -> None:
        del timeout_ms
        self.value = str(value)
        self.fill_history.append(self.value)
        if self.on_fill is not None:
            self.on_fill(self, self.value)

    def query_all(self, selector: str) -> list[FakeElement]:
        # Support comma-separated selectors cleanly.
        if selector in self.children:
            return list(self.children[selector])
        if "," in selector:
            out: list[FakeElement] = []
            for part in selector.split(","):
                out.extend(self.children.get(part.strip(), ()))
            return out
        return []


class FakeDriver:
    """Deterministic in-memory ``BrowserDriver`` with page routes & DOM state."""

    def __init__(
        self,
        *,
        url: str = "https://www.ifortuna.sk/match/123",
        title: str = "FortunaSK Match",
        elements: Optional[dict[str, list[FakeElement]]] = None,
        routes: Optional[dict[str, Callable[[FakeDriver, str], NavigationResponse]]] = None,
        png_bytes: bytes = SAMPLE_PNG,
    ) -> None:
        self._url = url
        self._title = title
        self.elements: dict[str, list[FakeElement]] = dict(elements or {})
        self.routes = dict(routes or {})
        self.png_bytes = png_bytes
        self.nav_history: list[str] = []
        self.screenshot_count = 0

    @property
    def url(self) -> str:
        return self._url

    def title(self) -> str:
        return self._title

    def goto(self, url: str, *, timeout_ms: int = 20000) -> NavigationResponse:
        del timeout_ms
        safe = assert_safe_http_url(url)
        self._url = safe
        self.nav_history.append(safe)
        handler = self.routes.get(safe)
        if handler is not None:
            return handler(self, safe)
        for prefix, h in self.routes.items():
            if safe.endswith(prefix):
                return h(self, safe)
        return NavigationResponse(url=safe, status=200, headers={"content-type": "text/html"})

    def query_all(self, selector: str) -> list[FakeElement]:
        if selector in self.elements:
            return list(self.elements[selector])
        if "," in selector:
            out: list[FakeElement] = []
            for part in selector.split(","):
                out.extend(self.elements.get(part.strip(), ()))
            return out
        return []

    def screenshot(self, *, full_page: bool = False) -> bytes:
        del full_page
        self.screenshot_count += 1
        return self.png_bytes

    def outer_html(self, selector: Optional[str] = None) -> str:
        if selector:
            els = self.query_all(selector)
            return els[0].outer_html() if els else ""
        body = self.elements.get("body", [])
        return body[0].outer_html() if body else "<html><body>ok</body></html>"

    def wait_ms(self, ms: int) -> None:
        del ms

    def readonly_page_view(self) -> Any:
        return ReadOnlyDriverPageView(self)

    def refund_banner_frame(self):
        """Structural CDP view of the in-memory fixture's flat, CSS-free document."""
        from contextlib import nullcontext
        from types import SimpleNamespace
        from ..readers.cdp import ReadOnlyCdpFrame

        def send(method, params, **kwargs):
            if method == "DOM.querySelectorAll":
                ids = dict.fromkeys(id(el) for key in params["selector"].split(",")
                                    for el in self.elements.get(key, ()))
                return {"nodeIds": list(ids)}
            if method == "DOM.describeNode":
                ids = dict.fromkeys(id(el) for group in self.elements.values() for el in group)
                children = [{"nodeId": nid, "nodeType": 1, "localName": "div",
                             "children": [], "childNodeCount": 0} for nid in ids]
                return {"node": {"nodeId": 1, "nodeType": 9, "children": children, "childNodeCount": len(children)}}
            raise AssertionError(method)

        return nullcontext(ReadOnlyCdpFrame(SimpleNamespace(send=send), session_id="", url=self.url, root_node_id=1))


# ---------------------------------------------------------------------------
# Builders for FortunaSK & NikeSK realistic fake pages
# ---------------------------------------------------------------------------


def _build_fortuna_match_driver(
    *,
    odds: str = "2.15",
    balance_text: str = "45,00 €",
    stake_cap_text: Optional[str] = None,
    stale_leg: bool = False,
    submit_mode: str = "accept",  # accept | cap | reject | timeout | click_error | post_logout | incomplete
    accepted_stake_cents: Optional[int] = None,
    selection_id: str = "ufo:opt:m1-k1-1",
    market_id: str = "ufo:mkt:m1-k1",
) -> tuple[FakeDriver, dict[str, Any]]:
    state: dict[str, Any] = {"submit_clicks": 0, "selection_clicks": 0, "payout_override": None}

    driver = FakeDriver(
        url="https://www.ifortuna.sk/stavkovanie/futbal/slovan-trnav",
        title="Slovan - Trnava | Fortuna",
    )

    payout_el = FakeElement(text="0,00 €", html='<span data-test="betslip-potential-win">0,00 €</span>')
    stake_el = FakeElement(
        value="",
        attrs={"data-test": "betslip-payin-input", "type": "text"},
        bbox=BoundingBox(50, 40, 40, 20),
    )

    def _on_fill(_el: FakeElement, val: str) -> None:
        submit_btn.text = f"STAVIŤ {val} €"
        if state["payout_override"] is not None:
            payout_el.text = state["payout_override"]
            return
        try:
            eur = Decimal(val)
            cur_odds = Decimal(leg_odds_el.text.replace(",", "."))
            win = (eur * cur_odds).quantize(Decimal("0.01"))
            payout_el.text = f"{win:.2f} €".replace(".", ",")
        except Exception:
            payout_el.text = ""
        if stake_cap_text:
            driver.elements['[data-test="stake-cap-banner"]'] = [
                FakeElement(text=stake_cap_text, html=f'<div data-test="stake-cap-banner">{stake_cap_text}</div>')
            ]

    stake_el.on_fill = _on_fill

    leg_odds_el = FakeElement(text=odds)
    leg_sel_el = FakeElement(text="Slovan")
    leg_el = FakeElement(
        text=f"Slovan - Trnava\nZápas : Slovan\n{odds}",
        attrs={"data-selection-id": selection_id},
        children={
            '[data-test="betslip-leg-odds"]': [leg_odds_el],
            '[data-test="betslip-leg-selection"]': [leg_sel_el],
            "[data-selection-id]": [FakeElement(attrs={"data-selection-id": selection_id})],
        },
        html=f'<div data-test="betslip-leg" data-selection-id="{selection_id}">Slovan {odds}</div>',
    )

    def _on_submit(_el: FakeElement) -> None:
        state["submit_clicks"] += 1
        if submit_mode == "click_error":
            raise TimeoutError("simulated network drop on click")
        if submit_mode == "timeout":
            return
        if submit_mode == "post_logout":
            driver.elements['[data-test="user-menu"]'] = []
            driver.elements['[data-test="user-balance"]'] = []
            driver.elements['[data-test="login-button"]'] = [FakeElement(text="PRIHLÁSIŤ")]
            return
        if submit_mode == "reject":
            driver.elements['[data-test="betslip-error"]'] = [
                FakeElement(text="Stávka bola zamietnutá - kurz sa zmenil")
            ]
            return
        if submit_mode == "incomplete":
            driver.elements['[data-test="ticket-receipt"]'] = [
                FakeElement(
                    text="Tiket prijatý",
                    attrs={"data-status": "prijatý"},
                    html='<div data-test="ticket-receipt">Tiket prijatý</div>',
                )
            ]
            return
        stake_c = accepted_stake_cents if accepted_stake_cents is not None else int(Decimal(stake_el.value) * 100)
        if submit_mode == "cap":
            stake_c = min(stake_c, 300)
        driver.elements['[data-test="ticket-receipt"]'] = [
            FakeElement(
                text=f"Tiket FT-9001 prijatý {stake_c/100:.2f} € @ {leg_odds_el.text}",
                attrs={
                    "data-ticket-id": "FT-9001",
                    "data-ticket-status": "prijatý",
                    "data-stake-cents": str(stake_c),
                    "data-odds": leg_odds_el.text,
                },
                html=f'<div data-test="ticket-receipt" data-ticket-id="FT-9001">Tiket FT-9001 prijatý</div>',
            )
        ]

    submit_btn = FakeElement(
        text="Podať tiket",
        attrs={"data-test": "betslip-submit", "type": "button"},
        bbox=BoundingBox(60, 50, 40, 24),
        on_click=_on_submit,
    )

    betslip_wrapper = FakeElement(
        text="Tiket je prázdny",
        html='<aside data-test="betslip">Betslip</aside>',
        children={
            '[data-test="betslip-leg"]': [leg_el] if stale_leg else [],
            'input[data-test="betslip-payin-input"]': [stake_el] if stale_leg else [],
            '[data-test="betslip-potential-win"]': [payout_el] if stale_leg else [],
            '[data-test="betslip-submit"]': [submit_btn] if stale_leg else [],
        },
    )

    def _on_pick(_el: FakeElement) -> None:
        state["selection_clicks"] += 1
        driver.elements['[data-test="betslip-empty"]'] = []
        betslip_wrapper.text = f"Slovan - Trnava {odds}"
        betslip_wrapper.children['[data-test="betslip-leg"]'] = [leg_el]
        betslip_wrapper.children['input[data-test="betslip-payin-input"]'] = [stake_el]
        betslip_wrapper.children['[data-test="betslip-potential-win"]'] = [payout_el]
        betslip_wrapper.children['[data-test="betslip-submit"]'] = [submit_btn]

    outcome_json = json.dumps(
        {
            "id": selection_id,
            "marketId": market_id,
            "name": "1",
            "longName": "Slovan",
            "displayType": "OPEN",
            "odds": float(odds),
        }
    )
    pick_btn = FakeElement(
        text=f"Slovan\n{odds}",
        attrs={
            "data-id": selection_id,
            "data-outcome": outcome_json,
            "data-market": "Zápas",
            "data-selection": "Slovan",
        },
        bbox=BoundingBox(20, 20, 40, 20),
        on_click=_on_pick,
    )

    clear_btn = FakeElement(
        text="Vymazať tiket",
        attrs={"data-test": "betslip-clear", "type": "button"},
        bbox=BoundingBox(15, 60, 30, 16),
    )

    def _on_clear(_el: FakeElement) -> None:
        betslip_wrapper.children['[data-test="betslip-leg"]'] = []
        driver.elements['[data-test="betslip-empty"]'] = [FakeElement(text="Tiket je prázdny")]

    clear_btn.on_click = _on_clear

    driver.elements = {
        "body": [FakeElement(text="Slovan - Trnava\nZápas\nSlovan\n" + odds, html="<body>Slovan - Trnava</body>")],
        '[data-test="user-menu"]': [FakeElement(text="Môj účet")],
        '[data-test="user-balance"]': [FakeElement(text=balance_text)],
        '[data-test="betslip"]': [betslip_wrapper],
        '[data-test="betslip-empty"]': [] if stale_leg else [FakeElement(text="Tiket je prázdny")],
        '[data-test="betslip-clear"]': [clear_btn],
        f'button.odds-button[data-id="{selection_id}"]': [pick_btn],
        "button.odds-button": [pick_btn],
    }
    state["leg_odds_el"] = leg_odds_el
    state["submit_btn"] = submit_btn
    state["pick_btn"] = pick_btn
    state["stake_el"] = stake_el
    state["payout_el"] = payout_el
    state["betslip_wrapper"] = betslip_wrapper
    return driver, state


def _build_nike_match_driver(
    *,
    odds: str = "1.95",
    balance_text: str = "60,00 €",
    submit_mode: str = "accept",
    selection_id: str = "777",
    market_id: str = "555",
) -> tuple[FakeDriver, dict[str, Any]]:
    state: dict[str, Any] = {"submit_clicks": 0, "selection_clicks": 0}
    driver = FakeDriver(
        url="https://www.nike.sk/tipovanie/futbal/slovan-trnava",
        title="Slovan - Trnava | Niké",
    )

    payout_el = FakeElement(text="0,00 €")
    stake_el = FakeElement(
        value="",
        attrs={"data-atid": "te-simple-stake-input", "type": "text"},
        bbox=BoundingBox(50, 40, 40, 20),
    )
    leg_odds_el = FakeElement(text=odds)

    def _on_fill(_el: FakeElement, val: str) -> None:
        eur = Decimal(val)
        submit_btn.text = f"Staviť {val} €"
        win = (eur * Decimal(leg_odds_el.text)).quantize(Decimal("0.01"))
        payout_el.text = f"{win:.2f} €".replace(".", ",")

    stake_el.on_fill = _on_fill

    leg_el = FakeElement(
        text=f"Slovan vs Trnava\nZápas Trnava\n1234 Niké Liga\nPrematch\n{odds}",
        attrs={"id": f"te-pick-simple-{market_id}-{selection_id}"},
        children={'[data-atid="ts-pick-odd"]': [leg_odds_el]},
    )

    def _on_submit(_el: FakeElement) -> None:
        state["submit_clicks"] += 1
        if submit_mode == "reject":
            driver.elements['[data-atid="te-error"]'] = [FakeElement(text="Tiket zamietnutý")]
            return
        if submit_mode == "timeout":
            return
        stake_c = int(Decimal(stake_el.value) * 100)
        driver.elements['[data-atid="ticket-receipt"]'] = [
            FakeElement(
                text=f"Tiket NK-2002 prijatý",
                attrs={
                    "data-ticket-id": "NK-2002",
                    "data-ticket-status": "prijatý",
                    "data-stake-cents": str(stake_c),
                    "data-odds": leg_odds_el.text,
                },
            )
        ]

    submit_btn = FakeElement(
        text="Staviť",
        attrs={"data-atid": "te-submit", "type": "button"},
        bbox=BoundingBox(60, 50, 40, 24),
        on_click=_on_submit,
    )

    slip_wrapper = FakeElement(
        text="Váš tiket je prázdny",
        children={
            '[data-atid="ts-pick-view"]': [],
            'input[data-atid="te-simple-stake-input"]': [],
            '[data-atid="te-simple-possible-win"]': [],
            '[data-atid="te-submit"]': [],
        },
    )

    def _on_pick(_el: FakeElement) -> None:
        state["selection_clicks"] += 1
        driver.elements[".te-empty .te-empty-text"] = []
        slip_wrapper.text = f"Slovan vs Trnava {odds}"
        slip_wrapper.children['[data-atid="ts-pick-view"]'] = [leg_el]
        slip_wrapper.children['input[data-atid="te-simple-stake-input"]'] = [stake_el]
        slip_wrapper.children['[data-atid="te-simple-possible-win"]'] = [payout_el]
        slip_wrapper.children['[data-atid="te-submit"]'] = [submit_btn]

    bet_box = FakeElement(
        text=f"Trnava\n{odds}",
        attrs={"data-atid": "n1-bet-box", "data-selection-id": selection_id},
        children={
            ".bet-left": [FakeElement(text="Trnava")],
            '[data-atid="n1-bet-odd"]': [FakeElement(text=odds)],
        },
        bbox=BoundingBox(25, 25, 40, 20),
        on_click=_on_pick,
    )
    prematch_row = FakeElement(
        text=f"Zápas | Trnava {odds}",
        attrs={"data-game-state": "PREMATCH", "title": f"Zápas | Bet ID: {market_id}"},
        children={'a[data-atid="n1-bet-box"]': [bet_box], '[data-atid="n1-bet-box"]': [bet_box]},
    )

    driver.elements = {
        "body": [FakeElement(text="Slovan - Trnava\nZápas\nTrnava " + odds)],
        '[data-atid="header-user"]': [FakeElement(text="Môj účet")],
        '[data-atid="user-balance"]': [FakeElement(text=balance_text)],
        '[data-atid="te-slip"]': [slip_wrapper],
        ".te-empty .te-empty-text": [FakeElement(text="Váš tiket je prázdny")],
        '[data-game-state="PREMATCH"]': [prematch_row],
    }
    state["leg_odds_el"] = leg_odds_el
    state["submit_btn"] = submit_btn
    return driver, state


def _synthetic_credit_fields(bookmaker="FortunaSK", at="1050") -> dict[str, str]:
    """Fully evidenced test control; no claim about the bookmaker's DOM."""
    return {"data-currency": "EUR", "data-entry-type": "storno_refund",
            "data-direction": "credit", "data-confirmed-at": at, "data-status": "fixture_final",
            "data-bookmaker": bookmaker, "data-ledger-complete": "true"}


def _build_storno_driver(
    *,
    bookmaker: str = "FortunaSK",
    ticket_id: str = "FT-9001",
    stake_cents: int = 500,
    synthetic_proof: bool = False,
    proof_at: str = "1050",
    mode: str = "dual_proof",  # dual_proof | balance_delta_only | cancel_only | ledger_only | wrong_amount | same_ref | rejected | disabled | click_error | expired_countdown
) -> tuple[FakeDriver, dict[str, Any]]:
    is_fortuna = bookmaker == "FortunaSK"
    attr_key = "data-test" if is_fortuna else "data-atid"
    storno_btn_sel = '[data-test="storno-button"]' if is_fortuna else '[data-atid="ticket-storno-btn"]'
    confirm_btn_sel = '[data-test="confirm-storno"]' if is_fortuna else '[data-atid="confirm-storno"]'
    row_sel = '[data-test="open-ticket-row"]' if is_fortuna else '[data-atid="open-ticket-row"]'
    ledger_sel = '[data-test="ledger-credit-row"]' if is_fortuna else '[data-atid="ledger-credit-row"]'
    err_sel = '[data-test="storno-error"]' if is_fortuna else '[data-atid="storno-error"]'
    countdown_sel = '[data-test="storno-countdown"]' if is_fortuna else '[data-atid="ticket-storno-countdown"]'
    user_sel = '[data-test="user-menu"]' if is_fortuna else '[data-atid="header-user"]'
    bal_sel = '[data-test="user-balance"]' if is_fortuna else '[data-atid="user-balance"]'

    base_url = "https://www.ifortuna.sk" if is_fortuna else "https://www.nike.sk"
    state: dict[str, Any] = {"storno_clicks": 0, "confirm_clicks": 0, "ledger_rows": []}

    bal_el = FakeElement(text="40,00 €")
    driver = FakeDriver(url=f"{base_url}/tickets")

    def _apply_storno_result() -> None:
        if mode == "rejected":
            driver.elements[err_sel] = [FakeElement(text="Čas na storno vypršal")]
            return
        if mode == "balance_delta_only":
            bal_el.text = "45,00 €"
            ticket_row.attrs["data-ticket-status"] = "stornovaný"
            ticket_row.attrs["data-cancellation-ref"] = "ST-REF-1"
            return
        if mode == "cancel_only":
            ticket_row.attrs["data-ticket-status"] = "stornovaný"
            ticket_row.attrs["data-cancellation-ref"] = "ST-REF-1"
            return
        if mode == "ledger_only":
            state["ledger_rows"] = [
                FakeElement(
                    text=f"Storno vrátenie {ticket_id} +{stake_cents/100:.2f} €",
                    attrs={
                        "data-ticket-id": ticket_id,
                        "data-ledger-entry-id": "LEDGER-9001",
                        "data-refunded-cents": str(stake_cents),
                        "data-ledger-source": "ledger_credit",
                    },
                )
            ]
            return
        if mode == "wrong_amount":
            ticket_row.attrs["data-ticket-status"] = "stornovaný"
            ticket_row.attrs["data-cancellation-ref"] = "ST-REF-1"
            state["ledger_rows"] = [
                FakeElement(
                    text=f"Storno {ticket_id}",
                    attrs={
                        "data-ticket-id": ticket_id,
                        "data-ledger-entry-id": "LEDGER-9001",
                        "data-refunded-cents": str(stake_cents - 100),
                        "data-ledger-source": "ledger_credit",
                    },
                )
            ]
            return
        if mode == "same_ref":
            ticket_row.attrs["data-ticket-status"] = "stornovaný"
            ticket_row.attrs["data-cancellation-ref"] = "DUP-REF-1"
            state["ledger_rows"] = [
                FakeElement(
                    text=f"Storno {ticket_id}",
                    attrs={
                        "data-ticket-id": ticket_id,
                        "data-ledger-entry-id": "DUP-REF-1",
                        "data-refunded-cents": str(stake_cents),
                        "data-ledger-source": "ledger_credit",
                    },
                )
            ]
            return
        # dual_proof happy path
        bal_el.text = "45,00 €"
        ticket_row.attrs["data-ticket-status"] = "stornovaný"
        ticket_row.attrs["data-cancellation-ref"] = f"CANCEL-{ticket_id}"
        state["ledger_rows"] = [
            FakeElement(
                text=f"Vrátenie storno {ticket_id} +{stake_cents/100:.2f} €",
                attrs={
                    "data-ticket-id": ticket_id,
                    "data-ledger-entry-id": f"LEDGER-{ticket_id}",
                    "data-refunded-cents": str(stake_cents),
                    "data-ledger-source": "ledger_credit",
                },
            )
        ]

    def _on_confirm(_el: FakeElement) -> None:
        state["confirm_clicks"] += 1
        driver.elements[confirm_btn_sel] = []
        _apply_storno_result()
        if synthetic_proof:
            ticket_row.attrs.update({"data-cancelled-at": proof_at, "data-evidence-type": "provider_ticket_cancelled",
                                     "data-bookmaker": bookmaker})
            for entry in state["ledger_rows"]:
                entry.attrs.update(_synthetic_credit_fields(bookmaker, proof_at))

    confirm_btn = FakeElement(
        text="Potvrdiť storno",
        attrs={attr_key: "confirm-storno"},
        bbox=BoundingBox(55, 55, 30, 18),
        on_click=_on_confirm,
    )

    def _on_storno(_el: FakeElement) -> None:
        state["storno_clicks"] += 1
        if mode == "click_error":
            raise TimeoutError("simulated timeout clicking storno")
        driver.elements[confirm_btn_sel] = [confirm_btn]

    storno_btn = FakeElement(
        text="Storno tiketu",
        attrs={"type": "button"},
        enabled=(mode != "disabled"),
        bbox=BoundingBox(40, 40, 35, 18),
        on_click=_on_storno,
    )

    countdown_txt = "00:00" if mode == "expired_countdown" else "04:30"
    ticket_row = FakeElement(
        text=f"Tiket {ticket_id} otvorený {stake_cents/100:.2f} €",
        attrs={
            "data-ticket-id": ticket_id,
            "data-ticket-status": "otvorený",
            "data-stake-cents": str(stake_cents),
            "data-odds": "2.15",
        },
        children={
            storno_btn_sel: [storno_btn],
            countdown_sel: [FakeElement(text=countdown_txt)],
        },
    )
    # Include a lookalike substring ticket row (e.g. FT-90010) to prove strict exact ID matching!
    lookalike_row = FakeElement(
        text=f"Tiket {ticket_id}0 otvorený",
        attrs={"data-ticket-id": f"{ticket_id}0", "data-ticket-status": "otvorený", "data-stake-cents": "1000"},
        children={storno_btn_sel: [FakeElement(text="Storno", bbox=BoundingBox(10, 10, 20, 10))]},
    )

    def _ledger_route(drv: FakeDriver, u: str) -> NavigationResponse:
        drv.elements[ledger_sel] = list(state["ledger_rows"])
        return NavigationResponse(url=u, status=200, headers={"content-type": "text/html"})

    driver.routes["/moj-ucet/transakcie"] = _ledger_route
    driver.routes["/my-account/transactions"] = _ledger_route
    driver.elements = {
        "body": [FakeElement(text="Moje tikety")],
        user_sel: [FakeElement(text="Môj účet")],
        bal_sel: [bal_el],
        row_sel: [lookalike_row, ticket_row],
    }
    return driver, state


# ---------------------------------------------------------------------------
# Test Cases
# ---------------------------------------------------------------------------


class TestPilotArmGuard(unittest.TestCase):
    def test_disarmed_refuses_live_submit_and_storno(self) -> None:
        guard = PilotArmGuard.disarmed()
        with self.assertRaises(PilotLockError):
            guard.assert_armed(bookmaker="FortunaSK", operation="submit_leg", stake_eur=5)
        with self.assertRaises(PilotLockError):
            guard.assert_armed(bookmaker="FortunaSK", operation="cancel_leg_online", stake_eur=5)

    def test_readonly_env_blocks_even_armed_guard(self) -> None:
        guard = PilotArmGuard.armed(
            arm_token="tok-123",
            env={"PHASE_B_LIVE_EXECUTION": "1", "PHASE_B_READONLY_ONLY": "1"},
        )
        with self.assertRaises(PilotLockError):
            guard.assert_armed(bookmaker="FortunaSK", operation="submit_leg", stake_eur=5)

    def test_kill_switch_blocks_armed_guard(self) -> None:
        ks = KillSwitch(engaged=True)
        guard = PilotArmGuard.armed(
            arm_token="tok-123",
            kill_switch=ks,
            env={"PHASE_B_LIVE_EXECUTION": "1"},
        )
        with self.assertRaises(KillSwitchEngagedError):
            guard.assert_armed(bookmaker="FortunaSK", operation="submit_leg", stake_eur=5)
        with self.assertRaises(KillSwitchEngagedError):
            guard.assert_armed(bookmaker="FortunaSK", operation="cancel_leg_online", stake_eur=5)

    def test_lock_file_and_bounds_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_file = Path(tmp) / "pilot.lock"
            guard = PilotArmGuard.armed(
                arm_token="secret-arm-tok",
                pilot_lock_file=lock_file,
                allowed_bookmakers=("FortunaSK",),
                max_stake_eur=10,
                expires_at=2000.0,
                env={"PHASE_B_LIVE_EXECUTION": "1"},
            )
            # Missing lock file -> fail closed.
            with self.assertRaises(PilotLockError):
                guard.assert_armed(bookmaker="FortunaSK", operation="submit_leg", stake_eur=5, now_ts=1500.0)

            # Valid armed JSON lock file passes within bounds.
            lock_file.write_text(json.dumps({"armed": True, "arm_token": "secret-arm-tok"}), encoding="utf-8")
            guard.assert_armed(bookmaker="FortunaSK", operation="submit_leg", stake_eur=10, now_ts=1500.0)

            # Token mismatch in lock file fails closed.
            lock_file.write_text(json.dumps({"armed": True, "arm_token": "wrong-tok"}), encoding="utf-8")
            with self.assertRaises(PilotLockError):
                guard.assert_armed(bookmaker="FortunaSK", operation="submit_leg", stake_eur=5, now_ts=1500.0)
            lock_file.write_text(json.dumps({"armed": True, "arm_token": "secret-arm-tok"}), encoding="utf-8")

            # Expired token fails.
            with self.assertRaises(PilotLockError):
                guard.assert_armed(bookmaker="FortunaSK", operation="submit_leg", stake_eur=5, now_ts=2001.0)

            # Wrong bookmaker fails.
            with self.assertRaises(PilotLockError):
                guard.assert_armed(bookmaker="NikeSK", operation="submit_leg", stake_eur=5, now_ts=1500.0)

            # Stake > max_stake_eur fails.
            with self.assertRaises(PilotLockError):
                guard.assert_armed(bookmaker="FortunaSK", operation="submit_leg", stake_eur=11, now_ts=1500.0)

            # Disarmed lock file fails.
            lock_file.write_text(json.dumps({"armed": False}), encoding="utf-8")
            with self.assertRaises(PilotLockError):
                guard.assert_armed(bookmaker="FortunaSK", operation="submit_leg", stake_eur=5, now_ts=1500.0)

    def test_phase_b_live_execution_env_and_default_max_stake_fail_closed(self) -> None:
        # P0-1 + P2: defaults enforce PHASE_B_LIVE_EXECUTION and max_stake_eur=15.
        default_guard = PilotArmGuard.armed(arm_token="tok-live", env={})
        self.assertEqual(default_guard.require_env_var, PHASE_B_LIVE_EXECUTION_ENV)
        self.assertEqual(default_guard.max_stake_eur, DEFAULT_PILOT_MAX_STAKE_EUR)
        self.assertEqual(default_guard.max_stake_eur, 15)

        # Unset, empty, falsey, or invalid values MUST fail closed.
        for bad_env in (
            {},
            {"PHASE_B_LIVE_EXECUTION": ""},
            {"PHASE_B_LIVE_EXECUTION": "0"},
            {"PHASE_B_LIVE_EXECUTION": "false"},
            {"PHASE_B_LIVE_EXECUTION": "off"},
            {"PHASE_B_LIVE_EXECUTION": "no"},
            {"PHASE_B_LIVE_EXECUTION": "maybe"},
        ):
            with self.subTest(bad_env=bad_env):
                g = PilotArmGuard.armed(arm_token="tok-live", env=bad_env)
                with self.assertRaises(PilotLockError):
                    g.assert_armed(bookmaker="FortunaSK", operation="submit_leg", stake_eur=5)
                with self.assertRaises(PilotLockError):
                    g.assert_armed(bookmaker="FortunaSK", operation="cancel_leg_online", stake_eur=5)

        # Explicit truthy flags pass within default max_stake_eur=15, and fail above 15.
        for good_val in ("1", "true", "TRUE", "yes", "on"):
            with self.subTest(good_val=good_val):
                g = PilotArmGuard.armed(arm_token="tok-live", env={"PHASE_B_LIVE_EXECUTION": good_val})
                g.assert_armed(bookmaker="FortunaSK", operation="submit_leg", stake_eur=15)
                with self.assertRaises(PilotLockError):
                    g.assert_armed(bookmaker="FortunaSK", operation="submit_leg", stake_eur=16)

        # Clearing require_env_var cannot disable the env gate.
        with self.assertRaises(ValueError):
            PilotArmGuard.armed(arm_token="tok-live", require_env_var="")
        extra_guard = PilotArmGuard.armed(
            arm_token="tok-live",
            require_env_var="CUSTOM_ARM_FLAG",
            env={"CUSTOM_ARM_FLAG": "1"},
        )
        with self.assertRaises(PilotLockError):
            extra_guard.assert_armed(bookmaker="FortunaSK", operation="submit_leg", stake_eur=5)


class TestSessionHealth(unittest.TestCase):
    def test_fortuna_and_nike_healthy_logged_in(self) -> None:
        drv_f, _ = _build_fortuna_match_driver(balance_text="42,50 €")
        res_f = FortunaSKAdapter(drv_f).check_session_health(observed_at=1000.0)
        self.assertTrue(res_f.healthy)
        self.assertTrue(res_f.logged_in)
        self.assertEqual(res_f.status, SessionHealthStatus.LOGGED_IN)
        self.assertFalse(res_f.needs_attention)
        self.assertEqual(res_f.balance_minor, 4250)
        self.assertEqual(res_f.balance_display, "42.50 EUR")
        self.assertEqual(res_f.anomaly_code, AnomalyCode.NONE)
        d = res_f.to_dict()
        self.assertEqual(d["status"], "logged_in")
        self.assertEqual(d["balance_minor"], 4250)
        self.assertEqual(d["balance_eur"], "42.50")

        drv_n, _ = _build_nike_match_driver(balance_text="19,00 €")
        res_n = NikeSKAdapter(drv_n).check_session_health(observed_at=1000.0)
        self.assertTrue(res_n.healthy)
        self.assertEqual(res_n.balance_minor, 1900)

    def test_logged_out_detected_fail_closed(self) -> None:
        drv = FakeDriver(
            url="https://www.ifortuna.sk/stavkovanie",
            elements={
                "body": [FakeElement(text="PRIHLÁSIŤ\nPonuka")],
                '[data-test="login-button"]': [FakeElement(text="PRIHLÁSIŤ")],
            },
        )
        res = FortunaSKAdapter(drv).check_session_health(observed_at=1000.0)
        self.assertFalse(res.healthy)
        self.assertFalse(res.logged_in)
        self.assertEqual(res.status, SessionHealthStatus.LOGGED_OUT)
        self.assertEqual(res.anomaly_code, AnomalyCode.LOGGED_OUT)

    def test_2fa_captcha_waf_and_missing_indicator_fail_closed(self) -> None:
        # 2FA
        drv_2fa = FakeDriver(
            url="https://www.ifortuna.sk/verify",
            elements={
                "body": [FakeElement(text="Zadajte SMS kód pre overenie")],
                'input[autocomplete="one-time-code"]': [FakeElement(text="")],
            },
        )
        r_2fa = FortunaSKAdapter(drv_2fa).check_session_health(observed_at=1000.0)
        self.assertFalse(r_2fa.healthy)
        self.assertEqual(r_2fa.status, SessionHealthStatus.NEEDS_ATTENTION)
        self.assertEqual(r_2fa.anomaly_code, AnomalyCode.CHALLENGE_2FA_CAPTCHA)

        # CAPTCHA
        drv_cap = FakeDriver(
            url="https://www.nike.sk/tipovanie",
            elements={
                "body": [FakeElement(text="Verify")],
                ".cf-turnstile": [FakeElement(text="")],
            },
        )
        r_cap = NikeSKAdapter(drv_cap).check_session_health(observed_at=1000.0)
        self.assertFalse(r_cap.healthy)
        self.assertEqual(r_cap.anomaly_code, AnomalyCode.CHALLENGE_2FA_CAPTCHA)

        # Cloudflare WAF
        drv_waf = FakeDriver(
            url="https://www.ifortuna.sk/stavkovanie",
            title="Just a moment...",
            elements={"body": [FakeElement(text="Checking if the site connection is secure")]},
        )
        r_waf = FortunaSKAdapter(drv_waf).check_session_health(observed_at=1000.0)
        self.assertFalse(r_waf.healthy)
        self.assertEqual(r_waf.anomaly_code, AnomalyCode.ACCESS_DENIED_WAF)

        # HTTP 407 Proxy auth
        drv_407 = FakeDriver(url="https://www.ifortuna.sk/stavkovanie", elements={"body": [FakeElement(text="Proxy")]})
        r_407 = FortunaSKAdapter(drv_407).check_session_health(
            response_meta={"status": 407, "headers": {}, "url": drv_407.url},
            observed_at=1000.0,
        )
        self.assertFalse(r_407.healthy)
        self.assertEqual(r_407.anomaly_code, AnomalyCode.PROXY_ERROR)

        # Ambiguous page with no login button AND no logged-in indicator -> FAIL CLOSED!
        drv_ambig = FakeDriver(url="https://www.ifortuna.sk/stavkovanie", elements={"body": [FakeElement(text="Welcome")]})
        r_ambig = FortunaSKAdapter(drv_ambig).check_session_health(observed_at=1000.0)
        self.assertFalse(r_ambig.healthy)
        self.assertFalse(r_ambig.logged_in)
        self.assertEqual(r_ambig.status, SessionHealthStatus.NEEDS_ATTENTION)
        self.assertEqual(r_ambig.anomaly_code, AnomalyCode.DOM_SELECTOR_MISSING)

    def test_r21_live_dom_fortuna_and_nike_expired_session_and_dormant_password_rules(self) -> None:
        # 1a. FortunaSK logged-in page with HIDDEN dormant <input type="password"> (visible=False)
        #     MUST pass when #login-btn is absent and #my-account-app / #uwpLoginTimeCounter are populated!
        drv_f_in = FakeDriver(
            url="https://www.ifortuna.sk/stavkovanie/futbal/match-1",
            elements={
                "body": [FakeElement(text="Slovan - Trnava\nPonuka\nTiket je prázdny")],
                'input[type="password"]': [FakeElement(text="", visible=False)],
                'main input[type="password"]': [FakeElement(text="", visible=False)],
                "div#my-account-app": [FakeElement(text="Môj účet 42,50 €", attrs={"class": "account-ready"})],
                'div#uwpLoginTimeCounter[aria-label="Trvanie relácie"]': [FakeElement(text="00:14:22")],
            },
        )
        r_f_in = FortunaSKAdapter(drv_f_in).check_session_health(observed_at=1000.0)
        self.assertTrue(r_f_in.healthy)
        self.assertTrue(r_f_in.logged_in)
        self.assertEqual(r_f_in.status, SessionHealthStatus.LOGGED_IN)
        self.assertEqual(r_f_in.gate, AccessGateKind.NONE)

        # 1a-bis. Dormant 0x0 password input that triggers waf.py gate.blocked -> gate MUST reset to AccessGateKind.NONE!
        pw_zero = FakeElement(text="", visible=True, bbox=BoundingBox(0.0, 0.0, 0.0, 0.0))
        drv_f_dormant_gate = FakeDriver(
            url="https://www.ifortuna.sk/stavkovanie/futbal/match-1",
            elements={
                "body": [FakeElement(text="Slovan - Trnava\nPonuka\nTiket je prázdny")],
                'input[type="password"]': [pw_zero],
                'main input[type="password"]': [pw_zero],
                "div#my-account-app": [FakeElement(text="Môj účet 42,50 €", attrs={"class": "account-ready"})],
                'div#uwpLoginTimeCounter[aria-label="Trvanie relácie"]': [FakeElement(text="00:14:22")],
            },
        )
        r_f_dormant = FortunaSKAdapter(drv_f_dormant_gate).check_session_health(observed_at=1000.0)
        self.assertTrue(r_f_dormant.healthy)
        self.assertTrue(r_f_dormant.logged_in)
        self.assertEqual(r_f_dormant.status, SessionHealthStatus.LOGGED_IN)
        self.assertEqual(r_f_dormant.gate, AccessGateKind.NONE)
        self.assertEqual(r_f_dormant.to_dict()["gate"], "none")

        # 1b. A visible login field conflicts with the authenticated markers when
        #     div#my-account-app and #uwpLoginTimeCounter are still mounted behind it and #login-btn is absent!
        drv_f_vis_pw = FakeDriver(
            url="https://www.ifortuna.sk/stavkovanie/futbal/match-1",
            elements={
                "body": [FakeElement(text="Slovan - Trnava\nPonuka\nTiket je prázdny")],
                'input[type="password"]': [FakeElement(text="", visible=True)],
                'main input[type="password"]': [FakeElement(text="", visible=True)],
                "div#my-account-app": [FakeElement(text="Môj účet 42,50 €", attrs={"class": "account-ready"})],
                'div#uwpLoginTimeCounter[aria-label="Trvanie relácie"]': [FakeElement(text="00:14:22")],
            },
        )
        r_f_vis_pw = FortunaSKAdapter(drv_f_vis_pw).check_session_health(observed_at=1000.0)
        self.assertFalse(r_f_vis_pw.healthy)
        self.assertFalse(r_f_vis_pw.logged_in)
        self.assertEqual(r_f_vis_pw.status, SessionHealthStatus.NEEDS_ATTENTION)
        self.assertEqual(r_f_vis_pw.attention_reason, "conflicting_session")
        self.assertNotEqual(r_f_vis_pw.anomaly_code, AnomalyCode.LOGGED_OUT)

        # 2. FortunaSK logged-out expired session (/user/betslips toast "Nie ste prihlásený." + #login-btn + #registracia)
        # Note (R21.2 live logged-in capture): div#my-account-app keeps class="w-0" even when genuinely
        # logged in (collapsed account drawer), so an empty w-0 alone is inconclusive (NEEDS_ATTENTION),
        # never LOGGED_IN and never a false LOGGED_OUT override when #user-box-view is present!
        for label, extra_els in (
            ("login-btn", {"button#login-btn": [FakeElement(text="Prihlásiť")]}),
            ("login-btn-mobile", {"button#login-btn-mobile": [FakeElement(text="Prihlásiť")]}),
            ("registracia", {'a[href="/registracia"]': [FakeElement(text="Registrácia")]}),
            ("toast-nie-ste-prihlaseny", {".info-card__text": [FakeElement(text="Nie ste prihlásený.")]}),
            ("blocking-login-modal", {'[aria-modal="true"] input[type="password"]': [FakeElement(text="")], "div#my-account-app": [FakeElement(text="Acc")]}),
        ):
            with self.subTest(fortuna_case=label):
                els = {"body": [FakeElement(text="Betslip | Fortuna")]}
                els.update(extra_els)
                r = FortunaSKAdapter(FakeDriver(url="https://www.ifortuna.sk/user/betslips", elements=els)).check_session_health(observed_at=1000.0)
                self.assertFalse(r.healthy)
                self.assertFalse(r.logged_in)
                if label == "blocking-login-modal":
                    self.assertEqual(r.status, SessionHealthStatus.NEEDS_ATTENTION)
                    self.assertEqual(r.attention_reason, "conflicting_session")
                    continue
                self.assertEqual(r.status, SessionHealthStatus.LOGGED_OUT)
                self.assertEqual(r.anomaly_code, AnomalyCode.LOGGED_OUT)

        # 2b. R21.2 live logged-in FortunaSK DOM: div#my-account-app.w-0 + div#notification-hub-app.hidden
        #     coexist with #user-box-view / #my-account-button / #user-box .money -> MUST detect LOGGED_IN + balance!
        drv_f_r212 = FakeDriver(
            url="https://www.ifortuna.sk/stavkovanie",
            elements={
                "body": [FakeElement(text="Stávkovanie\nTiket je prázdny")],
                "div#my-account-app": [FakeElement(text="", attrs={"class": "w-0"}, visible=False)],
                "div#notification-hub-app": [FakeElement(text="", attrs={"class": "flex size-10 hidden"}, visible=False)],
                "div#user-box-view": [FakeElement(text="user 42,50 €", visible=True)],
                "button#my-account-button": [FakeElement(text="user 42,50 €", visible=True)],
                "div#user-box": [FakeElement(text="user 42,50 €", visible=True)],
                "#user-box .money": [FakeElement(text="42,50 €", visible=True)],
            },
        )
        r_f_r212 = FortunaSKAdapter(drv_f_r212).check_session_health(observed_at=1000.0)
        self.assertTrue(r_f_r212.healthy)
        self.assertTrue(r_f_r212.logged_in)
        self.assertEqual(r_f_r212.status, SessionHealthStatus.LOGGED_IN)
        self.assertEqual(r_f_r212.balance_minor, 4250)

        # 2c. R21.2 fail-closed: div#my-account-app.w-0 ALONE without positive auth markers MUST stay logged_in=False!
        drv_f_w0_only = FakeDriver(
            url="https://www.ifortuna.sk/stavkovanie",
            elements={
                "body": [FakeElement(text="Stávkovanie")],
                "div#my-account-app": [FakeElement(text="", attrs={"class": "w-0"}, visible=False)],
            },
        )
        r_f_w0_only = FortunaSKAdapter(drv_f_w0_only).check_session_health(observed_at=1000.0)
        self.assertFalse(r_f_w0_only.healthy)
        self.assertFalse(r_f_w0_only.logged_in)
        self.assertEqual(r_f_w0_only.status, SessionHealthStatus.NEEDS_ATTENTION)

        # 2d. R21.2 live logged-in NikeSK DOM: header[data-atid="header-container"] + infobox-username + infobox-deposit-value
        drv_n_r212 = FakeDriver(
            url="https://www.nike.sk/tipovanie",
            elements={
                "body": [FakeElement(text="Tipovanie")],
                'header[data-atid="header-container"]': [
                    FakeElement(
                        text="u 37,25 €",
                        visible=True,
                        children={
                            '[data-atid="infobox-username"]': [FakeElement(text="u", visible=True)],
                            '[data-atid="infobox-deposit-value"]': [FakeElement(text="37,25 €", visible=True)],
                        },
                    )
                ],
            },
        )
        r_n_r212 = NikeSKAdapter(drv_n_r212).check_session_health(observed_at=1000.0)
        self.assertTrue(r_n_r212.healthy)
        self.assertTrue(r_n_r212.logged_in)
        self.assertEqual(r_n_r212.status, SessionHealthStatus.LOGGED_IN)
        self.assertEqual(r_n_r212.balance_minor, 3725)

        # 3. NikeSK live R21 expired-session guest markers
        for label, extra_els in (
            ("header-login-button", {'button[data-atid="header-login-button"]': [FakeElement(text="Prihlásiť sa")]}),
            ("registracia", {'button[data-atid="registracia"]': [FakeElement(text="Registrovať")]}),
            ("nonregistered-icon", {'div[data-atid="tiket-header-ico-nonregistered"]': [FakeElement(text="")]}),
            ("guest-tickets-empty", {'div[class*="guestTicketsEmptyState"]': [FakeElement(text="Prihlásiť sa")]}),
        ):
            with self.subTest(nike_case=label):
                els = {
                    "body": [FakeElement(text="Moje tikety")],
                    'header[data-atid="header-container"]': [FakeElement(text="Niké")],
                }
                els.update(extra_els)
                r = NikeSKAdapter(FakeDriver(url="https://www.nike.sk/moje-tikety", elements=els)).check_session_health(observed_at=1000.0)
                self.assertFalse(r.healthy)
                self.assertFalse(r.logged_in)
                self.assertEqual(r.status, SessionHealthStatus.LOGGED_OUT)
                self.assertEqual(r.anomaly_code, AnomalyCode.LOGGED_OUT)

    def test_nike_locked_bet_box_fails_closed_as_selection_suspended(self) -> None:
        drv = FakeDriver(
            url="https://www.nike.sk/tipovanie/futbal/slovan-trnava",
            elements={
                "body": [FakeElement(text="Slovan - Trnava")],
                '[data-atid="header-user"]': [FakeElement(text="Môj účet")],
                '[data-atid="user-balance"]': [FakeElement(text="40,00 €")],
                ".te-empty .te-empty-text": [FakeElement(text="Váš tiket je prázdny")],
                '[data-atid="n1-bet-box-locked"]': [
                    FakeElement(
                        text="Trnava\n1.95",
                        attrs={"data-selection-id": "777", "data-atid": "n1-bet-box-locked"},
                        children={".bet-left": [FakeElement(text="Trnava")]},
                    )
                ],
            },
        )
        res = NikeSKAdapter(drv, poll_interval_s=0.01).prepare_leg(
            "https://www.nike.sk/tipovanie/futbal/slovan-trnava",
            "Zápas",
            "Trnava",
            5,
            Decimal("1.90"),
            selection_id="777",
        )
        self.assertFalse(res.ready)
        self.assertEqual(res.status, AdapterPrepareStatus.SELECTION_SUSPENDED)


class TestPrepareAndSubmitLeg(unittest.TestCase):
    def setUp(self):
        # Exercise the downstream click and receipt checks on synthetic DOMs.
        for cls in (FortunaSKAdapter, NikeSKAdapter):
            self.enterContext(patch.object(cls, "receipt_binding_verified", True))

    def test_fortuna_prepare_and_dry_run_halt_zero_submit_clicks_with_real_audit(self) -> None:
        drv, state = _build_fortuna_match_driver(odds="2.15")
        with tempfile.TemporaryDirectory() as tmp:
            audit_root = Path(tmp) / "audit"
            with AuditRecorder(audit_root=audit_root, bookmaker="FortunaSK", dry_run=True) as rec:
                adapter = FortunaSKAdapter(drv, audit=rec, poll_interval_s=0.01)
                prep = adapter.prepare_leg(
                    match_url="https://www.ifortuna.sk/stavkovanie/futbal/slovan-trnav",
                    market="Zápas",
                    selection="Slovan",
                    stake_eur=5,
                    min_acceptable_odds=Decimal("2.10"),
                    selection_id="ufo:opt:m1-k1-1",
                    market_id="ufo:mkt:m1-k1",
                    leg="LEG1",
                )
                self.assertTrue(prep.ready)
                self.assertEqual(prep.status, AdapterPrepareStatus.READY)
                self.assertEqual(prep.observed_odds, Decimal("2.15"))
                self.assertEqual(prep.potential_payout_cents, 1075)
                self.assertEqual(state["selection_clicks"], 1)
                self.assertEqual(state["submit_clicks"], 0)

                # Default dry_run=True -> MUST halt before submit click!
                sub = adapter.submit_leg(prep, leg="LEG1")
                self.assertEqual(sub.status, AdapterSubmitStatus.DRY_RUN_HALT)
                self.assertTrue(sub.dry_run)
                self.assertEqual(state["submit_clicks"], 0)
                self.assertIsNotNone(sub.submit_xy)

                # Calling dry_run=False without armed pilot guard MUST raise PilotLockError with 0 clicks!
                with self.assertRaises(PilotLockError):
                    adapter.submit_leg(prep, dry_run=False, leg="LEG1")
                self.assertEqual(state["submit_clicks"], 0)

                bundle = read_attempt(rec.attempt_dir)
                actions = [s["action"] for s in bundle.steps]
                self.assertIn("open_match", actions)
                self.assertIn("check_login", actions)
                self.assertIn("click_selection", actions)
                self.assertIn("read_odds", actions)
                self.assertIn("fill_stake", actions)
                self.assertIn("pre_submit_check", actions)
                self.assertIn("dry_run_halt", actions)
                halt_step = [s for s in bundle.steps if s["action"] == "dry_run_halt"][0]
                self.assertIsNotNone(halt_step["before_screenshot"])
                self.assertIsNotNone(halt_step["marked_screenshot"])
                self.assertIsNotNone(halt_step["dom_snapshot"])
                self.assertIsNotNone(halt_step["click_xy"])
                # Confirm marked PNG differs from raw before PNG (red ring drawn on copy ONLY).
                raw_bytes = (rec.attempt_dir / halt_step["before_screenshot"]).read_bytes()
                marked_bytes = (rec.attempt_dir / halt_step["marked_screenshot"]).read_bytes()
                self.assertNotEqual(raw_bytes, marked_bytes)

    def test_nike_prepare_and_armed_live_submit_accepted(self) -> None:
        drv, state = _build_nike_match_driver(odds="1.95")
        guard = PilotArmGuard.armed(arm_token="pilot-arm-nike", max_stake_eur=15, env={"PHASE_B_LIVE_EXECUTION": "1"})
        adapter = NikeSKAdapter(drv, pilot_guard=guard, poll_interval_s=0.01)
        prep = adapter.prepare_leg(
            match_url="https://www.nike.sk/tipovanie/futbal/slovan-trnava",
            market="Zápas",
            selection="Trnava",
            stake_eur=5,
            min_acceptable_odds=Decimal("1.90"),
            selection_id="777",
            market_id="555",
        )
        self.assertTrue(prep.ready)
        self.assertEqual(prep.observed_odds, Decimal("1.95"))
        self.assertEqual(prep.potential_payout_cents, 975)

        res = adapter.submit_leg(prep, dry_run=False)
        self.assertEqual(res.status, AdapterSubmitStatus.ACCEPTED)
        self.assertEqual(res.ticket_id, "NK-2002")
        self.assertEqual(res.accepted_stake_cents, 500)
        self.assertEqual(res.accepted_odds, Decimal("1.95"))
        self.assertEqual(res.storno_window_seconds, NIKE_STORNO_WINDOW_SECONDS)
        self.assertEqual(state["submit_clicks"], 1)

    def test_receipt_audit_flags_accepted_odds_below_the_shown_ones(self) -> None:
        for accepted, below in (("1.94", True), ("1.95", False), ("1.96", False)):
            with self.subTest(accepted=accepted), tempfile.TemporaryDirectory() as tmp:
                drv, state = _build_nike_match_driver(odds="1.95")
                guard = PilotArmGuard.armed(arm_token="arm-1", env={"PHASE_B_LIVE_EXECUTION": "1"})
                with AuditRecorder(audit_root=Path(tmp) / "audit", bookmaker="NikeSK", dry_run=False) as rec:
                    adapter = NikeSKAdapter(drv, audit=rec, pilot_guard=guard, poll_interval_s=0.01)
                    prep = adapter.prepare_leg(
                        "https://www.nike.sk/tipovanie/futbal/slovan-trnava", "Zápas", "Trnava", 5, Decimal("1.90"),
                        selection_id="777", market_id="555",
                    )
                    read = adapter._inspect_receipt_modal
                    adapter._inspect_receipt_modal = lambda: (r := read()) and {**r, "accepted_odds": Decimal(accepted)}
                    res = adapter.submit_leg(prep, dry_run=False)
                    steps = [s for s in read_attempt(rec.attempt_dir).steps if s["state"] == "SUBMIT_ACCEPTED"]
                # A warning only: the result, the ticket and the single click stay as they are.
                self.assertEqual((res.status, res.ticket_id, state["submit_clicks"]),
                                 (AdapterSubmitStatus.ACCEPTED, "NK-2002", 1))
                self.assertEqual((res.accepted_odds, res.observed_odds), (Decimal(accepted), Decimal("1.95")))
                self.assertEqual([s["meta"]["accepted_odds_below_shown"] for s in steps], [below])

    def test_prepare_rejects_invalid_stake_and_non_empty_betslip_and_odds_drop_and_cap(self) -> None:
        # Float stake rejected fail-closed
        drv, state = _build_fortuna_match_driver()
        adapter = FortunaSKAdapter(drv, poll_interval_s=0.01)
        bad_float = adapter.prepare_leg(
            "https://www.ifortuna.sk/match/1", "Zápas", "Slovan", 5.5, Decimal("2.00")  # type: ignore[arg-type]
        )
        self.assertFalse(bad_float.ready)
        self.assertEqual(bad_float.status, AdapterPrepareStatus.INVALID_STAKE)
        self.assertEqual(state["selection_clicks"], 0)

        # Stale betslip rejected by default
        drv_stale, state_stale = _build_fortuna_match_driver(stale_leg=True)
        res_stale = FortunaSKAdapter(drv_stale, poll_interval_s=0.01).prepare_leg(
            "https://www.ifortuna.sk/match/1", "Zápas", "Slovan", 5, Decimal("2.00")
        )
        self.assertFalse(res_stale.ready)
        self.assertEqual(res_stale.status, AdapterPrepareStatus.BETSLIP_NOT_EMPTY)
        self.assertEqual(state_stale["selection_clicks"], 0)

        # Odds drop before click
        drv_drop, state_drop = _build_fortuna_match_driver(odds="1.85")
        res_drop = FortunaSKAdapter(drv_drop, poll_interval_s=0.01).prepare_leg(
            "https://www.ifortuna.sk/match/1", "Zápas", "Slovan", 5, Decimal("2.00"), selection_id="ufo:opt:m1-k1-1"
        )
        self.assertFalse(res_drop.ready)
        self.assertEqual(res_drop.status, AdapterPrepareStatus.ODDS_DROPPED)
        self.assertEqual(state_drop["selection_clicks"], 0)

        # Stake-cap banner below requested stake
        drv_cap, _ = _build_fortuna_match_driver(odds="2.15", stake_cap_text="Maximálny vklad: 3,00 €")
        res_cap = FortunaSKAdapter(drv_cap, poll_interval_s=0.01).prepare_leg(
            "https://www.ifortuna.sk/match/1", "Zápas", "Slovan", 5, Decimal("2.00"), selection_id="ufo:opt:m1-k1-1"
        )
        self.assertFalse(res_cap.ready)
        self.assertEqual(res_cap.status, AdapterPrepareStatus.STAKE_CAPPED)
        self.assertEqual(res_cap.max_stake_cents, 300)

        # Insufficient balance
        drv_bal, state_bal = _build_fortuna_match_driver(balance_text="3,00 €")
        res_bal = FortunaSKAdapter(drv_bal, poll_interval_s=0.01).prepare_leg(
            "https://www.ifortuna.sk/match/1", "Zápas", "Slovan", 5, Decimal("2.00"), selection_id="ufo:opt:m1-k1-1"
        )
        self.assertFalse(res_bal.ready)
        self.assertEqual(res_bal.status, AdapterPrepareStatus.INSUFFICIENT_BALANCE)
        self.assertEqual(res_bal.anomaly_code, AnomalyCode.INSUFFICIENT_BALANCE)
        self.assertEqual(state_bal["selection_clicks"], 0)

        # Payout mismatch
        drv_pay, state_pay = _build_fortuna_match_driver(odds="2.15")
        state_pay["payout_override"] = "99,00 €"
        res_pay = FortunaSKAdapter(drv_pay, poll_interval_s=0.01).prepare_leg(
            "https://www.ifortuna.sk/match/1", "Zápas", "Slovan", 5, Decimal("2.00"), selection_id="ufo:opt:m1-k1-1"
        )
        self.assertFalse(res_pay.ready)
        self.assertEqual(res_pay.status, AdapterPrepareStatus.PAYOUT_MISMATCH)

    def test_submit_pre_check_odds_drop_aborts_with_zero_clicks(self) -> None:
        drv, state = _build_fortuna_match_driver(odds="2.15")
        guard = PilotArmGuard.armed(arm_token="arm-1", env={"PHASE_B_LIVE_EXECUTION": "1"})
        adapter = FortunaSKAdapter(drv, pilot_guard=guard, poll_interval_s=0.01)
        prep = adapter.prepare_leg(
            "https://www.ifortuna.sk/match/1", "Zápas", "Slovan", 5, Decimal("2.10"), selection_id="ufo:opt:m1-k1-1"
        )
        self.assertTrue(prep.ready)
        # Drop live betslip odds right before submit!
        state["leg_odds_el"].text = "1.90"
        res = adapter.submit_leg(prep, dry_run=False)
        self.assertEqual(res.status, AdapterSubmitStatus.ABORTED)
        self.assertEqual(state["submit_clicks"], 0)

    def test_submit_timeout_click_error_post_logout_incomplete_return_uncertain_zero_retry(self) -> None:
        guard = PilotArmGuard.armed(arm_token="arm-1", env={"PHASE_B_LIVE_EXECUTION": "1"})
        for mode in ("timeout", "click_error", "post_logout", "incomplete"):
            with self.subTest(mode=mode):
                drv, state = _build_fortuna_match_driver(odds="2.15", submit_mode=mode)
                adapter = FortunaSKAdapter(drv, pilot_guard=guard, poll_interval_s=0.01)
                prep = adapter.prepare_leg(
                    "https://www.ifortuna.sk/match/1",
                    "Zápas",
                    "Slovan",
                    5,
                    Decimal("2.10"),
                    selection_id="ufo:opt:m1-k1-1",
                )
                self.assertTrue(prep.ready)
                res = adapter.submit_leg(prep, dry_run=False, receipt_timeout_s=0.05)
                self.assertEqual(res.status, AdapterSubmitStatus.UNCERTAIN)
                self.assertEqual(res.anomaly_code, AnomalyCode.UNCERTAIN)
                # CRITICAL INVARIANT: strictly 1 click, ZERO blind retries!
                self.assertEqual(state["submit_clicks"], 1)

    def test_submit_capped_and_rejected(self) -> None:
        guard = PilotArmGuard.armed(arm_token="arm-1", env={"PHASE_B_LIVE_EXECUTION": "1"})
        # Fractional capped acceptance (413 cents = 4.13 EUR on a 10 EUR leg) must write
        # consistent stake_cents=413 and stake_eur="4.13" (never 10!) into timeline.jsonl.
        drv_cap, state_cap = _build_fortuna_match_driver(
            odds="2.15", submit_mode="accept", accepted_stake_cents=413
        )
        with tempfile.TemporaryDirectory() as tmp:
            with AuditRecorder(audit_root=Path(tmp) / "audit", bookmaker="FortunaSK", dry_run=False) as rec:
                ad_cap = FortunaSKAdapter(drv_cap, audit=rec, pilot_guard=guard, poll_interval_s=0.01)
                prep = ad_cap.prepare_leg(
                    "https://www.ifortuna.sk/match/1",
                    "Zápas",
                    "Slovan",
                    10,
                    Decimal("2.10"),
                    selection_id="ufo:opt:m1-k1-1",
                )
                res_cap = ad_cap.submit_leg(prep, dry_run=False)
                self.assertEqual(res_cap.status, AdapterSubmitStatus.CAPPED)
                self.assertEqual(res_cap.accepted_stake_cents, 413)
                self.assertEqual(res_cap.storno_window_seconds, FORTUNA_STORNO_WINDOW_SECONDS)
                self.assertEqual(state_cap["submit_clicks"], 1)
                receipt_steps = [s for s in read_attempt(rec.attempt_dir).steps if s["action"] == "read_receipt"]
                self.assertEqual(len(receipt_steps), 1)
                self.assertEqual(receipt_steps[0]["stake_cents"], 413)
                self.assertEqual(receipt_steps[0]["stake_eur"], "4.13")

        drv_rej, state_rej = _build_fortuna_match_driver(odds="2.15", submit_mode="reject")
        ad_rej = FortunaSKAdapter(drv_rej, pilot_guard=guard, poll_interval_s=0.01)
        prep2 = ad_rej.prepare_leg(
            "https://www.ifortuna.sk/match/1", "Zápas", "Slovan", 5, Decimal("2.10"), selection_id="ufo:opt:m1-k1-1"
        )
        res_rej = ad_rej.submit_leg(prep2, dry_run=False)
        self.assertEqual(res_rej.status, AdapterSubmitStatus.REJECTED)
        self.assertEqual(state_rej["submit_clicks"], 1)


class TestCancelLegOnlineAndDualProof(unittest.TestCase):
    def test_ticket_limit_rechecked_at_both_storno_clicks(self):
        for stage, expected, triggers in (("entry", StornoStatus.STORNO_FAILED, 0),
                                          ("rollback", StornoStatus.STORNO_FAILED, 0),
                                          ("trigger", StornoStatus.STORNO_FAILED, 0),
                                          ("confirm", StornoStatus.UNCERTAIN, 1),
                                          ("rollback_confirm", StornoStatus.UNCERTAIN, 1),
                                          ("open", StornoStatus.STORNO_CONFIRMED, 1)):
            with self.subTest(stage=stage):
                drv, state = _build_storno_driver(bookmaker="FortunaSK", ticket_id="FT-9001",
                                                  synthetic_proof=stage == "open", proof_at="1001")

                def clock():
                    if stage == "rollback":
                        return 1000.5
                    if stage == "rollback_confirm":
                        return 1001.0 if state["storno_clicks"] else 1002.0
                    expired = (stage == "entry" or (stage == "trigger" and drv.screenshot_count)
                               or (stage == "confirm" and state["storno_clicks"]))
                    return 1005.0 if expired else 1001.0

                request = CancelTicketRequest("exec", "intent", "cmd", "FortunaSK", "FT-9001",
                                              500, 1000., 1001., ticket_storno_deadline_at=1005.)
                guard = PilotArmGuard.armed(arm_token="offline", env={"PHASE_B_LIVE_EXECUTION": "1"})
                adapter = FortunaSKAdapter(drv, pilot_guard=guard, clock=clock, poll_interval_s=0.01)
                result = adapter.cancel_leg_online(request, dry_run=False)
                self.assertEqual(result.status, expected)
                if stage == "confirm":
                    self.assertIn("storno_window_expired", result.reason)
                self.assertEqual((state["storno_clicks"], state["confirm_clicks"]), (triggers, int(stage == "open")))

    def test_original_incomplete_native_rows_never_verify_storno(self) -> None:
        for bm, tid in (("FortunaSK", "FT-9001"), ("NikeSK", "NK-2002")):
            with self.subTest(bookmaker=bm):
                drv, state = _build_storno_driver(bookmaker=bm, ticket_id=tid, stake_cents=500, mode="dual_proof")
                guard = PilotArmGuard.armed(arm_token="arm-storno", env={"PHASE_B_LIVE_EXECUTION": "1"})
                adapter = get_execution_adapter(bm, drv, pilot_guard=guard, poll_interval_s=0.01)
                res = adapter.cancel_leg_online(tid, accepted_at=1000.0, expected_stake_eur=5, dry_run=False,
                                                now_ts=1050.0, confirm_timeout_s=0.05)
                self.assertEqual(res.status, StornoStatus.STORNO_UNVERIFIED)
                self.assertFalse(res.verified)
                self.assertEqual((state["storno_clicks"], state["confirm_clicks"]), (1, 1))

    def test_storno_dry_run_zero_clicks_and_armed_dual_proof_confirmed(self) -> None:
        for bm, tid, win_sec in (
            ("FortunaSK", "FT-9001", FORTUNA_STORNO_WINDOW_SECONDS),
            ("NikeSK", "NK-2002", NIKE_STORNO_WINDOW_SECONDS),
        ):
            with self.subTest(bookmaker=bm):
                drv, state = _build_storno_driver(bookmaker=bm, ticket_id=tid, stake_cents=500, mode="dual_proof", synthetic_proof=True)
                guard = PilotArmGuard.armed(arm_token="arm-storno", env={"PHASE_B_LIVE_EXECUTION": "1"})
                adapter = get_execution_adapter(bm, drv, pilot_guard=guard, poll_interval_s=0.01)

                # Default dry_run=True -> 0 clicks!
                dry = adapter.cancel_leg_online(tid, accepted_at=1000.0, expected_stake_eur=5, now_ts=1050.0)
                self.assertEqual(dry.status, StornoStatus.DRY_RUN_HALT)
                self.assertTrue(dry.dry_run)
                self.assertFalse(dry.verified)
                self.assertEqual(dry.storno_window_seconds, win_sec)
                self.assertIsNotNone(dry.storno_xy)
                self.assertEqual(state["storno_clicks"], 0)
                self.assertEqual(state["confirm_clicks"], 0)

                # Armed live dual-proof storno -> STORNO_CONFIRMED + attempt.json storno.dual_proof_confirmed=True!
                with tempfile.TemporaryDirectory() as tmp:
                    with AuditRecorder(audit_root=Path(tmp) / "audit", bookmaker=bm, dry_run=False) as rec:
                        live = adapter.cancel_leg_online(
                            tid,
                            accepted_at=1000.0,
                            expected_stake_eur=5,
                            dry_run=False,
                            audit=rec,
                            now_ts=1050.0,
                        )
                        self.assertEqual(live.status, StornoStatus.STORNO_CONFIRMED)
                        self.assertTrue(live.verified)
                        self.assertFalse(live.balance_delta_only)
                        self.assertIsNotNone(live.ticket_id_cancelled_proof)
                        self.assertIsNotNone(live.ledger_credit_proof)
                        self.assertIsNotNone(live.dual_proof)
                        self.assertEqual(state["storno_clicks"], 1)
                        self.assertEqual(state["confirm_clicks"], 1)
                        summary = read_attempt(rec.attempt_dir).summary
                        self.assertTrue(summary.storno["triggered"])
                        self.assertEqual(summary.storno["ticket_id"], tid)
                        self.assertEqual(summary.storno["status"], "storno_confirmed")
                        self.assertTrue(summary.storno["dual_proof_confirmed"])

    def test_balance_delta_only_and_incomplete_proofs_fail_closed(self) -> None:
        guard = PilotArmGuard.armed(arm_token="arm-storno", env={"PHASE_B_LIVE_EXECUTION": "1"})
        for mode, expect_bal_only in (
            ("balance_delta_only", True),
            ("cancel_only", False),
            ("ledger_only", False),
            ("wrong_amount", False),
            ("same_ref", False),
        ):
            with self.subTest(mode=mode):
                drv, _ = _build_storno_driver(bookmaker="FortunaSK", ticket_id="FT-9001", stake_cents=500, mode=mode, synthetic_proof=True)
                adapter = FortunaSKAdapter(drv, pilot_guard=guard, poll_interval_s=0.01)
                res = adapter.cancel_leg_online(
                    "FT-9001",
                    accepted_at=1000.0,
                    expected_stake_eur=5,
                    dry_run=False,
                    confirm_timeout_s=0.05,
                    now_ts=1050.0,
                )
                self.assertEqual(res.status, StornoStatus.STORNO_UNVERIFIED)
                self.assertFalse(res.verified)
                self.assertEqual(res.anomaly_code, AnomalyCode.STORNO_UNVERIFIED)
                if expect_bal_only:
                    self.assertTrue(res.balance_delta_only)
                    self.assertEqual(res.balance_delta_cents, 500)

        # Also verify attempt.json keeps dual_proof_confirmed=False on balance-delta-only!
        drv_bd, _ = _build_storno_driver(bookmaker="FortunaSK", ticket_id="FT-9001", stake_cents=500, mode="balance_delta_only")
        with tempfile.TemporaryDirectory() as tmp:
            with AuditRecorder(audit_root=Path(tmp) / "audit", bookmaker="FortunaSK", dry_run=False) as rec:
                res_bd = FortunaSKAdapter(drv_bd, audit=rec, pilot_guard=guard, poll_interval_s=0.01).cancel_leg_online(
                    "FT-9001",
                    accepted_at=1000.0,
                    expected_stake_eur=5,
                    dry_run=False,
                    confirm_timeout_s=0.05,
                    now_ts=1050.0,
                )
                self.assertEqual(res_bd.status, StornoStatus.STORNO_UNVERIFIED)
                summary_bd = read_attempt(rec.attempt_dir).summary
                self.assertTrue(summary_bd.storno["triggered"])
                self.assertFalse(summary_bd.storno["dual_proof_confirmed"])
                self.assertEqual(summary_bd.storno["status"], "storno_unverified_balance_delta_only")

    def test_storno_window_expired_disabled_rejected_and_uncertain(self) -> None:
        guard = PilotArmGuard.armed(arm_token="arm-storno", env={"PHASE_B_LIVE_EXECUTION": "1"})

        # Window expired by timestamp (NikeSK > 300s, FortunaSK > 600s) -> 0 clicks!
        drv_n, st_n = _build_storno_driver(bookmaker="NikeSK", ticket_id="NK-2002")
        res_exp_n = NikeSKAdapter(drv_n, pilot_guard=guard).cancel_leg_online(
            "NK-2002", accepted_at=1000.0, expected_stake_eur=5, dry_run=False, now_ts=1305.0
        )
        self.assertEqual(res_exp_n.status, StornoStatus.STORNO_FAILED)
        self.assertEqual(res_exp_n.anomaly_code, AnomalyCode.STORNO_WINDOW_EXPIRED)
        self.assertEqual(st_n["storno_clicks"], 0)

        drv_f, st_f = _build_storno_driver(bookmaker="FortunaSK", ticket_id="FT-9001")
        res_exp_f = FortunaSKAdapter(drv_f, pilot_guard=guard).cancel_leg_online(
            "FT-9001", accepted_at=1000.0, expected_stake_eur=5, dry_run=False, now_ts=1605.0
        )
        self.assertEqual(res_exp_f.status, StornoStatus.STORNO_FAILED)
        self.assertEqual(res_exp_f.anomaly_code, AnomalyCode.STORNO_WINDOW_EXPIRED)
        self.assertEqual(st_f["storno_clicks"], 0)

        # Countdown 00:00 -> STORNO_FAILED, 0 clicks
        drv_cd, st_cd = _build_storno_driver(bookmaker="FortunaSK", ticket_id="FT-9001", mode="expired_countdown")
        res_cd = FortunaSKAdapter(drv_cd, pilot_guard=guard).cancel_leg_online(
            "FT-9001", accepted_at=1000.0, expected_stake_eur=5, dry_run=False, now_ts=1050.0
        )
        self.assertEqual(res_cd.status, StornoStatus.STORNO_FAILED)
        self.assertEqual(res_cd.anomaly_code, AnomalyCode.STORNO_WINDOW_EXPIRED)
        self.assertEqual(st_cd["storno_clicks"], 0)

        # Disabled storno button -> STORNO_FAILED, 0 clicks
        drv_dis, st_dis = _build_storno_driver(bookmaker="FortunaSK", ticket_id="FT-9001", mode="disabled")
        res_dis = FortunaSKAdapter(drv_dis, pilot_guard=guard).cancel_leg_online(
            "FT-9001", dry_run=False, now_ts=1050.0
        )
        self.assertEqual(res_dis.status, StornoStatus.STORNO_FAILED)
        self.assertEqual(st_dis["storno_clicks"], 0)

        # Explicit storno rejection banner -> STORNO_FAILED
        drv_rej, _ = _build_storno_driver(bookmaker="FortunaSK", ticket_id="FT-9001", mode="rejected")
        res_rej = FortunaSKAdapter(drv_rej, pilot_guard=guard, poll_interval_s=0.01).cancel_leg_online(
            "FT-9001", dry_run=False, confirm_timeout_s=0.05, now_ts=1050.0
        )
        self.assertEqual(res_rej.status, StornoStatus.STORNO_FAILED)
        self.assertEqual(res_rej.anomaly_code, AnomalyCode.STORNO_FAILED)

        # Click exception -> UNCERTAIN, strictly 1 click (ZERO retry!)
        drv_err, st_err = _build_storno_driver(bookmaker="FortunaSK", ticket_id="FT-9001", mode="click_error")
        res_err = FortunaSKAdapter(drv_err, pilot_guard=guard, poll_interval_s=0.01).cancel_leg_online(
            "FT-9001", dry_run=False, now_ts=1050.0
        )
        self.assertEqual(res_err.status, StornoStatus.UNCERTAIN)
        self.assertEqual(res_err.anomaly_code, AnomalyCode.UNCERTAIN)
        self.assertEqual(st_err["storno_clicks"], 1)


class TestQueryTicketStatusAndCoreBridge(unittest.TestCase):
    def test_query_ticket_status_read_only_and_dual_proof(self) -> None:
        drv, state = _build_storno_driver(bookmaker="FortunaSK", ticket_id="FT-9001", stake_cents=500)
        adapter = FortunaSKAdapter(drv, poll_interval_s=0.01)
        q1 = adapter.query_ticket_status("FT-9001", navigate=False, now_ts=1050.0)
        self.assertEqual(q1.status, TicketStatus.PENDING)
        self.assertEqual(q1.accepted_stake_cents, 500)
        self.assertEqual(state["storno_clicks"], 0)

        # Mutate to cancelled + ledger credit -> delayed dual-proof confirmed!
        row = drv.elements['[data-test="open-ticket-row"]'][1]
        row.attrs["data-ticket-status"] = "stornovaný"
        row.attrs["data-cancellation-ref"] = "C-9001"
        drv.elements['[data-test="ledger-credit-row"]'] = [
            FakeElement(
                text="Storno FT-9001",
                attrs={
                    "data-ticket-id": "FT-9001",
                    "data-ledger-entry-id": "L-9001",
                    "data-refunded-cents": "500",
                    "data-ledger-source": "ledger_credit",
                },
            )
        ]
        incomplete = adapter.query_ticket_status("FT-9001", accepted_at=1000.0, expected_stake_eur=5, navigate=False, now_ts=1060.0)
        self.assertFalse(incomplete.dual_proof_confirmed)
        row.attrs.update({"data-cancelled-at": "1050", "data-evidence-type": "provider_ticket_cancelled",
                          "data-bookmaker": "FortunaSK"})
        drv.elements['[data-test="ledger-credit-row"]'][0].attrs.update(_synthetic_credit_fields())
        q2 = adapter.query_ticket_status("FT-9001", accepted_at=1000.0, expected_stake_eur=5, navigate=False, now_ts=1060.0)
        self.assertEqual(q2.status, TicketStatus.CANCELLED)
        self.assertTrue(q2.dual_proof_confirmed)
        core_ts = q2.to_core_result()
        self.assertEqual(core_ts.status, TicketStatus.CANCELLED)
        self.assertIsNotNone(core_ts.dual_proof)

    def test_core_execution_adapter_bridge_protocol(self) -> None:
        self.enterContext(patch.object(FortunaSKAdapter, "receipt_binding_verified", True))
        drv, state = _build_fortuna_match_driver(odds="2.15")
        guard = PilotArmGuard.armed(arm_token="bridge-tok", env={"PHASE_B_LIVE_EXECUTION": "1"})
        adapter = FortunaSKAdapter(drv, pilot_guard=guard, poll_interval_s=0.01)
        bridge = CoreExecutionAdapterBridge(adapter, dry_run=False, pilot_guard=guard)
        self.assertIsInstance(bridge, BookmakerExecutionAdapter)

        p_req = PrepareLegRequest(
            execution_id="exec-1",
            command_id="cmd-1",
            leg_role=LegRole.LEG1,
            bookmaker="FortunaSK",
            requested_stake_cents=500,
            expected_odds=Decimal("2.15"),
            requested_at=1000.0,
            outcome="Slovan",
            market_id="ufo:mkt:m1-k1",
            selection_id="ufo:opt:m1-k1-1",
            metadata={
                "match_url": "https://www.ifortuna.sk/stavkovanie/futbal/slovan-trnav",
                "market": "Zápas",
                "selection": "Slovan",
                "min_acceptable_odds": Decimal("2.10"),
            },
        )
        p_res = bridge.prepare_leg(p_req)
        self.assertEqual(p_res.status, PrepareStatus.READY)
        self.assertIsNotNone(p_res.prepare_token)

        s_req = SubmitLegRequest(
            execution_id="exec-1",
            intent_id="intent-1",
            command_id="cmd-2",
            leg_role=LegRole.LEG1,
            bookmaker="FortunaSK",
            stake_cents=500,
            expected_odds=Decimal("2.15"),
            submitted_at=1001.0,
            prepare_token=p_res.prepare_token,
        )
        inspect = adapter._inspect_receipt_modal
        def native_receipt():
            row = inspect()
            return None if row is None else dict(row, accepted_at=1001.5, observed_at=1002.)
        with patch.object(adapter, "_inspect_receipt_modal", side_effect=native_receipt):
            s_res = bridge.submit_leg(s_req)
        self.assertEqual(s_res.status, SubmitStatus.ACCEPTED)
        self.assertEqual(s_res.accepted_at, 1001.5)
        self.assertEqual(s_res.ticket_id, "FT-9001")
        self.assertEqual(state["submit_clicks"], 1)


class TestDriverSecurityAndProfileLocks(unittest.TestCase):
    def test_assert_safe_http_url(self) -> None:
        self.assertEqual(assert_safe_http_url("https://www.ifortuna.sk/test"), "https://www.ifortuna.sk/test")
        for bad in (
            "",
            "javascript:alert(1)",
            "file:///etc/passwd",
            "https://user:pass@www.ifortuna.sk/",
            "https://www.ifortuna.sk/\nheader",
        ):
            with self.assertRaises(UnsafeNavigationUrlError):
                assert_safe_http_url(bad)

    def test_cleanup_stale_profile_locks_dead_vs_live_vs_foreign(self) -> None:
        host = socket.gethostname()
        with tempfile.TemporaryDirectory() as tmp:
            prof = Path(tmp) / "FortunaSK"
            prof.mkdir(mode=0o700)
            # Dead same-host PID symlink -> safely cleaned!
            (prof / "SingletonLock").symlink_to(f"{host}-99999999")
            (prof / "SingletonCookie").symlink_to("dead-cookie")
            (prof / "DevToolsActivePort").write_text("9299\n/devtools/browser/abc\n", encoding="utf-8")
            removed = cleanup_stale_profile_locks(prof)
            self.assertIn("SingletonLock", removed)
            self.assertIn("DevToolsActivePort", removed)
            self.assertFalse((prof / "SingletonLock").exists())

            # Live current PID -> REFUSED!
            (prof / "SingletonLock").symlink_to(f"{host}-{os.getpid()}")
            with self.assertRaises(BrowserDriverError):
                cleanup_stale_profile_locks(prof)
            (prof / "SingletonLock").unlink()

            # Foreign hostname -> REFUSED!
            (prof / "SingletonLock").symlink_to("other-host-99999999")
            with self.assertRaises(BrowserDriverError):
                cleanup_stale_profile_locks(prof)
            (prof / "SingletonLock").unlink()

            # Path traversal -> REFUSED!
            with self.assertRaises(BrowserDriverError):
                cleanup_stale_profile_locks(Path(tmp) / ".." / "FortunaSK")

    def test_per_call_audit_override_and_selector_provenance_and_scoped_storno_text(self) -> None:
        from surebet.execution.adapters import (
            FORTUNA_ACTIVE_SELECTORS,
            FORTUNA_TICKETS_URL,
            NIKE_ACTIVE_SELECTORS,
            NIKE_TICKETS_URL,
            SELECTOR_STATUS_HYBRID_LIVE_R21,
        )

        self.assertEqual(FORTUNA_ACTIVE_SELECTORS.default_tickets_url, "/user/betslips")
        self.assertEqual(FORTUNA_TICKETS_URL, "/user/betslips")
        self.assertEqual(NIKE_ACTIVE_SELECTORS.default_tickets_url, "/moje-tikety")
        self.assertEqual(NIKE_TICKETS_URL, "/moje-tikety")
        self.assertEqual(FORTUNA_ACTIVE_SELECTORS.selector_status, SELECTOR_STATUS_HYBRID_LIVE_R21)
        self.assertEqual(NIKE_ACTIVE_SELECTORS.selector_status, SELECTOR_STATUS_HYBRID_LIVE_R21)
        self.assertEqual(FORTUNA_ACTIVE_SELECTORS.selector_provenance["logged_out_indicators"], "verified_live_r21_2")
        self.assertEqual(FORTUNA_ACTIVE_SELECTORS.selector_provenance["balance_display"], "verified_live_r21_2")
        self.assertEqual(NIKE_ACTIVE_SELECTORS.selector_provenance["balance_display"], "verified_live_r21_2")
        self.assertEqual(
            FORTUNA_ACTIVE_SELECTORS.selector_provenance["storno_controls"],
            "provisional_unobserved_authenticated",
        )
        self.assertEqual(
            NIKE_ACTIVE_SELECTORS.selector_provenance["header_and_logged_out_indicators"],
            "verified_live_r21",
        )
        self.assertEqual(
            NIKE_ACTIVE_SELECTORS.selector_provenance["storno_controls"],
            "provisional_unobserved_authenticated",
        )
        self.assertIn('button[data-test="betslip-clear-open-button"]', FORTUNA_ACTIVE_SELECTORS.betslip_clear_button)
        self.assertIn("span.odds-button__name", FORTUNA_ACTIVE_SELECTORS.selection_label_subselectors)
        self.assertIn("span.odds-button__value-current", FORTUNA_ACTIVE_SELECTORS.selection_odds_subselectors)

        # Verify per-call audit= override records to the passed recorder (not self.audit)
        drv, _ = _build_fortuna_match_driver(odds="2.15")
        with tempfile.TemporaryDirectory() as tmp:
            # Verify R21.2 single-tab saved-session cleanup preserves Cookies & restore_on_startup=1
            from surebet.execution.adapters.driver import (
                clear_saved_session_tabs,
                enforce_single_cdp_tab,
                ensure_persist_session_cookies_pref,
            )

            prof = Path(tmp) / "FortunaSK"
            (prof / "Default" / "Sessions").mkdir(parents=True, mode=0o700)
            (prof / "Default" / "Sessions" / "Session_1").write_bytes(b"tabs")
            (prof / "Default" / "Sessions" / "Tabs_1").write_bytes(b"tabs")
            (prof / "Default" / "Last Session").write_bytes(b"legacy")
            (prof / "Default" / "Cookies").write_bytes(b"keep-my-cookies")
            ensure_persist_session_cookies_pref(prof)
            removed = clear_saved_session_tabs(prof)
            self.assertIn("Default/Sessions", removed)
            self.assertIn("Default/Last Session", removed)
            self.assertFalse((prof / "Default" / "Sessions").exists())
            self.assertFalse((prof / "Default" / "Last Session").exists())
            self.assertEqual((prof / "Default" / "Cookies").read_bytes(), b"keep-my-cookies")
            prefs = json.loads((prof / "Default" / "Preferences").read_text(encoding="utf-8"))
            self.assertEqual(prefs["session"]["restore_on_startup"], 1)
            self.assertEqual(prefs["profile"]["exit_type"], "Normal")
            self.assertTrue(prefs["profile"]["exited_cleanly"])

            # Verify enforce_single_cdp_tab closes extra page targets and leaves strictly 1
            class _FakeCdp:
                def __init__(self) -> None:
                    self.targets = [
                        {"targetId": "keep", "type": "page", "url": "https://www.ifortuna.sk/"},
                        {"targetId": "extra1", "type": "page", "url": "about:blank"},
                        {"targetId": "extra2", "type": "page", "url": "https://www.ifortuna.sk/stavkovanie"},
                        {"targetId": "sw1", "type": "service_worker", "url": "https://www.ifortuna.sk/sw.js"},
                    ]
                    self.closed: list[str] = []

                def send(self, method: str, params=None):
                    if method == "Target.getTargets":
                        return {"targetInfos": list(self.targets)}
                    if method == "Target.closeTarget":
                        tid = params["targetId"]
                        self.closed.append(tid)
                        self.targets = [t for t in self.targets if t["targetId"] != tid]
                        return {"success": True}
                    raise AssertionError(method)

            fc = _FakeCdp()
            rem_count = enforce_single_cdp_tab(fc, "keep")
            self.assertEqual(rem_count, 1)
            self.assertEqual(fc.closed, ["extra1", "extra2"])

            rec_a = AuditRecorder(audit_root=Path(tmp) / "a", bookmaker="FortunaSK", dry_run=True)
            rec_b = AuditRecorder(audit_root=Path(tmp) / "b", bookmaker="FortunaSK", dry_run=True)
            try:
                adapter = FortunaSKAdapter(drv, audit=rec_a, poll_interval_s=0.01)
                prep = adapter.prepare_leg(
                    "https://www.ifortuna.sk/match/1",
                    "Zápas",
                    "Slovan",
                    5,
                    Decimal("2.10"),
                    selection_id="ufo:opt:m1-k1-1",
                    audit=rec_b,
                    leg="LEG1",
                )
                self.assertTrue(prep.ready)
                self.assertEqual(len(read_attempt(rec_a.attempt_dir).steps), 0)
                self.assertGreaterEqual(len(read_attempt(rec_b.attempt_dir).steps), 4)
            finally:
                rec_a.close()
                rec_b.close()

        # Verify Fortuna scoped "Storno" text button fallback strictly inside matched ticket row ONLY
        other_clicks = {"n": 0}
        target_clicks = {"n": 0}
        other_row = FakeElement(
            text="Tiket FT-OTHER",
            attrs={"data-ticket-id": "FT-OTHER", "data-ticket-status": "otvorený", "data-stake-cents": "500"},
            children={
                "button": [
                    FakeElement(
                        text="Stornovať",
                        on_click=lambda _: other_clicks.__setitem__("n", other_clicks["n"] + 1),
                    )
                ]
            },
        )
        target_row = FakeElement(
            text="Tiket FT-TARGET",
            attrs={"data-ticket-id": "FT-TARGET", "data-ticket-status": "otvorený", "data-stake-cents": "500"},
            children={
                "button": [
                    FakeElement(
                        text="Stornovať",
                        bbox=BoundingBox(30, 30, 40, 20),
                        on_click=lambda _: target_clicks.__setitem__("n", target_clicks["n"] + 1),
                    )
                ]
            },
        )
        drv_s = FakeDriver(
            url="https://www.ifortuna.sk/user/betslips",
            elements={
                "body": [FakeElement(text="Moje tikety")],
                "div#my-account-app": [FakeElement(text="Môj účet 40,00 €")],
                '[data-test="open-ticket-row"]': [other_row, target_row],
            },
        )
        dry_s = FortunaSKAdapter(drv_s).cancel_leg_online("FT-TARGET", dry_run=True, now_ts=1050.0)
        self.assertEqual(dry_s.status, StornoStatus.DRY_RUN_HALT)
        self.assertEqual(dry_s.storno_xy, (50, 40))
        self.assertEqual(other_clicks["n"], 0)
        self.assertEqual(target_clicks["n"], 0)


class TestAgReviewHardeningRegressions(unittest.TestCase):
    """Regression suite covering every P0, P1, and P2 finding from AG-REVIEW (#41/#42/#43)."""

    def test_p0_2_partial_refund_omitted_expected_and_missing_row_stake_fails_closed(self) -> None:
        # 400c refund on a 500c ticket, caller omits expected_stake_cents/expected_refund_cents,
        # AND ticket row has NO data-stake-cents / data-stake -> MUST fail closed STORNO_UNVERIFIED!
        guard = PilotArmGuard.armed(arm_token="arm-p02", env={"PHASE_B_LIVE_EXECUTION": "1"})
        drv, _ = _build_storno_driver(bookmaker="FortunaSK", ticket_id="FT-500", stake_cents=500, mode="wrong_amount", synthetic_proof=True)
        # Strip stake metadata/text from the ticket row so row_stake_cents is None.
        row = drv.elements['[data-test="open-ticket-row"]'][1]
        row.attrs.pop("data-stake-cents", None)
        row.attrs.pop("data-stake", None)
        row.text = "Tiket FT-500 otvorený"

        adapter = FortunaSKAdapter(drv, pilot_guard=guard, poll_interval_s=0.01)
        res = adapter.cancel_leg_online("FT-500", dry_run=False, confirm_timeout_s=0.05, now_ts=1050.0)
        self.assertEqual(res.status, StornoStatus.STORNO_UNVERIFIED)
        self.assertFalse(res.verified)
        self.assertEqual(res.anomaly_code, AnomalyCode.STORNO_UNVERIFIED)
        # Both rows exist and the amount is short. Neither half may leave that response.
        self.assertIsNotNone(adapter._extract_ticket_id_cancelled_proof("FT-500", observed_at=1050.0))
        credit = adapter._extract_ledger_credit_proof("FT-500", observed_at=1050.0)
        self.assertIsNotNone(credit)
        self.assertEqual(credit.refunded_cents, 400)
        self.assertIsNone(res.ticket_id_cancelled_proof)
        self.assertIsNone(res.ledger_credit_proof)
        self.assertIsNone(res.dual_proof)

        # query_ticket_status MUST also refuse self-validating ledger_proof.refunded_cents when expected is absent.
        q_unv = adapter.query_ticket_status("FT-500", navigate=False, now_ts=1060.0)
        self.assertEqual(q_unv.status, TicketStatus.CANCELLED)
        self.assertFalse(q_unv.dual_proof_confirmed)
        self.assertEqual(q_unv.anomaly_code, AnomalyCode.STORNO_UNVERIFIED)

        # Explicit conflicting expected_refund_cents vs expected_stake_cents fails closed before clicking.
        drv2, state2 = _build_storno_driver(bookmaker="FortunaSK", ticket_id="FT-501", stake_cents=500, mode="dual_proof", synthetic_proof=True)
        ad2 = FortunaSKAdapter(drv2, pilot_guard=guard, poll_interval_s=0.01)
        with self.assertRaises(ValueError):
            ad2.cancel_leg_online(
                "FT-501",
                expected_refund_cents=500,
                expected_stake_cents=600,
                dry_run=False,
                now_ts=1050.0,
            )
        self.assertEqual(state2["storno_clicks"], 0)

        # Explicit expected_refund_cents + placed_at alias succeeds on exact full refund.
        res_ok = ad2.cancel_leg_online(
            "FT-501",
            placed_at=1000.0,
            expected_refund_cents=500,
            dry_run=False,
            now_ts=1050.0,
        )
        self.assertEqual(res_ok.status, StornoStatus.STORNO_CONFIRMED)
        self.assertTrue(res_ok.verified)

    def test_p0_4_str_enum_equals_value_and_audit_attempt_session_artifacts(self) -> None:
        # Every (str, Enum) / StrEnum in adapters MUST satisfy str(e) == f"{e}" == e.value.
        for enum_cls in (
            AnomalyCode,
            SessionHealthStatus,
            AdapterPrepareStatus,
            AdapterSubmitStatus,
            StornoStatus,
        ):
            for member in enum_cls:
                self.assertEqual(str(member), member.value)
                self.assertEqual(f"{member}", member.value)

        # Duck-typed AG-PILOT-CORE AuditAttemptSession (save_screenshot + filename record_step, NO before_png/dom_html).
        with tempfile.TemporaryDirectory() as tmp:
            attempt_dir = Path(tmp) / "attempt_core"
            attempt_dir.mkdir(mode=0o700)

            class FakeAuditAttemptSession:
                def __init__(self, root: Path) -> None:
                    self.attempt_dir = root
                    self.step_count = 0
                    self.saved_screenshots: list[tuple[int, str, str, bytes, str]] = []
                    self.steps: list[dict[str, Any]] = []

                def save_screenshot(self, *, step_seq: int, action: str, phase: str, png_bytes: bytes) -> str:
                    fname = f"{step_seq:03d}_{action}_{phase}.png"
                    (self.attempt_dir / fname).write_bytes(png_bytes)
                    self.saved_screenshots.append((step_seq, action, phase, png_bytes, fname))
                    return fname

                def record_step(
                    self,
                    *,
                    state: str,
                    action: str,
                    bookmaker: Optional[str] = None,
                    leg: Optional[str] = None,
                    selector: Optional[str] = None,
                    click_xy: Optional[dict[str, int]] = None,
                    outcome: Optional[str] = None,
                    error_code: Optional[str] = None,
                    error: Optional[str] = None,
                    before_screenshot: Optional[str] = None,
                    after_screenshot: Optional[str] = None,
                    marked_screenshot: Optional[str] = None,
                    dom_snapshot: Optional[str] = None,
                    meta: Optional[dict[str, Any]] = None,
                    ts: Optional[float] = None,
                ) -> int:
                    self.step_count += 1
                    self.steps.append(
                        {
                            "step_seq": self.step_count,
                            "state": state,
                            "action": action,
                            "bookmaker": bookmaker,
                            "leg": leg,
                            "selector": selector,
                            "click_xy": click_xy,
                            "outcome": outcome,
                            "error_code": error_code,
                            "error": error,
                            "before_screenshot": before_screenshot,
                            "after_screenshot": after_screenshot,
                            "marked_screenshot": marked_screenshot,
                            "dom_snapshot": dom_snapshot,
                            "meta": meta,
                            "ts": ts,
                        }
                    )
                    return self.step_count

            session = FakeAuditAttemptSession(attempt_dir)
            drv, state = _build_fortuna_match_driver(odds="2.15")
            # Inject canary secret in betslip DOM to verify sanitize_dom_html + 0600 file write.
            state["betslip_wrapper"].html = (
                '<aside data-test="betslip">'
                '<input type="text" data-test="user-password" value="LeakPass1">'
                "</aside>"
            )
            adapter = FortunaSKAdapter(drv, audit=session, poll_interval_s=0.01)
            prep = adapter.prepare_leg(
                "https://www.ifortuna.sk/match/1",
                "Zápas",
                "Slovan",
                5,
                Decimal("2.10"),
                selection_id="ufo:opt:m1-k1-1",
                leg="LEG1",
            )
            self.assertTrue(prep.ready)
            halt = adapter.submit_leg(prep, dry_run=True, leg="LEG1")
            self.assertEqual(halt.status, AdapterSubmitStatus.DRY_RUN_HALT)
            self.assertEqual(state["submit_clicks"], 0)

            halt_steps = [s for s in session.steps if s["action"] == "dry_run_halt"]
            self.assertEqual(len(halt_steps), 1)
            hs = halt_steps[0]
            self.assertIsNotNone(hs["before_screenshot"])
            self.assertIsNotNone(hs["marked_screenshot"])
            self.assertIsNotNone(hs["dom_snapshot"])
            self.assertIsInstance(hs["ts"], float)
            self.assertTrue((attempt_dir / hs["before_screenshot"]).is_file())
            self.assertTrue((attempt_dir / hs["marked_screenshot"]).is_file())
            # Marked PNG must have red ring rendered on PNG copy (differs from raw PNG).
            self.assertNotEqual(
                (attempt_dir / hs["before_screenshot"]).read_bytes(),
                (attempt_dir / hs["marked_screenshot"]).read_bytes(),
            )
            # Sanitized DOM snapshot file must exist with strict 0600 mode and redacted canary.
            dom_path = attempt_dir / hs["dom_snapshot"]
            self.assertTrue(dom_path.is_file())
            self.assertEqual(stat.S_IMODE(os.lstat(dom_path).st_mode), 0o600)
            dom_text = dom_path.read_text(encoding="utf-8")
            self.assertNotIn("LeakPass1", dom_text)
            self.assertIn("<REDACTED>", dom_text)

    def test_p1_1_static_slovak_accept_odds_change_checkbox_does_not_false_reject(self) -> None:
        self.enterContext(patch.object(FortunaSKAdapter, "receipt_binding_verified", True))
        guard = PilotArmGuard.armed(arm_token="arm-p11", env={"PHASE_B_LIVE_EXECUTION": "1"})
        drv, state = _build_fortuna_match_driver(odds="2.15", submit_mode="accept")
        adapter = FortunaSKAdapter(drv, pilot_guard=guard, poll_interval_s=0.01)
        prep = adapter.prepare_leg(
            "https://www.ifortuna.sk/match/1",
            "Zápas",
            "Slovan",
            5,
            Decimal("2.10"),
            selection_id="ufo:opt:m1-k1-1",
        )
        self.assertTrue(prep.ready)
        # Put static Slovak checkbox copy inside betslip_wrapper text AND even a pre-click alert notice.
        state["betslip_wrapper"].text = (
            "Slovan - Trnava 2.15\nPrijať zmenu kurzu\nZmena kurzu akceptovaná automaticky"
        )
        drv.elements['[role="alert"]'] = [FakeElement(text="Prijať zmenu kurzu")]

        res = adapter.submit_leg(prep, dry_run=False)
        self.assertEqual(res.status, AdapterSubmitStatus.ACCEPTED)
        self.assertEqual(res.ticket_id, "FT-9001")
        self.assertEqual(state["submit_clicks"], 1)

        # Genuine newly-appearing post-click [role="alert"] toast MUST still detect REJECTED.
        drv2, state2 = _build_fortuna_match_driver(odds="2.15", submit_mode="timeout")
        orig_click = state2["submit_btn"].on_click

        def _post_click_toast(el: FakeElement) -> None:
            orig_click(el)
            drv2.elements['[role="alert"]'] = [FakeElement(text="Kurz sa zmenil — stávka zamietnutá")]

        state2["submit_btn"].on_click = _post_click_toast
        ad2 = FortunaSKAdapter(drv2, pilot_guard=guard, poll_interval_s=0.01)
        prep2 = ad2.prepare_leg(
            "https://www.ifortuna.sk/match/1",
            "Zápas",
            "Slovan",
            5,
            Decimal("2.10"),
            selection_id="ufo:opt:m1-k1-1",
        )
        res2 = ad2.submit_leg(prep2, dry_run=False, receipt_timeout_s=0.1)
        self.assertEqual(res2.status, AdapterSubmitStatus.REJECTED)
        self.assertEqual(state2["submit_clicks"], 1)

    def test_p1_2_post_click_exceptions_return_uncertain_with_forensic_audit_and_zero_retry(self) -> None:
        self.enterContext(patch.object(FortunaSKAdapter, "receipt_binding_verified", True))
        guard = PilotArmGuard.armed(arm_token="arm-p12", env={"PHASE_B_LIVE_EXECUTION": "1"})

        # 1. submit_leg post-click exceptions from _inspect_error_banner, check_session_health, wait_ms.
        for inject_target in ("_inspect_error_banner", "check_session_health", "wait_ms"):
            with self.subTest(op="submit_leg", inject=inject_target):
                drv, state = _build_fortuna_match_driver(odds="2.15", submit_mode="timeout")
                with tempfile.TemporaryDirectory() as tmp:
                    with AuditRecorder(audit_root=Path(tmp) / "audit", bookmaker="FortunaSK", dry_run=False) as rec:
                        adapter = FortunaSKAdapter(drv, audit=rec, pilot_guard=guard, poll_interval_s=0.01)
                        prep = adapter.prepare_leg(
                            "https://www.ifortuna.sk/match/1",
                            "Zápas",
                            "Slovan",
                            5,
                            Decimal("2.10"),
                            selection_id="ufo:opt:m1-k1-1",
                        )
                        self.assertTrue(prep.ready)
                        if inject_target == "_inspect_error_banner":
                            adapter._inspect_error_banner = lambda *a, **kw: (_ for _ in ()).throw(
                                RuntimeError("boom_error_banner")
                            )  # type: ignore[method-assign]
                        elif inject_target == "check_session_health":
                            orig_health = adapter.check_session_health

                            def _boom_post_health(*a: Any, **kw: Any) -> Any:
                                if kw.get("state") == "SUBMIT_POLL":
                                    raise RuntimeError("boom_health_poll")
                                return orig_health(*a, **kw)

                            adapter.check_session_health = _boom_post_health  # type: ignore[method-assign]
                        else:
                            drv.wait_ms = lambda _ms: (_ for _ in ()).throw(RuntimeError("boom_wait_ms"))  # type: ignore[method-assign]

                        res = adapter.submit_leg(prep, dry_run=False, receipt_timeout_s=0.1)
                        self.assertEqual(res.status, AdapterSubmitStatus.UNCERTAIN)
                        self.assertEqual(res.anomaly_code, AnomalyCode.UNCERTAIN)
                        self.assertEqual(state["submit_clicks"], 1)
                        self.assertIsNotNone(res.audit_step_seq)
                        steps = read_attempt(rec.attempt_dir).steps
                        self.assertTrue(any(s["state"] == "SUBMIT_UNCERTAIN" for s in steps))

        # 2. cancel_leg_online post-click exceptions from _inspect_error_banner, wait_ms, check_session_health, ledger check.
        for inject_target in ("_inspect_error_banner", "wait_ms", "check_session_health", "_extract_ledger_credit_proof"):
            with self.subTest(op="cancel_leg_online", inject=inject_target):
                mode = "cancel_only" if inject_target in ("check_session_health", "_extract_ledger_credit_proof") else "dual_proof"
                drv, state = _build_storno_driver(bookmaker="FortunaSK", ticket_id="FT-9001", stake_cents=500, mode=mode)
                with tempfile.TemporaryDirectory() as tmp:
                    with AuditRecorder(audit_root=Path(tmp) / "audit", bookmaker="FortunaSK", dry_run=False) as rec:
                        adapter = FortunaSKAdapter(drv, audit=rec, pilot_guard=guard, poll_interval_s=0.01)
                        if inject_target == "_inspect_error_banner":
                            adapter._inspect_error_banner = lambda *a, **kw: (_ for _ in ()).throw(
                                RuntimeError("boom_storno_banner")
                            )  # type: ignore[method-assign]
                            # Delay cancelled proof so _inspect_error_banner is reached in proof polling.
                            adapter._extract_ticket_id_cancelled_proof = lambda *a, **kw: None  # type: ignore[method-assign]
                        elif inject_target == "wait_ms":
                            drv.wait_ms = lambda _ms: (_ for _ in ()).throw(RuntimeError("boom_storno_wait"))  # type: ignore[method-assign]
                        elif inject_target == "check_session_health":
                            orig_health = adapter.check_session_health

                            def _boom_storno_health(*a: Any, **kw: Any) -> Any:
                                if kw.get("state") == "STORNO_POST_TICKETS":
                                    raise RuntimeError("boom_post_storno_health")
                                return orig_health(*a, **kw)

                            adapter.check_session_health = _boom_storno_health  # type: ignore[method-assign]
                        else:
                            adapter._extract_ledger_credit_proof = lambda *a, **kw: (_ for _ in ()).throw(
                                RuntimeError("boom_ledger_verify")
                            )  # type: ignore[method-assign]

                        res = adapter.cancel_leg_online(
                            "FT-9001",
                            accepted_at=1000.0,
                            expected_refund_cents=500,
                            dry_run=False,
                            confirm_timeout_s=0.1,
                            now_ts=1050.0,
                        )
                        self.assertEqual(res.status, StornoStatus.UNCERTAIN)
                        self.assertFalse(res.verified)
                        self.assertEqual(res.anomaly_code, AnomalyCode.UNCERTAIN)
                        self.assertEqual(state["storno_clicks"], 1)
                        self.assertIsNotNone(res.audit_step_seq)
                        steps = read_attempt(rec.attempt_dir).steps
                        self.assertTrue(any(s["state"] == "STORNO_UNCERTAIN" for s in steps))

    def test_p1_4_pilot_core_request_dtos_aliases_and_selection_open(self) -> None:
        self.enterContext(patch.object(FortunaSKAdapter, "receipt_binding_verified", True))
        guard = PilotArmGuard.armed(arm_token="arm-p14", env={"PHASE_B_LIVE_EXECUTION": "1"})

        # 1. PrepareLegResult.selection_open semantics
        drv_ok, _ = _build_fortuna_match_driver(odds="2.15")
        p_ready = FortunaSKAdapter(drv_ok, poll_interval_s=0.01).prepare_leg(
            "https://www.ifortuna.sk/match/1", "Zápas", "Slovan", 5, Decimal("2.10"), selection_id="ufo:opt:m1-k1-1"
        )
        self.assertTrue(p_ready.selection_open)

        drv_drop, _ = _build_fortuna_match_driver(odds="1.85")
        p_drop = FortunaSKAdapter(drv_drop, poll_interval_s=0.01).prepare_leg(
            "https://www.ifortuna.sk/match/1", "Zápas", "Slovan", 5, Decimal("2.10"), selection_id="ufo:opt:m1-k1-1"
        )
        self.assertEqual(p_drop.status, AdapterPrepareStatus.ODDS_DROPPED)
        self.assertTrue(p_drop.selection_open)

        drv_cap, _ = _build_fortuna_match_driver(odds="2.15", stake_cap_text="Maximálny vklad: 3,00 €")
        p_cap = FortunaSKAdapter(drv_cap, poll_interval_s=0.01).prepare_leg(
            "https://www.ifortuna.sk/match/1", "Zápas", "Slovan", 5, Decimal("2.10"), selection_id="ufo:opt:m1-k1-1"
        )
        self.assertEqual(p_cap.status, AdapterPrepareStatus.STAKE_CAPPED)
        self.assertTrue(p_cap.selection_open)

        p_susp = PrepareLegResult(
            ready=False,
            status=AdapterPrepareStatus.SELECTION_SUSPENDED,
            bookmaker="FortunaSK",
            match_url="https://www.ifortuna.sk/match/1",
            market="Zápas",
            selection="Slovan",
            stake_eur=5,
            min_acceptable_odds=Decimal("2.10"),
            prepared_at=1000.0,
        )
        self.assertFalse(p_susp.selection_open)

        p_miss = PrepareLegResult(
            ready=False,
            status=AdapterPrepareStatus.SELECTION_NOT_FOUND,
            bookmaker="FortunaSK",
            match_url="https://www.ifortuna.sk/match/1",
            market="Zápas",
            selection="Slovan",
            stake_eur=5,
            min_acceptable_odds=Decimal("2.10"),
            prepared_at=1000.0,
        )
        self.assertFalse(p_miss.selection_open)

        # 2. SubmitLegResult.accepted_cents alias
        sub = FortunaSKAdapter(drv_ok, pilot_guard=guard, poll_interval_s=0.01).submit_leg(p_ready, dry_run=False)
        self.assertEqual(sub.accepted_cents, 500)
        self.assertEqual(sub.accepted_cents, sub.accepted_stake_cents)

        # 3. query_ticket_status positional TicketStatusRequest + accepted_cents alias
        drv_q, _ = _build_storno_driver(bookmaker="FortunaSK", ticket_id="FT-9001", stake_cents=500, mode="dual_proof", synthetic_proof=True)
        ad_q = FortunaSKAdapter(drv_q, pilot_guard=guard, poll_interval_s=0.01, clock=lambda: 1050.)
        ts_req = TicketStatusRequest(
            execution_id="exec-q",
            intent_id="intent-q",
            bookmaker="FortunaSK",
            queried_at=1050.0,
            ticket_id="FT-9001",
            leg_role=LegRole.LEG1,
            expected_stake_cents=500,
            metadata={"navigate": False},
        )
        q_res = ad_q.query_ticket_status(ts_req)
        self.assertEqual(q_res.status, TicketStatus.PENDING)
        self.assertEqual(q_res.accepted_cents, 500)
        self.assertEqual(q_res.accepted_cents, q_res.accepted_stake_cents)

        # Missing ticket_id on TicketStatusRequest fails closed cleanly.
        ts_missing = TicketStatusRequest(
            execution_id="exec-q",
            intent_id="intent-q",
            bookmaker="FortunaSK",
            queried_at=1050.0,
            ticket_id=None,
        )
        q_miss = ad_q.query_ticket_status(ts_missing)
        self.assertEqual(q_miss.status, TicketStatus.UNKNOWN)
        self.assertIsNone(q_miss.to_core_result().ticket_id)

        # 4. cancel_leg_online positional CancelTicketRequest
        c_req = CancelTicketRequest(
            execution_id="exec-c",
            intent_id="intent-c",
            command_id="cmd-c",
            bookmaker="FortunaSK",
            ticket_id="FT-9001",
            expected_refund_cents=500,
            accepted_at=1000.0,
            requested_at=1050.0,
        )
        c_res = ad_q.cancel_leg_online(c_req, dry_run=False)
        self.assertEqual(c_res.status, StornoStatus.STORNO_CONFIRMED)
        self.assertTrue(c_res.verified)

    def test_p2_hardening_dormant_pw_notif_hub_nike_header_debit_ledger_tid_and_cdp_frameid(self) -> None:
        # 1. FortunaSK dormant password inputs (0x0, offscreen, opacity:0, aria-hidden, clipped-ancestor)
        #    MUST be ignored while genuinely visible onscreen password input MUST STILL fail closed!
        for case, pw_el in (
            ("0x0", FakeElement(text="", visible=True, bbox=BoundingBox(0.0, 0.0, 0.0, 0.0))),
            ("offscreen", FakeElement(text="", visible=True, bbox=BoundingBox(-9999.0, 10.0, 120.0, 30.0))),
            ("opacity_0", FakeElement(text="", visible=True, attrs={"style": "opacity: 0"})),
            ("aria_hidden", FakeElement(text="", visible=True, attrs={"aria-hidden": "true"})),
            ("clipped_ancestor", FakeElement(text="", visible=True, attrs={"data-clipped-ancestor": "true"})),
        ):
            with self.subTest(fortuna_dormant=case):
                drv = FakeDriver(
                    url="https://www.ifortuna.sk/stavkovanie/futbal/match-1",
                    elements={
                        "body": [FakeElement(text="Slovan - Trnava\nPonuka")],
                        'input[type="password"]': [pw_el],
                        'main input[type="password"]': [pw_el],
                        "div#my-account-app": [FakeElement(text="Môj účet 42,50 €", attrs={"class": "account-ready"})],
                        "div#notification-hub-app": [FakeElement(text="Notifikácie", attrs={"class": "notif-ready"})],
                    },
                )
                r = FortunaSKAdapter(drv).check_session_health(observed_at=1000.0)
                self.assertTrue(r.healthy)
                self.assertEqual(r.status, SessionHealthStatus.LOGGED_IN)
                self.assertEqual(r.gate, AccessGateKind.NONE)

        # Conservative box=None handling: visible password input whose bounding_box() returns None
        # without a hidden attribute conflicts with the visible account.
        pw_none_box = FakeElement(text="", visible=True)
        pw_none_box.bbox = None  # type: ignore[assignment]
        drv_none_box = FakeDriver(
            url="https://www.ifortuna.sk/stavkovanie/futbal/match-1",
            elements={
                "body": [FakeElement(text="Slovan - Trnava")],
                'input[type="password"]': [pw_none_box],
                'main input[type="password"]': [pw_none_box],
                "div#my-account-app": [FakeElement(text="Môj účet 42,50 €", attrs={"class": "account-ready"})],
            },
        )
        r_none_box = FortunaSKAdapter(drv_none_box).check_session_health(observed_at=1000.0)
        self.assertFalse(r_none_box.healthy)
        self.assertEqual(r_none_box.status, SessionHealthStatus.NEEDS_ATTENTION)
        self.assertEqual(r_none_box.attention_reason, "conflicting_session")

        # NikeSK Bet ID word-boundary regex: market_id="555" must NOT falsely match "Bet ID: 5550".
        drv_bet_id, _ = _build_nike_match_driver(odds="2.05", market_id="555", selection_id="777")
        wrong, _ = _build_nike_match_driver(odds="1.95", market_id="5550", selection_id="777")
        rows = drv_bet_id.elements['[data-game-state="PREMATCH"]']
        box_right = rows[0].query_all('a[data-atid="n1-bet-box"]')[0]
        rows.insert(0, wrong.elements['[data-game-state="PREMATCH"]'][0])
        nike = NikeSKAdapter(drv_bet_id)
        request = dict(market="Zápas", selection="Trnava", market_id="555")
        self.assertEqual(nike._find_selection_candidates(**request)[1], [])
        _, cands_bid = nike._find_selection_candidates(**request, selection_id="777")
        self.assertEqual(cands_bid, [box_right])
        cands_bid[0].click()
        leg, = nike._betslip_leg_elements()
        self.assertEqual(leg.get_attribute("id"), "te-pick-simple-555-777")
        info = nike._read_betslip_leg_info(leg)
        self.assertFalse(info["suspended"])
        self.assertEqual((info["market_id"], info["selection_id"]), ("555", "777"))

        # A dormant field does not cancel the conflict with a visible field.
        drv_mixed_pw = FakeDriver(
            url="https://www.ifortuna.sk/stavkovanie/futbal/match-1",
            elements={
                "body": [FakeElement(text="Slovan - Trnava")],
                'input[type="password"]': [
                    FakeElement(text="", visible=True, bbox=BoundingBox(0.0, 0.0, 0.0, 0.0)),
                    FakeElement(text="", visible=True, bbox=BoundingBox(100.0, 100.0, 200.0, 32.0)),
                ],
                'main input[type="password"]': [
                    FakeElement(text="", visible=True, bbox=BoundingBox(100.0, 100.0, 200.0, 32.0)),
                ],
                "div#my-account-app": [FakeElement(text="Môj účet 42,50 €", attrs={"class": "account-ready"})],
            },
        )
        r_mixed = FortunaSKAdapter(drv_mixed_pw).check_session_health(observed_at=1000.0)
        self.assertFalse(r_mixed.healthy)
        self.assertEqual(r_mixed.status, SessionHealthStatus.NEEDS_ATTENTION)
        self.assertEqual(r_mixed.attention_reason, "conflicting_session")

        # 2. R21.1: FortunaSK div#notification-hub-app.hidden stays hidden even when genuinely
        # logged in on live ifortuna.sk -> MUST return LOGGED_IN when div#my-account-app is active,
        # while a footer a[href="/my-account/deposit"] outside <header> MUST NOT falsely claim LOGGED_IN!
        drv_notif_hidden = FakeDriver(
            url="https://www.ifortuna.sk/user/betslips",
            elements={
                "body": [FakeElement(text="Fortuna")],
                "div#notification-hub-app": [FakeElement(text="", attrs={"class": "hidden"}, visible=False)],
                "div#my-account-app": [FakeElement(text="Môj účet 42,50 €", attrs={"class": "account-ready"})],
            },
        )
        r_nh = FortunaSKAdapter(drv_notif_hidden).check_session_health(observed_at=1000.0)
        self.assertTrue(r_nh.healthy)
        self.assertEqual(r_nh.status, SessionHealthStatus.LOGGED_IN)

        drv_footer_deposit_only = FakeDriver(
            url="https://www.ifortuna.sk/stavkovanie",
            elements={
                "body": [FakeElement(text="Fortuna")],
                'a[href="/my-account/deposit"]': [FakeElement(text="", attrs={"class": "footer-icon"})],
            },
        )
        r_fd = FortunaSKAdapter(drv_footer_deposit_only).check_session_health(observed_at=1000.0)
        self.assertFalse(r_fd.healthy)
        self.assertFalse(r_fd.logged_in)

        # 3. NikeSK checks NIKE_HEADER_CONTAINER in positive logged-in check.
        header_ok = FakeElement(
            text="Niké pilot_sk 33,00 €",
            children={
                '[data-atid="header-user"]': [FakeElement(text="pilot_sk")],
                '[data-atid="user-balance"]': [FakeElement(text="33,00 €")],
            },
        )
        drv_nk_hdr = FakeDriver(
            url="https://www.nike.sk/moje-tikety",
            elements={
                "body": [FakeElement(text="Moje tikety")],
                NIKE_HEADER_CONTAINER: [header_ok],
            },
        )
        r_nk = NikeSKAdapter(drv_nk_hdr).check_session_health(observed_at=1000.0)
        self.assertTrue(r_nk.healthy)
        self.assertEqual(r_nk.balance_minor, 3300)
        self.assertIn(NIKE_HEADER_CONTAINER, str(r_nk.metadata.get("selector")))

        # Hidden NIKE_HEADER_CONTAINER fails closed!
        drv_nk_hidden = FakeDriver(
            url="https://www.nike.sk/moje-tikety",
            elements={
                "body": [FakeElement(text="Moje tikety")],
                NIKE_HEADER_CONTAINER: [FakeElement(text="Niké", visible=False)],
                '[data-atid="header-user"]': [FakeElement(text="pilot_sk")],
            },
        )
        r_nk_hid = NikeSKAdapter(drv_nk_hidden).check_session_health(observed_at=1000.0)
        self.assertFalse(r_nk_hid.healthy)
        self.assertEqual(r_nk_hid.anomaly_code, AnomalyCode.DOM_SELECTOR_MISSING)

        # 4. Unsigned ledger debit rows MUST be rejected/skipped (never treated as LedgerCreditProof!).
        drv_deb = FakeDriver(
            url="https://www.ifortuna.sk/my-account/transactions",
            elements={
                "body": [FakeElement(text="Transakcie")],
                '[data-test="ledger-entry"]': [
                    FakeElement(
                        text="Podanie tiketu FT-9001 5,00 €",
                        attrs={
                            "class": "ledger-entry tx-debit",
                            "data-tx-type": "debit",
                            "data-ticket-id": "FT-9001",
                            "data-ledger-entry-id": "LED-DEBIT-1",
                        },
                        children={".ledger-amount": [FakeElement(text="5,00 €")]},
                    ),
                    FakeElement(
                        text="Podanie tiketu FT-9001 5,00 €",
                        attrs={
                            "class": "ledger-entry",
                            "data-ticket-id": "FT-9001",
                            "data-ledger-entry-id": "LED-DEBIT-2",
                        },
                        children={".ledger-amount": [FakeElement(text="5,00 €")]},
                    ),
                ],
            },
        )
        ad_deb = FortunaSKAdapter(drv_deb)
        self.assertIsNone(ad_deb._extract_ledger_credit_proof("FT-9001", observed_at=1060.0))

        # When a real refund credit row follows the debit row, it skips debit and extracts the credit row!
        drv_deb.elements['[data-test="ledger-entry"]'].append(
            FakeElement(
                text="Storno vrátenie FT-9001 5,00 €",
                attrs={
                    "class": "ledger-entry tx-credit",
                    "data-tx-type": "credit",
                    "data-ticket-id": "FT-9001",
                    "data-ledger-entry-id": "LED-CREDIT-9",
                    "data-ledger-source": "ledger_credit",
                },
                children={".ledger-amount": [FakeElement(text="5,00 €")]},
            )
        )
        self.assertIsNone(ad_deb._extract_ledger_credit_proof("FT-9001", observed_at=1060.0))
        drv_deb.elements['[data-test="ledger-entry"]'][-1].attrs.update(_synthetic_credit_fields())
        drv_deb.elements['[data-test="ledger-entry"]'][-1].attrs["data-refunded-cents"] = "500"
        credit_proof = ad_deb._extract_ledger_credit_proof("FT-9001", observed_at=1060.0)
        self.assertIsNotNone(credit_proof)
        assert credit_proof is not None
        self.assertEqual(credit_proof.ledger_entry_id, "LED-CREDIT-9")
        self.assertEqual(credit_proof.refunded_cents, 500)

        # 5. SubmitLegResult strips ticket_id (whitespace-only -> missing!).
        sr_ok = SubmitLegResult(
            status=AdapterSubmitStatus.ACCEPTED,
            bookmaker="FortunaSK",
            dry_run=False,
            observed_at=1000.0,
            ticket_id="  FT-777  ",
            accepted_stake_cents=500,
            accepted_odds=Decimal("2.10"),
        )
        self.assertEqual(sr_ok.ticket_id, "FT-777")
        with self.assertRaises(ValueError):
            SubmitLegResult(
                status=AdapterSubmitStatus.ACCEPTED,
                bookmaker="FortunaSK",
                dry_run=False,
                observed_at=1000.0,
                ticket_id="   \t\n  ",
                accepted_stake_cents=500,
                accepted_odds=Decimal("2.10"),
            )
        sr_unc = SubmitLegResult(
            status=AdapterSubmitStatus.UNCERTAIN,
            bookmaker="FortunaSK",
            dry_run=False,
            observed_at=1000.0,
            ticket_id="   ",
        )
        self.assertIsNone(sr_unc.ticket_id)

        # 6. ActiveCdpPageDriver.goto filters Network.responseReceived/requestWillBeSent by main frameId!
        class FakeCdpClient:
            def __init__(self) -> None:
                self._pumped = False

            def send(self, method: str, params: Any = None, *, session_id: Any = None, timeout: Any = None) -> dict[str, Any]:
                del params, session_id, timeout
                if method == "Page.navigate":
                    return {"frameId": "MAIN-FRAME-1"}
                if method == "Page.getFrameTree":
                    return {"frameTree": {"frame": {"id": "MAIN-FRAME-1", "url": "https://www.ifortuna.sk/match/1"}}}
                return {}

            def drain_events(self) -> list[dict[str, Any]]:
                return []

            def pump_events(self, *, duration: float = 0.1) -> list[dict[str, Any]]:
                del duration
                if self._pumped:
                    return []
                self._pumped = True
                return [
                    {
                        "sessionId": "S1",
                        "method": "Network.requestWillBeSent",
                        "params": {
                            "type": "Document",
                            "frameId": "SUB-IFRAME-9",
                            "redirectResponse": {"url": "https://ads.example/iframe", "status": 302, "headers": {"location": "/login"}},
                        },
                    },
                    {
                        "sessionId": "S1",
                        "method": "Network.responseReceived",
                        "params": {
                            "type": "Document",
                            "frameId": "MAIN-FRAME-1",
                            "response": {"status": 200, "headers": {"Content-Type": "text/html"}},
                        },
                    },
                    {
                        "sessionId": "S1",
                        "method": "Network.responseReceived",
                        "params": {
                            "type": "Document",
                            "frameId": "SUB-IFRAME-9",
                            "response": {"status": 403, "headers": {"Content-Type": "text/html"}},
                        },
                    },
                    {"sessionId": "S1", "method": "Page.loadEventFired", "params": {}},
                ]

        cdp_drv = ActiveCdpPageDriver(FakeCdpClient(), session_id="S1")  # type: ignore[arg-type]
        nav = cdp_drv.goto("https://www.ifortuna.sk/match/1")
        self.assertEqual(nav.status, 200)
        self.assertEqual(nav.redirect_chain, ())

    def test_p0_a_p1_a_audit_attempt_session_5a345aa2_signature_redacts_marks_and_sets_ts(self) -> None:
        # Matches AG-PILOT-CORE commit 5a345aa2 AuditAttemptSession.record_step() signature:
        # accepts before_png, after_png, marked_png, dom_html, before_screenshot, after_screenshot,
        # marked_screenshot, dom_snapshot, ts, meta — and NO mark_click!
        with tempfile.TemporaryDirectory() as tmp:
            attempt_dir = Path(tmp) / "attempt_5a345aa2"
            attempt_dir.mkdir(mode=0o700)
            started_ts = 1700000000.0
            tick = {"t": started_ts}

            def _mono_clock() -> float:
                tick["t"] += 0.25
                return tick["t"]

            class FakeAuditAttemptSession5a345aa2:
                def __init__(self, root: Path) -> None:
                    self.attempt_dir = root
                    self.started_at = started_ts
                    self.step_count = 0
                    self.steps: list[dict[str, Any]] = []

                def save_screenshot(self, *, step_seq: int, action: str, phase: str, png_bytes: bytes) -> str:
                    fname = f"{step_seq:03d}_{action}_{phase}.png"
                    (self.attempt_dir / fname).write_bytes(png_bytes)
                    return fname

                def record_step(
                    self,
                    *,
                    state: str,
                    action: str,
                    bookmaker: Optional[str] = None,
                    leg: Optional[str] = None,
                    selector: Optional[str] = None,
                    click_xy: Optional[dict[str, int]] = None,
                    outcome: Optional[str] = None,
                    error_code: Optional[str] = None,
                    error: Optional[str] = None,
                    before_screenshot: Optional[str] = None,
                    after_screenshot: Optional[str] = None,
                    marked_screenshot: Optional[str] = None,
                    dom_snapshot: Optional[str] = None,
                    before_png: Optional[bytes] = None,
                    after_png: Optional[bytes] = None,
                    marked_png: Optional[bytes] = None,
                    dom_html: Optional[str] = None,
                    meta: Optional[dict[str, Any]] = None,
                    ts: Optional[float] = None,
                ) -> int:
                    self.step_count += 1
                    elapsed_ms = int(round((ts - self.started_at) * 1000)) if ts is not None else 0
                    # Deliberately do NOT sanitize dom_html here (like pilot-core 5a345aa2) to prove
                    # adapter takes is_filename_session AND defense-in-depth redacts before disk write!
                    if dom_html is not None and dom_snapshot is None:
                        raw_name = f"{self.step_count:03d}_{action}_raw_dom.html"
                        (self.attempt_dir / raw_name).write_text(dom_html, encoding="utf-8")
                        dom_snapshot = raw_name
                    self.steps.append(
                        {
                            "step_seq": self.step_count,
                            "state": state,
                            "action": action,
                            "bookmaker": bookmaker,
                            "leg": leg,
                            "selector": selector,
                            "click_xy": click_xy,
                            "outcome": outcome,
                            "error_code": error_code,
                            "error": error,
                            "before_screenshot": before_screenshot,
                            "after_screenshot": after_screenshot,
                            "marked_screenshot": marked_screenshot,
                            "dom_snapshot": dom_snapshot,
                            "before_png": before_png,
                            "after_png": after_png,
                            "marked_png": marked_png,
                            "dom_html": dom_html,
                            "meta": meta,
                            "ts": ts,
                            "elapsed_ms": elapsed_ms,
                        }
                    )
                    return self.step_count

            session = FakeAuditAttemptSession5a345aa2(attempt_dir)
            drv, state = _build_fortuna_match_driver(odds="2.15")
            state["betslip_wrapper"].html = (
                '<aside data-test="betslip" data-auth="AuthSec777">'
                '<input type="text" data-test="login-password-input" value="SuperSecretPwd999">'
                '<input type="text" autocomplete="current-password" value="CurrPwd888">'
                "</aside>"
            )
            adapter = FortunaSKAdapter(drv, audit=session, clock=_mono_clock, poll_interval_s=0.01)
            prep = adapter.prepare_leg(
                "https://www.ifortuna.sk/match/1",
                "Zápas",
                "Slovan",
                5,
                Decimal("2.10"),
                selection_id="ufo:opt:m1-k1-1",
                leg="LEG1",
            )
            self.assertTrue(prep.ready)
            halt = adapter.submit_leg(prep, dry_run=True, leg="LEG1")
            self.assertEqual(halt.status, AdapterSubmitStatus.DRY_RUN_HALT)

            halt_steps = [s for s in session.steps if s["action"] == "dry_run_halt"]
            self.assertEqual(len(halt_steps), 1)
            hs = halt_steps[0]

            # (a) Zero plaintext secret leaks on disk (0600 sanitized DOM files only!).
            dom_files = list(attempt_dir.glob("*_dom.html"))
            self.assertGreater(len(dom_files), 0)
            for df in dom_files:
                self.assertEqual(stat.S_IMODE(os.lstat(df).st_mode), 0o600)
                txt = df.read_text(encoding="utf-8")
                for secret in ("SuperSecretPwd999", "CurrPwd888", "AuthSec777"):
                    self.assertNotIn(secret, txt)
            halt_dom_txt = (attempt_dir / hs["dom_snapshot"]).read_text(encoding="utf-8")
            self.assertIn("<REDACTED>", halt_dom_txt)

            # (b) marked_screenshot generated via render_click_marker_png (not raw before_png bypass!).
            self.assertIsNotNone(hs["before_screenshot"])
            self.assertIsNotNone(hs["marked_screenshot"])
            self.assertIsNone(hs["before_png"])
            self.assertIsNone(hs["dom_html"])
            self.assertNotEqual(
                (attempt_dir / hs["before_screenshot"]).read_bytes(),
                (attempt_dir / hs["marked_screenshot"]).read_bytes(),
            )

            # (c) Monotonic ts passed -> elapsed_ms > 0 on every recorded step.
            self.assertTrue(all(isinstance(s["ts"], float) and s["elapsed_ms"] > 0 for s in session.steps))
            self.assertGreater(hs["elapsed_ms"], session.steps[0]["elapsed_ms"])


class TestR213LiveDomSelectors(unittest.TestCase):
    """Regression tests pinned to real live proxmox2 FortunaSK & NikeSK DOM captures (R21.3)."""

    def test_fortuna_collapsed_card_expansion_live_payout_and_placement_button(self) -> None:
        state: dict[str, Any] = {"card_clicks": 0, "selection_clicks": 0, "submit_clicks": 0}
        driver = FakeDriver(
            url="https://www.ifortuna.sk/stavkovanie/futbal/anglicko/crystal-palace-sunderland?filter=all&tab=offer",
            title="Crystal Palace - Sunderland | Fortuna",
        )
        financial_el = FakeElement(text="Celkový kurz:\n2.16\nMožná výhra:\n0,00 €")
        stake_el = FakeElement(
            value="",
            attrs={"data-test": "betslip-payin-input", "type": "text"},
            bbox=BoundingBox(50, 40, 40, 20),
        )

        def _on_fill(_el: FakeElement, val: str) -> None:
            win = (Decimal(val) * Decimal("2.16")).quantize(Decimal("0.01"))
            financial_el.text = f"Celkový kurz:\n2.16\nMožná výhra:\n{win:.2f} €".replace(".", ",")

        stake_el.on_fill = _on_fill
        leg_el = FakeElement(
            text=(
                "dnes 20:30\nCrystal Palace - Sunderland\n"
                "Počet gólov 2.5: Menej ako 2.5\n2.16\n"
                "Futbal / Anglicko - EFL Cup štvrťfinále"
            ),
            attrs={"data-test": "betslip-leg"},
            children={"[data-selection-id]": [FakeElement(attrs={"data-selection-id": "ufo:opt:1yk-008-02g-01"})]},
        )

        def _on_submit(_el: FakeElement) -> None:
            state["submit_clicks"] += 1

        placement_btn = FakeElement(
            text="STAVIŤ 5,00 €",
            attrs={"data-test": "betslip-placement-button", "type": "button"},
            bbox=BoundingBox(60, 50, 60, 24),
            on_click=_on_submit,
        )

        def _on_pick(_el: FakeElement) -> None:
            state["selection_clicks"] += 1
            driver.elements['[data-test="betslip-leg"]'] = [leg_el]
            driver.elements['input[data-test="betslip-payin-input"]'] = [stake_el]
            driver.elements[".betslip-financial"] = [financial_el]
            driver.elements['[data-test="betslip-placement-button"]'] = [placement_btn]

        odds_btn = FakeElement(
            text="Menej ako 2.5\n2.16",
            attrs={
                "data-id": "ufo:opt:1yk-008-02g-01",
                "aria-label": "Menej ako 2.5: 2.16",
            },
            children={".odds-button__value-current": [FakeElement(text="2.16")]},
            bbox=BoundingBox(25, 25, 40, 20),
            on_click=_on_pick,
        )

        def _on_expand(_el: FakeElement) -> None:
            state["card_clicks"] += 1
            driver.elements['div.match-detail-card[aria-expanded="false"]'] = []
            driver.elements['button.odds-button[data-id="ufo:opt:1yk-008-02g-01"]'] = [odds_btn]

        card_h2 = FakeElement(text="Počet gólov", bbox=BoundingBox(10, 10, 80, 20), on_click=_on_expand)
        collapsed_card = FakeElement(
            text="Počet gólov",
            attrs={"aria-expanded": "false", "aria-label": "Počet gólov"},
            children={"h2": [card_h2]},
        )

        driver.elements = {
            "body": [FakeElement(text="Crystal Palace - Sunderland Počet gólov")],
            "div#user-box-view": [FakeElement(text="VKLAD 25,00 €")],
            "div#user-box-view a.user-box-balance": [FakeElement(text="25,00 €")],
            'div.match-detail-card[aria-expanded="false"]': [collapsed_card],
        }

        adapter = FortunaSKAdapter(driver, poll_interval_s=0.01)
        prep = adapter.prepare_leg(
            "https://www.ifortuna.sk/stavkovanie/futbal/anglicko/crystal-palace-sunderland?filter=all&tab=offer",
            "Počet gólov 2.5",
            "Menej ako 2.5",
            5,
            Decimal("2.10"),
            selection_id="ufo:opt:1yk-008-02g-01",
            leg="LEG1",
        )
        self.assertTrue(prep.ready, f"Expected READY, got {prep.status}: {prep.reason}")
        self.assertEqual(state["card_clicks"], 1)
        self.assertEqual(state["selection_clicks"], 1)
        self.assertEqual(prep.observed_odds, Decimal("2.16"))
        self.assertEqual(prep.potential_payout_cents, 1080)
        self.assertEqual(prep.submit_selector, '[data-test="betslip-placement-button"]')

        halt = adapter.submit_leg(prep, dry_run=True, leg="LEG1")
        self.assertEqual(halt.status, AdapterSubmitStatus.DRY_RUN_HALT)
        self.assertEqual(state["submit_clicks"], 0)

    def test_nike_live_te_selectors_and_nested_prematch_dedup(self) -> None:
        state: dict[str, Any] = {"selection_clicks": 0, "submit_clicks": 0}
        driver = FakeDriver(
            url="https://www.nike.sk/tipovanie/zapas/1019414126",
            title="Crystal Palace - Sunderland | Niké",
        )
        payout_el = FakeElement(text="0,00 €")
        stake_el = FakeElement(
            value="",
            attrs={"data-atid": "te-simple-stake-input", "type": "text"},
            bbox=BoundingBox(50, 40, 40, 20),
        )
        leg_odds_el = FakeElement(text="2.14")

        def _on_fill(_el: FakeElement, val: str) -> None:
            win = (Decimal(val) * Decimal("2.14")).quantize(Decimal("0.01"))
            submit_btn.text = f"Staviť {val} €"
            payout_el.text = f"{win:.2f} €".replace(".", ",")

        stake_el.on_fill = _on_fill
        leg_el = FakeElement(
            text="Crystal Palace - Sunderland\nmenej ako 2.5\n2.14",
            attrs={"id": "te-pick-simple-971097034-50"},
            children={'[data-atid="te-pick-odds"]': [leg_odds_el]},
        )

        def _on_submit(_el: FakeElement) -> None:
            state["submit_clicks"] += 1

        submit_btn = FakeElement(
            text="Podať tiket",
            attrs={"data-atid": "te-submit-button", "type": "button"},
            bbox=BoundingBox(60, 50, 40, 24),
            on_click=_on_submit,
        )

        def _on_pick(_el: FakeElement) -> None:
            state["selection_clicks"] += 1
            driver.elements[".te-empty .te-empty-text"] = []
            driver.elements['[data-atid="ts-pick-view"]'] = [leg_el]
            driver.elements['input[data-atid="te-simple-stake-input"]'] = [stake_el]
            driver.elements['[data-atid="te-submit-win"]'] = [payout_el]
            driver.elements['[data-atid="te-submit-button"]'] = [submit_btn]

        shared_box = FakeElement(
            text="menej ako 2.5\n2.14",
            attrs={"data-atid": "n1-bet-box"},
            children={
                ".bet-left": [FakeElement(text="menej ako 2.5")],
                '[data-atid="n1-bet-odd"]': [FakeElement(text="2.14")],
            },
            bbox=BoundingBox(25, 25, 40, 20),
            on_click=_on_pick,
        )
        # Simulate live NikeSK nested [data-game-state="PREMATCH"] rows returning the same DOM node twice.
        setattr(shared_box, "_node_id", 4242)
        outer_row = FakeElement(
            text="Počet gólov 2.5 | menej ako 2.5 2.14",
            attrs={"data-game-state": "PREMATCH", "title": "Bet ID: 971097034"},
            children={'a[data-atid="n1-bet-box"]': [shared_box]},
        )
        inner_row = FakeElement(
            text="menej ako 2.5 2.14",
            attrs={"data-game-state": "PREMATCH", "title": "Bet ID: 971097034"},
            children={'a[data-atid="n1-bet-box"]': [shared_box]},
        )

        driver.elements = {
            "body": [FakeElement(text="Crystal Palace - Sunderland menej ako 2.5 2.14")],
            '[data-atid="infobox-username"]': [FakeElement(text="player")],
            '[data-atid="infobox-balance"]': [FakeElement(text="40,00 €")],
            ".te-empty .te-empty-text": [FakeElement(text="Váš tiket je prázdny")],
            '[data-game-state="PREMATCH"]': [outer_row, inner_row],
        }

        adapter = NikeSKAdapter(driver, poll_interval_s=0.01)
        prep = adapter.prepare_leg(
            "https://www.nike.sk/tipovanie/zapas/1019414126",
            "Počet gólov 2.5",
            "menej ako 2.5",
            5,
            Decimal("2.10"),
            market_id="971097034",
            selection_id="50",
            leg="LEG2",
        )
        self.assertTrue(prep.ready, f"Expected READY, got {prep.status}: {prep.reason}")
        self.assertEqual(state["selection_clicks"], 1)
        self.assertEqual(prep.observed_odds, Decimal("2.14"))
        self.assertEqual(prep.potential_payout_cents, 1070)
        self.assertEqual(prep.submit_selector, '[data-atid="te-submit-button"]')

        halt = adapter.submit_leg(prep, dry_run=True, leg="LEG2")
        self.assertEqual(halt.status, AdapterSubmitStatus.DRY_RUN_HALT)
        self.assertEqual(state["submit_clicks"], 0)

    def test_fortuna_requeries_betslip_leg_after_vue_hydration_detach(self) -> None:
        """Regression for live proxmox2 R21.3: detached optimistic betslip-leg nodeId must be re-queried."""
        driver, state = _build_fortuna_match_driver(odds="2.16", selection_id="ufo:opt:1yk-008-02g-01")
        detached_leg = FakeElement(text="", attrs={"data-test": "betslip-leg"}, children={})
        real_leg = FakeElement(
            text="dnes 20:30\nSlovan - Trnava\nZápas : Slovan\n2.16",
            attrs={"data-test": "betslip-leg"},
            children={
                "[data-selection-id]": [
                    FakeElement(
                        text="Zápas : Slovan",
                        attrs={"data-selection-id": "ufo:opt:1yk-008-02g-01"},
                    )
                ]
            },
        )
        wrapper = state["betslip_wrapper"]
        orig_wrapper_qa = wrapper.query_all
        leg_queries = {"n": 0}

        def _wrapper_qa_with_hydration(selector: str) -> list[FakeElement]:
            res = orig_wrapper_qa(selector)
            if selector == '[data-test="betslip-leg"]' and res:
                leg_queries["n"] += 1
                # First poll right after click sees optimistic/detached node; re-query sees hydrated node.
                return [detached_leg] if leg_queries["n"] == 1 else [real_leg]
            return res

        wrapper.query_all = _wrapper_qa_with_hydration  # type: ignore[method-assign]

        adapter = FortunaSKAdapter(driver, poll_interval_s=0.01)
        prep = adapter.prepare_leg(
            "https://www.ifortuna.sk/stavkovanie/futbal/slovan-trnava",
            "Zápas",
            "Slovan",
            5,
            Decimal("2.10"),
            selection_id="ufo:opt:1yk-008-02g-01",
            leg="LEG1",
        )
        self.assertTrue(prep.ready, f"Expected READY after re-query, got {prep.status}: {prep.reason}")
        self.assertGreaterEqual(leg_queries["n"], 2)
        self.assertEqual(prep.observed_odds, Decimal("2.16"))


# ---------------------------------------------------------------------------
# Hit-target guard regressions (Playwright + active CDP, no force/blind/JS clicks)
# ---------------------------------------------------------------------------


class _FakeLocator:
    """Scriptable Playwright Locator fake for hit-target guard tests."""

    def __init__(
        self,
        *,
        bbox: Optional[dict[str, Any]] = None,
        hit_results: Optional[list[dict[str, Any]]] = None,
        focus_results: Optional[list[dict[str, Any]]] = None,
    ) -> None:
        self._bbox = bbox if bbox is not None else {"x": 10.0, "y": 10.0, "width": 40.0, "height": 20.0}
        self._hits = list(hit_results or [{"ok": True, "reason": "ok"}])
        self._focus = list(focus_results or [{"focused": True, "readonly": False}])
        self.hover_count = 0
        self.click_calls: list[dict[str, Any]] = []
        self.fill_calls: list[str] = []
        self.focus_count = 0

    def is_visible(self) -> bool:
        return True

    def is_enabled(self) -> bool:
        return True

    def bounding_box(self, **_kw: Any) -> Optional[dict[str, Any]]:
        return dict(self._bbox)

    def scroll_into_view_if_needed(self, **_kw: Any) -> None:
        pass

    def evaluate(self, expr: str, arg: Any = None, **_kw: Any) -> Any:
        if "fence(" in expr:
            if arg == "edit":
                state = self._focus.pop(0)
                return state["focused"] and not state["readonly"]
            return {"x": 0, "y": 0} if arg == "arm" else True
        if "elementFromPoint" in expr:
            return self._hits.pop(0) if self._hits else {"ok": True, "reason": "ok"}
        return None

    def evaluate_handle(self, *args, **kw):
        return self

    def owner_frame(self):
        return self

    parent_frame = None

    def dispose(self):
        pass

    def hover(self, **_kw: Any) -> None:
        self.hover_count += 1

    def click(self, **kw: Any) -> None:
        self.click_calls.append(kw)

    def focus(self, **_kw: Any) -> None:
        self.focus_count += 1

    @property
    def page(self):
        return self

    @property
    def keyboard(self):
        return self

    def press(self, key):
        pass

    def insert_text(self, value: str) -> None:
        self.fill_calls.append(str(value))

    def get_attribute(self, name: str, **_kw: Any) -> Optional[str]:
        return None


class _FakeCdpDriver:
    """Scriptable ActiveCdpPageDriver stand-in for ActiveCdpElement guard tests."""

    def __init__(
        self,
        *,
        hit_results: Optional[list[Any]] = None,
        focus_results: Optional[list[dict[str, Any]]] = None,
        box: Optional[BoundingBox] = None,
        visible: bool = True,
    ) -> None:
        self.sent: list[tuple[str, Any]] = []
        self._document = object()
        self._hits = list(hit_results if hit_results is not None else [True, True, True])
        self._focus = list(focus_results if focus_results is not None else [{"focused": True, "readonly": False}])
        self._box = box if box is not None else BoundingBox(10.0, 10.0, 40.0, 20.0)
        self._visible = visible
        self.releases: list[Any] = []

    def _send(self, method: str, params: Any = None, **_kw: Any) -> dict[str, Any]:
        self.sent.append((method, params))
        if method == "DOM.resolveNode":
            return {"object": {"objectId": "obj-1"}}
        if method == "Runtime.releaseObject":
            self.releases.append((params or {}).get("objectId"))
            return {}
        if method == "Runtime.callFunctionOn":
            decl = str((params or {}).get("functionDeclaration") or "")
            if params.get("returnByValue") is False:
                return {"result": {"objectId": "fence-1"}}
            if params["objectId"] == "fence-1":
                if params["arguments"][0]["value"] == "edit":
                    state = self._focus.pop(0)
                    return {"result": {"value": state["focused"] and not state["readonly"]}}
                return {"result": {"value": True}}
            if "elementFromPoint" in decl:
                nxt = self._hits.pop(0) if self._hits else True
                if isinstance(nxt, Mapping):
                    val = dict(nxt)
                    if "ok" not in val:
                        val["ok"] = False
                    return {"result": {"value": val}}
                ok = bool(nxt)
                return {"result": {"value": {"ok": ok, "reason": "ok" if ok else "occluded"}}}
            return {"result": {}}
        if method == "DOM.getBoxModel":
            b = self._box
            quad = [b.x, b.y, b.x + b.width, b.y, b.x + b.width, b.y + b.height, b.x, b.y + b.height]
            return {"model": {"border": quad}}
        if method == "DOM.getAttributes":
            return {"attributes": []}
        if method == "CSS.getComputedStyleForNode":
            return {"computedStyle": []}
        return {}

    def _invalidate_doc_cache(self) -> None:
        pass


class TestHitTargetGuard(unittest.TestCase):
    # ---- Playwright ----
    def test_playwright_click_ok_and_hover_then_recheck_no_force(self) -> None:
        loc = _FakeLocator()
        el = PlaywrightElement(loc)
        el.click()
        self.assertEqual(loc.hover_count, 1)
        self.assertEqual(len(loc.click_calls), 1)
        self.assertNotIn("force", loc.click_calls[0])

    def test_playwright_occluded_before_press_fails_closed_no_click(self) -> None:
        loc = _FakeLocator(hit_results=[{"ok": False, "reason": "occluded"}])
        with self.assertRaises(BrowserDriverError):
            PlaywrightElement(loc).click()
        self.assertEqual(loc.hover_count, 0)
        self.assertEqual(loc.click_calls, [])

    def test_playwright_injected_overlay_on_hover_fails_closed_no_press(self) -> None:
        loc = _FakeLocator(hit_results=[{"ok": True, "reason": "ok"}, {"ok": False, "reason": "occluded"}])
        with self.assertRaises(BrowserDriverError):
            PlaywrightElement(loc).click()
        self.assertEqual(loc.hover_count, 1)
        self.assertEqual(loc.click_calls, [])

    def test_playwright_failed_pin_never_falls_back_to_locator(self) -> None:
        class MissingTarget(_FakeLocator):
            def element_handle(self, **kwargs):
                raise TimeoutError("private-playwright-message")

        loc = MissingTarget()
        with self.assertRaises(BrowserDriverError) as ctx:
            PlaywrightElement(loc).click()
        self.assertNotIn("private", str(ctx.exception))
        self.assertEqual((loc.hover_count, loc.click_calls), (0, []))

    def test_hover_error_without_proof_is_generic(self) -> None:
        class FailedHover(_FakeLocator):
            def hover(self, **kw):
                super().hover(**kw)
                raise RuntimeError("private-playwright-message")

        loc = FailedHover()
        with self.assertRaises(BrowserDriverError) as ctx:
            PlaywrightElement(loc).click()
        self.assertIs(type(ctx.exception), BrowserDriverError)
        self.assertIsNone(getattr(ctx.exception, "detail", None))
        self.assertNotIn("private", str(ctx.exception))
        self.assertEqual((loc.hover_count, loc.click_calls), (1, []))

    def test_playwright_removed_or_zero_box_fails_closed(self) -> None:
        loc = _FakeLocator(bbox={"x": 0.0, "y": 0.0, "width": 0.0, "height": 0.0})
        with self.assertRaises(BrowserDriverError):
            PlaywrightElement(loc).click()
        self.assertEqual(loc.click_calls, [])

    def test_playwright_legitimate_svg_descendant_hit_counts_as_ok(self) -> None:
        # elementFromPoint returns inner SVG/use; el.contains(hit) is true, so
        # the guard's JS returns ok:true — simulated here as an ok hit.
        loc = _FakeLocator(hit_results=[{"ok": True, "reason": "ok"}, {"ok": True, "reason": "ok"}])
        PlaywrightElement(loc).click()
        self.assertEqual(len(loc.click_calls), 1)

    def test_playwright_assert_hit_target_ok_and_occluded_raises(self) -> None:
        PlaywrightElement(_FakeLocator()).assert_hit_target()
        with self.assertRaises(BrowserDriverError):
            PlaywrightElement(_FakeLocator(hit_results=[{"ok": False, "reason": "occluded"}])).assert_hit_target()

    def test_playwright_fill_requires_focus_and_rejects_readonly(self) -> None:
        ok_loc = _FakeLocator()
        PlaywrightElement(ok_loc).fill("5")
        self.assertEqual(ok_loc.fill_calls, ["5"])
        with self.assertRaises(BrowserDriverError):
            PlaywrightElement(_FakeLocator(focus_results=[{"focused": False, "readonly": False}])).fill("5")
        with self.assertRaises(BrowserDriverError):
            PlaywrightElement(_FakeLocator(focus_results=[{"focused": True, "readonly": True}])).fill("5")

    def test_playwright_fill_rejects_reused_stale_locator_no_focus(self) -> None:
        loc = _FakeLocator(focus_results=[{"focused": False, "readonly": False}])
        with self.assertRaises(BrowserDriverError):
            PlaywrightElement(loc).fill("10")
        self.assertEqual(loc.fill_calls, [])

    # ---- Active CDP ----
    def test_cdp_click_ok_hover_then_recheck(self) -> None:
        drv = _FakeCdpDriver()
        el = ActiveCdpElement(drv, 11)  # type: ignore[arg-type]
        el.click()
        moved = [m for m, _ in drv.sent if m == "Input.dispatchMouseEvent"]
        self.assertEqual(len(moved), 3)  # moved + pressed + released
        self.assertEqual(moved[0], "Input.dispatchMouseEvent")

    def test_cdp_occluded_before_press_fails_closed_zero_press(self) -> None:
        drv = _FakeCdpDriver(hit_results=[False])
        with self.assertRaises(BrowserDriverError):
            ActiveCdpElement(drv, 11).click()  # type: ignore[arg-type]
        presses = [p for m, p in drv.sent if m == "Input.dispatchMouseEvent" and (p or {}).get("type") == "mousePressed"]
        self.assertEqual(presses, [])

    def test_cdp_injected_overlay_on_hover_fails_closed_no_press(self) -> None:
        drv = _FakeCdpDriver(hit_results=[True, False])
        with self.assertRaises(BrowserDriverError):
            ActiveCdpElement(drv, 11).click()  # type: ignore[arg-type]
        presses = [p for m, p in drv.sent if m == "Input.dispatchMouseEvent" and (p or {}).get("type") == "mousePressed"]
        self.assertEqual(presses, [])

    def test_cdp_legitimate_svg_descendant_hit_counts_as_ok(self) -> None:
        drv = _FakeCdpDriver(hit_results=[True, True])
        ActiveCdpElement(drv, 11).click()  # type: ignore[arg-type]
        releases = [p for m, p in drv.sent if m == "Input.dispatchMouseEvent" and (p or {}).get("type") == "mouseReleased"]
        self.assertEqual(len(releases), 1)

    def test_cdp_assert_hit_target_ok_and_occluded_raises(self) -> None:
        ActiveCdpElement(_FakeCdpDriver(), 11).assert_hit_target()  # type: ignore[arg-type]
        with self.assertRaises(BrowserDriverError):
            ActiveCdpElement(_FakeCdpDriver(hit_results=[False]), 11).assert_hit_target()  # type: ignore[arg-type]

    def test_cdp_fill_requires_focus_and_rejects_readonly(self) -> None:
        ok_drv = _FakeCdpDriver()
        ActiveCdpElement(ok_drv, 11).fill("5")  # type: ignore[arg-type]
        self.assertTrue(any(m == "Input.insertText" for m, _ in ok_drv.sent))
        with self.assertRaises(BrowserDriverError):
            ActiveCdpElement(_FakeCdpDriver(focus_results=[{"focused": False, "readonly": False}]), 11).fill("5")  # type: ignore[arg-type]
        with self.assertRaises(BrowserDriverError):
            ActiveCdpElement(_FakeCdpDriver(focus_results=[{"focused": True, "readonly": True}]), 11).fill("5")  # type: ignore[arg-type]

    def test_cdp_fill_rejects_reused_stale_locator_no_focus(self) -> None:
        drv = _FakeCdpDriver(focus_results=[{"focused": False, "readonly": False}])
        with self.assertRaises(BrowserDriverError):
            ActiveCdpElement(drv, 11).fill("10")  # type: ignore[arg-type]
        self.assertFalse(any(m == "Input.insertText" for m, _ in drv.sent))

    def test_cdp_clipped_zero_box_fails_closed(self) -> None:
        drv = _FakeCdpDriver(box=BoundingBox(0.0, 0.0, 0.0, 0.0))
        with self.assertRaises(ElementClickInterceptedError):
            ActiveCdpElement(drv, 11).click()  # type: ignore[arg-type]
        self.assertFalse(any(m == "Input.dispatchMouseEvent" for m, _ in drv.sent))

    def test_intercepted_is_browser_driver_error_subclass(self) -> None:
        self.assertTrue(issubclass(ElementClickInterceptedError, BrowserDriverError))

    def test_cdp_occluder_evidence_allowlisted_no_pii(self) -> None:
        evil = {
            "ok": False,
            "reason": "occluded",
            "occluder": {"tag": "div", "class_tokens": ["modal-overlay"], "role": "dialog", "data_test": "cookie-banner"},
            "portal": {"present": True, "host_tag": "div", "host_class_tokens": ["portal-root"]},
            "close": {"present": True, "tag": "button", "class_tokens": ["close-x"]},
        }
        drv = _FakeCdpDriver(hit_results=[evil])
        try:
            ActiveCdpElement(drv, 11).click()  # type: ignore[arg-type]
            self.fail("expected ElementClickInterceptedError")
        except ElementClickInterceptedError as exc:
            detail = exc.detail
            self.assertEqual(detail["reason"], "occluded")
            self.assertEqual(detail["occluder"]["tag"], "div")
            self.assertEqual(detail["occluder"]["class_tokens"], ["modal-overlay"])
            self.assertEqual(detail["occluder"]["data_test"], "cookie-banner")
            self.assertEqual(detail["portal"]["host_class_tokens"], ["portal-root"])
            self.assertEqual(detail["close"]["present"], True)
            blob = json.dumps(detail)
            for forbidden in ("secret-pw", "SK", "http", "outerHTML", "cookie="):
                self.assertNotIn(forbidden, blob)
            self.assertIn("ElementClickInterceptedError", json.dumps(exc.to_dict()))

    def test_playwright_occluder_evidence_allowlisted_no_pii(self) -> None:
        evil = {
            "ok": False,
            "reason": "occluded",
            "occluder": {"tag": "div", "class_tokens": ["modal-overlay"], "role": "dialog", "data_test": "cookie-banner"},
            "portal": {"present": True, "host_tag": "div", "host_class_tokens": ["portal-root"]},
            "close": {"present": True, "tag": "button", "class_tokens": ["close-x"]},
        }
        loc = _FakeLocator(hit_results=[evil])
        try:
            PlaywrightElement(loc).click()
            self.fail("expected ElementClickInterceptedError")
        except ElementClickInterceptedError as exc:
            self.assertEqual(exc.detail["occluder"]["data_test"], "cookie-banner")
            self.assertEqual(exc.detail["close"]["class_tokens"], ["close-x"])

    def test_prepress_only_never_after_dispatch(self) -> None:
        # Intercepted error is raised by hit-checks BEFORE click/fill dispatch;
        # post-dispatch locator errors remain generic BrowserDriverError.
        self.assertTrue(issubclass(ElementClickInterceptedError, BrowserDriverError))
        class _LateFailLocator(_FakeLocator):
            def click(self, **_kw: Any) -> None:
                raise RuntimeError("late dispatch failure")

        with self.assertRaises(BrowserDriverError) as ctx:
            PlaywrightElement(_LateFailLocator()).click()
        self.assertNotIsInstance(ctx.exception, ElementClickInterceptedError)
        self.assertNotIn("late dispatch failure", str(ctx.exception))

    def test_cdp_release_object_even_on_exception(self) -> None:
        drv = _FakeCdpDriver()
        el = ActiveCdpElement(drv, 11)  # type: ignore[arg-type]
        orig = drv._send

        def _throwing(method: str, params: Any = None, **kw: Any) -> dict[str, Any]:
            if method == "Runtime.callFunctionOn":
                raise RuntimeError("boom")
            return orig(method, params, **kw)

        drv._send = _throwing  # type: ignore[method-assign]
        err = None
        try:
            el.assert_hit_target()
        except (BrowserDriverError, ElementClickInterceptedError) as exc:  # noqa: B904
            err = exc
        self.assertIsNotNone(err)
        self.assertIn("obj-1", drv.releases)


# ---------------------------------------------------------------------------
# Real localhost Chromium E2E (skipped without a chrome binary)
# ---------------------------------------------------------------------------

def _find_chrome() -> Optional[str]:
    for cand in (
        os.environ.get("PHASE_B_CHROME_BIN", ""),
        shutil.which("chromium") or "",
        shutil.which("chromium-browser") or "",
        shutil.which("google-chrome") or "",
        "/usr/bin/chromium",
        "/usr/bin/google-chrome",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    ):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


_OVERLAY_HTML = """<!doctype html><html><body>
<style>#t{position:absolute;left:40px;top:40px;width:120px;height:36px;background:#eee}
#ov{position:fixed;inset:0;background:rgba(0,0,0,.4);z-index:99}</style>
<button id="t">Target</button>
<div id="ov"><button class="close-x" data-test="close">X</button></div>
<script>document.getElementById('t').addEventListener('click',() => window.__clicked = true);</script>
</body></html>"""

_HOVER_HTML = """<!doctype html><html><body>
<style>#t{position:absolute;left:40px;top:40px;width:120px;height:36px;background:#eee}
#ov{position:fixed;inset:0;background:rgba(0,0,0,.4);z-index:99;display:none}</style>
<button id="t">Target</button>
<div id="ov"><button class="close-x" data-test="close">X</button></div>
<script>const t=document.getElementById('t');t.addEventListener('mouseenter',()=>document.getElementById('ov').style.display='block');
t.addEventListener('click',() => window.__clicked = true);</script>
</body></html>"""

_SVG_HTML = """<!doctype html><html><body>
<style>#t{position:absolute;left:40px;top:40px;width:120px;height:36px}</style>
<button id="t"><svg width="20" height="20"><use href="#i"></use></svg>Target</button>
<script>document.getElementById('t').addEventListener('click',() => window.__clicked = true);</script>
</body></html>"""

_FOCUS_HTML = """<!doctype html><html><body>
<style>#i{position:absolute;left:40px;top:40px;width:120px;height:36px}
#ov{position:fixed;inset:0;background:rgba(0,0,0,.4);z-index:99;display:none}</style>
<input id="i" value=""/>
<div id="ov"><button class="close-x" data-test="close">X</button></div>
<script>document.getElementById('i').addEventListener('focus',()=>document.getElementById('ov').style.display='block');</script>
</body></html>"""


class _LocalhostPage(threading.Thread):
    def __init__(self, html: str) -> None:
        super().__init__(daemon=True)
        self._html = html.encode()
        self._srv: Any = None
        self.port = 0

    def run(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        html = self._html

        class H(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)

            def log_message(self, *a: Any) -> None:
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self._srv = srv
        self.port = int(srv.server_address[1])
        srv.serve_forever()

    def stop(self) -> None:
        if self._srv is not None:
            self._srv.shutdown()
            self._srv.server_close()


@unittest.skipUnless(_find_chrome(), "no chromium binary on this host")
class TestRealChromiumHitTarget(unittest.TestCase):
    def _launch(self) -> tuple[subprocess.Popen[Any], str, Path]:
        chrome = _find_chrome()
        assert chrome is not None
        prof = Path(tempfile.mkdtemp(prefix="hitguard-chrome-"))
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = int(s.getsockname()[1])
        proc = subprocess.Popen(
            [
                chrome,
                *chrome_keychain_args(),
                "--headless=new",
                "--remote-debugging-address=127.0.0.1",
                f"--remote-debugging-port={port}",
                f"--user-data-dir={prof}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-background-networking",
                "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
                "--disable-gpu",
                "--window-size=1280,800",
                "about:blank",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        ws_url = ""
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1.0) as r:
                    ws_url = str(json.loads(r.read().decode("utf-8")).get("webSocketDebuggerUrl") or "")
                    if ws_url:
                        break
            except Exception:
                time.sleep(0.1)
        self.assertTrue(ws_url, "chromium CDP never became ready")
        return proc, ws_url, prof

    def _attach(self, ws_url: str) -> tuple[Any, Any]:
        from surebet.execution.adapters.driver import ActiveCdpClient

        client = ActiveCdpClient(ws_url, timeout=15.0)
        self.addCleanup(client.close)
        targets = [
            t
            for t in (client.send("Target.getTargets").get("targetInfos") or ())
            if isinstance(t, dict) and t.get("type") == "page"
        ]
        self.assertTrue(targets)
        tid = str(targets[0]["targetId"])
        sid = str(client.send("Target.attachToTarget", {"targetId": tid, "flatten": True})["sessionId"])
        return client, sid

    def _cleanup(self, proc: subprocess.Popen[Any], prof: Path) -> None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        import shutil as _sh

        _sh.rmtree(prof, ignore_errors=True)

    def test_real_chromium_target_and_ancestor_styles(self) -> None:
        from surebet.execution.adapters.driver import ActiveCdpPageDriver

        proc, ws_url, prof = self._launch()
        self.addCleanup(self._cleanup, proc, prof)
        client, sid = self._attach(ws_url)
        drv = ActiveCdpPageDriver(client, session_id=sid)
        for parent, style, reason in (
            ('style="pointer-events:none"', 'pointer-events:auto', None),
            ('style="visibility:hidden"', 'visibility:visible', None),
            ('style="pointer-events:none"', '', 'pointer-events-none'),
            ('inert', 'pointer-events:auto', 'inert'),
            ('aria-disabled="true"', 'pointer-events:auto', 'disabled'),
            ('style="opacity:0"', 'opacity:1', 'opacity-zero'),
            ('', 'opacity:0', 'opacity-zero'),
            ('', 'visibility:hidden', 'visibility-hidden'),
        ):
            with self.subTest(parent=parent, style=style):
                html = f'<div {parent}><button style="{style}"><span>Target</span></button></div>'
                drv._send("Runtime.evaluate", {"expression": f"document.body.innerHTML={json.dumps(html)}"})
                target, = drv.query_all("button")
                if reason is None:
                    target.assert_hit_target()
                else:
                    # The post-hover check runs without the initial CDP is_visible gate.
                    result = target._hit_result(*target._center_xy())
                    self.assertEqual(result, {"ok": False, "reason": reason})
                    with self.assertRaises(ElementClickInterceptedError):
                        target.assert_hit_target()

    def test_real_chromium_close_evidence_only_unique_visible_descendant(self) -> None:
        from surebet.execution.adapters.driver import ActiveCdpPageDriver

        proc, ws_url, prof = self._launch()
        self.addCleanup(self._cleanup, proc, prof)
        client, sid = self._attach(ws_url)
        drv = ActiveCdpPageDriver(client, session_id=sid)
        close = '<button class="close-x user123" id="private">Private text</button>'
        other = '<button data-test="close">X</button>'
        for controls, expected in (
            ('<section>' + close + '</section>', ['close-x']),
            ('<button hidden data-test="close">X</button>' + other, []),
            ('<button>Close</button>', None),
            (close + other, None),
            ('<div style="opacity:0">' + close + '</div>', None),
            ('<div inert>' + close + '</div>', None),
            ('<div style="visibility:hidden">' + close + '</div>', None),
            ('<div style="position:absolute;left:-500px">' + close + '</div>', None),
            ('<button disabled data-test="close">X</button>', None),
            ('<button data-test="close" style="pointer-events:none">X</button>', None),
            ('<div class="modal" style="position:fixed">' + close + '</div>', None),
            ('<button aria-label="Zavrieť">X</button>', []),
        ):
            with self.subTest(controls=controls):
                html = ('<button id="t">Target</button>' + other +
                        '<div class="overlay" style="position:fixed;inset:0;padding:100px">'
                        '<button>Confirm</button>' + controls + '</div>')
                drv._send("Runtime.evaluate", {"expression": f"document.body.innerHTML={json.dumps(html)};"
                                              "window.presses=0;document.onclick=()=>window.presses++"})
                with self.assertRaises(ElementClickInterceptedError) as ctx:
                    drv.query_all("#t")[0].assert_hit_target()
                self.assertEqual(ctx.exception.reason, "occluded")
                self.assertEqual(ctx.exception.detail["close"], {"present": False} if expected is None else
                                 {"present": True, "tag": "button", "class_tokens": expected})
                clicks = drv._send("Runtime.evaluate", {"expression": "window.presses"})
                self.assertEqual(clicks["result"]["value"], 0)

    def test_click_wrapping_label_and_sibling_field(self) -> None:
        from playwright.sync_api import sync_playwright
        from surebet.execution.adapters.driver import ActiveCdpPageDriver

        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=_find_chrome(), args=[
                "--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND"])
            page = browser.new_page(offline=True, service_workers="block")
            session = page.context.new_cdp_session(page)

            class Client:
                def send(self, method, params, **kwargs):
                    return session.send(method, params)

            for backend in ("cdp", "pw"):
                with self.subTest(backend=backend):
                    page.set_content("""<div data-action="panel"><label>Amount<input></label>
                        <button type="button" onclick="window.clicked=event.isTrusted">OK</button></div>""")
                    drv = ActiveCdpPageDriver(Client(), session_id="offline")

                    def target(selector):
                        if backend == "cdp":
                            return drv.query_all(selector)[0]
                        return PlaywrightElement(page.locator(selector))

                    target("input").click()
                    self.assertTrue(page.evaluate("document.activeElement===document.querySelector('input')"))
                    target("button").click()
                    self.assertTrue(page.evaluate("window.clicked"))
            browser.close()

    def test_exact_native_submit_only(self) -> None:
        from playwright.sync_api import sync_playwright
        from surebet.execution.adapters.driver import ActiveCdpPageDriver

        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=_find_chrome(), args=[
                "--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND"])
            page = browser.new_page(offline=True, service_workers="block")
            session = page.context.new_cdp_session(page)

            class Client:
                def send(self, method, params, **kwargs):
                    return session.send(method, params)

            for backend in ("cdp", "pw"):
                for phase, mutation in (
                    ("before", "f.target='another'"),
                    ("before", "f.replaceWith(f.cloneNode(true))"),
                    ("before", "b.formAction='about:blank#changed'"),
                    ("before", "b.formTarget='elsewhere'"),
                    ("before", "b.type='button'"),
                    ("before", "b.setAttribute('form','g')"),
                    ("click", "f.action='about:blank#changed'"),
                    ("click", "b.setAttribute('form','g')"),
                    ("click", "f.requestSubmit(other)"),
                    ("click", "f.requestSubmit(b)"),
                    ("click", "f.dispatchEvent(new SubmitEvent('submit',{submitter:b,bubbles:true}))"),
                    ("click", "other.click()"),
                    ("click", "b.formTarget='elsewhere'"),
                    ("click", "e.preventDefault()"),
                    ("clean", ""),
                ):
                    with self.subTest(backend=backend, phase=phase, mutation=mutation):
                        page.set_content("""<form id="f"><button id="other" type="submit">Other</button>
                            </form><form id="g"></form><button id="b" type="submit" form="f">OK</button>""")
                        page.evaluate("""() => {
                            window.delivered = [];
                            document.onclick = e => delivered.push('click');
                            document.onsubmit = e => {
                                e.preventDefault();
                                delivered.push([e.target.id, e.submitter.id, e.isTrusted]);
                            };
                        }""")
                        if phase == "click":
                            page.evaluate(f"() => b.addEventListener('click', e => {{ {mutation} }})")
                        if backend == "cdp":
                            target = ActiveCdpPageDriver(Client(), session_id="offline").query_all("#b")[0]
                        else:
                            target = PlaywrightElement(page.locator("#b"))
                        target.assert_hit_target()
                        if phase == "before":
                            page.evaluate(f"() => {{ {mutation} }}")
                            with self.assertRaises(ElementClickInterceptedError):
                                target.click()
                            expected = []
                        elif phase == "click":
                            with self.assertRaises(BrowserDriverError) as err:
                                target.click()
                            self.assertIs(type(err.exception), BrowserDriverError)
                            expected = ["click"]
                        else:
                            target.click()
                            expected = ["click", ["f", "b", True]]
                        self.assertEqual(page.evaluate("delivered"), expected)
            browser.close()

    def test_native_click_fence(self) -> None:
        from playwright.sync_api import sync_playwright
        from surebet.execution.adapters.driver import ActiveCdpPageDriver

        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=_find_chrome(), args=[
                "--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND"])
            page = browser.new_page(offline=True, service_workers="block")
            session = page.context.new_cdp_session(page)

            class Client:
                def send(self, method, params, **kwargs):
                    return session.send(method, params)

            for backend in ("cdp", "pw"):
                for phase, mutation in (
                    ("audit", "b.style.left='100px'"),
                    ("audit", "b.dataset.test='other'"),
                    ("audit", "b.replaceWith(b.cloneNode(true))"),
                    ("hover", "b.setAttribute('aria-label','private')"),
                    ("hover", "b.dataset.unsafeAction='submit'"),
                    ("hover", "b.dataset.atid='other'"),
                    ("hover", "b.dataset.selectionId='778'"),
                    ("hover", "b.parentElement.dataset.gameState='LIVE'"),
                    ("hover", "delete b.parentElement.dataset.gameState"),
                    ("hover", "b.firstChild.innerHTML='<button style=\"width:100%;height:100%\">Other</button>'"),
                    ("hover", "b.lastChild.data='private'"),
                    ("hover", "b.style.left='100px'"),
                    ("press", "b.setAttribute('type','submit')"),
                    ("press", "document.querySelector('#overlay').hidden=false"),
                    ("down", "b.dataset.test='other'"),
                    ("down", "b.parentElement.dataset.gameState='LIVE'"),
                    ("timeout", ""),
                ):
                    with self.subTest(backend=backend, phase=phase, mutation=mutation):
                        page.mouse.move(400, 400)
                        page.set_content("""<div data-game-state="PREMATCH">
                            <button style="position:absolute;left:8px;top:8px;padding:0;
                            border:none;width:120px;height:40px"><span style="display:block;width:100%;
                            height:40px">pick</span>ok</button></div><button id="overlay" hidden
                            style="position:fixed;inset:0;width:100%;height:100%">other</button>""")
                        page.evaluate("""() => {
                            window.b = document.querySelector('button');
                            window.seen = [];
                            for (const name of ['pointerdown','mousedown','pointerup','mouseup','click'])
                                document.addEventListener(name, e => { if (e.isTrusted) seen.push(name) });
                        }""")
                        if phase in ("hover", "down"):
                            event = "mouseenter" if phase == "hover" else "pointerdown"
                            page.evaluate(f"() => b.addEventListener('{event}', () => {{ {mutation} }})")
                        attempts = []

                        def before_press():
                            attempts.append(1)
                            if phase == "press":
                                page.evaluate(f"() => {{ {mutation} }}")
                            if phase == "timeout":
                                raise TimeoutError("private")

                        if backend == "cdp":
                            drv = ActiveCdpPageDriver(Client(), session_id="offline")
                            target = drv.query_all("span")[0]
                            send = drv._send

                            def intercept(method, params=None, **kw):
                                if method == "Input.dispatchMouseEvent" and params["type"] == "mousePressed":
                                    before_press()
                                return send(method, params, **kw)

                            drv._send = intercept
                        else:
                            loc = page.locator("span")
                            handle = loc.element_handle()
                            native = handle.click

                            def intercept_click(**kw):
                                before_press()
                                native(**kw)

                            handle.click = intercept_click
                            target = PlaywrightElement(loc)
                        target.assert_hit_target()
                        if backend == "pw":
                            loc.element_handle = lambda **kw: handle
                        if phase == "audit":
                            page.evaluate(f"() => {{ {mutation} }}")
                        with self.assertRaises(BrowserDriverError) as err:
                            target.click(timeout_ms=500)
                        if phase not in ("audit", "hover"):
                            self.assertIs(type(err.exception), BrowserDriverError)
                        self.assertNotIn("private", str(err.exception))
                        self.assertEqual(len(attempts), int(phase not in ("audit", "hover")))
                        self.assertEqual(page.evaluate("seen"), ["pointerdown"] if phase == "down" else [])
                        # No stale capture may intercept a later independent gesture at the same point.
                        page.mouse.click(68, 28)
                        self.assertEqual(page.evaluate("seen.at(-1)"), "click")
            browser.close()

    def test_parent_readback_before_paint(self) -> None:
        from playwright.sync_api import sync_playwright
        from surebet.execution.adapters.driver import _FENCE_JS

        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=_find_chrome(), args=[
                "--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND"])
            page = browser.new_page(offline=True, service_workers="block")
            for change in ("veil", "detach", "replace", "clean"):
                with self.subTest(change=change):
                    page.set_content("""<iframe></iframe>
                        <div hidden style="position:fixed;inset:0"></div>""")
                    # Same task: no paint, no mouse events in the parent when Blink
                    # delivered the gesture to the child using the previous layout.
                    ok = page.evaluate("""change => {
                        const frame = document.querySelector('iframe');
                        const proof = (""" + _FENCE_JS + """)(frame, [30, 30, true]);
                        if (!proof('arm')) throw Error('parent not armed');
                        if (change === 'veil') document.querySelector('div').hidden = false;
                        if (change === 'detach') frame.remove();
                        if (change === 'replace') frame.replaceWith(frame.cloneNode());
                        return proof('stop');
                    }""", change)
                    self.assertIs(ok, change == "clean")
            browser.close()

    def test_dispose_hit_proof_releases_only_gesture_handles(self) -> None:
        from playwright.sync_api import Error, sync_playwright
        from surebet.execution.adapters.driver import ActiveCdpPageDriver

        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=_find_chrome(), args=[
                "--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND"])
            page = browser.new_page(offline=True, service_workers="block")
            page.set_content("""<style>body{margin:0}iframe{border:0}</style>
                <iframe srcdoc="<button>child</button>"></iframe><button>outer</button>""")
            child = page.frame_locator("iframe").locator("button")
            session = page.context.new_cdp_session(page)

            class Client:
                def send(self, method, params, **kwargs):
                    return session.send(method, params)

            driver = ActiveCdpPageDriver(Client(), session_id="offline")
            for cycle in range(20):
                with self.subTest(cycle=cycle):
                    outer = driver.query_all("button")[0]
                    inner = PlaywrightElement(child)
                    for target in (inner, outer):
                        target.assert_hit_target()
                    handles = tuple(inner._proof)
                    self.assertEqual(len(handles), 2)
                    for handle in handles:
                        self.assertTrue(handle.evaluate("proof => typeof proof === 'function'"))
                    remote = {"objectId": outer._proof, "functionDeclaration": "function(){return true}"}
                    self.assertTrue(session.send("Runtime.callFunctionOn", remote)["result"]["value"])
                    for target in (inner, outer):
                        target.dispose_hit_proof()
                        target.dispose_hit_proof()
                        self.assertFalse(target._proof)
                        with self.assertRaises(BrowserDriverError):
                            target.assert_hit_target()
                    for handle in handles:
                        # Playwright also reports a disposed handle as TargetClosedError.
                        with self.assertRaisesRegex(Error, "disposed|has been closed"):
                            handle.evaluate("() => true")
                    with self.assertRaisesRegex(Error, "Could not find object"):
                        session.send("Runtime.callFunctionOn", remote)
            self.assertEqual(child.inner_text(), "child")
            browser.close()

    def test_field_interception_only_before_contact(self) -> None:
        from playwright.sync_api import sync_playwright
        from surebet.execution.adapters.driver import ActiveCdpPageDriver

        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=_find_chrome(), args=[
                "--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND"])
            page = browser.new_page(offline=True, service_workers="block")
            session = page.context.new_cdp_session(page)

            class Client:
                def send(self, method, params, **kwargs):
                    return session.send(method, params)

            for backend, phases in (("pw", ("audit", "focus")), ("cdp", ("audit", "mouseenter", "pointerdown"))):
                for phase in phases:
                    with self.subTest(backend=backend, phase=phase):
                        page.mouse.move(400, 400)
                        page.set_content("""<input id="slip-spin" value="1">
                            <div hidden class="bonus-popup-toast private123" style="position:fixed;inset:0">
                            <button class="close-x" style="position:absolute;right:0">private</button></div>""")
                        page.evaluate("""([phase, contact]) => {
                            window.contacts = 0;
                            const field = document.querySelector('input');
                            field.addEventListener(phase, () => document.querySelector('div').hidden = false);
                            field.addEventListener(contact, () => contacts++);
                        }""", [phase, "focus" if backend == "pw" else "pointerdown"])
                        if backend == "cdp":
                            target = ActiveCdpPageDriver(Client(), session_id="offline").query_all("input")[0]
                        else:
                            target = PlaywrightElement(page.locator("input"))
                        self.assertEqual(target.input_value(), "1")
                        target.assert_hit_target()
                        if phase == "audit":
                            page.evaluate("document.querySelector('div').hidden = false")
                        with self.assertRaises(BrowserDriverError) as err:
                            target.fill("57")
                        if phase in ("focus", "pointerdown"):
                            self.assertIs(type(err.exception), BrowserDriverError)
                            self.assertEqual(page.evaluate("contacts"), 1)
                        else:
                            self.assertIs(type(err.exception), ElementClickInterceptedError)
                            detail = err.exception.detail
                            self.assertEqual(detail["reason"], "occluded")
                            self.assertIn("bonus-popup-toast", detail["occluder"]["class_tokens"])
                            self.assertIn("bonus-popup-toast", detail["portal"]["host_class_tokens"])
                            self.assertIn("close-x", detail["close"]["class_tokens"])
                            self.assertNotIn("private", str(detail))
                            self.assertEqual(page.evaluate("contacts"), 0)
            browser.close()

    def test_original_field_only(self) -> None:
        from playwright.sync_api import sync_playwright
        from surebet.execution.adapters.driver import ActiveCdpPageDriver

        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=_find_chrome(), args=[
                "--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND"])
            page = browser.new_page(offline=True, service_workers="block")
            session = page.context.new_cdp_session(page)

            class Client:
                def send(self, method, params, **kwargs):
                    return session.send(method, params)

            for backend in ("cdp", "pw"):
                for phase, mutation in (
                    ("before", "stake.type='password'"),
                    ("before", "stake.autocomplete='one-time-code'"),
                    ("before", "stake.autocomplete='current-password'"),
                    ("before", "stake.name='otp'"),
                    ("before", "stake.name='slip-pin'"),
                    ("audit", "stake.replaceWith(stake.cloneNode())"),
                    ("audit", "stake.type='number'"),
                    ("focus", "stake.dataset.atid='other'"),
                    ("focus", "stake.type='password'"),
                    ("focus", "stake.replaceWith(stake.cloneNode())"),
                    ("focus", "other.focus()"),
                    ("focus", "other.focus();stake.focus()"),
                    ("beforeinput", "if(e.inputType==='insertText')other.focus()"),
                    ("beforeinput", "if(e.inputType==='insertText')stake.type='password'"),
                    ("beforeinput", "if(e.inputType==='insertText'){stake.type='password';e.stopPropagation()}"),
                    ("beforeinput", "if(e.inputType==='insertText'){stake.autocomplete='one-time-code';e.stopPropagation()}"),
                    ("keydown", "e.preventDefault()"),
                    ("keyup", "if(e.key==='a')other.focus()"),
                    ("keyup", "if(e.key==='Backspace')other.focus()"),
                    ("input", "if(e.inputType==='deleteContentBackward')other.focus()"),
                    ("read", "stake.type='password'"),
                    ("read", "stake.autocomplete='one-time-code'"),
                    ("read", "stake.replaceWith(stake.cloneNode())"),
                    ("ok", ""),
                ):
                    if backend == "pw" and "Back" in mutation:
                        continue  # PW replaces the selection without a separate deletion.
                    with self.subTest(backend=backend, phase=phase, mutation=mutation):
                        page.set_content('<input id="stake" value="1"><input id="other">')
                        page.evaluate("""() => {
                            window.writes = window.sensitiveReads = 0;
                            const value = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value');
                            Object.defineProperty(stake, 'value', {
                                get() {
                                    if (this.type === 'password' || this.autocomplete ||
                                        ['otp','slip-pin'].includes(this.name)) sensitiveReads++;
                                    return value.get.call(this);
                                },
                                set: value.set
                            });
                            document.oninput = e => {
                                if (e.inputType !== 'deleteContentBackward') writes++;
                            };
                        }""")
                        if phase == "before":
                            page.evaluate(f"() => {{ {mutation} }}")
                        elif phase in ("focus", "keydown", "keyup", "input", "beforeinput"):
                            page.evaluate(f"() => stake.addEventListener('{phase}', e => {{ {mutation} }})")
                        if backend == "cdp":
                            target = ActiveCdpPageDriver(Client(), session_id="offline").query_all("#stake")[0]
                        else:
                            target = PlaywrightElement(page.locator("#stake"))
                        if phase == "before":
                            self.assertEqual(target.input_value(), "")
                        else:
                            target.assert_hit_target()
                        if phase == "audit":
                            page.evaluate(f"() => {{ {mutation} }}")
                        if phase in ("ok", "read"):
                            target.fill("57")
                            page.evaluate(f"() => {{ {mutation} }}")
                            self.assertEqual(target.input_value(), "57" if phase == "ok" else "")
                        else:
                            with self.assertRaises(BrowserDriverError) as err:
                                target.fill("57", timeout_ms=600)
                            if phase not in ("audit", "before"):
                                self.assertIs(type(err.exception), BrowserDriverError)
                            self.assertEqual(page.evaluate("writes"), 0)
                            self.assertEqual(page.evaluate("other.value"), "")
                            self.assertEqual(target.input_value(), "")
                        self.assertEqual(page.evaluate("sensitiveReads"), 0)
            browser.close()

    def test_playwright_failed_hover_original_node_only(self) -> None:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=_find_chrome(), args=[
                "--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND"])
            page = browser.new_page(offline=True, service_workers="block")
            for marker, replace in (("bonus-popup-toast", False), ("bonus-manager-popup-root", False),
                                    ("bonus-popup-toast", True), ("", False)):
                with self.subTest(marker=marker, replace=replace):
                    page.set_content('<button id="t">Target</button>')
                    page.mouse.move(400, 400)
                    page.evaluate("""([marker, replace]) => {
                        window.presses = 0; document.onmousedown = () => window.presses++;
                        const t = document.querySelector('#t');
                        t.onmouseenter = () => {
                            if (replace) t.replaceWith(t.cloneNode(true));
                            if (marker) document.body.insertAdjacentHTML('beforeend',
                              `<div class="private123 ${marker}" style="position:fixed;inset:0">
                               <button class="close-x" style="position:absolute;right:0">X</button></div>`);
                        };
                    }""", [marker, replace])
                    loc = page.locator("#t").nth(0)
                    handle = loc.element_handle()
                    loc.element_handle = lambda **kw: handle
                    hover = handle.hover
                    calls = []

                    def fail_hover(**kwargs):
                        calls.append("hover")
                        hover(**kwargs)
                        raise TimeoutError("private-playwright-message")

                    handle.hover = fail_hover
                    with self.assertRaises(BrowserDriverError) as ctx:
                        PlaywrightElement(loc).click(timeout_ms=500)
                    self.assertIs(type(ctx.exception), BrowserDriverError)
                    self.assertNotIn("private", str(ctx.exception))
                    self.assertEqual(calls, ["hover"])
                    self.assertEqual(page.evaluate("window.presses"), 0)
                    detail = getattr(ctx.exception, "detail", None)
                    if replace or not marker:
                        self.assertIsNone(detail)
                    else:
                        self.assertEqual(detail["reason"], "occluded")
                        self.assertEqual(detail["occluder"]["class_tokens"], [marker])
                        self.assertEqual(detail["portal"], {"present": True, "host_tag": "div",
                                                           "host_class_tokens": [marker]})
                        self.assertEqual(detail["close"], {"present": True, "tag": "button",
                                                          "class_tokens": ["close-x"]})
            browser.close()

    def test_playwright_successful_hover_cannot_retarget_nth(self) -> None:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=_find_chrome(), args=[
                "--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND"])
            page = browser.new_page(offline=True, service_workers="block")
            page.set_content("""<button>Private target</button><script>
                window.presses = 0; document.onmousedown = () => window.presses++;
                const t = document.querySelector('button');
                t.onmouseenter = () => t.replaceWith(t.cloneNode(true));
            </script>""")
            class ObstructedFrame(PlaywrightElement):
                def _hit_result(self, cx, cy, *, timeout_ms=5000):
                    return {"ok": False, "reason": "obstructed-frame"}

            with self.assertRaises(ElementClickInterceptedError) as blocked:
                ObstructedFrame(page.locator("button").nth(0)).click(timeout_ms=500)
            self.assertEqual(blocked.exception.reason, "obstructed-frame")
            self.assertTrue(page.evaluate("t.isConnected"))
            with self.assertRaises(BrowserDriverError) as ctx:
                PlaywrightElement(page.locator("button").nth(0)).click(timeout_ms=500)
            self.assertNotIn("Private target", str(ctx.exception))
            self.assertTrue(page.evaluate("!t.isConnected"))
            self.assertEqual(page.evaluate("window.presses"), 0)
            browser.close()

    def test_real_chromium_overlay_occluded_fail_closed_with_evidence(self) -> None:
        from surebet.execution.adapters.driver import ActiveCdpPageDriver

        page = _LocalhostPage(_OVERLAY_HTML)
        page.start()
        proc, ws_url, prof = self._launch()
        try:
            client, sid = self._attach(ws_url)
            drv = ActiveCdpPageDriver(client, session_id=sid)
            drv.goto(f"http://127.0.0.1:{page.port}/")
            els = drv.query_all("#t")
            self.assertTrue(els)
            with self.assertRaises(ElementClickInterceptedError) as ctx:
                els[0].click()
            detail = ctx.exception.detail
            self.assertEqual(detail["reason"], "occluded")
            self.assertIsNotNone(detail["occluder"])
        finally:
            page.stop()
            self._cleanup(proc, prof)

    def test_real_chromium_hover_overlay_fails_closed_no_press(self) -> None:
        from surebet.execution.adapters.driver import ActiveCdpPageDriver

        page = _LocalhostPage(_HOVER_HTML)
        page.start()
        proc, ws_url, prof = self._launch()
        try:
            client, sid = self._attach(ws_url)
            drv = ActiveCdpPageDriver(client, session_id=sid)
            drv.goto(f"http://127.0.0.1:{page.port}/")
            els = drv.query_all("#t")
            self.assertTrue(els)
            with self.assertRaises(ElementClickInterceptedError):
                els[0].click()
        finally:
            page.stop()
            self._cleanup(proc, prof)

    def test_real_chromium_svg_legitimate_descendant_click_ok(self) -> None:
        from surebet.execution.adapters.driver import ActiveCdpPageDriver

        page = _LocalhostPage(_SVG_HTML)
        page.start()
        proc, ws_url, prof = self._launch()
        try:
            client, sid = self._attach(ws_url)
            drv = ActiveCdpPageDriver(client, session_id=sid)
            drv.goto(f"http://127.0.0.1:{page.port}/")
            els = drv.query_all("#t")
            self.assertTrue(els)
            els[0].click()
            clicked = drv._send("Runtime.evaluate", {"expression": "window.__clicked === true", "returnByValue": True})
            self.assertTrue(((clicked.get("result") or {}).get("value")))
        finally:
            page.stop()
            self._cleanup(proc, prof)

    def test_real_chromium_focus_overlay_fill_fails_closed_no_write(self) -> None:
        from surebet.execution.adapters.driver import ActiveCdpPageDriver

        page = _LocalhostPage(_FOCUS_HTML)
        page.start()
        proc, ws_url, prof = self._launch()
        try:
            client, sid = self._attach(ws_url)
            drv = ActiveCdpPageDriver(client, session_id=sid)
            drv.goto(f"http://127.0.0.1:{page.port}/")
            els = drv.query_all("#i")
            self.assertTrue(els)
            with self.assertRaises(BrowserDriverError) as err:
                els[0].fill("5")
            self.assertIs(type(err.exception), BrowserDriverError)
            self.assertEqual(els[0].input_value(), "")
        finally:
            page.stop()
            self._cleanup(proc, prof)

    def test_stake_reads_current_value_not_stale_attribute(self) -> None:
        from surebet.execution.adapters.driver import ActiveCdpPageDriver

        page = _LocalhostPage(
            '<input id="stake" value="2"><input type="PASSWORD" value="5">'
            '<span>Visible<i hidden>Hidden</i></span><button onclick="this.remove()">Close</button>'
        )
        page.start()
        self.addCleanup(page.stop)
        proc, ws_url, prof = self._launch()
        self.addCleanup(self._cleanup, proc, prof)
        client, sid = self._attach(ws_url)
        drv = ActiveCdpPageDriver(client, session_id=sid)
        drv.goto(f"http://127.0.0.1:{page.port}/")
        stake, other = drv.query_all("input")
        drv.query_all("button")[0].click()
        self.assertFalse(drv.query_all("button"))
        self.assertIn("Visible", drv.outer_html())
        self.assertTrue(drv.screenshot())
        self.assertEqual(drv.query_all("span")[0].inner_text(), "Visible")
        stake.fill("13")
        self.assertEqual(stake.input_value(), "13")
        self.assertEqual(other.input_value(), "")
        drv._send("Runtime.evaluate", {"expression": "document.getElementById('stake').type='password'"})
        self.assertEqual(stake.input_value(), "")
        drv._send("Page.reload")
        deadline = time.monotonic() + 5
        while not drv.query_all("button") and time.monotonic() < deadline:
            drv.wait_ms(25)
        self.assertEqual(drv.query_all("#stake")[0].input_value(), "2")
        self.assertEqual(stake.input_value(), "")
        with self.assertRaises(ElementClickInterceptedError):
            stake.click()

    def test_real_chromium_cdp_release_object_called(self) -> None:
        from surebet.execution.adapters.driver import ActiveCdpPageDriver

        page = _LocalhostPage(_SVG_HTML)
        page.start()
        proc, ws_url, prof = self._launch()
        try:
            client, sid = self._attach(ws_url)
            drv = ActiveCdpPageDriver(client, session_id=sid)
            drv.goto(f"http://127.0.0.1:{page.port}/")
            els = drv.query_all("#t")
            self.assertTrue(els)
            releases: list[str] = []
            orig_send = drv._send

            def _spy(method: str, params: Any = None, **kw: Any) -> dict[str, Any]:
                if method == "Runtime.releaseObject":
                    releases.append(str((params or {}).get("objectId") or ""))
                return orig_send(method, params, **kw)

            drv._send = _spy  # type: ignore[method-assign]
            els[0].assert_hit_target()
            self.assertTrue(releases, "Runtime.releaseObject must be called for the resolve")
        finally:
            page.stop()
            self._cleanup(proc, prof)


if __name__ == "__main__":
    unittest.main()
