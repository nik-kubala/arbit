"""R28 Track B tests: async AuditAttemptSession artifacts, single-pass DOM redaction,
minimal prep screenshots, and tightened fixed waits in BaseBrowserExecutionAdapter.
"""
from __future__ import annotations

import json
import os
import stat
import struct
import tempfile
import threading
import time
import unittest
import zlib
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from surebet.execution import audit as audit_mod
from surebet.execution import pilot_audit as pa
from surebet.execution.adapters import base as base_mod
from surebet.execution.adapters.base import (
    ActiveSelectorMap,
    BaseBrowserExecutionAdapter,
    BrowserDriver,
    BrowserDriverError,
    NavigationResponse,
)
from surebet.execution.pilot_audit import AuditAttemptSession, PNG_MAGIC, PilotAuditStore
from surebet.execution.pilot_contracts import PilotValidationError


def _make_rgb_png(width: int, height: int, rgb: tuple[int, int, int] = (16, 48, 180)) -> bytes:
    r, g, b = rgb
    row = b"\x00" + bytes((r, g, b)) * width
    raw = row * height
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(raw, level=1)
    return (
        PNG_MAGIC
        + pa._png_chunk(b"IHDR", ihdr)
        + pa._png_chunk(b"IDAT", idat)
        + pa._png_chunk(b"IEND", b"")
    )


def _decode_rgb_pixel(png_bytes: bytes, x: int, y: int) -> tuple[int, int, int]:
    pos = len(PNG_MAGIC)
    width = height = 0
    idat = bytearray()
    while pos + 12 <= len(png_bytes):
        length = struct.unpack(">I", png_bytes[pos : pos + 4])[0]
        ctype = png_bytes[pos + 4 : pos + 8]
        data = png_bytes[pos + 8 : pos + 8 + length]
        if ctype == b"IHDR":
            width, height = struct.unpack(">II", data[:8])
        elif ctype == b"IDAT":
            idat.extend(data)
        elif ctype == b"IEND":
            break
        pos += 12 + length
    raw = zlib.decompress(bytes(idat))
    off = y * (1 + width * 3) + 1 + x * 3
    return (raw[off], raw[off + 1], raw[off + 2])


def _dummy_selectors() -> ActiveSelectorMap:
    return ActiveSelectorMap(
        bookmaker="FortunaSK",
        logged_in_indicators=(".user-logged-in",),
        logged_out_indicators=(".login-btn",),
        balance_display=(".balance",),
        selection_candidates=("button[data-selection-id]",),
        betslip_wrapper=(".betslip",),
        betslip_leg=(".betslip-leg",),
        betslip_odds=(".betslip-odds",),
        betslip_stake_input=("input[name='stake']",),
        betslip_payout=(".betslip-payout",),
        submit_button=("button.submit",),
        betslip_clear_button=("button.clear",),
        betslip_remove_marker=("button.remove",),
        default_tickets_url="https://example.test/tickets",
        default_ledger_url="https://example.test/ledger",
    )


class _StubElement:
    def __init__(self, *, text: str = "", value: str = "", attrs: dict[str, str] | None = None) -> None:
        self._text = text
        self._value = value
        self._attrs = dict(attrs or {})
        self.clicks = 0

    def inner_text(self) -> str:
        return self._text

    def get_attribute(self, name: str) -> str | None:
        return self._attrs.get(name)

    def is_visible(self) -> bool:
        return True

    def is_enabled(self) -> bool:
        return True

    def input_value(self) -> str:
        return self._value

    def fill(self, value: str) -> None:
        self._value = value

    def click(self, timeout_ms: int | None = None) -> None:
        del timeout_ms
        self.clicks += 1

    def outer_html(self) -> str:
        return f"<div class='el'>{self._text}</div>"

    def query_all(self, selector: str) -> list[_StubElement]:
        del selector
        return []


class _StubDriver(BrowserDriver):
    def __init__(self, png_bytes: bytes, *, url: str = "https://example.test/match/1") -> None:
        self._url = url
        self._png_bytes = png_bytes
        self.screenshot_calls = 0
        self.waits_ms: list[int] = []
        self.html = "<div class='betslip'><span>1.95</span></div>"
        self.on_wait = None

    @property
    def url(self) -> str:
        return self._url

    def goto(self, url: str) -> NavigationResponse:
        self._url = url
        return NavigationResponse(url=url, status=200, error_text="")

    def title(self) -> str:
        return "Stub"

    def body_text(self) -> str:
        return ""

    def screenshot(self, *, full_page: bool = False) -> bytes:
        del full_page
        self.screenshot_calls += 1
        return self._png_bytes

    def outer_html(self, selector: str | None = None) -> str:
        del selector
        return self.html

    def query_all(self, selector: str) -> list[_StubElement]:
        del selector
        return []

    def wait_ms(self, ms: int) -> None:
        self.waits_ms.append(int(ms))
        if callable(self.on_wait):
            self.on_wait(int(ms))

    def evaluate(self, script: str, arg=None):
        del script, arg
        return None


class _StubAdapter(BaseBrowserExecutionAdapter):
    BOOKMAKER = "FortunaSK"

    def _default_selector_map(self) -> ActiveSelectorMap:
        return _dummy_selectors()


class TestAsyncAuditArtifacts(unittest.TestCase):
    def test_defaults_remain_synchronous(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = PilotAuditStore(tmp)
            sess = store.start_attempt(attempt_id="20261219-180000_sync0001", started_at=1700000000.0)
            try:
                self.assertFalse(sess.async_artifacts)
            finally:
                sess.close()
        adapter = _StubAdapter(_StubDriver(_make_rgb_png(8, 8)))
        self.assertFalse(adapter.minimal_prep_screenshots)

    def test_async_record_step_timing_order_and_finalize_flush(self) -> None:
        large_png = _make_rgb_png(640, 360, (12, 40, 190))
        large_dom = (
            "<div class='betslip'><span data-id='1'>1.95</span><button>OK</button></div>" * 3000
        )
        with tempfile.TemporaryDirectory() as tmp:
            store = PilotAuditStore(tmp)

            # Sync baseline for comparison.
            sync_sess = store.start_attempt(attempt_id="20261219-180000_sync0002", started_at=1700000000.0)
            t0 = time.perf_counter()
            sync_sess.record_step(
                bookmaker="FortunaSK",
                state="PREPARE",
                action="click_selection",
                outcome="ok",
                click_xy=(120, 90),
                mark_click=True,
                marker_source="before",
                before_png=large_png,
                after_png=large_png,
                dom_html=large_dom,
                ts=1700000000.1,
            )
            sync_ms = (time.perf_counter() - t0) * 1000.0
            sync_sess.finalize({"mode": "DRY_RUN", "status": "DRY_RUN_COMPLETE", "started_at": 1700000000.0})

            # Async fast-path.
            async_sess = store.start_attempt(
                attempt_id="20261219-180000_asyn0001",
                started_at=1700000000.0,
                async_artifacts=True,
            )
            self.assertTrue(async_sess.async_artifacts)
            enqueue_times_ms: list[float] = []
            for idx in range(1, 5):
                step_t0 = time.perf_counter()
                row = async_sess.record_step(
                    bookmaker="FortunaSK",
                    leg="leg1",
                    state="PREPARE",
                    action="click_selection" if idx in (1, 3) else "fill_stake",
                    outcome="ok",
                    click_xy=(120, 90),
                    mark_click=idx in (1, 3),
                    marker_source="before",
                    before_png=large_png,
                    after_png=large_png,
                    dom_html=large_dom,
                    ts=1700000000.0 + idx * 0.1,
                )
                enqueue_times_ms.append((time.perf_counter() - step_t0) * 1000.0)
                self.assertEqual(row["step_seq"], idx)

            # record_step() must return much faster than synchronous render+sanitize+fsync.
            self.assertLess(max(enqueue_times_ms), sync_ms * 0.5)
            self.assertLess(max(enqueue_times_ms), 25.0)

            summary = async_sess.finalize(
                {"mode": "DRY_RUN", "status": "DRY_RUN_COMPLETE", "started_at": 1700000000.0}
            )
            self.assertEqual(summary["step_count"], 4)
            self.assertEqual(summary["screenshot_count"], 10)  # 4*(before+after) + 2*marked
            self.assertEqual(summary["audit_worker_errors"], [])
            self.assertFalse((async_sess.attempt_dir / ".active.lock").exists())

            detail = store.read_attempt("20261219-180000_asyn0001")
            seqs = [r["step_seq"] for r in detail["timeline"]]
            self.assertEqual(seqs, [1, 2, 3, 4])
            self.assertEqual(len(detail["screenshots"]), 10)
            for row in detail["timeline"]:
                self.assertTrue((async_sess.attempt_dir / row["before_screenshot"]).is_file())
                self.assertTrue((async_sess.attempt_dir / row["after_screenshot"]).is_file())
                self.assertTrue((async_sess.attempt_dir / row["dom_snapshot"]).is_file())
                if row["step_seq"] in (1, 3):
                    self.assertIsNotNone(row["marked_screenshot"])
                    marked_bytes = store.read_screenshot_bytes("20261219-180000_asyn0001", row["marked_screenshot"])
                    self.assertEqual(_decode_rgb_pixel(marked_bytes, 120, 90), (255, 32, 32))

            # Verify strict 0700 dir & 0600 file perms.
            self.assertEqual(stat.S_IMODE(os.stat(async_sess.attempt_dir).st_mode), 0o700)
            for child in async_sess.attempt_dir.iterdir():
                self.assertEqual(stat.S_IMODE(os.stat(child).st_mode), 0o600)

    def test_queue_full_fallback_preserves_monotonic_seq_order(self) -> None:
        tiny_png = _make_rgb_png(8, 8)
        gate = threading.Event()
        orig_exec = AuditAttemptSession._execute_step_job

        def _slow_first(self, job):
            if job[0] == 1:
                gate.wait(timeout=1.0)
            return orig_exec(self, job)

        with tempfile.TemporaryDirectory() as tmp:
            store = PilotAuditStore(tmp)
            sess = store.start_attempt(
                attempt_id="20261219-180000_qfull001",
                started_at=1700000000.0,
                async_artifacts=True,
            )
            sess._max_queue_size = 2
            with patch.object(AuditAttemptSession, "_execute_step_job", _slow_first):
                def _release():
                    time.sleep(0.05)
                    gate.set()

                t = threading.Thread(target=_release, daemon=True)
                t.start()
                try:
                    for idx in range(1, 7):
                        sess.record_step(
                            bookmaker="FortunaSK",
                            state="PREPARE",
                            action="step",
                            outcome="ok",
                            before_png=tiny_png,
                            ts=1700000000.0 + idx * 0.01,
                        )
                finally:
                    gate.set()
                    t.join(timeout=2.0)
            summary = sess.finalize({"mode": "DRY_RUN", "status": "DRY_RUN_COMPLETE", "started_at": 1700000000.0})
            self.assertEqual(summary["step_count"], 6)
            self.assertEqual(summary["screenshot_count"], 6)
            self.assertEqual(summary["audit_worker_errors"], [])
            detail = store.read_attempt("20261219-180000_qfull001")
            self.assertEqual([r["step_seq"] for r in detail["timeline"]], [1, 2, 3, 4, 5, 6])

    def test_worker_error_fail_closed_and_surfaced_on_finalize(self) -> None:
        png = _make_rgb_png(16, 16)
        with tempfile.TemporaryDirectory() as tmp:
            store = PilotAuditStore(tmp)
            sess = store.start_attempt(
                attempt_id="20261219-180000_werr0001",
                started_at=1700000000.0,
                async_artifacts=True,
            )
            with patch.object(pa, "_render_red_ring_png", side_effect=OSError("disk full secret token=abc123")):
                sess.record_step(
                    bookmaker="FortunaSK",
                    state="PREPARE",
                    action="click_selection",
                    outcome="ok",
                    click_xy=(8, 8),
                    mark_click=True,
                    before_png=png,
                    ts=1700000000.1,
                )
                sess.record_step(
                    bookmaker="FortunaSK",
                    state="PREPARE",
                    action="after_ok",
                    outcome="ok",
                    before_png=png,
                    ts=1700000000.2,
                )
                flushed = sess.flush_artifacts(timeout_s=5.0)
            self.assertFalse(flushed)
            self.assertEqual(len(sess.audit_worker_errors), 1)
            self.assertNotIn("abc123", sess.audit_worker_errors[0])

            summary = sess.finalize({"mode": "DRY_RUN", "status": "DRY_RUN_COMPLETE", "started_at": 1700000000.0})
            self.assertEqual(len(summary["audit_worker_errors"]), 1)
            disk_summary = json.loads((sess.attempt_dir / "attempt.json").read_text(encoding="utf-8"))
            self.assertEqual(len(disk_summary["audit_worker_errors"]), 1)
            # Step 2 still completed even though step 1 errored in the worker!
            self.assertTrue((sess.attempt_dir / "0002_after_ok_before.png").is_file())

    def test_context_manager_close_flushes_without_write_summary(self) -> None:
        png = _make_rgb_png(24, 24)
        with tempfile.TemporaryDirectory() as tmp:
            store = PilotAuditStore(tmp)
            with store.start_attempt(
                attempt_id="20261219-180000_clos0001",
                started_at=1700000000.0,
                async_artifacts=True,
            ) as sess:
                sess.record_step(
                    bookmaker="FortunaSK",
                    state="PREPARE",
                    action="click_selection",
                    outcome="ok",
                    click_xy=(12, 12),
                    mark_click=True,
                    before_png=png,
                    dom_html="<div>Authorization: Bearer SECRET_BEARER_99</div>",
                )
                worker = sess._worker_thread
            self.assertTrue((sess.attempt_dir / "0001_click_selection_before.png").is_file())
            self.assertTrue((sess.attempt_dir / "0001_click_selection_marked.png").is_file())
            self.assertTrue((sess.attempt_dir / "0001_click_selection_dom.html").is_file())
            self.assertTrue((sess.attempt_dir / "timeline.jsonl").is_file())
            self.assertFalse((sess.attempt_dir / ".active.lock").exists())
            if worker is not None:
                self.assertFalse(worker.is_alive())
            dom_text = (sess.attempt_dir / "0001_click_selection_dom.html").read_text(encoding="utf-8")
            self.assertNotIn("SECRET_BEARER_99", dom_text)

    def test_invalid_png_rejected_sync_and_bytearray_snapshotted(self) -> None:
        png_mut = bytearray(_make_rgb_png(16, 16, (10, 20, 30)))
        expected = bytes(png_mut)
        with tempfile.TemporaryDirectory() as tmp:
            store = PilotAuditStore(tmp)
            sess = store.start_attempt(
                attempt_id="20261219-180000_snap0001",
                started_at=1700000000.0,
                async_artifacts=True,
            )
            with self.assertRaises(PilotValidationError):
                sess.record_step(
                    bookmaker="FortunaSK",
                    state="PREPARE",
                    action="bad",
                    outcome="ok",
                    before_png=b"not-a-png",
                )
            sess.record_step(
                bookmaker="FortunaSK",
                state="PREPARE",
                action="good",
                outcome="ok",
                before_png=png_mut,
            )
            png_mut[:] = b"\x00" * len(png_mut)
            sess.finalize({"mode": "DRY_RUN", "status": "DRY_RUN_COMPLETE", "started_at": 1700000000.0})
            saved = store.read_screenshot_bytes("20261219-180000_snap0001", "0001_good_before.png")
            self.assertEqual(saved, expected)


class TestSinglePassDomRedaction(unittest.TestCase):
    def test_dom_redaction_scrubs_all_secrets_in_single_pass(self) -> None:
        hex64 = "a1b2c3d4" * 8
        tg_tok = "123456:ABCdefghijklmnopqrstuvwx"
        raw_html = (
            "<html><head><meta name='csrf-token' content='META_CSRF_SECRET'></head><body>"
            "<input type='password' value='PW_SECRET_42'>"
            "<input name='csrf' value='INPUT_CSRF_SECRET'>"
            "<input name='stake' value='25'>"
            "<textarea name='token'>AREA_TOKEN_SECRET</textarea>"
            "<div data-api-token='DATA_TOKEN_SECRET'>Authorization: Basic dXNlcjpzZWNyZXQ==</div>"
            "<div>Bearer BEARER_SECRET_77</div>"
            "<div>Cookie: sid=COOKIE_SID_1; cf_clearance=CF_CLEAR_2</div>"
            "<div>cookie=alt=ALT_COOKIE_1; other=ALT_COOKIE_2</div>"
            "<div>{\"my_token_val\": \"JSON_SECRET_88\"}</div>"
            f"<div>https://api.telegram.org/bot{tg_tok}/sendMessage</div>"
            f"<div>{hex64}</div>"
            "<div>alice@example.com SK31 1200 0000 1987 4263 7541</div>"
            "</body></html>"
        )
        with tempfile.TemporaryDirectory() as tmp:
            store = PilotAuditStore(tmp)
            sess = store.start_attempt(
                attempt_id="20261219-180000_rdct0001",
                started_at=1700000000.0,
                async_artifacts=True,
            )
            with patch.object(pa, "sanitize_pilot_text", wraps=pa.sanitize_pilot_text) as spy_pilot_text:
                sess.record_step(
                    bookmaker="FortunaSK",
                    state="PREPARE",
                    action="open_match",
                    outcome="ok",
                    dom_html=raw_html,
                )
                sess.finalize({"mode": "DRY_RUN", "status": "DRY_RUN_COMPLETE", "started_at": 1700000000.0})
            # Ensure sanitize_pilot_text was never called on the full DOM HTML.
            for call in spy_pilot_text.call_args_list:
                self.assertNotIn("META_CSRF_SECRET", str(call.args))

            dom_text = (sess.attempt_dir / "0001_open_match_dom.html").read_text(encoding="utf-8")
            for canary in (
                "META_CSRF_SECRET",
                "PW_SECRET_42",
                "INPUT_CSRF_SECRET",
                "AREA_TOKEN_SECRET",
                "DATA_TOKEN_SECRET",
                "dXNlcjpzZWNyZXQ",
                "BEARER_SECRET_77",
                "COOKIE_SID_1",
                "CF_CLEAR_2",
                "ALT_COOKIE_1",
                "ALT_COOKIE_2",
                "JSON_SECRET_88",
                tg_tok,
                hex64,
                "alice@example.com",
                "1987 4263 7541",
            ):
                self.assertNotIn(canary, dom_text, f"Secret leaked in dom.html: {canary}")
            self.assertIn("value='25'", dom_text)

    def test_already_sanitized_skips_sanitize_dom_html(self) -> None:
        hex64 = "f0e1d2c3" * 8
        pre = f"<div>{hex64} {{\"my_token_val\": \"JSON_ONLY\"}} cookie=a=ONE; b=TWO</div>"
        with tempfile.TemporaryDirectory() as tmp:
            store = PilotAuditStore(tmp)
            sess = store.start_attempt(attempt_id="20261219-180000_alrd0001", started_at=1700000000.0)
            try:
                with patch.object(pa, "sanitize_dom_html", wraps=pa.sanitize_dom_html) as spy:
                    fname = sess.save_dom_snapshot(
                        step_seq=1,
                        action="open_match",
                        dom_html=pre,
                        already_sanitized=True,
                    )
                spy.assert_not_called()
                saved = (sess.attempt_dir / fname).read_text(encoding="utf-8")
                self.assertNotIn(hex64, saved)
                self.assertNotIn("JSON_ONLY", saved)
                self.assertNotIn("ONE", saved)
                self.assertNotIn("TWO", saved)
            finally:
                sess.close()

    def test_adapter_delegates_dom_sanitization_to_pilot_session(self) -> None:
        png = _make_rgb_png(8, 8)
        driver = _StubDriver(png)
        with tempfile.TemporaryDirectory() as tmp:
            store = PilotAuditStore(tmp)
            sess = store.start_attempt(
                attempt_id="20261219-180000_dlgt0001",
                started_at=1700000000.0,
                async_artifacts=True,
            )
            adapter = _StubAdapter(driver, audit=sess, minimal_prep_screenshots=True)
            with patch.object(audit_mod, "sanitize_dom_html", wraps=audit_mod.sanitize_dom_html) as base_spy:
                adapter._record_audit(
                    state="PREPARE",
                    action="open_match",
                    outcome="ok",
                    dom_snapshot="<div>Bearer LEAK_ME_12345</div>",
                )
                # No synchronous sanitize_dom_html inside base._record_audit!
                self.assertEqual(base_spy.call_count, 0)
            sess.finalize({"mode": "DRY_RUN", "status": "DRY_RUN_COMPLETE", "started_at": 1700000000.0})
            saved = (sess.attempt_dir / "0001_open_match_dom.html").read_text(encoding="utf-8")
            self.assertNotIn("LEAK_ME_12345", saved)


class TestMinimalPrepScreenshotsAndTightWaits(unittest.TestCase):
    def test_untrusted_audit_document_is_not_a_healthy_prep(self):
        adapter = _StubAdapter(_StubDriver(_make_rgb_png(16, 16)))
        health = adapter.check_session_health(state="PREPARE", record_audit=False)
        self.assertFalse(health.healthy)
        self.assertEqual(health.attention_reason, "unexpected_origin")

    def test_minimal_prep_screenshots_skips_only_healthy_prep_steps(self) -> None:
        png = _make_rgb_png(16, 16)
        with tempfile.TemporaryDirectory() as tmp:
            store = PilotAuditStore(tmp)
            driver = _StubDriver(png, url="http://localhost:8765/match/1")
            with store.start_attempt(
                attempt_id="20261219-180000_mpss0001",
                started_at=1700000000.0,
                async_artifacts=True,
            ) as sess:
                adapter = _StubAdapter(driver, audit=sess, minimal_prep_screenshots=True)

                # Successful PREPARE open_match, check_login, read_odds -> 0 screenshots, DOM kept.
                adapter._record_audit(state="PREPARE", action="open_match", outcome="ok", dom_snapshot="<div>open</div>")
                adapter._record_audit(state="PREPARE", action="check_login", outcome="ok", dom_snapshot="<div>in</div>")
                adapter._record_audit(state="PREPARE", action="read_odds", outcome="ok", dom_snapshot="<div>1.95</div>")
                self.assertEqual(driver.screenshot_calls, 0)

                # check_session_health healthy PREPARE -> 0 screenshots.
                clear_gate = base_mod.AccessGateVerdict(
                    blocked=False, kind=base_mod.AccessGateKind.NONE, reason="ok"
                )
                with patch.object(base_mod, "detect_access_gate", return_value=clear_gate), \
                     patch.object(adapter, "_detect_2fa_challenge", return_value=None), \
                     patch.object(adapter, "_detect_logged_out", return_value=None), \
                     patch.object(adapter, "_read_logged_in_and_balance", return_value=(True, 5000, "50 EUR", ".user")):
                    health = adapter.check_session_health(state="PREPARE", record_audit=True, audit=sess)
                    self.assertTrue(health.healthy)
                self.assertEqual(driver.screenshot_calls, 0)

                # Error/unhealthy/click/fill/halt/clear/LIVE steps MUST capture screenshots.
                adapter._record_audit(
                    state="PREPARE",
                    action="click_selection",
                    outcome="ok",
                    click_xy=(8, 8),
                    mark_click=True,
                    before_screenshot=png,
                    after_screenshot=png,
                )
                adapter._record_audit(
                    state="PREPARE",
                    action="fill_stake",
                    outcome="ok",
                    click_xy=(8, 8),
                    mark_click=True,
                    before_screenshot=png,
                    after_screenshot=png,
                )
                adapter._record_audit(state="PRE_SUBMIT", action="dry_run_halt", outcome="ok")
                adapter._record_audit(state="CLEANUP", action="clear_betslip", outcome="ok")
                adapter._record_audit(state="PREPARE", action="open_match", outcome="navigation_error", error="net_err")
                adapter._record_audit(state="PREPARE", action="read_odds", outcome="odds_check_failed")
                adapter._record_audit(state="PREPARE", action="check_login", outcome="logged_out", error="logout")
                adapter._record_audit(state="SUBMIT", action="submit_click", outcome="ok")
                self.assertEqual(driver.screenshot_calls, 6)

                detail_sum = sess.finalize({"mode": "DRY_RUN", "status": "DRY_RUN_COMPLETE", "started_at": 1700000000.0})
            detail = store.read_attempt("20261219-180000_mpss0001")
            by_seq = {r["step_seq"]: r for r in detail["timeline"]}
            for seq in (1, 2, 3, 4):
                self.assertIsNone(by_seq[seq]["after_screenshot"])
                self.assertIsNotNone(by_seq[seq]["dom_snapshot"])
            for seq in (5, 6):
                self.assertIsNotNone(by_seq[seq]["before_screenshot"])
                self.assertIsNotNone(by_seq[seq]["after_screenshot"])
                self.assertIsNotNone(by_seq[seq]["marked_screenshot"])
            for seq in (7, 8, 9, 10, 11, 12):
                self.assertIsNotNone(by_seq[seq]["after_screenshot"])
            self.assertEqual(detail_sum["screenshot_count"], 12)

    def test_minimal_prep_screenshots_false_captures_prep_steps(self) -> None:
        png = _make_rgb_png(8, 8)
        driver = _StubDriver(png)
        with tempfile.TemporaryDirectory() as tmp:
            store = PilotAuditStore(tmp)
            sess = store.start_attempt(attempt_id="20261219-180000_full0001", started_at=1700000000.0)
            adapter = _StubAdapter(driver, audit=sess, minimal_prep_screenshots=False)
            adapter._record_audit(state="PREPARE", action="open_match", outcome="ok")
            adapter._record_audit(state="PREPARE", action="check_login", outcome="ok")
            adapter._record_audit(state="PREPARE", action="read_odds", outcome="ok")
            self.assertEqual(driver.screenshot_calls, 3)
            sess.finalize({"mode": "DRY_RUN", "status": "DRY_RUN_COMPLETE", "started_at": 1700000000.0})

    def test_wait_for_empty_uses_30ms_poll_with_750ms_bound(self) -> None:
        driver = _StubDriver(_make_rgb_png(8, 8))
        adapter = _StubAdapter(driver)
        with patch.object(adapter, "_confirmed_empty", side_effect=[(False, "busy"), (False, "busy"), (True, "ok")]):
            ok, reason = adapter._wait_for_empty()
        self.assertTrue(ok)
        self.assertEqual(reason, "ok")
        self.assertEqual(driver.waits_ms, [30, 30])

        driver2 = _StubDriver(_make_rgb_png(8, 8))
        adapter2 = _StubAdapter(driver2)
        with patch.object(adapter2, "_confirmed_empty", return_value=(False, "still_full")):
            ok2, _ = adapter2._wait_for_empty()
        self.assertFalse(ok2)
        self.assertEqual(driver2.waits_ms, [30] * 25)
        self.assertEqual(sum(driver2.waits_ms), 750)

    def test_prepare_leg_post_fill_polls_immediately_and_bounds_retries(self) -> None:
        png = _make_rgb_png(8, 8)
        driver = _StubDriver(png)
        adapter = _StubAdapter(driver, minimal_prep_screenshots=True)
        stake_el = _StubElement(value="10", attrs={"name": "stake"})
        pick_el = _StubElement(text="Home 2.00", attrs={"data-event-id": "ev1", "data-market-id": "m1", "data-selection-id": "s1"})
        slip_el = _StubElement(text="Home 2.00")
        sub_el = _StubElement(text="Submit")

        class _Identity:
            event_id = "ev1"

        healthy = base_mod.SessionHealthResult(
            bookmaker="FortunaSK",
            status=base_mod.SessionHealthStatus.LOGGED_IN,
            logged_in=True,
            healthy=True,
            needs_attention=False,
            detail="ok",
            checked_at=1700000000.0,
            balance_minor=50000,
        )
        leg_info = {"live_odds": Decimal("2.00"), "suspended": False, "selection_text": "Home", "full_text": "Home 2.00"}
        no_cap = base_mod.StakeCapBanner(detected=False)

        with patch.object(adapter, "check_session_health", return_value=healthy), \
             patch.object(adapter, "_is_betslip_clean_empty", return_value=(True, "ok")), \
             patch.object(adapter, "_find_selection_candidates", return_value=("button[data-id='s1']", [pick_el])), \
             patch.object(adapter, "_read_candidate_odds", return_value=Decimal("2.00")), \
             patch.object(adapter, "_pick_matches_request", return_value=True), \
             patch.object(adapter, "_prepare_click_target", return_value=((10, 10), None)), \
             patch.object(adapter, "_betslip_leg_elements", return_value=[slip_el]), \
             patch.object(adapter, "_read_betslip_leg_info", return_value=leg_info), \
             patch.object(adapter, "_leg_identity", return_value=_Identity()), \
             patch.object(adapter, "_leg_labels_match", return_value=True), \
             patch.object(adapter, "_scan_stake_cap_banner", return_value=no_cap), \
             patch.object(adapter, "_locate_stake_input", return_value=("input[name='stake']", stake_el, None)), \
             patch.object(adapter, "_stake_field_matches", return_value=True), \
             patch.object(adapter, "_still_valid", return_value=True), \
             patch.object(adapter, "_same_leg", return_value=True), \
             patch.object(adapter, "_read_betslip_payout_cents", return_value=2000), \
             patch.object(adapter, "_locate_submit_button", return_value=("button.submit", sub_el, None)), \
             patch.object(adapter, "_final_slip_matches", return_value=True):
            res = adapter.prepare_leg(
                match_url="https://example.test/match/1",
                market="1X2",
                selection="Home",
                stake_eur=10,
                min_acceptable_odds=Decimal("1.90"),
                market_id="m1",
                selection_id="s1",
            )
        self.assertTrue(res.ready, res.reason)
        self.assertEqual(driver.waits_ms, [])

        # Delayed readback: matches on 2nd 25 ms retry.
        driver2 = _StubDriver(png)
        adapter2 = _StubAdapter(driver2, minimal_prep_screenshots=True)
        stake_el2 = _StubElement(value="", attrs={"name": "stake"})
        reads = {"n": 0}

        def _delayed_fill(val: str) -> None:
            del val
            stake_el2._value = ""

        def _delayed_read() -> str:
            reads["n"] += 1
            return "10" if reads["n"] >= 3 else ""

        stake_el2.fill = _delayed_fill  # type: ignore[method-assign]
        stake_el2.input_value = _delayed_read  # type: ignore[method-assign]
        with patch.object(adapter2, "check_session_health", return_value=healthy), \
             patch.object(adapter2, "_is_betslip_clean_empty", return_value=(True, "ok")), \
             patch.object(adapter2, "_find_selection_candidates", return_value=("button[data-id='s1']", [pick_el])), \
             patch.object(adapter2, "_read_candidate_odds", return_value=Decimal("2.00")), \
             patch.object(adapter2, "_pick_matches_request", return_value=True), \
             patch.object(adapter2, "_prepare_click_target", return_value=((10, 10), None)), \
             patch.object(adapter2, "_betslip_leg_elements", return_value=[slip_el]), \
             patch.object(adapter2, "_read_betslip_leg_info", return_value=leg_info), \
             patch.object(adapter2, "_leg_identity", return_value=_Identity()), \
             patch.object(adapter2, "_leg_labels_match", return_value=True), \
             patch.object(adapter2, "_scan_stake_cap_banner", return_value=no_cap), \
             patch.object(adapter2, "_locate_stake_input", return_value=("input[name='stake']", stake_el2, None)), \
             patch.object(adapter2, "_stake_field_matches", return_value=True), \
             patch.object(adapter2, "_still_valid", return_value=True), \
             patch.object(adapter2, "_same_leg", return_value=True), \
             patch.object(adapter2, "_read_betslip_payout_cents", return_value=2000), \
             patch.object(adapter2, "_locate_submit_button", return_value=("button.submit", sub_el, None)), \
             patch.object(adapter2, "_final_slip_matches", return_value=True):
            res2 = adapter2.prepare_leg(
                match_url="https://example.test/match/1",
                market="1X2",
                selection="Home",
                stake_eur=10,
                min_acceptable_odds=Decimal("1.90"),
                market_id="m1",
                selection_id="s1",
            )
        self.assertTrue(res2.ready, res2.reason)
        self.assertEqual(driver2.waits_ms, [25, 25])

    def test_prepare_leg_pre_pick_clear_polls_30ms_up_to_200ms(self) -> None:
        png = _make_rgb_png(8, 8)
        driver = _StubDriver(png)
        adapter = _StubAdapter(driver, minimal_prep_screenshots=True)
        clr_el = _StubElement(text="Clear")
        empty_seq = iter([(False, "has_leg"), (False, "still"), (True, "ok")])
        healthy = base_mod.SessionHealthResult(
            bookmaker="FortunaSK",
            status=base_mod.SessionHealthStatus.LOGGED_IN,
            logged_in=True,
            healthy=True,
            needs_attention=False,
            detail="ok",
            checked_at=1700000000.0,
            balance_minor=50000,
        )
        with patch.object(adapter, "check_session_health", return_value=healthy), \
             patch.object(adapter, "_is_betslip_clean_empty", side_effect=lambda: next(empty_seq)), \
             patch.object(adapter, "_query_visible", return_value=("button.clear", [clr_el])), \
             patch.object(adapter, "_prepare_click_target", return_value=((5, 5), None)), \
             patch.object(adapter, "_find_selection_candidates", return_value=("button", [])), \
             patch.object(adapter, "_is_selection_locked", return_value=False):
            res = adapter.prepare_leg(
                match_url="https://example.test/match/1",
                market="1X2",
                selection="Home",
                stake_eur=10,
                min_acceptable_odds=Decimal("1.90"),
                market_id="m1",
                selection_id="s1",
            )
        self.assertFalse(res.ready)
        self.assertEqual(res.status, base_mod.AdapterPrepareStatus.SELECTION_NOT_FOUND)
        self.assertEqual(driver.waits_ms, [30])


if __name__ == "__main__":
    unittest.main()
