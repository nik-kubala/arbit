"""Comprehensive offline real-Chromium, dual-proof, sanitizer, and zero-dep CDP tests
for ``surebet.execution.readers``.

100% offline: uses ``LocalFixtureServer`` bound strictly to ``127.0.0.1:0``
across two localhost ports (main + distinct-port cross-origin iframe) and
launches real headless Chromium with ``--host-resolver-rules=MAP * ~NOTFOUND,
EXCLUDE 127.0.0.1`` so ZERO external network requests can occur.
"""
from __future__ import annotations

import http.client
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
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
from surebet.execution.readers.fixtures import (
    LocalFixtureServer,
    launch_headless_chromium,
    resolve_chromium_binary,
)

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

            # 3. Cross-origin MonacoBetSK iframe probe via zero-dep stdlib CDP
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
            self.assertEqual(
                m_res.returncode,
                0,
                f"MonacoBet CDP CLI failed (rc={m_res.returncode}): stdout={m_res.stdout!r} stderr={m_res.stderr!r}",
            )
            m_payload = json.loads(m_report_path.read_text(encoding="utf-8"))
            self.assertEqual(m_payload["bookmaker"], "MonacoBetSK")
            self.assertFalse(m_payload["gate"]["blocked"])
            self.assertEqual(m_payload["betslip"]["frame_origin"], srv.iframe_origin)
            self.assertEqual(m_payload["stake_cap_banner"]["offered_max_stake_cents"], 500)


if __name__ == "__main__":
    unittest.main()
