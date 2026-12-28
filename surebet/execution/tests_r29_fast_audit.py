"""R29 Track C tests: minimal click/fill before-screenshots (4 -> 2 sync captures),
explicit marker_source handling, and pre-truncation residual DOM redaction.
"""
from __future__ import annotations

import struct
import tempfile
import unittest
import zlib
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from surebet.execution import pilot_audit as pa
from surebet.execution.adapters.base import (
    AdapterPrepareStatus,
    AdapterSubmitStatus,
    BrowserDriverError,
    NavigationResponse,
    PilotArmGuard,
)
from surebet.execution.adapters.driver import BoundingBox
from surebet.execution.adapters.fortuna import FortunaSKAdapter
from surebet.execution.adapters.tests_adapters import FakeElement, _build_fortuna_match_driver
from surebet.execution.audit import AuditRecorder, TRUNCATED_MARKER, read_attempt
from surebet.execution.pilot_audit import MAX_DOM_SNAPSHOT_BYTES, PNG_MAGIC, PilotAuditStore


def setUpModule() -> None:
    # These cases are about the rest of the LIVE path; tests_r36_submit covers the odds-change stop.
    unittest.enterModuleContext(patch.object(FortunaSKAdapter, "_odds_policy", lambda self: None))


def _make_rgb_png(width: int = 32, height: int = 32, rgb: tuple[int, int, int] = (20, 60, 180)) -> bytes:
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
    width = 0
    idat = bytearray()
    while pos + 12 <= len(png_bytes):
        length = struct.unpack(">I", png_bytes[pos : pos + 4])[0]
        ctype = png_bytes[pos + 4 : pos + 8]
        data = png_bytes[pos + 8 : pos + 8 + length]
        if ctype == b"IHDR":
            width = struct.unpack(">I", data[:4])[0]
        elif ctype == b"IDAT":
            idat.extend(data)
        elif ctype == b"IEND":
            break
        pos += 12 + length
    raw = zlib.decompress(bytes(idat))
    off = y * (1 + width * 3) + 1 + x * 3
    return (raw[off], raw[off + 1], raw[off + 2])


def _instrument_driver(drv, png_bytes: bytes) -> list[int]:
    calls: list[int] = []

    def _screenshot(*, full_page: bool = False) -> bytes:
        del full_page
        calls.append(len(calls) + 1)
        return png_bytes

    drv.screenshot = _screenshot
    return calls


def _prepare_fortuna(adapter: FortunaSKAdapter):
    return adapter.prepare_leg(
        match_url="https://www.ifortuna.sk/stavkovanie/futbal/slovan-trnav",
        market="Zápas",
        selection="Slovan",
        stake_eur=5,
        min_acceptable_odds=Decimal("2.10"),
        selection_id="ufo:opt:m1-k1-1",
        market_id="ufo:mkt:m1-k1",
        leg="LEG1",
    )


class TestFastVisualAuditPrepareLeg(unittest.TestCase):
    def test_pilot_session_minimal_cuts_before_pick_and_before_stake_with_after_red_rings(self) -> None:
        png = _make_rgb_png(48, 48)
        with tempfile.TemporaryDirectory() as tmp:
            store = PilotAuditStore(tmp)

            # Minimal mode: 2 PNG captures on happy prepare_leg (after_pick + after_stake only).
            drv_min, state_min = _build_fortuna_match_driver(odds="2.15")
            calls_min = _instrument_driver(drv_min, png)
            with store.start_attempt(
                attempt_id="20261219-193500_r29min01",
                started_at=1700000000.0,
                async_artifacts=True,
            ) as sess_min:
                adapter_min = FortunaSKAdapter(
                    drv_min,
                    audit=sess_min,
                    poll_interval_s=0.01,
                    minimal_prep_screenshots=True,
                )
                prep_min = _prepare_fortuna(adapter_min)
                self.assertTrue(prep_min.ready)
                self.assertEqual(prep_min.status, AdapterPrepareStatus.READY)
                self.assertEqual(len(calls_min), 2)
                self.assertEqual(state_min["selection_clicks"], 1)
                self.assertEqual(state_min["submit_clicks"], 0)

                # dry_run_halt and clear_prepared_leg MUST still capture PNG + red-ring proof.
                sub_min = adapter_min.submit_leg(prep_min, leg="LEG1")
                self.assertEqual(sub_min.status, AdapterSubmitStatus.DRY_RUN_HALT)
                self.assertEqual(state_min["submit_clicks"], 0)
                after_halt_calls = len(calls_min)
                self.assertGreater(after_halt_calls, 2)

                betslip_el = drv_min.elements['[data-test="betslip"]'][0]
                leg_el = betslip_el.children['[data-test="betslip-leg"]'][0]

                def _on_remove(_el: FakeElement) -> None:
                    betslip_el.children['[data-test="betslip-leg"]'] = []
                    drv_min.elements['[data-test="betslip-empty"]'] = [FakeElement(text="Tiket je prázdny")]

                rem_btn = FakeElement(
                    text="x",
                    attrs={"data-test": "betslip-leg-remove-button", "type": "button"},
                    bbox=BoundingBox(70, 30, 18, 18),
                    on_click=_on_remove,
                )
                leg_el.children['[data-test="betslip-leg-remove-button"],[data-test="betslip-leg-remove"]'] = [rem_btn]
                self.assertTrue(adapter_min.clear_prepared_leg(prep_min))
                self.assertGreater(len(calls_min), after_halt_calls)

                summary_min = sess_min.finalize(
                    {"mode": "DRY_RUN", "status": "DRY_RUN_COMPLETE", "started_at": 1700000000.0}
                )
            self.assertEqual(summary_min["audit_worker_errors"], [])
            detail_min = store.read_attempt("20261219-193500_r29min01")
            by_action_min = {r["action"]: r for r in detail_min["timeline"]}

            for act in ("click_selection", "fill_stake"):
                row = by_action_min[act]
                self.assertIsNone(row["before_screenshot"], act)
                self.assertIsNotNone(row["after_screenshot"], act)
                self.assertIsNotNone(row["marked_screenshot"], act)
                self.assertEqual(row["marker_source"], "after", act)
                marked = store.read_screenshot_bytes("20261219-193500_r29min01", row["marked_screenshot"])
                after = store.read_screenshot_bytes("20261219-193500_r29min01", row["after_screenshot"])
                self.assertTrue(marked.startswith(PNG_MAGIC))
                self.assertNotEqual(marked, after)
                cx = max(0, min(47, row["click_xy"]["x"]))
                cy = max(0, min(47, row["click_xy"]["y"]))
                self.assertEqual(_decode_rgb_pixel(marked, cx, cy), (255, 32, 32))

            halt_row = by_action_min["dry_run_halt"]
            self.assertIsNotNone(halt_row["before_screenshot"])
            self.assertIsNotNone(halt_row["marked_screenshot"])
            self.assertEqual(halt_row["marker_source"], "before")

            clear_row = by_action_min["clear_betslip"]
            self.assertIsNotNone(clear_row["after_screenshot"])

            # Legacy mode (minimal_prep_screenshots=False): unchanged full screenshots + before markers.
            drv_full, _ = _build_fortuna_match_driver(odds="2.15")
            calls_full = _instrument_driver(drv_full, png)
            with store.start_attempt(
                attempt_id="20261219-193500_r29ful01",
                started_at=1700000000.0,
                async_artifacts=True,
            ) as sess_full:
                adapter_full = FortunaSKAdapter(
                    drv_full,
                    audit=sess_full,
                    poll_interval_s=0.01,
                    minimal_prep_screenshots=False,
                )
                prep_full = _prepare_fortuna(adapter_full)
                self.assertTrue(prep_full.ready)
                # Legacy PilotAuditSession captures open_match, check_login, before/after pick, read_odds, before/after stake = 7.
                self.assertEqual(len(calls_full), 7)
                sess_full.finalize({"mode": "DRY_RUN", "status": "DRY_RUN_COMPLETE", "started_at": 1700000000.0})
            detail_full = store.read_attempt("20261219-193500_r29ful01")
            by_action_full = {r["action"]: r for r in detail_full["timeline"]}
            for act in ("click_selection", "fill_stake"):
                row = by_action_full[act]
                self.assertIsNotNone(row["before_screenshot"], act)
                self.assertIsNotNone(row["after_screenshot"], act)
                self.assertIsNotNone(row["marked_screenshot"], act)
                self.assertEqual(row["marker_source"], "before", act)

    def test_audit_recorder_minimal_vs_legacy_screenshot_delta_is_four_with_two_before_cuts(self) -> None:
        png = _make_rgb_png(48, 48)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "audit"
            drv_min, _ = _build_fortuna_match_driver(odds="2.15")
            calls_min = _instrument_driver(drv_min, png)
            with AuditRecorder(audit_root=root, bookmaker="FortunaSK", dry_run=True) as rec_min:
                adapter_min = FortunaSKAdapter(
                    drv_min,
                    audit=rec_min,
                    poll_interval_s=0.01,
                    minimal_prep_screenshots=True,
                )
                self.assertTrue(_prepare_fortuna(adapter_min).ready)
                bundle_min = read_attempt(rec_min.attempt_dir)

            drv_full, _ = _build_fortuna_match_driver(odds="2.15")
            calls_full = _instrument_driver(drv_full, png)
            with AuditRecorder(audit_root=root, bookmaker="FortunaSK", dry_run=True) as rec_full:
                adapter_full = FortunaSKAdapter(
                    drv_full,
                    audit=rec_full,
                    poll_interval_s=0.01,
                    minimal_prep_screenshots=False,
                )
                self.assertTrue(_prepare_fortuna(adapter_full).ready)
                bundle_full = read_attempt(rec_full.attempt_dir)

            self.assertEqual(len(calls_min), 2)
            self.assertEqual(len(calls_full), 6)
            min_by = {s["action"]: s for s in bundle_min.steps}
            full_by = {s["action"]: s for s in bundle_full.steps}
            for act in ("click_selection", "fill_stake"):
                self.assertIsNone(min_by[act]["before_screenshot"])
                self.assertIsNotNone(min_by[act]["after_screenshot"])
                self.assertIsNotNone(min_by[act]["marked_screenshot"])
                after_bytes = (rec_min.attempt_dir / min_by[act]["after_screenshot"]).read_bytes()
                marked_bytes = (rec_min.attempt_dir / min_by[act]["marked_screenshot"]).read_bytes()
                self.assertTrue(marked_bytes.startswith(PNG_MAGIC))
                self.assertNotEqual(marked_bytes, after_bytes)
                self.assertIsNotNone(full_by[act]["before_screenshot"])
                self.assertIsNotNone(full_by[act]["after_screenshot"])
                self.assertIsNotNone(full_by[act]["marked_screenshot"])

    def test_minimal_mode_keeps_error_unhealthy_and_live_submit_screenshots(self) -> None:
        png = _make_rgb_png(32, 32)
        with tempfile.TemporaryDirectory() as tmp:
            store = PilotAuditStore(tmp)

            # 1. Navigation error still captures PNG.
            drv_nav, _ = _build_fortuna_match_driver()
            calls_nav = _instrument_driver(drv_nav, png)
            drv_nav.goto = lambda url: NavigationResponse(url=url, status=502, error_text="bad_gateway")
            with store.start_attempt(
                attempt_id="20261219-193500_r29err01",
                started_at=1700000000.0,
                async_artifacts=True,
            ) as sess:
                adapter = FortunaSKAdapter(drv_nav, audit=sess, poll_interval_s=0.01, minimal_prep_screenshots=True)
                res = _prepare_fortuna(adapter)
                self.assertEqual(res.status, AdapterPrepareStatus.NAVIGATION_ERROR)
                self.assertGreaterEqual(len(calls_nav), 1)
                sess.finalize({"mode": "DRY_RUN", "status": "ABORTED", "started_at": 1700000000.0})
            det_nav = store.read_attempt("20261219-193500_r29err01")
            self.assertIsNotNone(det_nav["timeline"][0]["after_screenshot"])

            # 2. click_selection driver error still captures after_screenshot even with before=None.
            drv_clk, _ = _build_fortuna_match_driver()
            calls_clk = _instrument_driver(drv_clk, png)
            orig_query = drv_clk.query_all

            def _failing_query(sel: str):
                els = orig_query(sel)
                if "odds-button" in sel:
                    for el in els:
                        def _boom(timeout_ms=None):
                            del timeout_ms
                            raise BrowserDriverError("click_timeout")
                        el.click = _boom
                return els

            drv_clk.query_all = _failing_query
            with store.start_attempt(
                attempt_id="20261219-193500_r29err02",
                started_at=1700000000.0,
                async_artifacts=True,
            ) as sess:
                adapter = FortunaSKAdapter(drv_clk, audit=sess, poll_interval_s=0.01, minimal_prep_screenshots=True)
                res = _prepare_fortuna(adapter)
                self.assertEqual(res.status, AdapterPrepareStatus.SELECTION_NOT_FOUND)
                self.assertEqual(len(calls_clk), 1)
                sess.finalize({"mode": "DRY_RUN", "status": "ABORTED", "started_at": 1700000000.0})
            det_clk = store.read_attempt("20261219-193500_r29err02")
            clk_row = [r for r in det_clk["timeline"] if r["action"] == "click_selection"][0]
            self.assertIsNone(clk_row["before_screenshot"])
            self.assertIsNotNone(clk_row["after_screenshot"])

            # 3. LIVE submit_leg still captures pre-submit before_screenshot + marked_screenshot + post-submit proof.
            drv_live, state_live = _build_fortuna_match_driver(odds="2.15")
            calls_live = _instrument_driver(drv_live, png)
            guard = PilotArmGuard.armed(
                arm_token="pilot-arm-r29",
                max_stake_eur=15,
                env={"PHASE_B_LIVE_EXECUTION": "1"},
            )
            with store.start_attempt(
                attempt_id="20261219-193500_r29liv01",
                started_at=1700000000.0,
                async_artifacts=True,
            ) as sess:
                adapter = FortunaSKAdapter(
                    drv_live,
                    audit=sess,
                    pilot_guard=guard,
                    poll_interval_s=0.01,
                    minimal_prep_screenshots=True,
                )
                prep = _prepare_fortuna(adapter)
                self.assertTrue(prep.ready)
                self.assertEqual(len(calls_live), 2)
                adapter.receipt_binding_verified = True
                sub = adapter.submit_leg(prep, dry_run=False, leg="LEG1")
                self.assertEqual(sub.status, AdapterSubmitStatus.ACCEPTED)
                self.assertEqual(state_live["submit_clicks"], 1)
                self.assertGreater(len(calls_live), 2)
                sess.finalize({"mode": "LIVE", "status": "HEDGED", "started_at": 1700000000.0})
            det_live = store.read_attempt("20261219-193500_r29liv01")
            sub_row = [r for r in det_live["timeline"] if r["action"] == "submit_click"][0]
            self.assertIsNotNone(sub_row["before_screenshot"])
            self.assertIsNotNone(sub_row["after_screenshot"])
            self.assertIsNotNone(sub_row["marked_screenshot"])

    def test_record_audit_marker_source_validation_and_fallbacks(self) -> None:
        png_before = _make_rgb_png(16, 16, (10, 20, 200))
        png_after = _make_rgb_png(16, 16, (20, 200, 10))
        drv, _ = _build_fortuna_match_driver()
        _instrument_driver(drv, png_after)
        adapter = FortunaSKAdapter(drv, minimal_prep_screenshots=True)

        captured: list[dict] = []

        class _NativeStub:
            def record_step(self, *, before_png=None, after_png=None, mark_click=False, marker_source="before", **kw):
                captured.append(
                    {
                        "before_png": before_png,
                        "after_png": after_png,
                        "mark_click": mark_click,
                        "marker_source": marker_source,
                        **kw,
                    }
                )
                return len(captured)

        stub = _NativeStub()
        # Explicit after preferred even if before exists.
        adapter._record_audit(
            audit=stub,
            state="PREPARE",
            action="click_selection",
            click_xy=(4, 4),
            mark_click=True,
            marker_source="after",
            before_screenshot=png_before,
            after_screenshot=png_after,
        )
        # Fallback to after when marker_source="before" but before_screenshot is None.
        adapter._record_audit(
            audit=stub,
            state="PREPARE",
            action="click_selection",
            click_xy=(4, 4),
            mark_click=True,
            marker_source="before",
            before_screenshot=None,
            after_screenshot=png_after,
        )
        # Fallback to before when marker_source="after" but after_screenshot is None.
        adapter._record_audit(
            audit=stub,
            state="PREPARE",
            action="click_selection",
            click_xy=(4, 4),
            mark_click=True,
            marker_source="after",
            before_screenshot=png_before,
            after_screenshot=None,
        )
        self.assertEqual([c["marker_source"] for c in captured], ["after", "after", "before"])

        with self.assertRaises(ValueError):
            adapter._record_audit(
                audit=stub,
                state="PREPARE",
                action="click_selection",
                marker_source="middle",
            )


class TestSanitizeDomResidualBeforeTruncation(unittest.TestCase):
    def test_residual_secrets_straddling_truncation_boundary_leave_no_prefix(self) -> None:
        cut = MAX_DOM_SNAPSHOT_BYTES - len(TRUNCATED_MARKER.encode("utf-8"))
        tg_tok = "987654321:ABCDEFGHIJKLMNOPQRSTUVWXYZ123456"
        tg_url = f"https://api.telegram.org/bot{tg_tok}/sendMessage"
        json_secret_val = "ULTRA_SECRET_JSON_VALUE_9876543210ABCDEF"
        json_kv = f'{{"my_token_val":"{json_secret_val}"}}'
        hex64 = "deadbeef01234567" * 4

        cases = [
            ("tg_api_url", tg_url, tg_tok[:8]),
            ("tg_bot_token", tg_tok, tg_tok[:12]),
            ("json_secret_kv", json_kv, json_secret_val[:8]),
            ("hex64_key", hex64, hex64[:12]),
        ]
        for label, secret_text, prefix in cases:
            with self.subTest(label=label):
                # Position the secret so the truncation cut lands right inside it.
                prefix_offset = len(secret_text) // 2
                if label == "tg_api_url":
                    prefix_offset = len("https://api.telegram.org/bot") + 6
                elif label == "json_secret_kv":
                    prefix_offset = len('{"my_token_val":"') + 6
                pad_len = cut - prefix_offset
                raw_html = (" " * pad_len) + secret_text + (" " * 200)
                self.assertGreater(len(raw_html.encode("utf-8")), MAX_DOM_SNAPSHOT_BYTES)
                sanitized_bytes = pa._sanitize_dom_html_once(raw_html, already_sanitized=False)
                self.assertLessEqual(len(sanitized_bytes), MAX_DOM_SNAPSHOT_BYTES)
                sanitized_text = sanitized_bytes.decode("utf-8")
                self.assertNotIn(prefix, sanitized_text, f"{label} leaked truncated prefix")


class TestDeferredPurePythonRedRing(unittest.TestCase):
    def test_deferred_red_ring_written_on_flush_without_pillow(self) -> None:
        png = _make_rgb_png(16, 16)
        with tempfile.TemporaryDirectory(prefix="r32b_defer_ring_") as td:
            sess = pa.AuditAttemptSession(Path(td), "r32b-defer-01", started_at=1797000000.0, async_artifacts=True)
            sess.record_step(
                bookmaker="Tipos",
                state="PREPARE",
                action="click_selection",
                outcome="ok",
                click_xy=(8, 8),
                after_screenshot=png,
                mark_click=True,
                marker_source="after",
                ts=1797000001.0,
            )
            # Drain worker queue before flush drains deferred red rings (verify deferred path used).
            with sess._worker_cond:
                while sess._in_flight > 0:
                    sess._worker_cond.wait(timeout=2.0)
            self.assertEqual(len(sess._deferred_red_rings), 1)
            self.assertFalse((sess.attempt_dir / "0001_click_selection_marked.png").exists())
            flushed = sess.flush_artifacts(timeout_s=5.0)
            self.assertTrue(flushed)
            self.assertEqual(sess.audit_worker_errors, ())
            marked = sess.attempt_dir / "0001_click_selection_marked.png"
            self.assertTrue(marked.is_file())
            self.assertTrue(marked.read_bytes().startswith(pa.PNG_MAGIC))
            self.assertIn("0001_click_selection_marked.png", sess.screenshots)
            sess.close()


if __name__ == "__main__":
    unittest.main()
