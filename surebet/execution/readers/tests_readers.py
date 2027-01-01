"""Comprehensive offline real-Chromium, dual-proof, sanitizer, and zero-dep CDP tests
for ``surebet.execution.readers``.

100% offline: uses ``LocalFixtureServer`` bound strictly to ``127.0.0.1:0``
across two localhost ports (main + distinct-port cross-origin iframe) and
launches real headless Chromium with ``--host-resolver-rules=MAP * ~NOTFOUND,
EXCLUDE 127.0.0.1`` so ZERO external network requests can occur.
"""
from __future__ import annotations

import base64
import contextlib
import http.client
import io
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from decimal import Decimal
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from playwright.sync_api import sync_playwright

from surebet.execution.adapter import DualProofCancellationEvidence
from surebet.execution.journal import (
    BalanceDeltaInsufficientError,
    StornoConfirmationError,
)
from surebet.execution.readers import (
    ALL_READONLY_BOOKMAKERS,
    MONACOBET_ALLOWED_FRAME_ORIGINS,
    PHASE_B_LIVE_EXECUTION_ENV,
    PHASE_B_READONLY_ONLY_ENV,
    AccessGateKind,
    AccessGateSignals,
    AccessGateVerdict,
    BetslipSnapshot,
    DualProofRefundObservation,
    LedgerCreditProof,
    OpenTicketsSnapshot,
    ReadOnlyLockViolationError,
    ReadOnlyProbeReport,
    StakeCapBanner,
    StornoButtonState,
    TicketIdCancelledProof,
    TicketReadStatus,
    TicketReceiptSnapshot,
    assert_readonly_pilot_locks,
    detect_stake_cap_banner,
    detect_storno_button_state,
    get_readonly_reader,
    inspect_betslip,
    inspect_open_tickets,
    inspect_ticket_receipt,
    probe_readonly_page,
    sanitize_payload,
)
from surebet.execution.readers.cdp import (
    CdpProtocolError,
    ReadOnlyCdpClient,
    ReadOnlyCdpPage,
    _atomic_write_bytes_0600,
    assert_safe_navigation_url,
    cleanup_stale_singleton_locks,
    launch_readonly_cdp_browser,
)
from surebet.execution.readers import cli as readers_cli
from surebet.execution.readers.cli import (
    PHASE_B_RO_PROFILES_DIR_ENV,
    _write_private_json,
    load_and_validate_proxy_route,
    resolve_profile_dir,
)
from surebet.execution.readers.fixtures import (
    DEFAULT_CHROMIUM_ARGS,
    LocalFixtureServer,
    LocalMock407ProxyServer,
    launch_headless_chromium,
    resolve_chromium_binary,
)
from surebet.execution.readers.fixtures import bookmaker_pages
from surebet.execution.state_machine import CreditFinality
from unittest.mock import patch
from surebet.execution.readers.models import (
    ReadOnlyProxyConfigError,
    _raw_number_token_to_cents,
    parse_eur_cents,
    parse_ticket_status,
)
from surebet.execution.readers.waf import detect_access_gate

REPO_ROOT = Path(__file__).resolve().parents[3]


def _pick_free_localhost_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _goto_with_response_meta(page: Any, url: str) -> dict[str, Any]:
    """Navigate a Playwright page and capture main-document HTTP response metadata."""
    redirect_chain: list[dict[str, Any]] = []
    main_response = page.goto(url, wait_until="load")
    headers: dict[str, str] = {}
    status: int | None = None
    final_url = page.url
    if main_response is not None:
        status = main_response.status
        try:
            headers = dict(main_response.all_headers())
        except Exception:
            headers = dict(main_response.headers)
        req = main_response.request
        chain_nodes = []
        cur = req
        while cur is not None:
            chain_nodes.append(cur)
            cur = cur.redirected_from
        chain_nodes.reverse()
        for node in chain_nodes:
            resp = node.response()
            if resp is not None and 300 <= resp.status < 400:
                redirect_chain.append(
                    {
                        "url": node.url,
                        "status": resp.status,
                        "location": resp.headers.get("location", ""),
                    }
                )
    return {
        "status": status,
        "http_status": status,
        "url": final_url,
        "requested_url": url,
        "headers": headers,
        "redirect_chain": redirect_chain,
    }


def _assert_zero_unsafe_actions(
    testcase: unittest.TestCase,
    page: Any,
    *,
    include_frames: bool = False,
) -> None:
    """Assert ZERO click/submit/stake-write traps fired on the page (and frames)."""
    triggered = page.evaluate("() => Boolean(window.__UNSAFE_ACTION_TRIGGERED)")
    count = page.evaluate("() => Number(window.__UNSAFE_ACTION_COUNT || 0)")
    events = page.evaluate("() => window.__UNSAFE_ACTION_EVENTS || []")
    console_errors = page.evaluate("() => window.__CONSOLE_ERRORS || []")
    testcase.assertFalse(triggered, f"Unsafe DOM action triggered on {page.url}: {events!r}")
    testcase.assertEqual(count, 0, f"Unsafe DOM action count non-zero on {page.url}: {events!r}")
    testcase.assertEqual(console_errors, [], f"Console errors on {page.url}: {console_errors!r}")

    if include_frames:
        for frame in page.frames:
            if frame == page.main_frame:
                continue
            f_triggered = frame.evaluate("() => Boolean(window.__UNSAFE_ACTION_TRIGGERED)")
            f_count = frame.evaluate("() => Number(window.__UNSAFE_ACTION_COUNT || 0)")
            f_events = frame.evaluate("() => window.__UNSAFE_ACTION_EVENTS || []")
            f_errs = frame.evaluate("() => window.__CONSOLE_ERRORS || []")
            testcase.assertFalse(
                f_triggered,
                f"Unsafe DOM action triggered in iframe {frame.url}: {f_events!r}",
            )
            testcase.assertEqual(
                f_count,
                0,
                f"Unsafe DOM action count non-zero in iframe {frame.url}: {f_events!r}",
            )
            testcase.assertEqual(
                f_errs,
                [],
                f"Console errors in iframe {frame.url}: {f_errs!r}",
            )


def _synthetic_refund_html(html: str) -> str:
    """Fully evidenced synthetic control; the original fixture stays unchanged."""
    book = "NikeSK" if "NIKE-CANC" in html else "FortunaSK"
    return html.replace('data-cancelled-at=', f'data-bookmaker="{book}" data-evidence-type="provider_ticket_cancelled" data-cancelled-at=').replace(
        'data-ledger-source=', f'data-bookmaker="{book}" data-status="fixture_final" data-ledger-complete="true" '
                               'data-direction="credit" data-entry-type="storno_refund" data-currency="EUR" data-ledger-source='
    )


def setUpModule():
    unittest.enterModuleContext(patch("surebet.execution.state_machine._FINAL_CREDIT_STATUSES", frozenset(
        (book, "ledger_credit", "fixture_final") for book in ("FortunaSK", "NikeSK"))))


class TestRealChromiumReaders(unittest.TestCase):
    """End-to-end real headless Chromium tests for all 7 bookmakers + access gates."""

    server: LocalFixtureServer
    pw: Any
    browser: Any

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = LocalFixtureServer()
        cls.pw = sync_playwright().start()
        cls.browser = launch_headless_chromium(cls.pw)

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            cls.browser.close()
        finally:
            try:
                cls.pw.stop()
            finally:
                cls.server.close()

    def setUp(self) -> None:
        self.server.clear_requests()
        self.context = self.browser.new_context()
        self.page = self.context.new_page()
        self.page_errors: list[str] = []
        self.page.on("pageerror", lambda exc: self.page_errors.append(str(exc)))

    def tearDown(self) -> None:
        self.context.close()
        self.assertEqual(self.page_errors, [], f"Unexpected Chromium page errors: {self.page_errors!r}")
        mutating = [r for r in self.server.all_requests() if r["method"] not in ("GET", "HEAD")]
        self.assertEqual(mutating, [], f"Mutating HTTP requests detected: {mutating!r}")

    def _run_all_readers_and_verify_zero_clicks(
        self,
        bookmaker: str,
        *,
        response_meta: dict[str, Any] | None = None,
        allowed_frame_origins: tuple[str, ...] | None = None,
        include_frames: bool = False,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        if response_meta is not None:
            kwargs["response_meta"] = response_meta
        if allowed_frame_origins is not None:
            kwargs["allowed_frame_origins"] = allowed_frame_origins

        betslip = inspect_betslip(bookmaker, self.page, **kwargs)
        open_tickets = inspect_open_tickets(bookmaker, self.page, **kwargs)
        receipt = inspect_ticket_receipt(bookmaker, self.page, **kwargs)
        storno = detect_storno_button_state(bookmaker, self.page, **kwargs)
        cap = detect_stake_cap_banner(bookmaker, self.page, **kwargs)
        report = probe_readonly_page(bookmaker, self.page, **kwargs)

        _assert_zero_unsafe_actions(self, self.page, include_frames=include_frames)
        return {
            "betslip": betslip,
            "open_tickets": open_tickets,
            "receipt": receipt,
            "storno": storno,
            "cap": cap,
            "report": report,
        }

    # --- 1. FortunaSK ---
    def test_fortuna_active_betslip_receipt_storno_and_zero_clicks(self) -> None:
        meta = _goto_with_response_meta(self.page, self.server.url("/fortuna/active"))
        out = self._run_all_readers_and_verify_zero_clicks("FortunaSK", response_meta=meta)

        slip: BetslipSnapshot = out["betslip"]
        self.assertFalse(slip.gate.blocked)
        self.assertFalse(slip.is_empty)
        self.assertEqual(slip.bookmaker, "FortunaSK")
        self.assertEqual(len(slip.selections), 1)
        self.assertEqual(slip.selections[0].selection_id, "ufo:opt:fort-101-s1")
        self.assertEqual(slip.selections[0].live_odds, Decimal("2.15"))
        self.assertIsInstance(slip.selections[0].live_odds, Decimal)
        self.assertEqual(slip.current_stake_cents, 1000)
        self.assertEqual(slip.potential_payout_cents, 2150)

        tickets: OpenTicketsSnapshot = out["open_tickets"]
        self.assertEqual(len(tickets.tickets), 1)
        self.assertEqual(tickets.tickets[0].ticket_id, "FORT-2026-0001")
        self.assertEqual(tickets.tickets[0].status, TicketReadStatus.ACCEPTED)
        self.assertEqual(tickets.tickets[0].odds, Decimal("2.15"))
        self.assertEqual(tickets.tickets[0].stake_cents, 1000)

        receipt: TicketReceiptSnapshot = out["receipt"]
        self.assertEqual(receipt.ticket_id, "FORT-2026-0001")
        self.assertEqual(receipt.status, TicketReadStatus.ACCEPTED)
        self.assertEqual(receipt.stake_cents, 1000)

        storno: StornoButtonState = out["storno"]
        self.assertTrue(storno.visible)
        self.assertTrue(storno.enabled)
        self.assertTrue(storno.online_storno_supported)
        self.assertEqual(storno.remaining_seconds, 582)
        self.assertLessEqual(storno.remaining_seconds, 600)

    def test_fortuna_empty_slip_and_cancelled_dual_proof_fixture(self) -> None:
        meta = _goto_with_response_meta(self.page, self.server.url("/fortuna/empty"))
        slip = inspect_betslip("FortunaSK", self.page, response_meta=meta)
        self.assertFalse(slip.gate.blocked)
        self.assertTrue(slip.is_empty)
        self.assertEqual(slip.selections, ())
        _assert_zero_unsafe_actions(self, self.page)

        meta2 = _goto_with_response_meta(self.page, self.server.url("/fortuna/cancelled-dual-proof"))
        original = inspect_ticket_receipt("FortunaSK", self.page, response_meta=meta2)
        self.assertEqual(original.status, TicketReadStatus.CANCELLED)
        self.assertIsNone(original.dual_proof_refund)
        _assert_zero_unsafe_actions(self, self.page)
        self.page.set_content(_synthetic_refund_html(bookmaker_pages.fortuna_cancelled_dual_proof_page()))
        receipt = inspect_ticket_receipt("FortunaSK", self.page, response_meta=meta2)
        _assert_zero_unsafe_actions(self, self.page)
        self.assertEqual(receipt.ticket_id, "FORT-2026-0001")
        self.assertEqual(receipt.status, TicketReadStatus.CANCELLED)
        self.assertIsNotNone(receipt.ticket_id_cancelled_proof)
        self.assertIsNotNone(receipt.ledger_credit_proof)
        self.assertIsNotNone(receipt.dual_proof_refund)
        assert receipt.ticket_id_cancelled_proof is not None
        assert receipt.ledger_credit_proof is not None
        assert receipt.dual_proof_refund is not None
        self.assertEqual(receipt.ticket_id_cancelled_proof.cancellation_ref, "FORT-STORNO-9001")
        self.assertEqual(receipt.ledger_credit_proof.ledger_entry_id, "LEDGER-FORT-7701")
        self.assertEqual(receipt.ledger_credit_proof.refunded_cents, 1000)
        ev = receipt.dual_proof_refund.validate_or_raise(
            expected_stake_cents=1000,
            accepted_at=1700000100.0,
        )
        self.assertIsInstance(ev, DualProofCancellationEvidence)

    def test_reversal_by_entry_alias_invalidates_both_proofs_in_either_order(self) -> None:
        for book, path, html in (
            ("FortunaSK", "/fortuna/cancelled-dual-proof", bookmaker_pages.fortuna_cancelled_dual_proof_page()),
            ("NikeSK", "/nike/cancelled-dual-proof", bookmaker_pages.nike_cancelled_dual_proof_page()),
        ):
            meta = _goto_with_response_meta(self.page, self.server.url(path))
            for position in ("beforebegin", "afterend"):
                with self.subTest(book=book, position=position):
                    self.page.set_content(_synthetic_refund_html(html))
                    self.assertIsNotNone(inspect_ticket_receipt(book, self.page, response_meta=meta).dual_proof_refund)
                    self.page.locator("[data-ledger-entry-id]").evaluate("""(credit, position) => {
                        const reversal = document.createElement('div');
                        reversal.dataset.entryId = credit.dataset.ledgerEntryId;
                        reversal.dataset.ticketId = 'different-ticket';
                        reversal.dataset.status = 'reversed';
                        reversal.textContent = 'Refund reversed';
                        credit.insertAdjacentElement(position, reversal);
                    }""", position)
                    receipt = inspect_ticket_receipt(book, self.page, response_meta=meta)
                    self.assertIsNone(receipt.dual_proof_refund)
                    self.assertIsNone(receipt.ticket_id_cancelled_proof)
                    self.assertIsNone(receipt.ledger_credit_proof)
                    _assert_zero_unsafe_actions(self, self.page)

    # --- 2. NikeSK ---
    def test_nike_active_empty_and_cancelled_dual_proof(self) -> None:
        meta = _goto_with_response_meta(self.page, self.server.url("/nike/active"))
        out = self._run_all_readers_and_verify_zero_clicks("NikeSK", response_meta=meta)

        slip: BetslipSnapshot = out["betslip"]
        self.assertFalse(slip.gate.blocked)
        self.assertFalse(slip.is_empty)
        self.assertEqual(len(slip.selections), 1)
        self.assertEqual(slip.selections[0].live_odds, Decimal("2.05"))
        self.assertEqual(slip.current_stake_cents, 1500)
        self.assertEqual(slip.potential_payout_cents, 3075)

        receipt: TicketReceiptSnapshot = out["receipt"]
        self.assertEqual(receipt.ticket_id, "NIKE-2026-0102")
        self.assertEqual(receipt.status, TicketReadStatus.OPEN)

        storno: StornoButtonState = out["storno"]
        self.assertTrue(storno.visible)
        self.assertTrue(storno.enabled)
        self.assertTrue(storno.online_storno_supported)
        self.assertEqual(storno.remaining_seconds, 270)
        self.assertLessEqual(storno.remaining_seconds, 300)

        meta_empty = _goto_with_response_meta(self.page, self.server.url("/nike/empty"))
        empty_slip = inspect_betslip("NikeSK", self.page, response_meta=meta_empty)
        self.assertTrue(empty_slip.is_empty)
        self.assertEqual(empty_slip.selections, ())
        _assert_zero_unsafe_actions(self, self.page)

        meta_canc = _goto_with_response_meta(self.page, self.server.url("/nike/cancelled-dual-proof"))
        original = inspect_ticket_receipt("NikeSK", self.page, response_meta=meta_canc)
        self.assertEqual(original.status, TicketReadStatus.CANCELLED)
        self.assertIsNone(original.dual_proof_refund)
        _assert_zero_unsafe_actions(self, self.page)
        self.page.set_content(_synthetic_refund_html(bookmaker_pages.nike_cancelled_dual_proof_page()))
        canc_receipt = inspect_ticket_receipt("NikeSK", self.page, response_meta=meta_canc)
        _assert_zero_unsafe_actions(self, self.page)
        self.assertEqual(canc_receipt.status, TicketReadStatus.CANCELLED)
        self.assertIsNotNone(canc_receipt.dual_proof_refund)
        assert canc_receipt.dual_proof_refund is not None
        ev = canc_receipt.dual_proof_refund.validate_or_raise(
            expected_stake_cents=1500,
            accepted_at=1700000100.0,
        )
        self.assertIsInstance(ev, DualProofCancellationEvidence)

    # --- 3. Tipos (Betsys) ---
    def test_tipos_betsys_cap_banners_storno_and_receipt_variants(self) -> None:
        meta = _goto_with_response_meta(self.page, self.server.url("/tipos/active-cap"))
        out = self._run_all_readers_and_verify_zero_clicks("Tipos", response_meta=meta)

        slip: BetslipSnapshot = out["betslip"]
        self.assertFalse(slip.gate.blocked)
        self.assertFalse(slip.is_empty)
        self.assertEqual(slip.selections[0].live_odds, Decimal("2.20"))
        self.assertEqual(slip.current_stake_cents, 2000)

        cap: StakeCapBanner = out["cap"]
        self.assertTrue(cap.detected)
        self.assertEqual(cap.requested_stake_cents, 2000)
        self.assertEqual(cap.offered_max_stake_cents, 400)
        self.assertEqual(cap.currency, "EUR")

        storno: StornoButtonState = out["storno"]
        self.assertTrue(storno.visible)
        self.assertTrue(storno.enabled)
        self.assertTrue(storno.online_storno_supported)
        self.assertEqual(storno.remaining_seconds, 48)
        self.assertLessEqual(storno.remaining_seconds, 60)

        # Slovak European comma + unicode arrow cap variant
        meta_sk = _goto_with_response_meta(self.page, self.server.url("/tipos/active-cap-slovak"))
        cap_sk = detect_stake_cap_banner("Tipos", self.page, response_meta=meta_sk)
        _assert_zero_unsafe_actions(self, self.page)
        self.assertTrue(cap_sk.detected)
        self.assertEqual(cap_sk.requested_stake_cents, 2000)
        self.assertEqual(cap_sk.offered_max_stake_cents, 400)

        # Rejected / Void / Settled receipt status variants
        for path, expected_status in (
            ("/tipos/receipt-rejected", TicketReadStatus.REJECTED),
            ("/tipos/receipt-void", TicketReadStatus.VOID),
            ("/tipos/receipt-settled", TicketReadStatus.SETTLED),
        ):
            with self.subTest(receipt_path=path):
                rmeta = _goto_with_response_meta(self.page, self.server.url(path))
                rec = inspect_ticket_receipt("Tipos", self.page, response_meta=rmeta)
                _assert_zero_unsafe_actions(self, self.page)
                self.assertEqual(rec.status, expected_status)

    # --- 4. Synottip (Betsys, phone-only storno) ---
    def test_synottip_betsys_and_no_online_storno_phone_only(self) -> None:
        meta = _goto_with_response_meta(self.page, self.server.url("/synottip/active"))
        out = self._run_all_readers_and_verify_zero_clicks("Synottip", response_meta=meta)

        slip: BetslipSnapshot = out["betslip"]
        self.assertFalse(slip.gate.blocked)
        self.assertEqual(slip.selections[0].live_odds, Decimal("1.92"))
        self.assertEqual(slip.current_stake_cents, 1200)

        receipt: TicketReceiptSnapshot = out["receipt"]
        self.assertEqual(receipt.ticket_id, "SYNOT-2026-0401")
        self.assertEqual(receipt.status, TicketReadStatus.ACCEPTED)

        storno: StornoButtonState = out["storno"]
        self.assertFalse(storno.visible)
        self.assertFalse(storno.online_storno_supported)
        self.assertIn("phone", storno.policy_note.lower())

    def test_synottip_disaggregated_header_login_passes_and_real_blockers_fail_closed(self) -> None:
        """R20 SYNOTtip disaggregated gate detection: header password passes; real gates fail closed."""
        # 1. Public SYNOTtip page with header login form + empty betslip passes cleanly.
        meta_pub = _goto_with_response_meta(self.page, self.server.url("/synottip/public-header-login"))
        out_pub = self._run_all_readers_and_verify_zero_clicks("Synottip", response_meta=meta_pub)
        rep_pub: ReadOnlyProbeReport = out_pub["report"]
        self.assertFalse(rep_pub.gate.blocked)
        self.assertEqual(rep_pub.gate.kind, AccessGateKind.NONE)
        self.assertTrue(rep_pub.gate.signals.has_login_input)
        self.assertFalse(rep_pub.gate.signals.login_wall_blocking_content)
        self.assertFalse(rep_pub.gate.signals.has_captcha)
        self.assertFalse(rep_pub.gate.signals.has_challenge)
        self.assertFalse(rep_pub.gate.signals.has_maintenance)
        self.assertFalse(rep_pub.gate.signals.has_geo_block)
        self.assertFalse(rep_pub.gate.signals.has_blocking_signal)
        self.assertTrue(out_pub["betslip"].is_empty)
        sanitized_pub = rep_pub.to_sanitized_dict()
        self.assertTrue(sanitized_pub["gate"]["signals"]["has_login_input"])
        self.assertFalse(sanitized_pub["gate"]["signals"]["login_wall_blocking_content"])

        # 2. Public SYNOTtip page with header login form + active betslip reads odds & stake cleanly.
        meta_act = _goto_with_response_meta(self.page, self.server.url("/synottip/active-header-login"))
        out_act = self._run_all_readers_and_verify_zero_clicks("Synottip", response_meta=meta_act)
        slip_act: BetslipSnapshot = out_act["betslip"]
        self.assertFalse(slip_act.gate.blocked)
        self.assertTrue(slip_act.gate.signals.has_login_input)
        self.assertFalse(slip_act.gate.signals.login_wall_blocking_content)
        self.assertFalse(slip_act.is_empty)
        self.assertEqual(slip_act.selections[0].live_odds, Decimal("1.92"))
        self.assertEqual(slip_act.current_stake_cents, 1200)

        # 3. Non-<header> topbar login form + public Betsys betslip passes cleanly.
        meta_top = _goto_with_response_meta(self.page, self.server.url("/synottip/topbar-login"))
        rep_top = probe_readonly_page("Synottip", self.page, response_meta=meta_top)
        _assert_zero_unsafe_actions(self, self.page)
        self.assertFalse(rep_top.gate.blocked)
        self.assertTrue(rep_top.gate.signals.has_login_input)
        self.assertFalse(rep_top.gate.signals.login_wall_blocking_content)

        # 4. Public landing pages with header/top-div login + sportsbook main content before betslip mounts.
        for pub_path in (
            "/synottip/public-landing-header-login",
            "/synottip/div-bar-sportsbook-offer",
        ):
            with self.subTest(public_landing_path=pub_path):
                meta_land = _goto_with_response_meta(self.page, self.server.url(pub_path))
                rep_land = probe_readonly_page("Synottip", self.page, response_meta=meta_land)
                _assert_zero_unsafe_actions(self, self.page)
                self.assertFalse(rep_land.gate.blocked, f"{pub_path} should pass read-only")
                self.assertTrue(rep_land.gate.signals.has_login_input)
                self.assertFalse(rep_land.gate.signals.login_wall_blocking_content)

        # 5. Genuine login walls, modals, CAPTCHA, challenge, maintenance, geo-block, and 302 redirects MUST fail closed!
        strict_fail_cases: list[tuple[str, set[AccessGateKind], str]] = [
            ("/gate/login-wall", {AccessGateKind.LOGIN_REQUIRED}, "login_wall_blocking_content"),
            ("/gate/login-wall-plain", {AccessGateKind.LOGIN_REQUIRED}, "login_wall_blocking_content"),
            ("/gate/login-wall-bare-div", {AccessGateKind.LOGIN_REQUIRED}, "login_wall_blocking_content"),
            ("/gate/login-modal-over-content", {AccessGateKind.LOGIN_REQUIRED}, "login_wall_blocking_content"),
            ("/synottip/header-login-with-captcha", {AccessGateKind.CAPTCHA}, "has_captcha"),
            ("/synottip/header-login-with-challenge", {AccessGateKind.CLOUDFLARE_WAF}, "has_challenge"),
            ("/gate/maintenance", {AccessGateKind.MAINTENANCE}, "has_maintenance"),
            ("/sk/udrzba", {AccessGateKind.MAINTENANCE}, "has_maintenance"),
            ("/gate/maintenance-503", {AccessGateKind.MAINTENANCE}, "has_maintenance"),
            ("/gate/geo-block", {AccessGateKind.GEO_BLOCK}, "has_geo_block"),
            ("/gate/451", {AccessGateKind.GEO_BLOCK}, "has_geo_block"),
            ("/gate/redirect-prihlasenie", {AccessGateKind.HTTP_REDIRECT_302}, "login_wall_blocking_content"),
            ("/gate/redirect-maintenance", {AccessGateKind.HTTP_REDIRECT_302}, "has_maintenance"),
        ]
        for path, expected_kinds, expected_signal_flag in strict_fail_cases:
            with self.subTest(blocker_path=path):
                bmeta = _goto_with_response_meta(self.page, self.server.url(path))
                brep = probe_readonly_page("Synottip", self.page, response_meta=bmeta)
                _assert_zero_unsafe_actions(self, self.page)
                self.assertTrue(brep.gate.blocked, f"{path} MUST fail closed")
                self.assertIn(brep.gate.kind, expected_kinds, f"{path}: got {brep.gate.kind}")
                self.assertTrue(
                    getattr(brep.gate.signals, expected_signal_flag),
                    f"{path}: expected signals.{expected_signal_flag}=True, got {brep.gate.signals!r}",
                )
                self.assertTrue(brep.gate.signals.has_blocking_signal)

        # Confirm header login + CAPTCHA/challenge reports BOTH has_login_input AND real blocker.
        for path, blocker_attr in (
            ("/synottip/header-login-with-captcha", "has_captcha"),
            ("/synottip/header-login-with-challenge", "has_challenge"),
        ):
            with self.subTest(combined_signals_path=path):
                cmeta = _goto_with_response_meta(self.page, self.server.url(path))
                crep = probe_readonly_page("Synottip", self.page, response_meta=cmeta)
                self.assertTrue(crep.gate.blocked)
                self.assertTrue(crep.gate.signals.has_login_input)
                self.assertTrue(getattr(crep.gate.signals, blocker_attr))

        # 6. AG-REVIEW P1-2 regressions: all 4 login-wall bypass patterns MUST fail closed!
        p1_2_cases: list[tuple[str, str, AccessGateKind]] = [
            # (a) Self-certifying non-<main> login wall mentioning sportsbook keywords inside .content
            ("/gate/login-self-certifying", "Synottip", AccessGateKind.LOGIN_REQUIRED),
            # (b) Non-ARIA modal, Angular CDK overlay, and arbitrary custom overlay over background betslip
            ("/gate/login-non-aria-modal", "Synottip", AccessGateKind.LOGIN_REQUIRED),
            ("/gate/login-cdk-overlay", "Synottip", AccessGateKind.LOGIN_REQUIRED),
            ("/gate/login-custom-overlay", "Synottip", AccessGateKind.LOGIN_REQUIRED),
            # (c) Explicit login-wall body copy with 0 password inputs AND with header login + betslip
            ("/gate/login-copy-no-pw", "Synottip", AccessGateKind.LOGIN_REQUIRED),
            ("/gate/login-copy-with-header-betslip", "Synottip", AccessGateKind.LOGIN_REQUIRED),
            # (d) MonacoBetSK unrelated ad/cookie <iframe> must NOT certify header login as bookmaker DOM
            ("/gate/monacobet-unrelated-iframe-login", "MonacoBetSK", AccessGateKind.LOGIN_REQUIRED),
        ]
        for path, bk, expected_kind in p1_2_cases:
            with self.subTest(p1_2_bypass=path, bookmaker=bk):
                rmeta = _goto_with_response_meta(self.page, self.server.url(path))
                verdict = detect_access_gate(self.page, bk, response_meta=rmeta)
                _assert_zero_unsafe_actions(self, self.page)
                self.assertTrue(verdict.blocked, f"P1-2 bypass {path} MUST fail closed: {verdict!r}")
                self.assertEqual(verdict.kind, expected_kind)
                self.assertTrue(verdict.signals.login_wall_blocking_content)

        # P2: Browser neterror DOM fallback (#main-frame-error) fails closed as UNEXPECTED_HTML
        neterr_meta = _goto_with_response_meta(self.page, self.server.url("/gate/neterror-dom"))
        neterr_verdict = detect_access_gate(self.page, "FortunaSK", response_meta=neterr_meta)
        self.assertTrue(neterr_verdict.blocked)
        self.assertEqual(neterr_verdict.kind, AccessGateKind.UNEXPECTED_HTML)
        self.assertIn("neterror", neterr_verdict.reason)

    def test_tipsport_403_strictly_fails_closed(self) -> None:
        """TipsportSK HTTP 403 must always fail closed with clean diagnostics."""
        meta_403 = _goto_with_response_meta(self.page, self.server.url("/gate/403"))
        rep = probe_readonly_page("TipsportSK", self.page, response_meta=meta_403)
        _assert_zero_unsafe_actions(self, self.page)
        self.assertTrue(rep.gate.blocked)
        self.assertIn(rep.gate.kind, {AccessGateKind.HTTP_403_FORBIDDEN, AccessGateKind.CLOUDFLARE_WAF})
        self.assertEqual(rep.gate.http_status, 403)

        # Plain non-Cloudflare 403 on TipsportSK main document -> HTTP_403_FORBIDDEN
        v_plain = detect_access_gate(
            _DummyReadOnlyPage("https://www.tipsport.sk/", "403 Forbidden"),
            "TipsportSK",
            response_meta={
                "status": 403,
                "url": "https://www.tipsport.sk/",
                "headers": {"server": "cloudflare", "cf-ray": "abc123-PRG"},
                "is_subresource": False,
            },
        )
        self.assertTrue(v_plain.blocked)
        self.assertEqual(v_plain.kind, AccessGateKind.HTTP_403_FORBIDDEN)
        self.assertEqual(v_plain.http_status, 403)
        self.assertEqual(v_plain.header_hints.get("cf-ray"), "abc123-PRG")

    # --- 5. TipsportSK ---
    def test_tipsport_opprow_receipt_and_conditional_storno(self) -> None:
        meta = _goto_with_response_meta(self.page, self.server.url("/tipsport/active"))
        out = self._run_all_readers_and_verify_zero_clicks("TipsportSK", response_meta=meta)

        slip: BetslipSnapshot = out["betslip"]
        self.assertFalse(slip.gate.blocked)
        self.assertEqual(len(slip.selections), 1)
        self.assertEqual(slip.selections[0].live_odds, Decimal("1.95"))
        self.assertEqual(slip.current_stake_cents, 1000)
        self.assertEqual(slip.potential_payout_cents, 1950)

        receipt: TicketReceiptSnapshot = out["receipt"]
        self.assertEqual(receipt.ticket_id, "TP-2026-0501")
        self.assertEqual(receipt.status, TicketReadStatus.ACCEPTED)

        storno: StornoButtonState = out["storno"]
        self.assertTrue(storno.visible)
        self.assertTrue(storno.enabled)
        self.assertTrue(storno.online_storno_supported)
        self.assertEqual(storno.remaining_seconds, 45)
        self.assertGreaterEqual(storno.remaining_seconds, 30)

    # --- 6. Stake ---
    def test_stake_betslip_open_settled_and_no_online_storno(self) -> None:
        meta = _goto_with_response_meta(self.page, self.server.url("/stake/active-open"))
        out = self._run_all_readers_and_verify_zero_clicks("Stake", response_meta=meta)

        slip: BetslipSnapshot = out["betslip"]
        self.assertFalse(slip.gate.blocked)
        self.assertEqual(len(slip.selections), 1)
        self.assertEqual(slip.selections[0].live_odds, Decimal("2.10"))
        self.assertEqual(slip.current_stake_cents, 1000)
        self.assertEqual(slip.potential_payout_cents, 2100)

        receipt: TicketReceiptSnapshot = out["receipt"]
        self.assertEqual(receipt.ticket_id, "STAKE-2026-0601")
        self.assertEqual(receipt.status, TicketReadStatus.OPEN)

        storno: StornoButtonState = out["storno"]
        self.assertFalse(storno.visible)
        self.assertFalse(storno.online_storno_supported)
        note_l = storno.policy_note.lower()
        self.assertTrue(
            "jurisdiction" in note_l or "unavailable" in note_l or "blocked" in note_l,
            f"Expected jurisdiction_blocked/unavailable policy note, got: {storno.policy_note!r}",
        )

        # Settled receipt variant
        meta_settled = _goto_with_response_meta(self.page, self.server.url("/stake/active-settled"))
        settled_rec = inspect_ticket_receipt("Stake", self.page, response_meta=meta_settled)
        _assert_zero_unsafe_actions(self, self.page)
        self.assertEqual(settled_rec.status, TicketReadStatus.SETTLED)

    # --- 7. MonacoBetSK (Real Cross-Origin Iframe — all frame-safety cases!) ---
    def test_monacobet_cross_origin_iframe_valid_missing_and_ambiguous(self) -> None:
        # Case 1: Valid exact allowed origin (different localhost port -> true cross-origin iframe)
        self.assertNotEqual(self.server.main_origin, self.server.iframe_origin)
        meta = _goto_with_response_meta(self.page, self.server.url("/monacobet/kurzy"))
        out = self._run_all_readers_and_verify_zero_clicks(
            "MonacoBetSK",
            response_meta=meta,
            allowed_frame_origins=(self.server.iframe_origin,),
            include_frames=True,
        )

        slip: BetslipSnapshot = out["betslip"]
        self.assertFalse(slip.gate.blocked)
        self.assertEqual(slip.frame_origin, self.server.iframe_origin)
        self.assertEqual(len(slip.selections), 1)
        self.assertEqual(slip.selections[0].live_odds, Decimal("2.30"))
        self.assertEqual(slip.current_stake_cents, 1000)

        cap: StakeCapBanner = out["cap"]
        self.assertTrue(cap.detected)
        self.assertEqual(cap.requested_stake_cents, 1500)
        self.assertEqual(cap.offered_max_stake_cents, 500)

        receipt: TicketReceiptSnapshot = out["receipt"]
        self.assertEqual(receipt.ticket_id, "MONACO-2026-0701")
        self.assertEqual(receipt.status, TicketReadStatus.ACCEPTED)

        storno: StornoButtonState = out["storno"]
        self.assertTrue(storno.visible)
        self.assertTrue(storno.enabled)
        self.assertTrue(storno.online_storno_supported)
        self.assertEqual(storno.remaining_seconds, 35)
        self.assertGreaterEqual(storno.remaining_seconds, 30)

        # Case 2: Default production allowed_frame_origins against localhost iframe -> FRAME_MISSING
        self.assertEqual(MONACOBET_ALLOWED_FRAME_ORIGINS, ("https://ibet-monaco.dualsoft.bet",))
        default_slip = inspect_betslip("MonacoBetSK", self.page, response_meta=meta)
        self.assertTrue(default_slip.gate.blocked)
        self.assertEqual(default_slip.gate.kind, AccessGateKind.FRAME_MISSING)
        self.assertEqual(default_slip.selections, ())
        _assert_zero_unsafe_actions(self, self.page, include_frames=True)

        # Case 3: Two matching cross-origin iframes -> fail-closed FRAME_AMBIGUOUS
        meta_dup = _goto_with_response_meta(self.page, self.server.url("/monacobet/kurzy-ambiguous"))
        dup_slip = inspect_betslip(
            "MonacoBetSK",
            self.page,
            response_meta=meta_dup,
            allowed_frame_origins=(self.server.iframe_origin,),
        )
        self.assertTrue(dup_slip.gate.blocked)
        self.assertEqual(dup_slip.gate.kind, AccessGateKind.FRAME_AMBIGUOUS)
        self.assertEqual(dup_slip.selections, ())
        _assert_zero_unsafe_actions(self, self.page, include_frames=True)

        # Case 4: Zero iframes on outer page -> fail-closed FRAME_MISSING
        meta_empty = _goto_with_response_meta(self.page, self.server.url("/monacobet/kurzy-empty"))
        empty_frame_slip = inspect_betslip(
            "MonacoBetSK",
            self.page,
            response_meta=meta_empty,
            allowed_frame_origins=(self.server.iframe_origin,),
        )
        self.assertTrue(empty_frame_slip.gate.blocked)
        self.assertEqual(empty_frame_slip.gate.kind, AccessGateKind.FRAME_MISSING)
        _assert_zero_unsafe_actions(self, self.page)

        # Case 5: Cross-origin sportsbook iframe blocked by X-Frame-Options/CSP -> fail-closed FRAME_MISSING
        meta_blocked = _goto_with_response_meta(self.page, self.server.url("/monacobet/kurzy-blocked-iframe"))
        blocked_iframe_rep = probe_readonly_page(
            "MonacoBetSK",
            self.page,
            response_meta=meta_blocked,
            allowed_frame_origins=(self.server.iframe_origin,),
        )
        self.assertTrue(blocked_iframe_rep.gate.blocked)
        self.assertEqual(blocked_iframe_rep.gate.kind, AccessGateKind.FRAME_MISSING)
        _assert_zero_unsafe_actions(self, self.page)

    # --- 8. WAF / CAPTCHA / Login / HTTP Gates (Fail-Closed STOP) ---
    def test_waf_captcha_login_and_http_gates_fail_closed(self) -> None:
        gate_cases = [
            ("/gate/cloudflare", {AccessGateKind.CLOUDFLARE_WAF}),
            ("/gate/turnstile", {AccessGateKind.CAPTCHA, AccessGateKind.CLOUDFLARE_WAF}),
            ("/gate/recaptcha", {AccessGateKind.CAPTCHA}),
            ("/gate/login-wall", {AccessGateKind.LOGIN_REQUIRED}),
            ("/gate/redirect-login", {AccessGateKind.HTTP_REDIRECT_302, AccessGateKind.LOGIN_REQUIRED}),
            ("/gate/429", {AccessGateKind.HTTP_429_RATE_LIMIT}),
            ("/gate/403", {AccessGateKind.HTTP_403_FORBIDDEN, AccessGateKind.CLOUDFLARE_WAF}),
            ("/gate/401", {AccessGateKind.HTTP_401_UNAUTHORIZED}),
        ]
        for path, allowed_kinds in gate_cases:
            with self.subTest(gate_path=path):
                meta = _goto_with_response_meta(self.page, self.server.url(path))
                report: ReadOnlyProbeReport = probe_readonly_page(
                    "FortunaSK",
                    self.page,
                    response_meta=meta,
                )
                self.assertTrue(report.gate.blocked, f"Gate {path} MUST fail closed with blocked=True")
                self.assertIn(
                    report.gate.kind,
                    allowed_kinds,
                    f"Gate {path} returned {report.gate.kind}, expected one of {allowed_kinds}",
                )
                _assert_zero_unsafe_actions(self, self.page)

        # P1 #2: HTTP 500 and HTTP 404 main-document responses MUST fail closed
        for err_path in ("/gate/500", "/gate/404"):
            with self.subTest(gate_path=err_path):
                meta = _goto_with_response_meta(self.page, self.server.url(err_path))
                report_err = probe_readonly_page("FortunaSK", self.page, response_meta=meta)
                self.assertTrue(
                    report_err.gate.blocked,
                    f"Main-document HTTP error {err_path} MUST fail closed with blocked=True",
                )
                _assert_zero_unsafe_actions(self, self.page)

        # HTTP 407 Proxy Authentication Required:
        # 1) Chromium rejects a direct origin 407 with net::ERR_UNEXPECTED_PROXY_AUTH.
        # 2) Verify the real local server response (status 407 + Proxy-Authenticate)
        #    triggers fail-closed HTTP_407_PROXY_AUTH in probe_readonly_page().
        with self.subTest(gate_path="/gate/407"):
            conn = http.client.HTTPConnection("127.0.0.1", self.server.main_port, timeout=5)
            try:
                conn.request("GET", "/gate/407")
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 407)
                headers_407 = {k.lower(): v for k, v in resp.getheaders()}
            finally:
                conn.close()

            _goto_with_response_meta(self.page, self.server.url("/fortuna/empty"))
            meta_407 = {
                "status": 407,
                "http_status": 407,
                "url": self.server.url("/gate/407"),
                "requested_url": self.server.url("/gate/407"),
                "headers": headers_407,
                "redirect_chain": [],
            }
            report_407 = probe_readonly_page("FortunaSK", self.page, response_meta=meta_407)
            self.assertTrue(report_407.gate.blocked)
            self.assertEqual(report_407.gate.kind, AccessGateKind.HTTP_407_PROXY_AUTH)
            _assert_zero_unsafe_actions(self, self.page)

            # Confirm Chromium itself refuses raw 407 from origin (never silently succeeds)
            try:
                raw_resp = self.page.goto(self.server.url("/gate/407"), wait_until="load")
                self.assertIsNotNone(raw_resp)
                self.assertEqual(raw_resp.status, 407)
            except Exception as exc:
                self.assertIn("PROXY_AUTH", str(exc).upper())

    # --- 9. Meta-test proving the Zero-Click DOM Trap itself fires if clicked ---
    def test_dom_click_trap_meta_verification(self) -> None:
        _goto_with_response_meta(self.page, self.server.url("/fortuna/active"))
        _assert_zero_unsafe_actions(self, self.page)
        # Deliberately click submit and storno buttons inside this meta-test ONLY
        # to prove our DOM trap catches BOTH submit and storno clicks reliably.
        self.page.locator('[data-test="betslip-submit"]').click()
        triggered = self.page.evaluate("() => Boolean(window.__UNSAFE_ACTION_TRIGGERED)")
        count = self.page.evaluate("() => Number(window.__UNSAFE_ACTION_COUNT || 0)")
        self.assertTrue(triggered)
        self.assertEqual(count, 1)

        self.page.locator('[data-test="storno-button"]').click()
        count2 = self.page.evaluate("() => Number(window.__UNSAFE_ACTION_COUNT || 0)")
        self.assertEqual(count2, 2)

    # --- 10. Registry canonical alias lookup for all 7 bookmakers ---
    def test_registry_covers_all_seven_bookmakers_and_aliases(self) -> None:
        self.assertEqual(len(ALL_READONLY_BOOKMAKERS), 7)
        for name in ALL_READONLY_BOOKMAKERS:
            reader = get_readonly_reader(name)
            self.assertEqual(reader.bookmaker, name)
        self.assertEqual(get_readonly_reader("etipos").bookmaker, "Tipos")
        self.assertEqual(get_readonly_reader("monacobet").bookmaker, "MonacoBetSK")
        self.assertEqual(get_readonly_reader("fortuna").bookmaker, "FortunaSK")

    # --- 11. P1 #3: No substring ticket_id collision in receipt or ledger ---
    def test_substring_ticket_id_collision_never_matches_or_restamps(self) -> None:
        meta = _goto_with_response_meta(self.page, self.server.url("/fortuna/substring-collision"))
        rec_123 = inspect_ticket_receipt(
            "FortunaSK",
            self.page,
            ticket_id="T-123",
            response_meta=meta,
        )
        _assert_zero_unsafe_actions(self, self.page)
        self.assertEqual(rec_123.ticket_id, "T-123")
        self.assertEqual(rec_123.status, TicketReadStatus.OPEN)
        self.assertIsNone(rec_123.ticket_id_cancelled_proof)
        self.assertIsNone(rec_123.ledger_credit_proof)
        self.assertIsNone(rec_123.dual_proof_refund)

        original = inspect_ticket_receipt("FortunaSK", self.page, ticket_id="T-1234", response_meta=meta)
        self.assertEqual(original.status, TicketReadStatus.CANCELLED)
        self.assertIsNone(original.dual_proof_refund)
        _assert_zero_unsafe_actions(self, self.page)
        synthetic = _synthetic_refund_html(bookmaker_pages.fortuna_substring_collision_page())
        self.page.set_content(synthetic)
        conflict = inspect_ticket_receipt("FortunaSK", self.page, ticket_id="T-1234", response_meta=meta)
        self.assertIsNone(conflict.dual_proof_refund)
        # Only the attributed row remains in the positive control.
        self.page.set_content(synthetic.replace('data-ledger-entry-id="LEDGER-T-1234-DESC"',
                                               'data-ticket-id="other" data-ledger-entry-id="LEDGER-OTHER"')
                              .replace("Refund for ticket T-1234 without data-ticket-id", "Refund for other"))
        rec_1234 = inspect_ticket_receipt(
            "FortunaSK",
            self.page,
            ticket_id="T-1234",
            response_meta=meta,
        )
        _assert_zero_unsafe_actions(self, self.page)
        self.assertEqual(rec_1234.ticket_id, "T-1234")
        self.assertEqual(rec_1234.status, TicketReadStatus.CANCELLED)
        self.assertIsNotNone(rec_1234.ticket_id_cancelled_proof)
        self.assertIsNotNone(rec_1234.ledger_credit_proof)
        assert rec_1234.ledger_credit_proof is not None
        self.assertEqual(rec_1234.ledger_credit_proof.ticket_id, "T-1234")
        self.assertEqual(rec_1234.ledger_credit_proof.refunded_cents, 2000)

    # --- 12. P1-1: Zero cross-ticket storno/receipt misattribution ---
    def test_missing_ticket_id_fails_closed_without_leaking_other_ticket(self) -> None:
        meta = _goto_with_response_meta(self.page, self.server.url("/fortuna/multi-ticket-storno"))

        # Positive control: T-OTHER is accepted with visible 585s storno button.
        other_storno = detect_storno_button_state(
            "FortunaSK", self.page, ticket_id="T-OTHER", response_meta=meta
        )
        self.assertTrue(other_storno.visible)
        self.assertTrue(other_storno.enabled)
        self.assertEqual(other_storno.remaining_seconds, 585)

        other_receipt = inspect_ticket_receipt(
            "FortunaSK", self.page, ticket_id="T-OTHER", response_meta=meta
        )
        self.assertEqual(other_receipt.ticket_id, "T-OTHER")
        self.assertEqual(other_receipt.status, TicketReadStatus.ACCEPTED)
        self.assertEqual(other_receipt.stake_cents, 1500)
        self.assertEqual(other_receipt.storno_state.remaining_seconds, 585)

        # Negative control 1: T-MISSING-999 MUST fail closed (never leak T-OTHER fields or 585s storno!).
        missing_storno = detect_storno_button_state(
            "FortunaSK", self.page, ticket_id="T-MISSING-999", response_meta=meta
        )
        self.assertEqual(missing_storno.ticket_id, "T-MISSING-999")
        self.assertFalse(missing_storno.visible)
        self.assertFalse(missing_storno.enabled)
        self.assertIsNone(missing_storno.remaining_seconds)
        self.assertIsNone(missing_storno.countdown_text)
        self.assertIsNone(missing_storno.button_label)

        missing_receipt = inspect_ticket_receipt(
            "FortunaSK", self.page, ticket_id="T-MISSING-999", response_meta=meta
        )
        self.assertEqual(missing_receipt.ticket_id, "T-MISSING-999")
        self.assertEqual(missing_receipt.status, TicketReadStatus.UNKNOWN)
        self.assertIsNone(missing_receipt.match_text)
        self.assertIsNone(missing_receipt.selection_text)
        self.assertIsNone(missing_receipt.odds)
        self.assertIsNone(missing_receipt.stake_cents)
        self.assertIsNone(missing_receipt.offered_max_stake_cents)
        self.assertFalse(missing_receipt.stake_cap_banner.detected)
        self.assertFalse(missing_receipt.storno_state.visible)
        self.assertFalse(missing_receipt.storno_state.enabled)
        self.assertIsNone(missing_receipt.storno_state.remaining_seconds)
        self.assertIsNone(missing_receipt.storno_state.countdown_text)
        self.assertIsNone(missing_receipt.storno_state.button_label)
        self.assertIsNone(missing_receipt.ticket_id_cancelled_proof)
        self.assertIsNone(missing_receipt.ledger_credit_proof)
        self.assertIsNone(missing_receipt.dual_proof_refund)
        self.assertEqual(missing_receipt.warnings, ("ticket_id_not_found",))

        # probe_readonly_page with missing ticket_id must also fail closed without leaking T-OTHER.
        missing_probe = probe_readonly_page(
            "FortunaSK", self.page, ticket_id="T-MISSING-999", response_meta=meta
        )
        assert missing_probe.ticket_receipt is not None
        assert missing_probe.storno_state is not None
        self.assertEqual(missing_probe.ticket_receipt.status, TicketReadStatus.UNKNOWN)
        self.assertFalse(missing_probe.storno_state.visible)
        self.assertIsNone(missing_probe.storno_state.remaining_seconds)
        self.assertIn("ticket_id_not_found", missing_probe.warnings)

        # Negative control 2: T-SECOND exists without storno; must NOT inherit T-OTHER's storno.
        second_storno = detect_storno_button_state(
            "FortunaSK", self.page, ticket_id="T-SECOND", response_meta=meta
        )
        self.assertEqual(second_storno.ticket_id, "T-SECOND")
        self.assertFalse(second_storno.visible)
        self.assertIsNone(second_storno.remaining_seconds)
        _assert_zero_unsafe_actions(self, self.page)


class TestDualProofRefundValidation(unittest.TestCase):
    """Strict dual-proof refund tests — balance delta ALONE MUST ALWAYS FAIL CLOSED."""

    def _valid_cancel_proof(
        self,
        *,
        ticket_id: str = "FORT-2026-0001",
        bookmaker: str = "FortunaSK",
        cancellation_ref: str = "FORT-STORNO-9001",
        cancelled_at: float = 1700000120.0,
    ) -> TicketIdCancelledProof:
        return TicketIdCancelledProof(
            ticket_id=ticket_id,
            bookmaker=bookmaker,
            cancellation_ref=cancellation_ref,
            cancelled_at=cancelled_at,
            evidence_type="provider_ticket_cancelled",
            raw_status_text="Stornovaný",
            source_url="http://127.0.0.1/fortuna/cancelled-dual-proof",
        )

    def _valid_ledger_proof(
        self,
        *,
        ticket_id: str = "FORT-2026-0001",
        bookmaker: str = "FortunaSK",
        ledger_entry_id: str = "LEDGER-FORT-7701",
        refunded_cents: int = 1000,
        confirmed_at: float = 1700000125.0,
    ) -> LedgerCreditProof:
        return LedgerCreditProof(
            ticket_id=ticket_id,
            bookmaker=bookmaker,
            ledger_entry_id=ledger_entry_id,
            refunded_cents=refunded_cents,
            confirmed_at=confirmed_at,
            currency="EUR",
            source="ledger_credit",
            direction="credit", entry_type="storno_refund",  # Fully evidenced synthetic credit.
            credit_finality=CreditFinality.FINAL, observed_at=1700000130.0,
            provider_status="fixture_final", schema="refund_credit/v1",
            raw_description="Vrátenie vkladu - storno tiketu FORT-2026-0001",
        )

    def test_valid_dual_proof_succeeds(self) -> None:
        obs = DualProofRefundObservation(
            ticket_id="FORT-2026-0001",
            bookmaker="fortuna",
            ticket_id_cancelled_proof=self._valid_cancel_proof(),
            ledger_credit_proof=self._valid_ledger_proof(),
            balance_delta_cents=1000,
            observed_at=1700000130.0,
        )
        evidence = obs.validate_or_raise(expected_stake_cents=1000, accepted_at=1700000100.0)
        self.assertIsInstance(evidence, DualProofCancellationEvidence)
        self.assertTrue(obs.is_dual_proof_complete(expected_stake_cents=1000, accepted_at=1700000100.0))

    def test_balance_delta_alone_raises_balance_delta_insufficient(self) -> None:
        obs = DualProofRefundObservation(
            ticket_id="FORT-2026-0001",
            bookmaker="FortunaSK",
            ticket_id_cancelled_proof=None,
            ledger_credit_proof=None,
            balance_delta_cents=1000,
            observed_at=1700000130.0,
        )
        with self.assertRaises(BalanceDeltaInsufficientError):
            obs.validate_or_raise(expected_stake_cents=1000, accepted_at=1700000100.0)
        self.assertFalse(obs.is_dual_proof_complete(expected_stake_cents=1000, accepted_at=1700000100.0))

    def test_only_ticket_cancelled_proof_without_ledger_fails(self) -> None:
        obs_with_delta = DualProofRefundObservation(
            ticket_id="FORT-2026-0001",
            bookmaker="FortunaSK",
            ticket_id_cancelled_proof=self._valid_cancel_proof(),
            ledger_credit_proof=None,
            balance_delta_cents=1000,
            observed_at=1700000130.0,
        )
        with self.assertRaises(BalanceDeltaInsufficientError):
            obs_with_delta.validate_or_raise(expected_stake_cents=1000, accepted_at=1700000100.0)

        obs_no_delta = DualProofRefundObservation(
            ticket_id="FORT-2026-0001",
            bookmaker="FortunaSK",
            ticket_id_cancelled_proof=self._valid_cancel_proof(),
            ledger_credit_proof=None,
            balance_delta_cents=None,
            observed_at=1700000130.0,
        )
        with self.assertRaises(StornoConfirmationError):
            obs_no_delta.validate_or_raise(expected_stake_cents=1000, accepted_at=1700000100.0)

    def test_only_ledger_credit_proof_without_ticket_cancelled_fails(self) -> None:
        obs = DualProofRefundObservation(
            ticket_id="FORT-2026-0001",
            bookmaker="FortunaSK",
            ticket_id_cancelled_proof=None,
            ledger_credit_proof=self._valid_ledger_proof(),
            balance_delta_cents=None,
            observed_at=1700000130.0,
        )
        with self.assertRaises(StornoConfirmationError):
            obs.validate_or_raise(expected_stake_cents=1000, accepted_at=1700000100.0)

        obs_with_delta = DualProofRefundObservation(
            ticket_id="FORT-2026-0001",
            bookmaker="FortunaSK",
            ticket_id_cancelled_proof=None,
            ledger_credit_proof=self._valid_ledger_proof(),
            balance_delta_cents=1000,
            observed_at=1700000130.0,
        )
        with self.assertRaises(BalanceDeltaInsufficientError):
            obs_with_delta.validate_or_raise(expected_stake_cents=1000, accepted_at=1700000100.0)

    def test_mismatched_ticket_id_amount_ref_or_timestamp_fails_closed(self) -> None:
        # 1. Mismatched ticket_id on ledger proof
        bad_tid = DualProofRefundObservation(
            ticket_id="FORT-2026-0001",
            bookmaker="FortunaSK",
            ticket_id_cancelled_proof=self._valid_cancel_proof(),
            ledger_credit_proof=self._valid_ledger_proof(ticket_id="FORT-OTHER-9999"),
            observed_at=1700000130.0,
        )
        with self.assertRaises(StornoConfirmationError):
            bad_tid.validate_or_raise(expected_stake_cents=1000, accepted_at=1700000100.0)

        # 2. Mismatched refunded_cents
        bad_amt = DualProofRefundObservation(
            ticket_id="FORT-2026-0001",
            bookmaker="FortunaSK",
            ticket_id_cancelled_proof=self._valid_cancel_proof(),
            ledger_credit_proof=self._valid_ledger_proof(refunded_cents=900),
            observed_at=1700000130.0,
        )
        with self.assertRaises(StornoConfirmationError):
            bad_amt.validate_or_raise(expected_stake_cents=1000, accepted_at=1700000100.0)

        # 3. Identical cancellation_ref == ledger_entry_id (not independent!)
        same_ref = DualProofRefundObservation(
            ticket_id="FORT-2026-0001",
            bookmaker="FortunaSK",
            ticket_id_cancelled_proof=self._valid_cancel_proof(cancellation_ref="SAME-REF-123"),
            ledger_credit_proof=self._valid_ledger_proof(ledger_entry_id="same-ref-123"),
            observed_at=1700000130.0,
        )
        with self.assertRaises(StornoConfirmationError):
            same_ref.validate_or_raise(expected_stake_cents=1000, accepted_at=1700000100.0)

        # 4. Pre-acceptance timestamp (confirmed_at < accepted_at)
        pre_ts = DualProofRefundObservation(
            ticket_id="FORT-2026-0001",
            bookmaker="FortunaSK",
            ticket_id_cancelled_proof=self._valid_cancel_proof(cancelled_at=1700000050.0),
            ledger_credit_proof=self._valid_ledger_proof(confirmed_at=1700000055.0),
            observed_at=1700000130.0,
        )
        with self.assertRaises(StornoConfirmationError):
            pre_ts.validate_or_raise(expected_stake_cents=1000, accepted_at=1700000100.0)


class TestSanitizerAndMasterLocks(unittest.TestCase):
    """Sanitizer secret-stripping and fail-closed master environment lock tests."""

    def test_assert_readonly_pilot_locks_fail_closed(self) -> None:
        with self.assertRaises(ReadOnlyLockViolationError):
            assert_readonly_pilot_locks(
                {PHASE_B_LIVE_EXECUTION_ENV: "1", PHASE_B_READONLY_ONLY_ENV: "1"}
            )
        with self.assertRaises(ReadOnlyLockViolationError):
            assert_readonly_pilot_locks(
                {PHASE_B_LIVE_EXECUTION_ENV: "true", PHASE_B_READONLY_ONLY_ENV: "1"}
            )
        with self.assertRaises(ReadOnlyLockViolationError):
            assert_readonly_pilot_locks(
                {PHASE_B_LIVE_EXECUTION_ENV: "0", PHASE_B_READONLY_ONLY_ENV: "0"}
            )
        with self.assertRaises(ReadOnlyLockViolationError):
            assert_readonly_pilot_locks({PHASE_B_LIVE_EXECUTION_ENV: "0"})
        with self.assertRaises(ReadOnlyLockViolationError):
            assert_readonly_pilot_locks({})

        assert_readonly_pilot_locks(
            {PHASE_B_LIVE_EXECUTION_ENV: "0", PHASE_B_READONLY_ONLY_ENV: "1"}
        )
        assert_readonly_pilot_locks({PHASE_B_READONLY_ONLY_ENV: "1"})

    def test_sanitize_payload_and_probe_report_strip_all_secrets(self) -> None:
        fake_jwt = (
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
            "eyJzdWIiOiIxMjM0NTY3ODkwIn0."
            "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
        )
        dirty = {
            "Cookie": "session_id=SUPER_SECRET_COOKIE_999; csrftoken=ABC",
            "set-cookie": "sid=ANOTHER_SECRET_COOKIE; HttpOnly",
            "Authorization": f"Bearer {fake_jwt}",
            "password": "MySecretPassword123!",
            "proxy_url": "http://proxyuser99:proxypass99@198.51.100.10:8080",
            "nested": [
                {"token": "tok_live_secret_value"},
                f"Authorization: Bearer {fake_jwt}",
                "Connected via https://alice:secretpass@proxy.example.invalid:3128/path",
            ],
        }
        cleaned = sanitize_payload(dirty)
        serialized = json.dumps(cleaned)
        for leaked in (
            "SUPER_SECRET_COOKIE_999",
            "ANOTHER_SECRET_COOKIE",
            fake_jwt,
            "MySecretPassword123!",
            "proxyuser99",
            "proxypass99",
            "tok_live_secret_value",
            "secretpass",
        ):
            self.assertNotIn(leaked, serialized, f"Sanitizer leaked secret {leaked!r}: {serialized}")

        gate = AccessGateVerdict(
            blocked=False,
            kind=AccessGateKind.NONE,
            reason="ok",
            http_status=200,
            url="http://proxyuser99:proxypass99@127.0.0.1:8080/fortuna/active",
            header_hints={
                "cookie": "sid=REPORT_SECRET_COOKIE",
                "authorization": "Bearer SECRET_BEARER_TOKEN_XYZ",
                "cf-ray": "12345-BTS",
            },
            observed_at=1700000200.0,
        )
        report = ReadOnlyProbeReport(
            bookmaker="FortunaSK",
            page_url="http://127.0.0.1/fortuna/active",
            observed_at=1700000200.0,
            readonly_mode=True,
            gate=gate,
            betslip=None,
            open_tickets=None,
            ticket_receipt=None,
            storno_state=None,
            stake_cap_banner=None,
            frame_origin=None,
            page_title="FortunaSK",
            warnings=(),
            metadata={
                "cookie": "sid=META_SECRET_COOKIE",
                "proxy": "http://metauser:metapass@198.51.100.11:8080",
            },
        )
        sanitized_json = json.dumps(report.to_sanitized_dict())
        for leaked in (
            "proxyuser99",
            "proxypass99",
            "REPORT_SECRET_COOKIE",
            "SECRET_BEARER_TOKEN_XYZ",
            "META_SECRET_COOKIE",
            "metauser",
            "metapass",
        ):
            self.assertNotIn(leaked, sanitized_json, f"Report leaked {leaked!r}: {sanitized_json}")


class TestZeroDepCdpCliEndToEnd(unittest.TestCase):
    """Verify the zero-dep stdlib CDP backend via ``surebet.execution.readers.cli`` on real Chromium."""

    def test_cli_offline_fixture_fortuna_and_monacobet_via_cdp(self) -> None:
        chrome_bin = resolve_chromium_binary()
        if not chrome_bin:
            self.skipTest("No local Chrome/Chromium binary found for zero-dep CDP CLI test")

        with LocalFixtureServer() as srv, tempfile.TemporaryDirectory(prefix="phaseb_cdp_cli_") as tmp_dir:
            tmp = Path(tmp_dir)
            base_env = os.environ.copy()
            base_env[PHASE_B_LIVE_EXECUTION_ENV] = "0"
            base_env[PHASE_B_READONLY_ONLY_ENV] = "1"
            base_env["PYTHONDONTWRITEBYTECODE"] = "1"

            # 1. Fail-closed lock rejection when PHASE_B_LIVE_EXECUTION=1
            bad_env = dict(base_env)
            bad_env[PHASE_B_LIVE_EXECUTION_ENV] = "1"
            bad_res = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "surebet.execution.readers.cli",
                    "--backend",
                    "cdp",
                    "--cdp-port",
                    str(_pick_free_localhost_port()),
                    "--offline-fixture",
                    "--bookmaker",
                    "FortunaSK",
                    "--url",
                    srv.url("/fortuna/active"),
                    "--chrome-bin",
                    chrome_bin,
                ],
                cwd=str(REPO_ROOT),
                env=bad_env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertNotEqual(bad_res.returncode, 0, "CLI must refuse PHASE_B_LIVE_EXECUTION=1")

            # 2. Live offline FortunaSK probe via zero-dep stdlib CDP
            report_path = tmp / "fortuna-report.json"
            shot_path = tmp / "fortuna-shot.png"
            profile_dir = tmp / "chrome-profile-fortuna"
            res = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "surebet.execution.readers.cli",
                    "--backend",
                    "cdp",
                    "--cdp-port",
                    str(_pick_free_localhost_port()),
                    "--offline-fixture",
                    "--bookmaker",
                    "FortunaSK",
                    "--url",
                    srv.url("/fortuna/active"),
                    "--chrome-bin",
                    chrome_bin,
                    "--user-data-dir",
                    str(profile_dir),
                    "--report-out",
                    str(report_path),
                    "--screenshot-out",
                    str(shot_path),
                ],
                cwd=str(REPO_ROOT),
                env=base_env,
                capture_output=True,
                text=True,
                timeout=45,
            )
            self.assertEqual(
                res.returncode,
                0,
                f"CDP CLI failed (rc={res.returncode}): stdout={res.stdout!r} stderr={res.stderr!r}",
            )
            self.assertTrue(report_path.is_file(), "Expected sanitized JSON report file")
            self.assertTrue(shot_path.is_file(), "Expected PNG screenshot file")
            self.assertEqual(stat.S_IMODE(report_path.stat().st_mode) & 0o077, 0, "Report must be 0600")
            self.assertEqual(stat.S_IMODE(shot_path.stat().st_mode) & 0o077, 0, "Screenshot must be 0600")
            self.assertTrue(shot_path.read_bytes().startswith(b"\x89PNG"), "Screenshot must be valid PNG")

            payload = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["bookmaker"], "FortunaSK")
            self.assertFalse(payload["gate"]["blocked"])
            self.assertEqual(payload["betslip"]["current_stake_cents"], 1000)
            self.assertEqual(payload["storno_state"]["remaining_seconds"], 582)

            # 3. Account STOP applies even to the CLI's loopback fixture mode.
            srv.clear_requests()
            m_report_path = tmp / "monaco-report.json"
            m_profile_dir = tmp / "chrome-profile-monaco"
            m_res = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "surebet.execution.readers.cli",
                    "--backend",
                    "cdp",
                    "--cdp-port",
                    str(_pick_free_localhost_port()),
                    "--offline-fixture",
                    "--bookmaker",
                    "MonacoBetSK",
                    "--url",
                    srv.url("/monacobet/kurzy"),
                    "--allowed-frame-origin",
                    srv.iframe_origin,
                    "--chrome-bin",
                    chrome_bin,
                    "--user-data-dir",
                    str(m_profile_dir),
                    "--report-out",
                    str(m_report_path),
                ],
                cwd=str(REPO_ROOT),
                env=base_env,
                capture_output=True,
                text=True,
                timeout=45,
            )
            self.assertEqual(m_res.returncode, 2)
            self.assertIn("access_stop", m_res.stderr)
            self.assertEqual(m_res.stdout, "")
            self.assertFalse(m_report_path.exists())
            self.assertFalse(m_profile_dir.exists())
            self.assertEqual(srv.all_requests(), [])

            # Exercise the cross-origin parser separately on a synthetic CDP page.
            with launch_readonly_cdp_browser(
                chrome_bin=chrome_bin, cdp_port=_pick_free_localhost_port(),
                extra_args=DEFAULT_CHROMIUM_ARGS, timeout_ms=20000,
            ) as page:
                meta = page.goto(srv.url("/monacobet/kurzy"), timeout_ms=15000)
                m_payload = probe_readonly_page(
                    "MonacoBetSK", page, response_meta=meta, allowed_frame_origins=(srv.iframe_origin,),
                ).to_sanitized_dict()
                self.assertEqual(page.locator("#__unsafe_action_trap_state").get_attribute("data-triggered"), "false")
            self.assertEqual(m_payload["bookmaker"], "MonacoBetSK")
            self.assertFalse(m_payload["gate"]["blocked"])
            self.assertEqual(m_payload["betslip"]["frame_origin"], srv.iframe_origin)
            self.assertEqual(m_payload["stake_cap_banner"]["offered_max_stake_cents"], 500)

    def test_cdp_rejects_reserved_ports_and_never_hijacks_occupied_port(self) -> None:
        """P1 #1: Forbid prod CDP ports {9222, 9223} and never attach/close an occupied port."""
        chrome_bin = resolve_chromium_binary()
        if not chrome_bin:
            self.skipTest("No local Chrome/Chromium binary found for CDP port-hijack test")

        # 1. Direct API rejection for reserved production CDP ports
        for reserved in (9222, 9223):
            with self.subTest(reserved_port=reserved):
                with self.assertRaises(
                    (ReadOnlyLockViolationError, ValueError, CdpProtocolError, OSError, RuntimeError)
                ):
                    with launch_readonly_cdp_browser(
                        chrome_bin=chrome_bin,
                        cdp_port=reserved,
                        extra_args=DEFAULT_CHROMIUM_ARGS,
                    ):
                        pass

        # 2. CLI rejection for reserved production CDP ports
        base_env = os.environ.copy()
        base_env[PHASE_B_LIVE_EXECUTION_ENV] = "0"
        base_env[PHASE_B_READONLY_ONLY_ENV] = "1"
        base_env["PYTHONDONTWRITEBYTECODE"] = "1"
        for reserved in (9222, 9223):
            with self.subTest(cli_reserved_port=reserved):
                res = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        "-m",
                        "surebet.execution.readers.cli",
                        "--backend",
                        "cdp",
                        "--cdp-port",
                        str(reserved),
                        "--offline-fixture",
                        "--bookmaker",
                        "FortunaSK",
                        "--url",
                        "http://127.0.0.1:1/fortuna/active",
                        "--chrome-bin",
                        chrome_bin,
                    ],
                    cwd=str(REPO_ROOT),
                    env=base_env,
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                self.assertNotEqual(res.returncode, 0, f"CLI must reject reserved CDP port {reserved}")

        # 3. Pre-existing TCP listener on a test port must NOT be hijacked or sent Browser.close
        stop_evt = threading.Event()
        received_chunks: list[bytes] = []
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(8)
        listener.settimeout(0.1)
        occupied_port = int(listener.getsockname()[1])

        def _fake_listener() -> None:
            while not stop_evt.is_set():
                try:
                    conn, _ = listener.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    conn.settimeout(0.2)
                    try:
                        data = conn.recv(4096)
                        if data:
                            received_chunks.append(data)
                    except (socket.timeout, OSError):
                        pass
                finally:
                    try:
                        conn.close()
                    except OSError:
                        pass

        t = threading.Thread(target=_fake_listener, daemon=True)
        t.start()
        try:
            with self.assertRaises(
                (ReadOnlyLockViolationError, ValueError, CdpProtocolError, OSError, RuntimeError)
            ):
                with launch_readonly_cdp_browser(
                    chrome_bin=chrome_bin,
                    cdp_port=occupied_port,
                    extra_args=DEFAULT_CHROMIUM_ARGS,
                    timeout_ms=5000,
                ):
                    pass

            # Verify pre-existing listener is STILL alive and received ZERO Browser.close / CDP RPCs
            with socket.create_connection(("127.0.0.1", occupied_port), timeout=2.0) as probe_sock:
                self.assertIsNotNone(probe_sock)
            joined = b"".join(received_chunks)
            self.assertNotIn(b"Browser.close", joined)
            self.assertNotIn(b"/json/version", joined)
        finally:
            stop_evt.set()
            try:
                listener.close()
            except OSError:
                pass
            t.join(timeout=2.0)

    def test_cdp_domsnapshot_reads_dynamic_js_input_value(self) -> None:
        """P1 #5b: ReadOnlyCdpLocator.input_value() reads live JS-updated input.value via DOMSnapshot."""
        chrome_bin = resolve_chromium_binary()
        if not chrome_bin:
            self.skipTest("No local Chrome/Chromium binary found for CDP DOMSnapshot test")

        with LocalFixtureServer() as srv:
            with launch_readonly_cdp_browser(
                chrome_bin=chrome_bin,
                cdp_port=_pick_free_localhost_port(),
                extra_args=DEFAULT_CHROMIUM_ARGS,
                timeout_ms=20000,
            ) as cdp_page:
                meta = cdp_page.goto(srv.url("/fortuna/dynamic-stake"), timeout_ms=15000)
                slip = inspect_betslip("FortunaSK", cdp_page, response_meta=meta)
                self.assertFalse(slip.gate.blocked)
                self.assertFalse(slip.is_empty)
                self.assertEqual(
                    slip.current_stake_cents,
                    2500,
                    "Expected ReadOnlyCdpLocator.input_value() to read dynamic JS value='25.00' (2500 cents)",
                )
                trap_state = cdp_page.locator("#__unsafe_action_trap_state").get_attribute("data-triggered")
                self.assertEqual(trap_state, "false")

    def test_cdp_fortuna_blocked_child_iframe_passes_while_main_doc_block_fails_closed(self) -> None:
        """FortunaSK ERR_BLOCKED_BY_RESPONSE: blocked child iframe must not abort healthy main doc."""
        chrome_bin = resolve_chromium_binary()
        if not chrome_bin:
            self.skipTest("No local Chrome/Chromium binary found for Fortuna blocked-iframe CDP test")

        with LocalFixtureServer() as srv:
            with launch_readonly_cdp_browser(
                chrome_bin=chrome_bin,
                cdp_port=_pick_free_localhost_port(),
                extra_args=DEFAULT_CHROMIUM_ARGS,
                timeout_ms=20000,
            ) as cdp_page:
                meta = cdp_page.goto(srv.url("/fortuna/blocked-child-iframe"), timeout_ms=15000)
                self.assertEqual(meta.get("status"), 200)
                self.assertEqual(meta.get("error_text"), "")
                report = probe_readonly_page("FortunaSK", cdp_page, response_meta=meta)
                self.assertFalse(
                    report.gate.blocked,
                    f"Blocked child iframe must NOT trip main-document gate: {report.gate!r}",
                )
                assert report.betslip is not None
                self.assertFalse(report.betslip.is_empty)
                self.assertEqual(report.betslip.current_stake_cents, 1000)
                self.assertEqual(report.betslip.selections[0].live_odds, Decimal("2.15"))
                trap_state = cdp_page.locator("#__unsafe_action_trap_state").get_attribute("data-triggered")
                self.assertEqual(trap_state, "false")

    def test_cdp_monacobet_blocked_oopif_resolves_chrome_error_and_fails_closed(self) -> None:
        """Blocked MonacoBet OOPIF must resolve committed documentURL (chrome-error://) -> FRAME_MISSING."""
        chrome_bin = resolve_chromium_binary()
        if not chrome_bin:
            self.skipTest("No local Chrome/Chromium binary found for MonacoBet blocked-OOPIF CDP test")

        with LocalFixtureServer() as srv:
            with launch_readonly_cdp_browser(
                chrome_bin=chrome_bin,
                cdp_port=_pick_free_localhost_port(),
                extra_args=DEFAULT_CHROMIUM_ARGS,
                timeout_ms=20000,
            ) as cdp_page:
                meta = cdp_page.goto(srv.url("/monacobet/kurzy-blocked-iframe"), timeout_ms=15000)
                self.assertEqual(meta.get("status"), 200)
                self.assertEqual(meta.get("error_text"), "")
                child_urls = [f.url for f in cdp_page.frames if f is not cdp_page]
                self.assertNotIn(srv.iframe_url("/blocked-sportsbook"), child_urls)
                report = probe_readonly_page(
                    "MonacoBetSK",
                    cdp_page,
                    response_meta=meta,
                    allowed_frame_origins=(srv.iframe_origin,),
                )
                self.assertTrue(report.gate.blocked)
                self.assertEqual(report.gate.kind, AccessGateKind.FRAME_MISSING)
                self.assertIsNone(report.betslip)
                trap_state = cdp_page.locator("#__unsafe_action_trap_state").get_attribute("data-triggered")
                self.assertEqual(trap_state, "false")

    def test_cli_synottip_header_login_and_persistent_tipsport_profile_reuse_via_cdp(self) -> None:
        """Zero-dep CDP CLI: SYNOTtip header login passes + persistent TipsportSK profile reuse."""
        chrome_bin = resolve_chromium_binary()
        if not chrome_bin:
            self.skipTest("No local Chrome/Chromium binary found for CDP CLI profile test")

        with LocalFixtureServer() as srv, tempfile.TemporaryDirectory(prefix="phaseb_r20_cli_") as tmp_dir:
            tmp = Path(tmp_dir)
            profiles_root = tmp / "profiles"
            base_env = os.environ.copy()
            base_env[PHASE_B_LIVE_EXECUTION_ENV] = "0"
            base_env[PHASE_B_READONLY_ONLY_ENV] = "1"
            base_env["PYTHONDONTWRITEBYTECODE"] = "1"

            # 1. SYNOTtip public page with header login passes via CDP CLI with disaggregated signals.
            syn_report_path = tmp / "synottip-header-login.json"
            syn_res = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "surebet.execution.readers.cli",
                    "--backend",
                    "cdp",
                    "--cdp-port",
                    str(_pick_free_localhost_port()),
                    "--offline-fixture",
                    "--bookmaker",
                    "synottip",
                    "--profiles-root",
                    str(profiles_root),
                    "--url",
                    srv.url("/synottip/active-header-login"),
                    "--chrome-bin",
                    chrome_bin,
                    "--report-out",
                    str(syn_report_path),
                ],
                cwd=str(REPO_ROOT),
                env=base_env,
                capture_output=True,
                text=True,
                timeout=45,
            )
            self.assertEqual(
                syn_res.returncode,
                0,
                f"SYNOTtip CDP CLI failed: stdout={syn_res.stdout!r} stderr={syn_res.stderr!r}",
            )
            syn_payload = json.loads(syn_report_path.read_text(encoding="utf-8"))
            self.assertEqual(syn_payload["bookmaker"], "Synottip")
            self.assertFalse(syn_payload["gate"]["blocked"])
            self.assertTrue(syn_payload["gate"]["signals"]["has_login_input"])
            self.assertFalse(syn_payload["gate"]["signals"]["login_wall_blocking_content"])
            self.assertEqual(syn_payload["betslip"]["current_stake_cents"], 1200)
            syn_profile = profiles_root / "Synottip"
            self.assertTrue(syn_profile.is_dir())
            self.assertEqual(stat.S_IMODE(syn_profile.stat().st_mode) & 0o077, 0)

            # 2. Persistent TipsportSK profile created via --profiles-root and reused across 2 runs.
            tp_profile = profiles_root / "TipsportSK"
            for run_idx in (1, 2):
                tp_report = tmp / f"tipsport-run-{run_idx}.json"
                tp_res = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        "-m",
                        "surebet.execution.readers.cli",
                        "--backend",
                        "cdp",
                        "--cdp-port",
                        str(_pick_free_localhost_port()),
                        "--offline-fixture",
                        "--bookmaker",
                        "tipsport",
                        "--profiles-root",
                        str(profiles_root),
                        "--url",
                        srv.url("/tipsport/active"),
                        "--chrome-bin",
                        chrome_bin,
                        "--report-out",
                        str(tp_report),
                    ],
                    cwd=str(REPO_ROOT),
                    env=base_env,
                    capture_output=True,
                    text=True,
                    timeout=45,
                )
                self.assertEqual(
                    tp_res.returncode,
                    0,
                    f"Tipsport persistent profile run {run_idx} failed: stderr={tp_res.stderr!r}",
                )
                tp_payload = json.loads(tp_report.read_text(encoding="utf-8"))
                self.assertEqual(tp_payload["bookmaker"], "TipsportSK")
                self.assertFalse(tp_payload["gate"]["blocked"])
                self.assertEqual(tp_payload["betslip"]["current_stake_cents"], 1000)
            self.assertTrue(tp_profile.is_dir())
            self.assertEqual(stat.S_IMODE(tp_profile.stat().st_mode) & 0o077, 0)

    def test_cli_fails_closed_when_upstream_proxy_returns_407(self) -> None:
        """P1 #2: cli.py + prefill_proxy relay MUST fail closed on upstream 407 (never rc=0/is_empty)."""
        chrome_bin = resolve_chromium_binary()
        if not chrome_bin:
            self.skipTest("No local Chrome/Chromium binary found for mock 407 proxy CLI test")

        with LocalMock407ProxyServer() as mock_407, tempfile.TemporaryDirectory(
            prefix="phaseb_407_proxy_"
        ) as tmp_dir:
            tmp = Path(tmp_dir)
            proxy_cfg = tmp / "proxy.json"
            proxy_cfg.write_text(
                json.dumps(
                    {
                        "FortunaSK": {
                            "type": "http",
                            "host": "127.0.0.1",
                            "port": mock_407.port,
                            "username": "offline_user",
                            "password": "offline_pass",
                            "mode": "proxy",
                        }
                    }
                ),
                encoding="utf-8",
            )
            os.chmod(proxy_cfg, 0o600)

            report_path = tmp / "report-407.json"
            env = os.environ.copy()
            # Use an isolated ephemeral CDP profile even though this exercises proxy mode.
            env.pop(PHASE_B_RO_PROFILES_DIR_ENV, None)
            env[PHASE_B_LIVE_EXECUTION_ENV] = "0"
            env[PHASE_B_READONLY_ONLY_ENV] = "1"
            env["SUREBET_PHASE_B_ALLOW_DIRECT"] = "0"
            env["PREFILL_PROXY_FAIL_CLOSED"] = "1"
            env["PYTHONDONTWRITEBYTECODE"] = "1"

            # First prove default production mode rejects 127.0.0.1 loopback proxy BEFORE connecting.
            prod_reject = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "surebet.execution.readers.cli",
                    "--backend",
                    "cdp",
                    "--cdp-port",
                    str(_pick_free_localhost_port()),
                    "--bookmaker",
                    "FortunaSK",
                    "--url",
                    "http://offline-proxy-target.invalid/fortuna",
                    "--proxy-config",
                    str(proxy_cfg),
                    "--chrome-bin",
                    chrome_bin,
                    "--dry-run-preflight",
                ],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertNotEqual(
                prod_reject.returncode,
                0,
                "Production mode MUST reject loopback 127.0.0.1 proxy without --allow-loopback-proxy-for-test",
            )
            self.assertEqual(mock_407.request_count, 0)

            res = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "surebet.execution.readers.cli",
                    "--backend",
                    "cdp",
                    "--cdp-port",
                    str(_pick_free_localhost_port()),
                    "--bookmaker",
                    "FortunaSK",
                    "--url",
                    "http://offline-proxy-target.invalid/fortuna",
                    "--proxy-config",
                    str(proxy_cfg),
                    "--allow-loopback-proxy-for-test",
                    "--chrome-bin",
                    chrome_bin,
                    "--report-out",
                    str(report_path),
                    "--timeout-ms",
                    "15000",
                ],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=45,
            )
            self.assertNotEqual(
                res.returncode,
                0,
                f"CLI MUST fail closed (non-zero rc) when upstream proxy returns 407; "
                f"stdout={res.stdout!r} stderr={res.stderr!r}",
            )
            self.assertGreaterEqual(
                mock_407.request_count,
                1,
                "Expected traffic to hit local mock 407 proxy via loopback relay (no direct bypass)",
            )
            if report_path.is_file():
                payload = json.loads(report_path.read_text(encoding="utf-8"))
                self.assertTrue(
                    payload["gate"]["blocked"],
                    f"Written report on 407 proxy failure must have gate.blocked=True; got {payload!r}",
                )


class _DummyEmptyLocator:
    def count(self) -> int:
        return 0

    @property
    def first(self) -> "_DummyEmptyLocator":
        return self

    def nth(self, index: int) -> "_DummyEmptyLocator":
        return self

    def inner_text(self) -> str:
        return ""

    def text_content(self) -> str:
        return ""

    def is_visible(self) -> bool:
        return False

    def get_attribute(self, name: str) -> str | None:
        return None


class _DummyReadOnlyPage:
    def __init__(self, url: str, title: str = "") -> None:
        self.url = url
        self._title = title
        self.frames: tuple[Any, ...] = (self,)
        self.main_frame = self

    def title(self) -> str:
        return self._title

    def locator(self, selector: str) -> _DummyEmptyLocator:
        return _DummyEmptyLocator()


class TestP1P2RegressionHardening(unittest.TestCase):
    """Focused unit regressions for P1 #2/#4/#5a and P2 #1/#2 findings from #31."""

    def test_status_classification_slovak_and_english_word_boundaries(self) -> None:
        """P1 #4: Nevyhodnoteny -> OPEN, possible-storno notes != CANCELLED, Unpaid != SETTLED."""
        cases = (
            ("Nevyhodnotený", TicketReadStatus.OPEN),
            ("nevyhodnoteny", TicketReadStatus.OPEN),
            ("Otvorený (možné storno)", TicketReadStatus.OPEN),
            ("Prijatý — storno do 60s", TicketReadStatus.ACCEPTED),
            ("Prijatý (bez storna)", TicketReadStatus.ACCEPTED),
            ("Unpaid", TicketReadStatus.UNKNOWN),
            ("Stornovaný", TicketReadStatus.CANCELLED),
            ("Vyhodnotený", TicketReadStatus.SETTLED),
            ("Won", TicketReadStatus.SETTLED),
            ("Paid", TicketReadStatus.SETTLED),
        )
        for label, expected in cases:
            with self.subTest(label=label):
                self.assertEqual(parse_ticket_status(label), expected)

    def test_small_decimal_number_token_not_misread_as_thousands(self) -> None:
        """P2 #2: '0.135' must NOT be parsed as 135 EUR (13500 cents)."""
        self.assertNotEqual(_raw_number_token_to_cents("0.135"), 13500)
        self.assertNotEqual(parse_eur_cents("0.135 €"), 13500)

    def test_waf_fails_closed_on_chrome_error_and_navigation_errors(self) -> None:
        """P1 #2: chrome-error://, navigation errorText, and HTTP 500/502/404 fail closed."""
        chrome_err_page = _DummyReadOnlyPage("chrome-error://chromewebdata/", "chrome-error://chromewebdata/")
        v_err = detect_access_gate(chrome_err_page, "FortunaSK")
        self.assertTrue(v_err.blocked, f"chrome-error:// must fail closed: {v_err!r}")

        ok_page = _DummyReadOnlyPage("https://www.ifortuna.sk/", "Fortuna")
        v_nav = detect_access_gate(
            ok_page,
            "FortunaSK",
            response_meta={
                "status": None,
                "url": "https://www.ifortuna.sk/",
                "headers": {},
                "error_text": "net::ERR_TUNNEL_CONNECTION_FAILED",
                "errorText": "net::ERR_TUNNEL_CONNECTION_FAILED",
                "navigation_error": "net::ERR_TUNNEL_CONNECTION_FAILED",
            },
        )
        self.assertTrue(v_nav.blocked, f"Navigation error_text must fail closed: {v_nav!r}")

        for code in (404, 500, 502, 503):
            with self.subTest(http_status=code):
                v_http = detect_access_gate(
                    ok_page,
                    "FortunaSK",
                    response_meta={"status": code, "url": "https://www.ifortuna.sk/", "headers": {}},
                )
                self.assertTrue(v_http.blocked, f"HTTP {code} must fail closed: {v_http!r}")

    def test_cli_proxy_config_schema_parity_wildcards_and_fifo_safety(self) -> None:
        """P1 #5a & P2 #1: dict + string proxy URLs accepted; wildcards/direct/perms/FIFO rejected."""
        with tempfile.TemporaryDirectory(prefix="phaseb_proxy_schema_") as tmp_dir:
            tmp = Path(tmp_dir)

            # 1. Mixed dict entry + string URL entry (both canonical & lowercase alias)
            valid_path = tmp / "valid_proxy.json"
            valid_path.write_text(
                json.dumps(
                    {
                        "FortunaSK": {
                            "type": "http",
                            "host": "127.0.0.1",
                            "port": 18080,
                            "username": "u1",
                            "password": "p1",
                            "mode": "proxy",
                        },
                        "nike": "http://u2:p2@127.0.0.1:18081",
                    }
                ),
                encoding="utf-8",
            )
            os.chmod(valid_path, 0o600)

            # Default production mode rejects loopback proxy hosts
            with self.assertRaises(ReadOnlyProxyConfigError):
                load_and_validate_proxy_route(valid_path, "FortunaSK")

            # Explicit test opt-in allows loopback proxy route parsing
            r_fort = load_and_validate_proxy_route(
                valid_path, "FortunaSK", allow_unauth_or_local_proxy=True
            )
            self.assertEqual(r_fort.scheme, "http")
            self.assertEqual(r_fort.host, "127.0.0.1")
            self.assertEqual(r_fort.port, 18080)

            r_nike = load_and_validate_proxy_route(
                valid_path, "NikeSK", allow_unauth_or_local_proxy=True
            )
            self.assertEqual(r_nike.scheme, "http")
            self.assertEqual(r_nike.host, "127.0.0.1")
            self.assertEqual(r_nike.port, 18081)

            # 2. Rejects "default" and "_default" wildcard keys
            for bad_key in ("default", "_default"):
                with self.subTest(wildcard_key=bad_key):
                    w_path = tmp / f"wildcard_{bad_key}.json"
                    w_path.write_text(
                        json.dumps(
                            {
                                bad_key: {
                                    "type": "http",
                                    "host": "85.237.224.10",
                                    "port": 18080,
                                    "username": "u1",
                                    "password": "p1",
                                    "mode": "proxy",
                                }
                            }
                        ),
                        encoding="utf-8",
                    )
                    os.chmod(w_path, 0o600)
                    with self.assertRaises(ReadOnlyProxyConfigError):
                        load_and_validate_proxy_route(w_path, "FortunaSK")

            # 3. Rejects direct mode
            direct_path = tmp / "direct.json"
            direct_path.write_text(
                json.dumps(
                    {
                        "FortunaSK": {
                            "type": "http",
                            "host": "85.237.224.10",
                            "port": 18080,
                            "username": "u1",
                            "password": "p1",
                            "mode": "direct",
                        }
                    }
                ),
                encoding="utf-8",
            )
            os.chmod(direct_path, 0o600)
            with self.assertRaises(ReadOnlyProxyConfigError):
                load_and_validate_proxy_route(direct_path, "FortunaSK")

            # 4. Rejects permissive 0644 permissions
            os.chmod(valid_path, 0o644)
            with self.assertRaises(ReadOnlyProxyConfigError):
                load_and_validate_proxy_route(
                    valid_path, "FortunaSK", allow_unauth_or_local_proxy=True
                )

            # 5. Rejects POSIX FIFO without hanging (O_NONBLOCK)
            fifo_path = tmp / "proxy.fifo"
            os.mkfifo(fifo_path, 0o600)
            t0 = time.monotonic()
            with self.assertRaises(ReadOnlyProxyConfigError):
                load_and_validate_proxy_route(fifo_path, "FortunaSK")
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 2.0, f"FIFO proxy config check must fail immediately (took {elapsed:.2f}s)")

    def test_p0_1_blocks_javascript_and_non_https_urls_everywhere(self) -> None:
        """P0-1: Reject javascript:, data:, file:, chrome:, blob:, vbscript:, and embedded creds."""
        forbidden_urls = (
            "javascript:alert(1)",
            "JavaScript:document.forms[0].submit()",
            "data:text/html,<script>alert(1)</script>",
            "file:///etc/passwd",
            "chrome://settings",
            "blob:https://www.ifortuna.sk/1234",
            "vbscript:msgbox(1)",
            "http://secretuser:SuperSecretPass99@www.ifortuna.sk/",
            "https://onlyuser@www.ifortuna.sk/betslip",
            "http://@127.0.0.1:8080/",
            "http:///no-hostname",
            " https://www.ifortuna.sk/",
            "https://www.ifortuna.sk/\n",
            "",
        )

        # 1. Direct helper checks
        for bad_url in forbidden_urls:
            with self.subTest(helper_url=bad_url):
                with self.assertRaises(ReadOnlyLockViolationError):
                    assert_safe_navigation_url(bad_url, allow_about_blank=False)
                with self.assertRaises(ReadOnlyLockViolationError):
                    assert_safe_navigation_url(bad_url, allow_about_blank=True)

        # about:blank allowed ONLY when allow_about_blank=True and exact match
        with self.assertRaises(ReadOnlyLockViolationError):
            assert_safe_navigation_url("about:blank", allow_about_blank=False)
        with self.assertRaises(ReadOnlyLockViolationError):
            assert_safe_navigation_url("about:blank?x=1", allow_about_blank=True)
        self.assertEqual(
            assert_safe_navigation_url("about:blank", allow_about_blank=True),
            "about:blank",
        )
        self.assertEqual(
            assert_safe_navigation_url("https://www.ifortuna.sk/", allow_about_blank=False),
            "https://www.ifortuna.sk/",
        )

        # 2. ReadOnlyCdpClient.send() for Page.navigate and Target.createTarget (ZERO wire sends)
        class _RecordingFakeWs:
            def __init__(self) -> None:
                self.sent: list[str] = []

            def send_text(self, text: str) -> None:
                self.sent.append(text)

            def recv_text(self, *, timeout: float | None = None) -> str:
                del timeout
                req = json.loads(self.sent[-1])
                return json.dumps({"id": req["id"], "result": {"targetId": "t1"}})

            def close(self) -> None:
                return

        fake_ws = _RecordingFakeWs()
        client = object.__new__(ReadOnlyCdpClient)
        client._ws = fake_ws  # type: ignore[assignment]
        client._next_id = 1
        client._events = []
        client._default_timeout = 5.0

        for bad_url in (
            "javascript:alert(1)",
            "data:text/html,hi",
            "file:///etc/passwd",
            "chrome://version",
            "http://u:p@www.ifortuna.sk/",
            "about:blank",
        ):
            with self.subTest(cdp_navigate=bad_url):
                with self.assertRaises(ReadOnlyLockViolationError):
                    client.send("Page.navigate", {"url": bad_url})
        self.assertEqual(fake_ws.sent, [], "Forbidden Page.navigate must NEVER hit wire")

        for bad_url in (
            "javascript:alert(1)",
            "data:text/html,hi",
            "file:///etc/passwd",
            "chrome://version",
            "http://u:p@www.ifortuna.sk/",
            "about:blank?foo=1",
        ):
            with self.subTest(cdp_create_target=bad_url):
                with self.assertRaises(ReadOnlyLockViolationError):
                    client.send("Target.createTarget", {"url": bad_url})
        self.assertEqual(fake_ws.sent, [], "Forbidden Target.createTarget must NEVER hit wire")

        # Target.createTarget allows exact "about:blank"
        res_blank = client.send("Target.createTarget", {"url": "about:blank"})
        self.assertEqual(res_blank.get("targetId"), "t1")
        self.assertEqual(len(fake_ws.sent), 1)

        # 3. ReadOnlyCdpPage.goto() fails closed before sending CDP Page.navigate
        fake_page = object.__new__(ReadOnlyCdpPage)
        fake_page._client = client
        fake_page._session_id = "sess-1"
        fake_page._url = "about:blank"
        fake_page._frame_id = None
        fake_page._fixed_root_node_id = None
        fake_page._cached_doc_node_id = None
        fake_page._target_id = "t1"
        fake_page._oopif_sessions = {}
        fake_page._last_response_meta = None
        fake_page._main_frame_id = None
        sent_before = len(fake_ws.sent)
        for bad_url in (
            "javascript:alert(1)",
            "data:text/html,hi",
            "file:///etc/passwd",
            "chrome://settings",
            "about:blank",
            "http://u:p@www.ifortuna.sk/",
        ):
            with self.subTest(page_goto=bad_url):
                with self.assertRaises(ReadOnlyLockViolationError):
                    fake_page.goto(bad_url)
        self.assertEqual(len(fake_ws.sent), sent_before)

        # 4. cli.main(..., "--dry-run-preflight") rejects every forbidden URI (exits non-zero, never leaks creds)
        safe_env = {
            PHASE_B_LIVE_EXECUTION_ENV: "0",
            PHASE_B_READONLY_ONLY_ENV: "1",
        }
        for bad_url in (
            "javascript:alert(1)",
            "data:text/html,hi",
            "file:///etc/passwd",
            "chrome://settings",
            "http://secretuser:SuperSecretPass99@127.0.0.1:8080/fortuna",
        ):
            for extra_flags in ([], ["--offline-fixture"]):
                with self.subTest(cli_url=bad_url, extra=extra_flags):
                    out_buf = io.StringIO()
                    err_buf = io.StringIO()
                    with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                        rc = readers_cli.main(
                            [
                                "--bookmaker",
                                "FortunaSK",
                                "--url",
                                bad_url,
                                "--dry-run-preflight",
                                *extra_flags,
                            ],
                            env=safe_env,
                        )
                    self.assertNotEqual(rc, 0, f"CLI --dry-run-preflight MUST reject {bad_url!r}")
                    self.assertNotIn("SuperSecretPass99", err_buf.getvalue())
                    self.assertNotIn("SuperSecretPass99", out_buf.getvalue())

    def test_p2_1_atomic_write_0600_rejects_symlinks_and_enforces_mode(self) -> None:
        """P2-1: Atomic O_NOFOLLOW 0600 writer enforces 0600 and rejects existing/dangling symlinks."""
        with tempfile.TemporaryDirectory(prefix="phaseb_atomic_0600_") as tmp_dir:
            tmp = Path(tmp_dir)

            # 1. Fresh JSON report write creates strict 0600 regular file with zero leftover temp files
            json_target = tmp / "report.json"
            _write_private_json(json_target, {"ok": True, "cookie": "SECRET_COOKIE_VALUE"})
            st_json = os.lstat(json_target)
            self.assertTrue(stat.S_ISREG(st_json.st_mode))
            self.assertEqual(stat.S_IMODE(st_json.st_mode), 0o600)
            self.assertNotIn("SECRET_COOKIE_VALUE", json_target.read_text(encoding="utf-8"))
            leftover = [p.name for p in tmp.iterdir() if ".tmp." in p.name]
            self.assertEqual(leftover, [])

            # 2. Replacing a permissive 0644 file atomically tightens permissions to 0600
            perm_target = tmp / "existing.bin"
            perm_target.write_bytes(b"old")
            os.chmod(perm_target, 0o644)
            _atomic_write_bytes_0600(perm_target, b"new-secret-payload")
            self.assertEqual(perm_target.read_bytes(), b"new-secret-payload")
            self.assertEqual(stat.S_IMODE(os.lstat(perm_target).st_mode), 0o600)

            # 3. Symlink to an existing file MUST be rejected and victim file left untouched
            victim = tmp / "victim.txt"
            victim.write_text("DO_NOT_OVERWRITE", encoding="utf-8")
            sym_existing = tmp / "report-link.json"
            os.symlink(victim, sym_existing)
            with self.assertRaises(OSError):
                _write_private_json(sym_existing, {"tampered": True})
            self.assertEqual(victim.read_text(encoding="utf-8"), "DO_NOT_OVERWRITE")

            # 4. Dangling symlink MUST also be rejected
            dangling_target = tmp / "does-not-exist.png"
            sym_dangling = tmp / "shot-link.png"
            os.symlink(dangling_target, sym_dangling)
            with self.assertRaises(OSError):
                _atomic_write_bytes_0600(sym_dangling, b"\x89PNG\r\n\x1a\n")
            self.assertFalse(dangling_target.exists())

            # 5. ReadOnlyCdpPage.screenshot(path=...) uses atomic 0600 writer and rejects symlink target
            png_bytes = b"\x89PNG\r\n\x1a\nfake-png-data"
            png_b64 = base64.b64encode(png_bytes).decode("ascii")

            class _ShotClient:
                def send(self, method: str, params: Any = None, *, session_id: Any = None, timeout: Any = None) -> dict[str, Any]:
                    del params, session_id, timeout
                    assert method == "Page.captureScreenshot"
                    return {"data": png_b64}

            shot_page = object.__new__(ReadOnlyCdpPage)
            shot_page._client = _ShotClient()  # type: ignore[assignment]
            shot_page._session_id = "sess-shot"

            shot_ok = tmp / "shot.png"
            out_bytes = shot_page.screenshot(path=shot_ok, full_page=True)
            self.assertEqual(out_bytes, png_bytes)
            self.assertEqual(shot_ok.read_bytes(), png_bytes)
            self.assertEqual(stat.S_IMODE(os.lstat(shot_ok).st_mode), 0o600)

            with self.assertRaises(OSError):
                shot_page.screenshot(path=sym_dangling, full_page=True)
            self.assertFalse(dangling_target.exists())

    def test_p2_3_proxy_production_mode_requires_auth_and_rejects_local_or_private_hosts(self) -> None:
        """P2-3: Production mode requires auth and rejects loopback/RFC1918/link-local/unspecified hosts."""
        with tempfile.TemporaryDirectory(prefix="phaseb_proxy_prod_") as tmp_dir:
            tmp = Path(tmp_dir)

            def _write_cfg(name: str, entry: Any) -> Path:
                p = tmp / f"{name}.json"
                p.write_text(json.dumps({"FortunaSK": entry}), encoding="utf-8")
                os.chmod(p, 0o600)
                return p

            # 1. Valid authenticated public IP & hostname PASS default production mode
            pub_ip_cfg = _write_cfg(
                "pub_ip",
                {
                    "mode": "proxy",
                    "type": "http",
                    "host": "85.237.224.10",
                    "port": 8080,
                    "username": "sk_user",
                    "password": "sk_password_123",
                },
            )
            r_pub = load_and_validate_proxy_route(pub_ip_cfg, "FortunaSK")
            self.assertEqual(r_pub.host, "85.237.224.10")
            self.assertEqual(r_pub.username, "sk_user")

            pub_dns_cfg = _write_cfg("pub_dns", "https://sk_user:sk_pass@proxy1.sk-isp.example.net:3128")
            r_dns = load_and_validate_proxy_route(pub_dns_cfg, "FortunaSK")
            self.assertEqual(r_dns.host, "proxy1.sk-isp.example.net")

            # 2. Unauthenticated proxies REJECTED in production mode (dict and URL string)
            unauth_cases = {
                "dict_no_auth": {"mode": "proxy", "type": "http", "host": "85.237.224.10", "port": 8080},
                "url_no_auth": "http://85.237.224.10:8080",
                "empty_user": {
                    "mode": "proxy",
                    "type": "http",
                    "host": "85.237.224.10",
                    "port": 8080,
                    "username": "",
                    "password": "p1",
                },
                "empty_pass": {
                    "mode": "proxy",
                    "type": "http",
                    "host": "85.237.224.10",
                    "port": 8080,
                    "username": "u1",
                    "password": "",
                },
            }
            for cname, entry in unauth_cases.items():
                with self.subTest(unauth_case=cname):
                    cfg = _write_cfg(cname, entry)
                    with self.assertRaises(ReadOnlyProxyConfigError):
                        load_and_validate_proxy_route(cfg, "FortunaSK")

            # 3. Loopback, RFC1918 private, link-local, and unspecified hosts REJECTED in production mode
            forbidden_hosts = (
                "127.0.0.1",
                "127.255.0.1",
                "::1",
                "localhost",
                "sub.localhost",
                "::ffff:127.0.0.1",
                "10.0.0.1",
                "172.16.0.1",
                "172.31.255.254",
                "192.168.1.10",
                "fc00::1",
                "169.254.169.254",
                "fe80::1",
                "0.0.0.0",
                "::",
                "2130706433",
            )
            for bad_host in forbidden_hosts:
                with self.subTest(forbidden_proxy_host=bad_host):
                    cfg = _write_cfg(
                        f"host_{abs(hash(bad_host))}",
                        {
                            "mode": "proxy",
                            "type": "http",
                            "host": bad_host,
                            "port": 8080,
                            "username": "u1",
                            "password": "p1",
                        },
                    )
                    with self.assertRaises(ReadOnlyProxyConfigError):
                        load_and_validate_proxy_route(cfg, "FortunaSK")

            # 4. CLI --allow-loopback-proxy-for-test relaxes loopback host ONLY (still requires auth!)
            with LocalMock407ProxyServer() as live_local_proxy:
                loop_auth_cfg = _write_cfg(
                    "loop_auth",
                    {
                        "mode": "proxy",
                        "type": "http",
                        "host": "127.0.0.1",
                        "port": live_local_proxy.port,
                        "username": "u1",
                        "password": "p1",
                    },
                )
                loop_unauth_cfg = _write_cfg(
                    "loop_unauth",
                    {
                        "mode": "proxy",
                        "type": "http",
                        "host": "127.0.0.1",
                        "port": live_local_proxy.port,
                    },
                )
                safe_env = {
                    PHASE_B_LIVE_EXECUTION_ENV: "0",
                    PHASE_B_READONLY_ONLY_ENV: "1",
                    "SUREBET_PHASE_B_ALLOW_DIRECT": "0",
                    "PREFILL_PROXY_FAIL_CLOSED": "1",
                }
                # Without flag: rejected
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    rc_no_flag = readers_cli.main(
                        [
                            "--bookmaker",
                            "FortunaSK",
                            "--proxy-config",
                            str(loop_auth_cfg),
                            "--dry-run-preflight",
                        ],
                        env=safe_env,
                    )
                self.assertNotEqual(rc_no_flag, 0)

                # With flag + NO auth: STILL rejected
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    rc_unauth = readers_cli.main(
                        [
                            "--bookmaker",
                            "FortunaSK",
                            "--proxy-config",
                            str(loop_unauth_cfg),
                            "--allow-loopback-proxy-for-test",
                            "--dry-run-preflight",
                        ],
                        env=safe_env,
                    )
                self.assertNotEqual(rc_unauth, 0)

                # With flag + auth + reachable local port: succeeds in --dry-run-preflight
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    rc_ok = readers_cli.main(
                        [
                            "--bookmaker",
                            "FortunaSK",
                            "--proxy-config",
                            str(loop_auth_cfg),
                            "--allow-loopback-proxy-for-test",
                            "--dry-run-preflight",
                        ],
                        env=safe_env,
                    )
                self.assertEqual(rc_ok, 0)

    def test_cdp_goto_event_attribution_subframe_vs_main_document_err_blocked_by_response(self) -> None:
        """Unit CDP event-replay: child-iframe ERR_BLOCKED_BY_RESPONSE ignored; main-doc fails closed."""

        class _ScriptedCdpClient:
            def __init__(self, batches: list[list[dict[str, Any]]], committed_url: str) -> None:
                self._batches = list(batches)
                self._committed_url = committed_url

            def drain_events(self) -> list[dict[str, Any]]:
                return []

            def send(
                self,
                method: str,
                params: Any = None,
                *,
                session_id: Any = None,
                timeout: Any = None,
            ) -> dict[str, Any]:
                del params, session_id, timeout
                if method == "Page.navigate":
                    return {"frameId": "MAIN_FRAME", "loaderId": "LOADER_1"}
                if method == "Page.getFrameTree":
                    return {"frameTree": {"frame": {"id": "MAIN_FRAME", "url": self._committed_url}}}
                return {}

            def pump_events(self, *, duration: float = 0.1) -> list[dict[str, Any]]:
                del duration
                return self._batches.pop(0) if self._batches else []

        def _make_page(batches: list[list[dict[str, Any]]], committed_url: str) -> ReadOnlyCdpPage:
            pg = object.__new__(ReadOnlyCdpPage)
            pg._client = _ScriptedCdpClient(batches, committed_url)  # type: ignore[assignment]
            pg._session_id = "sess-1"
            pg._url = "about:blank"
            pg._frame_id = "MAIN_FRAME"
            pg._fixed_root_node_id = None
            pg._cached_doc_node_id = None
            pg._target_id = "t1"
            pg._oopif_sessions = {}
            pg._last_response_meta = None
            pg._main_frame_id = "MAIN_FRAME"
            return pg

        # 1. Main document returns 200; child iframe fails with ERR_BLOCKED_BY_RESPONSE -> MUST NOT fail!
        subframe_batches = [
            [
                {
                    "sessionId": "sess-1",
                    "method": "Network.requestWillBeSent",
                    "params": {"type": "Document", "frameId": "MAIN_FRAME", "requestId": "REQ_MAIN"},
                },
                {
                    "sessionId": "sess-1",
                    "method": "Network.responseReceived",
                    "params": {
                        "type": "Document",
                        "frameId": "MAIN_FRAME",
                        "requestId": "REQ_MAIN",
                        "response": {
                            "status": 200,
                            "url": "https://www.ifortuna.sk/",
                            "headers": {"content-type": "text/html; charset=utf-8"},
                        },
                    },
                },
                {
                    "sessionId": "sess-1",
                    "method": "Network.requestWillBeSent",
                    "params": {"type": "Document", "frameId": "CHILD_FRAME_99", "requestId": "REQ_CHILD"},
                },
                {
                    "sessionId": "sess-1",
                    "method": "Network.loadingFailed",
                    "params": {
                        "type": "Document",
                        "requestId": "REQ_CHILD",
                        "errorText": "net::ERR_BLOCKED_BY_RESPONSE",
                        "blockedReason": "corp-not-same-origin",
                        "canceled": False,
                    },
                },
                {"sessionId": "sess-1", "method": "Page.loadEventFired", "params": {}},
            ]
        ]
        pg_ok = _make_page(subframe_batches, "https://www.ifortuna.sk/")
        meta_ok = pg_ok.goto("https://www.ifortuna.sk/", timeout_ms=5000)
        self.assertEqual(meta_ok["status"], 200)
        self.assertEqual(meta_ok["error_text"], "")
        self.assertIn("net::ERR_BLOCKED_BY_RESPONSE(corp-not-same-origin)", meta_ok["subframe_loading_errors"])
        verdict_ok = detect_access_gate(_DummyReadOnlyPage("https://www.ifortuna.sk/", "Fortuna"), "FortunaSK", meta_ok)
        self.assertFalse(verdict_ok.blocked)

        # 2. Main document ITSELF fails with ERR_BLOCKED_BY_RESPONSE -> MUST fail closed!
        main_fail_batches = [
            [
                {
                    "sessionId": "sess-1",
                    "method": "Network.requestWillBeSent",
                    "params": {"type": "Document", "frameId": "MAIN_FRAME", "requestId": "REQ_MAIN"},
                },
                {
                    "sessionId": "sess-1",
                    "method": "Network.loadingFailed",
                    "params": {
                        "type": "Document",
                        "requestId": "REQ_MAIN",
                        "errorText": "net::ERR_BLOCKED_BY_RESPONSE",
                        "blockedReason": "corp-not-same-origin",
                        "canceled": False,
                    },
                },
            ]
        ]
        pg_fail = _make_page(main_fail_batches, "chrome-error://chromewebdata/")
        meta_fail = pg_fail.goto("https://www.ifortuna.sk/", timeout_ms=5000)
        self.assertEqual(meta_fail["error_text"], "net::ERR_BLOCKED_BY_RESPONSE")
        self.assertEqual(meta_fail["blocked_reason"], "corp-not-same-origin")
        verdict_fail = detect_access_gate(
            _DummyReadOnlyPage("https://www.ifortuna.sk/", "Fortuna"), "FortunaSK", meta_fail
        )
        self.assertTrue(verdict_fail.blocked)
        self.assertEqual(verdict_fail.kind, AccessGateKind.UNEXPECTED_HTML)
        self.assertIn("ERR_BLOCKED_BY_RESPONSE", verdict_fail.reason)

        # 3. Main-doc Network.loadingFailed with empty errorText/blockedReason -> fallback "loading_failed" (P2)
        empty_err_batches = [
            [
                {
                    "sessionId": "sess-1",
                    "method": "Network.requestWillBeSent",
                    "params": {"type": "Document", "frameId": "MAIN_FRAME", "requestId": "REQ_MAIN"},
                },
                {
                    "sessionId": "sess-1",
                    "method": "Network.loadingFailed",
                    "params": {
                        "type": "Document",
                        "requestId": "REQ_MAIN",
                        "errorText": "",
                        "blockedReason": "",
                        "canceled": False,
                    },
                },
            ]
        ]
        pg_empty_err = _make_page(empty_err_batches, "https://www.ifortuna.sk/")
        meta_empty_err = pg_empty_err.goto("https://www.ifortuna.sk/", timeout_ms=5000)
        self.assertEqual(meta_empty_err["error_text"], "loading_failed")
        verdict_empty_err = detect_access_gate(
            _DummyReadOnlyPage("https://www.ifortuna.sk/", "Fortuna"), "FortunaSK", meta_empty_err
        )
        self.assertTrue(verdict_empty_err.blocked)
        self.assertEqual(verdict_empty_err.kind, AccessGateKind.UNEXPECTED_HTML)

    def test_waf_p2_auth_sso_oauth_paths_and_error_offline_redirects_fail_closed(self) -> None:
        """P2: /auth, /sso, /oauth paths and error/offline redirects fail closed."""
        for auth_url in (
            "https://sport.synottip.sk/auth",
            "https://sport.synottip.sk/sk/sso",
            "https://sport.synottip.sk/oauth?client_id=1",
        ):
            with self.subTest(auth_url=auth_url):
                v = detect_access_gate(
                    _DummyReadOnlyPage(auth_url, "SYNOT TIP"),
                    "Synottip",
                    response_meta={"status": 200, "url": auth_url, "headers": {}},
                )
                self.assertTrue(v.blocked)
                self.assertEqual(v.kind, AccessGateKind.LOGIN_REQUIRED)
                self.assertTrue(v.signals.login_wall_blocking_content)

        for redir_target, expect_maint in (
            ("https://sport.synottip.sk/error", False),
            ("https://sport.synottip.sk/sk/chyba", False),
            ("https://error.synottip.sk/", False),
            ("https://offline.synottip.sk/", True),
        ):
            with self.subTest(redir_target=redir_target):
                v_r = detect_access_gate(
                    _DummyReadOnlyPage(redir_target, "SYNOT TIP"),
                    "Synottip",
                    response_meta={
                        "status": 200,
                        "url": redir_target,
                        "headers": {},
                        "redirect_chain": [
                            {"url": "https://sport.synottip.sk/", "status": 302, "location": redir_target}
                        ],
                    },
                )
                self.assertTrue(v_r.blocked)
                self.assertEqual(v_r.kind, AccessGateKind.HTTP_REDIRECT_302)
                if expect_maint:
                    self.assertTrue(v_r.signals.has_maintenance)

    def test_cdp_oopif_frames_uses_committed_document_url_over_target_src_url(self) -> None:
        """P1-1: OOPIF frames must never fall back to untrusted Target.getTargets URL on chrome-error/empty/missing root."""

        def _make_oopif_page(oopif_doc_response: Any) -> ReadOnlyCdpPage:
            class _MockOopifClient:
                def send(
                    self,
                    method: str,
                    params: Any = None,
                    *,
                    session_id: Any = None,
                    timeout: Any = None,
                ) -> dict[str, Any]:
                    del timeout
                    if method == "Target.getTargets":
                        return {
                            "targetInfos": [
                                {
                                    "targetId": "oopif-1",
                                    "type": "iframe",
                                    "url": "https://ibet-monaco.dualsoft.bet/sportsbook",
                                }
                            ]
                        }
                    if method == "Target.attachToTarget":
                        return {"sessionId": "oopif-sess-1"}
                    if method in ("DOM.enable", "CSS.enable"):
                        return {}
                    if method == "DOM.getDocument":
                        if session_id == "oopif-sess-1":
                            assert isinstance(params, dict) and params.get("depth") == 0
                            if isinstance(oopif_doc_response, Exception):
                                raise oopif_doc_response
                            return oopif_doc_response
                        return {
                            "root": {
                                "nodeId": 1,
                                "documentURL": "https://kurzy.monacobet.sk/kurzy",
                                "children": [],
                            }
                        }
                    return {}

            pg = object.__new__(ReadOnlyCdpPage)
            pg._client = _MockOopifClient()  # type: ignore[assignment]
            pg._session_id = "main-sess"
            pg._url = "https://kurzy.monacobet.sk/kurzy"
            pg._frame_id = "MAIN_FRAME"
            pg._fixed_root_node_id = None
            pg._cached_doc_node_id = None
            pg._target_id = "main-t1"
            pg._oopif_sessions = {}
            pg._last_response_meta = None
            pg._main_frame_id = "MAIN_FRAME"
            return pg

        # Case 1: Committed documentURL is chrome-error:// -> FRAME_MISSING
        pg_err = _make_oopif_page({"root": {"nodeId": 1, "documentURL": "chrome-error://chromewebdata/"}})
        frames_err = pg_err.frames
        self.assertEqual(len(frames_err), 2)
        self.assertEqual(frames_err[1].url, "chrome-error://chromewebdata/")
        rep_err = probe_readonly_page(
            "MonacoBetSK",
            pg_err,
            response_meta={"status": 200, "url": "https://kurzy.monacobet.sk/kurzy", "headers": {}},
        )
        self.assertTrue(rep_err.gate.blocked)
        self.assertEqual(rep_err.gate.kind, AccessGateKind.FRAME_MISSING)

        # Case 2 (P1-1): Empty documentURL="" -> MUST fail closed (never fall back to untrusted Target URL)
        for label, bad_resp in (
            ("empty_document_url", {"root": {"nodeId": 1, "documentURL": ""}}),
            ("missing_document_url", {"root": {"nodeId": 1}}),
            ("root_none", {"root": None}),
            ("empty_dict", {}),
            ("cdp_error", CdpProtocolError("detached")),
        ):
            with self.subTest(oopif_fail_closed=label):
                pg_bad = _make_oopif_page(bad_resp)
                self.assertEqual(len(pg_bad.frames), 1, f"{label} must skip unconfirmed OOPIF")
                rep_bad = probe_readonly_page(
                    "MonacoBetSK",
                    pg_bad,
                    response_meta={"status": 200, "url": "https://kurzy.monacobet.sk/kurzy", "headers": {}},
                )
                self.assertTrue(rep_bad.gate.blocked)
                self.assertEqual(rep_bad.gate.kind, AccessGateKind.FRAME_MISSING)

    def test_persistent_profile_resolution_and_stale_singleton_lock_hygiene(self) -> None:
        """Canonical profile resolution, traversal/symlink guards, and fail-closed SingletonLock cleanup."""
        with tempfile.TemporaryDirectory(prefix="phaseb_profile_hygiene_") as tmp_dir:
            tmp = Path(tmp_dir)
            root = tmp / "profiles"
            root.mkdir(mode=0o700)

            # 1. Canonical bookmaker resolution across aliases
            self.assertEqual(
                resolve_profile_dir("tipsport", profiles_root=str(root)),
                root / "TipsportSK",
            )
            self.assertEqual(
                resolve_profile_dir("synottip", profiles_root=str(root)),
                root / "Synottip",
            )
            # Explicit --user-data-dir overrides --profiles-root
            explicit = tmp / "custom-dir"
            self.assertEqual(
                resolve_profile_dir("TipsportSK", user_data_dir=str(explicit), profiles_root=str(root)),
                explicit,
            )

            # 2. Reject path traversal, unknown bookmakers, and symlinked profile root/target
            with self.assertRaises(ReadOnlyLockViolationError):
                resolve_profile_dir("TipsportSK", user_data_dir=str(tmp / ".." / "escape"))
            with self.assertRaises(ReadOnlyLockViolationError):
                resolve_profile_dir("TipsportSK", profiles_root=str(tmp / ".." / "escape"))
            with self.assertRaises(ValueError):
                resolve_profile_dir("UnknownBook", profiles_root=str(root))

            real_dir = tmp / "real-target"
            real_dir.mkdir(mode=0o700)
            sym_root = tmp / "sym-root"
            os.symlink(real_dir, sym_root)
            with self.assertRaises(ReadOnlyLockViolationError):
                resolve_profile_dir("TipsportSK", profiles_root=str(sym_root))
            sym_profile = root / "FortunaSK"
            os.symlink(real_dir, sym_profile)
            with self.assertRaises(ReadOnlyLockViolationError):
                resolve_profile_dir("FortunaSK", profiles_root=str(root))

            # 3. Stale SingletonLock (dead local PID) + dangling SingletonSocket + Cookie + DevToolsActivePort -> cleaned
            prof = root / "TipsportSK"
            prof.mkdir(mode=0o700)
            local_host = socket.gethostname()
            # Spawn and reap a short-lived child to get a guaranteed-dead PID on this host.
            dead_proc = subprocess.Popen([sys.executable, "-c", "pass"])
            dead_pid = dead_proc.pid
            dead_proc.wait(timeout=5)

            os.symlink(f"{local_host}-{dead_pid}", prof / "SingletonLock")
            os.symlink(str(tmp / "nonexistent-chrome-sock"), prof / "SingletonSocket")
            os.symlink("1234567890", prof / "SingletonCookie")
            (prof / "DevToolsActivePort").write_text("9299\n/devtools/browser/stale\n", encoding="utf-8")

            removed = cleanup_stale_singleton_locks(prof)
            self.assertEqual(
                set(removed),
                {"SingletonLock", "SingletonSocket", "SingletonCookie", "DevToolsActivePort"},
            )
            for fname in ("SingletonLock", "SingletonSocket", "SingletonCookie", "DevToolsActivePort"):
                self.assertFalse((prof / fname).exists() or (prof / fname).is_symlink())

            # 4. Live local PID -> MUST fail closed and NOT remove SingletonLock
            os.symlink(f"{local_host}-{os.getpid()}", prof / "SingletonLock")
            with self.assertRaises(CdpProtocolError):
                cleanup_stale_singleton_locks(prof)
            self.assertTrue((prof / "SingletonLock").is_symlink())
            (prof / "SingletonLock").unlink()

            # 5. Foreign hostname -> MUST fail closed and NOT remove SingletonLock
            os.symlink(f"foreign-host-invalid-{dead_pid}", prof / "SingletonLock")
            with self.assertRaises(CdpProtocolError):
                cleanup_stale_singleton_locks(prof)
            self.assertTrue((prof / "SingletonLock").is_symlink())
            (prof / "SingletonLock").unlink()

            # 6. Non-symlink SingletonLock -> MUST fail closed
            (prof / "SingletonLock").write_text("unexpected", encoding="utf-8")
            with self.assertRaises(CdpProtocolError):
                cleanup_stale_singleton_locks(prof)
            (prof / "SingletonLock").unlink()

            # 7. Active listening AF_UNIX SingletonSocket -> MUST fail closed
            af_unix = getattr(socket, "AF_UNIX", None)
            if af_unix is not None:
                # Use short path under /tmp to stay well below macOS 104-byte sun_path limit.
                short_sock_dir = Path(tempfile.mkdtemp(prefix="pb_sk_", dir="/tmp"))
                sock_file = short_sock_dir / "s.sock"
                srv_sock = socket.socket(af_unix, socket.SOCK_STREAM)
                try:
                    srv_sock.bind(str(sock_file))
                    srv_sock.listen(1)
                    os.symlink(str(sock_file), prof / "SingletonSocket")
                    with self.assertRaises(CdpProtocolError):
                        cleanup_stale_singleton_locks(prof)
                    self.assertTrue((prof / "SingletonSocket").is_symlink())
                finally:
                    srv_sock.close()
                    if (prof / "SingletonSocket").is_symlink():
                        (prof / "SingletonSocket").unlink()
                    if sock_file.exists():
                        sock_file.unlink()
                    short_sock_dir.rmdir()

            # 8. CLI dry-run-preflight honors PHASE_B_RO_PROFILES_DIR in non-offline mode,
            #    and ignores it in --offline-fixture mode.
            with LocalMock407ProxyServer() as local_proxy:
                pcfg = tmp / "proxy.json"
                pcfg.write_text(
                    json.dumps(
                        {
                            "TipsportSK": {
                                "mode": "proxy",
                                "type": "http",
                                "host": "127.0.0.1",
                                "port": local_proxy.port,
                                "username": "u1",
                                "password": "p1",
                            }
                        }
                    ),
                    encoding="utf-8",
                )
                os.chmod(pcfg, 0o600)
                env_with_profiles = {
                    PHASE_B_LIVE_EXECUTION_ENV: "0",
                    PHASE_B_READONLY_ONLY_ENV: "1",
                    "SUREBET_PHASE_B_ALLOW_DIRECT": "0",
                    "PREFILL_PROXY_FAIL_CLOSED": "1",
                    PHASE_B_RO_PROFILES_DIR_ENV: str(root),
                }
                out_buf = io.StringIO()
                err_buf = io.StringIO()
                with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                    rc = readers_cli.main(
                        [
                            "--bookmaker",
                            "tipsport",
                            "--proxy-config",
                            str(pcfg),
                            "--allow-loopback-proxy-for-test",
                            "--dry-run-preflight",
                        ],
                        env=env_with_profiles,
                    )
                self.assertEqual(rc, 0, f"stderr={err_buf.getvalue()!r}")
                pref = json.loads(out_buf.getvalue())
                self.assertEqual(pref["profile_mode"], "persistent")
                self.assertEqual(pref["user_data_dir"], str(root / "TipsportSK"))

                # Offline fixture mode ignores PHASE_B_RO_PROFILES_DIR unless --profiles-root is explicit
                out_off = io.StringIO()
                with contextlib.redirect_stdout(out_off), contextlib.redirect_stderr(io.StringIO()):
                    rc_off = readers_cli.main(
                        [
                            "--bookmaker",
                            "tipsport",
                            "--offline-fixture",
                            "--url",
                            "http://127.0.0.1:18080/tipsport/active",
                            "--dry-run-preflight",
                        ],
                        env=env_with_profiles,
                    )
                self.assertEqual(rc_off, 0)
                pref_off = json.loads(out_off.getvalue())
                self.assertEqual(pref_off["profile_mode"], "ephemeral")
                self.assertIsNone(pref_off["user_data_dir"])


if __name__ == "__main__":
    unittest.main()
