"""Exhaustive offline unit tests for surebet.execution.audit (forensic audit trail recorder)."""
from __future__ import annotations

import io
import json
import os
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import zlib
from decimal import Decimal
from pathlib import Path
from unittest import mock

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import surebet.execution.audit as audit_mod
from surebet.execution.audit import (
    AUDIT_SCHEMA_VERSION,
    AttemptStatus,
    AuditAction,
    AuditError,
    AuditImageError,
    AuditPathSafetyError,
    AuditRecorder,
    DEFAULT_AUDIT_ROOT,
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_MAX_DOM_BYTES,
    DEFAULT_MAX_TOTAL_BYTES,
    DIR_MODE,
    FILE_MODE,
    HAS_PILLOW,
    InvalidAttemptIdError,
    InvalidAuditActionError,
    MAX_PNG_FILE_BYTES,
    SAFE_ATTEMPT_ID_RE,
    SAFE_DOM_FILENAME_RE,
    SAFE_PNG_FILENAME_RE,
    VALID_AUDIT_ACTIONS,
    decode_png_bytes,
    encode_png_bytes,
    find_attempt_dir,
    is_attempt_active,
    list_attempts,
    prune_audit_root,
    read_attempt,
    render_click_marker_png,
    resolve_artifact_path,
    sanitize_audit_meta,
    sanitize_audit_text,
    sanitize_dom_html,
    validate_artifact_filename,
    validate_attempt_id,
    validate_audit_action,
)
from surebet.execution.journal import ExecutionState


def _make_solid_png(
    width: int = 80,
    height: int = 60,
    rgba: tuple[int, int, int, int] = (230, 235, 240, 255),
    *,
    channels: int = 4,
) -> bytes:
    if channels == 3:
        px = bytearray(rgba[:3] * (width * height))
    else:
        px = bytearray(rgba * (width * height))
    return encode_png_bytes(width, height, px, channels=channels)


def _make_filtered_png(
    width: int,
    height: int,
    *,
    color_type: int,
    filter_type: int,
) -> tuple[bytes, list[tuple[int, int, int]]]:
    """Build a valid 8-bit PNG with an explicit scanline filter (0..4) and color type (0/2/3/4/6)."""
    palette = bytes([10, 20, 30, 40, 120, 200, 180, 190, 210, 50, 90, 130])
    trns = bytes([255, 220, 180, 255])

    bpp_map = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
    bpp = bpp_map[color_type]
    stride = width * bpp

    # Generate deterministic pixel rows + expected RGB reference.
    rows: list[bytearray] = []
    expected_rgb: list[tuple[int, int, int]] = []
    for y in range(height):
        row = bytearray(stride)
        for x in range(width):
            r = (x * 7 + y * 13 + 30) & 0xFF
            g = (x * 11 + y * 5 + 60) & 0xFF
            b = (x * 3 + y * 17 + 90) & 0xFF
            if color_type == 0:
                row[x] = r
                expected_rgb.append((r, r, r))
            elif color_type == 2:
                row[x * 3 : x * 3 + 3] = bytes((r, g, b))
                expected_rgb.append((r, g, b))
            elif color_type == 3:
                idx = (x + y) % 4
                row[x] = idx
                expected_rgb.append((palette[idx * 3], palette[idx * 3 + 1], palette[idx * 3 + 2]))
            elif color_type == 4:
                row[x * 2] = r
                row[x * 2 + 1] = 240
                expected_rgb.append((r, r, r))
            elif color_type == 6:
                row[x * 4 : x * 4 + 4] = bytes((r, g, b, 255))
                expected_rgb.append((r, g, b))
        rows.append(row)

    # Apply the chosen PNG scanline filter.
    def _paeth(a: int, b: int, c: int) -> int:
        p = a + b - c
        pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
        if pa <= pb and pa <= pc:
            return a
        return b if pb <= pc else c

    raw = bytearray()
    prev = bytearray(stride)
    for row in rows:
        raw.append(filter_type)
        for i in range(stride):
            xval = row[i]
            a = row[i - bpp] if i >= bpp else 0
            b = prev[i]
            c = prev[i - bpp] if i >= bpp else 0
            if filter_type == 0:
                fval = xval
            elif filter_type == 1:
                fval = (xval - a) & 0xFF
            elif filter_type == 2:
                fval = (xval - b) & 0xFF
            elif filter_type == 3:
                fval = (xval - ((a + b) >> 1)) & 0xFF
            elif filter_type == 4:
                fval = (xval - _paeth(a, b, c)) & 0xFF
            else:
                raise ValueError(filter_type)
            raw.append(fval)
        prev = row

    def _chunk(ctype: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(payload, zlib.crc32(ctype)) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    parts = [b"\x89PNG\r\n\x1a\n", _chunk(b"IHDR", ihdr)]
    if color_type == 3:
        parts.append(_chunk(b"PLTE", palette))
        parts.append(_chunk(b"tRNS", trns))
    parts.append(_chunk(b"IDAT", zlib.compress(bytes(raw))))
    parts.append(_chunk(b"IEND", b""))
    return b"".join(parts), expected_rgb


def _get_pixel_rgb(png_bytes: bytes, x: int, y: int) -> tuple[int, int, int]:
    w, h, ch, px = decode_png_bytes(png_bytes)
    assert 0 <= x < w and 0 <= y < h
    off = (y * w + x) * ch
    return (px[off], px[off + 1], px[off + 2])


def _count_red_pixels(png_bytes: bytes) -> int:
    w, h, ch, px = decode_png_bytes(png_bytes)
    count = 0
    for i in range(0, w * h * ch, ch):
        if px[i] >= 240 and px[i + 1] <= 20 and px[i + 2] <= 20:
            count += 1
    return count


class TestPermissionsAndLayout(unittest.TestCase):
    def test_defaults_and_constants(self) -> None:
        self.assertEqual(DEFAULT_AUDIT_ROOT, Path("/var/lib/surebet-phase-b/audit"))
        self.assertEqual(DEFAULT_MAX_ATTEMPTS, 200)
        self.assertEqual(DEFAULT_MAX_TOTAL_BYTES, 500 * 1024 * 1024)
        self.assertEqual(DEFAULT_MAX_DOM_BYTES, 512 * 1024)
        self.assertEqual(MAX_PNG_FILE_BYTES, 8 * 1024 * 1024)
        self.assertEqual(DIR_MODE, 0o700)
        self.assertEqual(FILE_MODE, 0o600)
        self.assertEqual(AUDIT_SCHEMA_VERSION, 1)

    def test_permissions_0700_dirs_and_0600_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "audit_root"
            # Pre-create with overly permissive mode 0o755 to verify tightening to 0o700.
            root.mkdir(mode=0o755)
            os.chmod(root, 0o755)

            png = _make_solid_png(64, 48)
            rec = AuditRecorder(
                audit_root=root,
                attempt_id="att_perm_01",
                bookmaker="FortunaSK",
                match="Slovan Bratislava vs Spartak Trnava",
                sport="football",
                market="1X2",
                roi_pct=Decimal("3.45"),
                dry_run=True,
                total_stake_eur=Decimal("10.00"),
                guaranteed_net_profit_cents=35,
                created_at=1797463800.0,  # 2026-12-16T23:30:00Z -> 2026-12-17 in Europe/Bratislava (UTC+1)
            )
            # Active lock exists while open and must be 0o600.
            lock_file = rec.attempt_dir / ".active.lock"
            self.assertTrue(lock_file.is_file())
            self.assertEqual(stat.S_IMODE(os.lstat(lock_file).st_mode), 0o600)

            step = rec.record_step(
                action=AuditAction.CLICK_SELECTION,
                state=ExecutionState.LEG1_SUBMITTING,
                leg=1,
                selector="button.odds-1",
                frame_url="https://www.ifortuna.sk/match/123",
                element_text="Slovan 2.15",
                click_xy=(32, 24),
                expected_odds=Decimal("2.15"),
                observed_odds=Decimal("2.15"),
                stake_eur=Decimal("10.00"),
                ticket_id="FT-2026-0001",
                outcome="ok",
                before_png=png,
                after_png=png,
                dom_html="<div class='betslip'>Stake 10 EUR</div>",
                ts=1797463801.250,
            )
            summary = rec.finish(
                status=AttemptStatus.DRY_RUN_COMPLETE,
                finished_at=1797463802.500,
            )

            self.assertFalse(lock_file.exists())
            self.assertEqual(stat.S_IMODE(os.lstat(root).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.lstat(rec.attempt_dir).st_mode), 0o700)

            expected_files = [
                "attempt.json",
                "timeline.jsonl",
                step.before_screenshot,
                step.after_screenshot,
                step.marked_screenshot,
                step.dom_snapshot,
            ]
            for fname in expected_files:
                assert fname is not None
                fpath = rec.attempt_dir / fname
                self.assertTrue(fpath.is_file(), f"Missing {fname}")
                self.assertEqual(
                    stat.S_IMODE(os.lstat(fpath).st_mode),
                    0o600,
                    f"Wrong mode on {fname}",
                )

            # Locked #16 naming invariants.
            self.assertEqual(rec.attempt_id, rec.attempt_dir.name)
            self.assertEqual(summary.attempt_id, rec.attempt_dir.name)
            self.assertRegex(summary.attempt_id, SAFE_ATTEMPT_ID_RE)
            self.assertRegex(step.before_screenshot or "", SAFE_PNG_FILENAME_RE)
            self.assertRegex(step.after_screenshot or "", SAFE_PNG_FILENAME_RE)
            self.assertRegex(step.marked_screenshot or "", SAFE_PNG_FILENAME_RE)
            self.assertRegex(step.dom_snapshot or "", SAFE_DOM_FILENAME_RE)

            # Locked #16 + #42 attempt.json fields + Europe/Bratislava timezone check.
            attempt_json = json.loads((rec.attempt_dir / "attempt.json").read_text(encoding="utf-8"))
            self.assertEqual(attempt_json["attempt_id"], rec.attempt_dir.name)
            self.assertIsInstance(attempt_json["started_at"], float)
            self.assertAlmostEqual(attempt_json["started_at"], 1797463800.0, places=3)
            self.assertIsInstance(attempt_json["finished_at"], float)
            self.assertAlmostEqual(attempt_json["finished_at"], 1797463802.5, places=3)
            self.assertEqual(attempt_json["started_at_utc"], "2026-12-16T23:30:00.000000Z")
            self.assertEqual(attempt_json["finished_at_utc"], "2026-12-16T23:30:02.500000Z")
            self.assertEqual(attempt_json["date_bratislava"], "2026-12-17")
            self.assertEqual(attempt_json["mode"], "DRY_RUN")
            self.assertTrue(attempt_json["dry_run"])
            self.assertEqual(attempt_json["status"], "DRY_RUN_COMPLETE")
            self.assertEqual(attempt_json["duration_ms"], 2500)
            self.assertEqual(attempt_json["match"], "Slovan Bratislava vs Spartak Trnava")
            self.assertEqual(attempt_json["sport"], "football")
            self.assertEqual(attempt_json["market"], "1X2")
            self.assertEqual(attempt_json["roi_pct"], "3.45")
            self.assertEqual(attempt_json["total_stake_eur"], "10.00")
            self.assertEqual(attempt_json["total_stake_cents"], 1000)
            self.assertEqual(attempt_json["guaranteed_net_profit_cents"], 35)
            self.assertEqual(attempt_json["guaranteed_net_profit_eur"], "0.35")
            self.assertEqual(attempt_json["leg1"]["ticket_id"], "FT-2026-0001")
            self.assertEqual(attempt_json["leg1_ticket_id"], "FT-2026-0001")
            self.assertEqual(attempt_json["step_count"], 1)
            self.assertEqual(attempt_json["screenshot_count"], 3)
            self.assertFalse(attempt_json["unverified_pilot_override"])
            self.assertEqual(attempt_json["unverified_override_reasons"], [])

    def test_already_timestamped_attempt_id_not_double_prefixed_and_collision_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fixed_id = "20261216-120000_deadbeef"
            rec = AuditRecorder(audit_root=td, attempt_id=fixed_id)
            self.assertEqual(rec.attempt_id, fixed_id)
            self.assertEqual(rec.attempt_dir.name, fixed_id)
            rec.finish()

            # Reusing the exact same directory name must fail closed.
            with self.assertRaises(AuditPathSafetyError):
                AuditRecorder(audit_root=td, attempt_id=fixed_id)

    def test_auto_generated_attempt_id_format(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with AuditRecorder(audit_root=td, created_at=1797420000.0) as rec:
                self.assertRegex(rec.attempt_id, r"^\d{8}-\d{6}_[0-9a-f]{8}$")
                self.assertEqual(rec.attempt_id, rec.attempt_dir.name)


class TestActionsAndTimeline(unittest.TestCase):
    def test_zero_storno_click_neither_sets_nor_clears_a_trigger(self) -> None:
        with tempfile.TemporaryDirectory() as td, AuditRecorder(audit_root=td, dry_run=False) as rec:
            blocked = {"zero_storno_click": True, "hit_target": "blocked"}
            rec.record_step(action="storno_click", ticket_id="FT-1", outcome="hit_target_blocked", meta=blocked)
            summary = read_attempt(rec.attempt_dir).summary.storno
            self.assertIs(summary["triggered"], False)
            self.assertEqual((summary["ticket_id"], summary["status"]), ("FT-1", "hit_target_blocked"))

            rec.record_step(action="storno_click", ticket_id="FT-1", outcome="clicked")
            self.assertIs(read_attempt(rec.attempt_dir).summary.storno["triggered"], True)
            rec.record_step(action="storno_click", ticket_id="FT-1", outcome="hit_target_blocked", meta=blocked)
            audit = read_attempt(rec.attempt_dir)
            self.assertEqual([s["outcome"] for s in audit.steps], ["hit_target_blocked", "clicked", "hit_target_blocked"])
            self.assertIs(audit.summary.storno["triggered"], True)
            self.assertIs(audit.summary.storno["dual_proof_confirmed"], False)

    def test_enum_str_returns_value_on_python_311_plus(self) -> None:
        # [P0-4] Python 3.11+ str(Enum) must return exact .value, never 'ClassName.MEMBER'.
        for action in AuditAction:
            self.assertEqual(str(action), action.value)
            self.assertEqual(f"{action}", action.value)
        for status in AttemptStatus:
            self.assertEqual(str(status), status.value)
            self.assertEqual(f"{status}", status.value)

    def test_all_valid_actions_and_exact_timeline_schema(self) -> None:
        expected_actions = [
            "open_match",
            "check_login",
            "read_odds",
            "click_selection",
            "fill_stake",
            "pre_submit_check",
            "submit_click",
            "read_receipt",
            "open_tickets",
            "storno_click",
            "storno_confirm",
            "dry_run_halt",
            "clear_betslip",
            "dismiss_overlay",
            "error",
        ]
        self.assertEqual(set(expected_actions), VALID_AUDIT_ACTIONS)

        with tempfile.TemporaryDirectory() as td:
            t0 = 1797420000.0
            rec = AuditRecorder(
                audit_root=td,
                attempt_id="all_actions",
                bookmaker="fortuna",
                mode="LIVE",
                created_at=t0,
            )
            for idx, act in enumerate(expected_actions, start=1):
                xy_input = (
                    (10 + idx, 20 + idx)
                    if idx % 3 == 0
                    else ([30 + idx, 40 + idx] if idx % 3 == 1 else {"x": 50 + idx, "y": 60 + idx})
                )
                step = rec.record_step(
                    action=act if idx % 2 == 0 else AuditAction(act),
                    state="LEG1_SUBMITTING" if idx <= 8 else "STORNO_SUBMITTING",
                    bookmaker="FortunaSK" if idx <= 6 else ("NikeSK" if idx <= 8 else "FortunaSK"),
                    leg=1 if idx <= 6 else (2 if idx <= 8 else 1),
                    selector=f".sel-{idx}",
                    frame_url=f"https://example.test/step/{idx}",
                    element_text=f"Step {idx}",
                    click_xy=xy_input,
                    expected_odds=Decimal("2.10"),
                    observed_odds=Decimal("2.12"),
                    stake_cents=1500,
                    ticket_id=f"TKT-{idx:04d}" if act in ("read_receipt", "storno_confirm") else None,
                    outcome="ok",
                    error_code="ERR_TEST" if act == "error" else None,
                    error="sample error" if act == "error" else None,
                    meta={"dual_proof_confirmed": True} if act == "storno_confirm" else {"idx": idx},
                    ts=t0 + idx * 0.5,
                )
                self.assertEqual(step.step_seq, idx)
                self.assertEqual(step.elapsed_ms, idx * 500)
                self.assertTrue(step.ts_utc.endswith("Z"))
                self.assertIsInstance(step.click_xy, dict)
                assert step.click_xy is not None
                self.assertEqual(set(step.click_xy.keys()), {"x", "y"})

            summary = rec.finish(status=AttemptStatus.STORNO_CONFIRMED, finished_at=t0 + 10.0)
            self.assertEqual(summary.mode, "LIVE")
            self.assertFalse(summary.dry_run)
            self.assertEqual(summary.status, "STORNO_CONFIRMED")
            self.assertTrue(summary.storno["triggered"])
            self.assertTrue(summary.storno["dual_proof_confirmed"])
            self.assertEqual(summary.storno["ticket_id"], "TKT-0011")

            lines = rec.timeline_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), len(expected_actions))
            required_keys = {
                "step_seq",
                "ts_utc",
                "elapsed_ms",
                "bookmaker",
                "leg",
                "state",
                "action",
                "selector",
                "frame_url",
                "element_text",
                "click_xy",
                "expected_odds",
                "observed_odds",
                "stake_cents",
                "stake_eur",
                "ticket_id",
                "outcome",
                "error_code",
                "error",
                "before_screenshot",
                "after_screenshot",
                "marked_screenshot",
                "dom_snapshot",
                "meta",
            }
            for seq, line in enumerate(lines, start=1):
                obj = json.loads(line)
                self.assertEqual(set(obj.keys()), required_keys)
                self.assertEqual(obj["step_seq"], seq)
                self.assertEqual(obj["stake_cents"], 1500)
                self.assertEqual(obj["stake_eur"], "15.00")

    def test_invalid_actions_rejected_fail_closed(self) -> None:
        bad_actions: list[object] = [
            "",
            "   ",
            "OPEN_MATCH",
            " open_match",
            "click",
            "submit",
            "unknown_step",
            "open_match;rm -rf /",
            None,
            42,
            ["open_match"],
        ]
        for bad in bad_actions:
            with self.assertRaises((InvalidAuditActionError, ValueError)):
                validate_audit_action(bad)  # type: ignore[arg-type]

        with tempfile.TemporaryDirectory() as td:
            with AuditRecorder(audit_root=td) as rec:
                with self.assertRaises(InvalidAuditActionError):
                    rec.record_step(action="not_a_real_action")
                self.assertEqual(rec.step_count, 0)

    def test_invalid_click_xy_and_closed_recorder_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rec = AuditRecorder(audit_root=td)
            for bad_xy in (
                (1,),
                (1, 2, 3),
                (float("nan"), 10),
                (10, float("inf")),
                (True, 10),
                {"x": 10},
                "10,20",
            ):
                with self.assertRaises((ValueError, TypeError)):
                    rec.record_step(action="click_selection", click_xy=bad_xy)  # type: ignore[arg-type]

            rec.finish()
            with self.assertRaises(AuditError):
                rec.record_step(action="open_match")
            with self.assertRaises(AuditError):
                rec.update_summary(match="Late Update")

    def test_context_manager_records_failure_on_exception(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rec_ref: list[AuditRecorder] = []
            with self.assertRaises(RuntimeError):
                with AuditRecorder(audit_root=td, attempt_id="ctx_fail") as rec:
                    rec_ref.append(rec)
                    rec.record_step(action="open_match", bookmaker="NikeSK")
                    raise RuntimeError("boom with password=secret_pw_123")
            bundle = read_attempt(rec_ref[0].attempt_dir)
            self.assertEqual(bundle.summary.status, "FAILED")
            self.assertEqual(bundle.summary.error_code, "UNHANDLED_EXCEPTION")
            self.assertNotIn("secret_pw_123", bundle.summary.error_message or "")
            self.assertIn("<REDACTED>", bundle.summary.error_message or "")
            self.assertFalse(is_attempt_active(rec_ref[0].attempt_dir))

    def test_concurrent_record_step_thread_safety(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with AuditRecorder(audit_root=td, attempt_id="threaded") as rec:
                errors: list[Exception] = []

                def worker(worker_id: int) -> None:
                    try:
                        for i in range(10):
                            rec.record_step(
                                action="read_odds",
                                bookmaker="FortunaSK",
                                observed_odds=Decimal("1.95"),
                                meta={"worker": worker_id, "iter": i},
                            )
                    except Exception as exc:
                        errors.append(exc)

                threads = [threading.Thread(target=worker, args=(w,)) for w in range(4)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()

                self.assertEqual(errors, [])
                self.assertEqual(rec.step_count, 40)

            bundle = read_attempt(rec.attempt_dir)
            self.assertEqual(bundle.corrupt_lines, 0)
            self.assertEqual([s["step_seq"] for s in bundle.steps], list(range(1, 41)))


class TestPathAndSymlinkSafety(unittest.TestCase):
    def test_path_traversal_and_invalid_attempt_ids_rejected(self) -> None:
        bad_ids: list[object] = [
            "",
            "   ",
            ".",
            "..",
            "../escape",
            "../../etc/passwd",
            "foo/bar",
            "foo\\bar",
            ".hidden",
            "has.dot",  # Zero dots per locked #16 contract
            "has space",
            "null\x00byte",
            "-leadingdash",
            "_leadingunderscore",
            "semi;colon",
            "a" * 130,
            123,
        ]
        for bad in bad_ids:
            with self.assertRaises((InvalidAttemptIdError, ValueError)):
                validate_attempt_id(bad)  # type: ignore[arg-type]

        with tempfile.TemporaryDirectory() as td:
            for bad in ("../escape", "a/b", "a\\b", ".dot", "with.dot", "a\x00b"):
                with self.assertRaises(InvalidAttemptIdError):
                    AuditRecorder(audit_root=td, attempt_id=bad)
                with self.assertRaises(InvalidAttemptIdError):
                    find_attempt_dir(td, bad)

    def test_symlink_audit_root_and_artifact_traversal_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            real_root = Path(td) / "real_root"
            real_root.mkdir(mode=0o700)
            sym_root = Path(td) / "sym_root"
            sym_root.symlink_to(real_root)

            with self.assertRaises(AuditPathSafetyError):
                AuditRecorder(audit_root=sym_root)
            with self.assertRaises(AuditPathSafetyError):
                list_attempts(sym_root)
            with self.assertRaises(AuditPathSafetyError):
                prune_audit_root(sym_root)
            with self.assertRaises(AuditPathSafetyError):
                find_attempt_dir(sym_root, "20261216-120000_abcd1234")

            png = _make_solid_png(32, 32)
            with AuditRecorder(audit_root=real_root, attempt_id="safe_art") as rec:
                st = rec.record_step(action="open_match", before_png=png)
                assert st.before_screenshot is not None
                resolved = resolve_artifact_path(rec.attempt_dir, st.before_screenshot)
                self.assertEqual(resolved.name, st.before_screenshot)

                # Symlink planted inside attempt_dir must be refused.
                outside = Path(td) / "secret.txt"
                outside.write_text("do not read", encoding="utf-8")
                evil_link = rec.attempt_dir / "0099_evil_before.png"
                evil_link.symlink_to(outside)
                with self.assertRaises(AuditPathSafetyError):
                    resolve_artifact_path(rec.attempt_dir, "0099_evil_before.png")

                # Traversal & malformed filenames rejected.
                for bad_name in (
                    "../attempt.json",
                    "/etc/passwd",
                    ".hidden.png",
                    "sub/0001_a.png",
                    "a..b.png",
                    "double.ext.png",
                    "bad;cmd.png",
                    "page.html",
                ):
                    with self.assertRaises(AuditPathSafetyError):
                        validate_artifact_filename(bad_name)
                    with self.assertRaises(AuditPathSafetyError):
                        resolve_artifact_path(rec.attempt_dir, bad_name)

            # Symlink to attempt_dir refused by read_attempt.
            sym_att = Path(td) / "sym_att"
            sym_att.symlink_to(rec.attempt_dir)
            with self.assertRaises(AuditPathSafetyError):
                read_attempt(sym_att)

    def test_o1_find_attempt_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with AuditRecorder(audit_root=td, attempt_id="lookup_01") as rec:
                found = find_attempt_dir(td, rec.attempt_id)
                self.assertEqual(found, rec.attempt_dir)
                self.assertIsNone(find_attempt_dir(td, "20261216-000000_missing1"))


class TestPngMarkerOverlay(unittest.TestCase):
    def test_pure_python_png_decoder_all_filters_and_color_types(self) -> None:
        # Verify stdlib decoder accurately decodes every PNG filter (0..4) and color type (0,2,3,4,6).
        for color_type in (0, 2, 3, 4, 6):
            for filter_type in (0, 1, 2, 3, 4):
                png_bytes, expected_rgb = _make_filtered_png(
                    13, 11, color_type=color_type, filter_type=filter_type
                )
                w, h, ch, px = decode_png_bytes(png_bytes)
                self.assertEqual((w, h), (13, 11))
                self.assertIn(ch, (3, 4))
                for idx, exp in enumerate(expected_rgb):
                    actual = (px[idx * ch], px[idx * ch + 1], px[idx * ch + 2])
                    self.assertEqual(
                        actual,
                        exp,
                        f"Mismatch for color_type={color_type}, filter={filter_type}, idx={idx}",
                    )

    def test_marker_pixel_verification_pillow_and_pure_python_and_fallback(self) -> None:
        for channels in (3, 4):
            base_png = _make_solid_png(120, 90, rgba=(240, 240, 240, 255), channels=channels)
            cx, cy = 60, 45

            backends = ["pure_python"]
            if HAS_PILLOW:
                backends.append("pillow")

            for backend in backends:
                marked = render_click_marker_png(base_png, (cx, cy), backend=backend, radius=18)
                self.assertTrue(marked.startswith(b"\x89PNG\r\n\x1a\n"))
                w, h, _ch, _px = decode_png_bytes(marked)
                self.assertEqual((w, h), (120, 90))

                # Center pixel must be crisp red.
                r, g, b = _get_pixel_rgb(marked, cx, cy)
                self.assertGreaterEqual(r, 240, f"{backend} center not red")
                self.assertLessEqual(g, 20)
                self.assertLessEqual(b, 20)

                # Outer ring pixel at (cx + 18, cy) and (cx, cy - 18) must be red.
                for rx, ry in ((cx + 18, cy), (cx - 18, cy), (cx, cy + 18), (cx, cy - 18)):
                    rr, rg, rb = _get_pixel_rgb(marked, rx, ry)
                    self.assertGreaterEqual(rr, 240, f"{backend} ring ({rx},{ry}) not red")
                    self.assertLessEqual(rg, 20)
                    self.assertLessEqual(rb, 20)

                # Crosshair pixel outside outer ring at (cx + 22, cy) must be red.
                cr, cg, cb = _get_pixel_rgb(marked, cx + 22, cy)
                self.assertGreaterEqual(cr, 240)
                self.assertLessEqual(cg, 20)
                self.assertLessEqual(cb, 20)

                # Far background pixel (5, 5) must stay untouched (240, 240, 240).
                self.assertEqual(_get_pixel_rgb(marked, 5, 5), (240, 240, 240))
                self.assertGreater(_count_red_pixels(marked), 150)

            # Verify automatic fallback to pure-Python when HAS_PILLOW is False.
            with mock.patch.object(audit_mod, "HAS_PILLOW", False):
                marked_auto = render_click_marker_png(base_png, {"x": cx, "y": cy}, backend="auto")
                self.assertEqual(_get_pixel_rgb(marked_auto, cx, cy), (255, 0, 0))
                self.assertGreater(_count_red_pixels(marked_auto), 150)

    def test_marker_out_of_bounds_clamping_and_original_png_unmodified(self) -> None:
        base_png = _make_solid_png(60, 40, rgba=(220, 220, 220, 255), channels=4)
        for backend in (("pure_python", "pillow") if HAS_PILLOW else ("pure_python",)):
            for xy, expected_clamped in (
                ((-50, -30), (0, 0)),
                ((999, 888), (59, 39)),
                ((0, 39), (0, 39)),
            ):
                marked = render_click_marker_png(base_png, xy, backend=backend, radius=14)
                r, g, b = _get_pixel_rgb(marked, expected_clamped[0], expected_clamped[1])
                self.assertGreaterEqual(r, 240)
                self.assertLessEqual(g, 20)
                self.assertLessEqual(b, 20)

        with tempfile.TemporaryDirectory() as td:
            with AuditRecorder(audit_root=td, attempt_id="png_copy_check") as rec:
                st = rec.record_step(
                    action="submit_click",
                    click_xy=(30, 20),
                    before_png=base_png,
                    after_png=base_png,
                    mark_click=True,
                )
                assert st.before_screenshot and st.after_screenshot and st.marked_screenshot
                saved_before = (rec.attempt_dir / st.before_screenshot).read_bytes()
                saved_marked = (rec.attempt_dir / st.marked_screenshot).read_bytes()
                # Original saved before PNG is byte-for-byte untouched!
                self.assertEqual(saved_before, base_png)
                self.assertEqual(_count_red_pixels(saved_before), 0)
                self.assertGreater(_count_red_pixels(saved_marked), 80)

                # mark_click=False must NOT generate a marked screenshot.
                st2 = rec.record_step(
                    action="read_receipt",
                    click_xy=(30, 20),
                    before_png=base_png,
                    mark_click=False,
                )
                self.assertIsNone(st2.marked_screenshot)

    def test_invalid_or_oversized_png_rejected(self) -> None:
        with self.assertRaises(AuditImageError):
            render_click_marker_png(b"not a png at all", (10, 10))
        with self.assertRaises(AuditImageError):
            render_click_marker_png(b"\x89PNG\r\n\x1a\n" + b"\x00" * (MAX_PNG_FILE_BYTES + 1), (10, 10))


class TestRedactionAndTruncation(unittest.TestCase):
    def test_comprehensive_secret_and_pii_redaction_dom_timeline_summary(self) -> None:
        jwt_sample = (
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
            "eyJzdWIiOiJ1c2VyMTIzIiwicm9sZSI6InBsYXllciJ9."
            "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
        )
        secrets = [
            "SuperSecretPass123",
            "ReversedOrderPass99",
            "unquoted/pass88",
            "csrf_secret_tok_abc",
            "rvt_secret_999",
            "camel_auth_secret_77",
            "player.one@example.sk",
            "+421905123456",
            "SK89 7500 0000 0000 1234 5678",
            "SK8975000000000012345678",
            "DE89370400440532013000",
            "739184",
            "meta_csrf_secret_55",
            "top_secret_textarea_val",
            "dtok_val_44",
            "dsess_val_33",
            "cook_jsess_999",
            "clr_cf_888",
            "sk_live_api_777",
            "sec_obj_666",
            "sid_obj_555",
            "js_pass_444",
            "hdr_cook_val_1",
            "set_cook_val_3",
            "super_bearer_token_abc",
            "dXNlcjpwYXNzMTIz",
            jwt_sample,
            "proxyuser:proxypass123",
            "proxypass123",
            "suser:sockssecret",
            "qsid_secret_1",
            "qtok_secret_2",
            "qapi_secret_3",
            "jan.novak@gmail.com",
            "meta_nested_secret_99",
            "raw_cookie_meta_val",
        ]

        dirty_html = f"""
        <div class="betslip" data-testid="submit-betslip-btn" data-token="dtok_val_44" data-session-id="dsess_val_33">
          <meta name="csrf-token" content="meta_csrf_secret_55">
          <input type="password" name="heslo" value="SuperSecretPass123">
          <input value="ReversedOrderPass99" type="password">
          <input type=password value=unquoted/pass88/>
          <input type="hidden" name="csrf_token" value="csrf_secret_tok_abc">
          <input type="hidden" name="__RequestVerificationToken" value="rvt_secret_999">
          <input type="text" name="authToken" value="camel_auth_secret_77">
          <input type="email" value="player.one@example.sk">
          <input type="tel" value="+421905123456">
          <input type="text" name="iban" value="SK89 7500 0000 0000 1234 5678">
          <input type="text" name="pinCode" value="739184">
          <input type="text" name="stake" value="15">
          <textarea name="secret_note">top_secret_textarea_val</textarea>
          <span class="ticket">FT20261216000001</span>
          <span class="odds">2.15</span>
          <p>Contact jan.novak@gmail.com or IBAN DE89370400440532013000</p>
          <p>Proxy: http://proxyuser:proxypass123@10.20.30.40:8080/bet?sid=qsid_secret_1&amp;token=qtok_secret_2&amp;apikey=qapi_secret_3</p>
          <p>Socks: socks5://suser:sockssecret@10.0.0.1:1080</p>
          <pre>
Cookie: JSESSIONID=hdr_cook_val_1; theme=dark
Set-Cookie: sessionid=set_cook_val_3; Path=/; HttpOnly
Authorization: Bearer super_bearer_token_abc
Proxy-Authorization: Basic dXNlcjpwYXNzMTIz
JWT: {jwt_sample}
          </pre>
          <script>
            document.cookie = "JSESSIONID=cook_jsess_999; cf_clearance=clr_cf_888";
            window.CFG = {{ apiKey: "sk_live_api_777", secret: "sec_obj_666", sid: "sid_obj_555", password: "js_pass_444" }};
          </script>
        </div>
        """

        with tempfile.TemporaryDirectory() as td:
            with AuditRecorder(
                audit_root=td,
                attempt_id="redaction_test",
                bookmaker="FortunaSK",
                match="Slovan vs Spartak",
                meta={"cookie": "raw_cookie_meta_val", "safe_note": "ok"},
            ) as rec:
                st = rec.record_step(
                    action="pre_submit_check",
                    state="LEG1_PREPARING",
                    selector="button[data-testid='submit-betslip-btn']",
                    frame_url=(
                        "https://proxyuser:proxypass123@www.ifortuna.sk/betslip"
                        f"?sid=qsid_secret_1&token=qtok_secret_2&jwt={jwt_sample}"
                    ),
                    element_text=(
                        "Staviť 15 EUR jan.novak@gmail.com SK8975000000000012345678 "
                        "Authorization: Bearer super_bearer_token_abc"
                    ),
                    error="Set-Cookie: sessionid=set_cook_val_3; Path=/",
                    ticket_id="FT20261216000001",
                    dom_html=dirty_html,
                    meta={
                        "nested": {
                            "authorization": "Bearer super_bearer_token_abc",
                            "secret_field": "meta_nested_secret_99",
                            "raw_blob": b"secret_binary_bytes",
                            "safe_odds": Decimal("2.15"),
                        }
                    },
                )
                assert st.dom_snapshot is not None

            dom_text = (rec.attempt_dir / st.dom_snapshot).read_text(encoding="utf-8")
            timeline_text = rec.timeline_path.read_text(encoding="utf-8")
            summary_text = rec.summary_path.read_text(encoding="utf-8")

            combined = dom_text + "\n" + timeline_text + "\n" + summary_text
            for secret in secrets:
                self.assertNotIn(secret, combined, f"SECRET LEAKED: {secret!r}")
            self.assertNotIn("secret_binary_bytes", timeline_text)

            # Benign sportsbook content MUST be preserved without false positives.
            self.assertIn('name="stake" value="15"', dom_text)
            self.assertIn('data-testid="submit-betslip-btn"', dom_text)
            self.assertIn("FT20261216000001", dom_text)
            self.assertIn("2.15", dom_text)
            self.assertIn("FT20261216000001", timeline_text)
            self.assertIn("Slovan vs Spartak", summary_text)

    def test_oversized_dom_truncation_utf8_safe_with_marker(self) -> None:
        # Multi-byte Slovak text across default 512 KiB and custom tiny cap.
        chunk = "<div class='row'>Kurz 2,15 — Slovan Bratislava čšžýáíéťňľôä</div>\n"
        huge_html = "<input type='password' value='HiddenPw123'>" + (chunk * 12_000)
        self.assertGreater(len(huge_html.encode("utf-8")), DEFAULT_MAX_DOM_BYTES)

        sanitized, truncated = sanitize_dom_html(huge_html)
        self.assertTrue(truncated)
        self.assertLessEqual(len(sanitized.encode("utf-8")), DEFAULT_MAX_DOM_BYTES)
        self.assertIn("[TRUNCATED]", sanitized)
        self.assertNotIn("HiddenPw123", sanitized)

        # Custom tiny limit inside recorder sets meta.dom_truncated=True.
        with tempfile.TemporaryDirectory() as td:
            with AuditRecorder(audit_root=td, attempt_id="trunc_test", max_dom_bytes=256) as rec:
                st = rec.record_step(action="read_odds", dom_html=chunk * 50)
                assert st.dom_snapshot is not None
                self.assertTrue(st.meta.get("dom_truncated"))
                raw_saved = (rec.attempt_dir / st.dom_snapshot).read_bytes()
                self.assertLessEqual(len(raw_saved), 256)
                decoded = raw_saved.decode("utf-8")
                self.assertIn("[TRUNCATED]", decoded)

    def test_sanitize_audit_text_and_meta_edge_cases(self) -> None:
        self.assertEqual(sanitize_audit_text(""), "")
        clean_meta = sanitize_audit_meta(
            {
                "apiKey": "k1",
                "proxy_pass": "p1",
                "ok": [1, True, float("nan"), Decimal("2.25"), Path("/tmp/a?token=abc")],
            }
        )
        self.assertEqual(clean_meta["apiKey"], "<REDACTED>")
        self.assertEqual(clean_meta["proxy_pass"], "<REDACTED>")
        self.assertIsNone(clean_meta["ok"][2])
        self.assertEqual(clean_meta["ok"][3], "2.25")
        self.assertNotIn("abc", clean_meta["ok"][4])

    def test_verifier_regressions_proxy_at_sign_and_base64_trailing_nonword(self) -> None:
        # 1. Proxy password containing embedded '@' (and multiple '@' / email username).
        p1 = sanitize_audit_text("http://myuser:p@ssword123@198.51.100.10:8080/api")
        self.assertEqual(p1, "http://<REDACTED>@198.51.100.10:8080/api")
        self.assertNotIn("myuser", p1)
        self.assertNotIn("ssword123", p1)

        p2 = sanitize_audit_text("socks5://user@corp.sk:p@ss@w0rd@10.0.0.5:1080/x?a=1")
        self.assertEqual(p2, "socks5://<REDACTED>@10.0.0.5:1080/x?a=1")
        self.assertNotIn("w0rd", p2)

        # Benign URL without authority creds must NOT swallow path/query '@'.
        p3 = sanitize_audit_text("https://www.ifortuna.sk:443/match/123?note=plain")
        self.assertEqual(p3, "https://www.ifortuna.sk:443/match/123?note=plain")

        # 2. Trailing '=' / '-' / '+' / '/' on Basic, Bearer, and JWT tokens.
        b1 = sanitize_audit_text("Header Basic ab== end")
        self.assertEqual(b1, "Header Basic <REDACTED> end")
        self.assertNotIn("ab==", b1)

        b2 = sanitize_audit_text("Header Bearer secret-tok- next")
        self.assertEqual(b2, "Header Bearer <REDACTED> next")
        self.assertNotIn("secret-tok-", b2)

        jwt_dash = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NSJ9.sig123456-"
        j1 = sanitize_audit_text(f"tok={jwt_dash} done")
        self.assertNotIn("sig123456", j1)
        self.assertNotIn("sig123456-", j1)
        self.assertIn("<REDACTED_JWT>", j1)

        jwt_pad = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NSJ9.sig12345=="
        j2 = sanitize_audit_text(f"val {jwt_pad} ok")
        self.assertEqual(j2, "val <REDACTED_JWT> ok")

    def test_p0_3_telegram_bot_tokens_and_vnc_secrets_redacted(self) -> None:
        tg_secret_half = "AAH0123456789abcdefGHIJKLMNOPQRSTUV"
        tg_bot_id = "987654321"
        tg_raw_token = f"{tg_bot_id}:{tg_secret_half}"
        tg_short_secret = "AAH0123456789abcdefGH"

        text_in = (
            f"api=https://api.telegram.org/bot{tg_raw_token}/sendMessage "
            f"file=https://api.telegram.org/file/bot{tg_raw_token}/photo.png "
            f"pref=bot{tg_bot_id}:{tg_short_secret} "
            f"raw={tg_raw_token} "
            f"TELEGRAM_BOT_TOKEN=tg_env_secret_1 "
            f"bot_token=tg_env_secret_2 "
            f"telegram_token=tg_env_secret_3 "
            f"rfbauth=/var/lib/surebet/vnc_secret_file "
            f"x11vnc -rfbauth /run/surebet/vnc_cli_secret -localhost "
            f"vnc_password=VncSuperSecret99! "
            f"ts=2026-12-16T13:19:35Z host=127.0.0.1:5999 ticket=FT20261216000001"
        )
        redacted_text = sanitize_audit_text(text_in)
        for canary in (
            tg_secret_half,
            tg_bot_id,
            tg_short_secret,
            "tg_env_secret_1",
            "tg_env_secret_2",
            "tg_env_secret_3",
            "vnc_secret_file",
            "vnc_cli_secret",
            "VncSuperSecret99!",
        ):
            self.assertNotIn(canary, redacted_text, f"Leaked {canary!r} in text")

        # Benign timestamps, host:ports, and ticket IDs must NOT be mangled.
        self.assertIn("2026-12-16T13:19:35Z", redacted_text)
        self.assertIn("127.0.0.1:5999", redacted_text)
        self.assertIn("FT20261216000001", redacted_text)

        # DOM + meta redaction across all 5 sensitive keys while preserving benign vnc_url.
        dom_in = (
            f'<div data-rfbauth="dom_rfb_sec" data-vnc-password="dom_vnc_sec">'
            f'<a href="https://api.telegram.org/bot{tg_raw_token}/getMe">tg</a>'
            f'<input type="text" name="vnc_password" value="dom_vnc_input_sec">'
            f'<input type="text" name="telegram_bot_token" value="dom_tg_input_sec">'
            f"</div>"
        )
        dom_out, _ = sanitize_dom_html(dom_in)
        for canary in (tg_secret_half, tg_bot_id, "dom_rfb_sec", "dom_vnc_sec", "dom_vnc_input_sec", "dom_tg_input_sec"):
            self.assertNotIn(canary, dom_out, f"Leaked {canary!r} in DOM")

        meta_out = sanitize_audit_meta(
            {
                "telegram_bot_token": "m_tg_1",
                "bot_token": "m_tg_2",
                "telegram_token": "m_tg_3",
                "rfbauth": "m_rfb_1",
                "vnc_password": "m_vnc_1",
                "vnc_url": "vnc://127.0.0.1:5999",
                "vnc_login_active": True,
                "embedded_note": f"notify {tg_raw_token}",
            }
        )
        for k in ("telegram_bot_token", "bot_token", "telegram_token", "rfbauth", "vnc_password"):
            self.assertEqual(meta_out[k], "<REDACTED>")
        self.assertEqual(meta_out["vnc_url"], "vnc://127.0.0.1:5999")
        self.assertTrue(meta_out["vnc_login_active"])
        self.assertNotIn(tg_secret_half, meta_out["embedded_note"])

    def test_p1_3_data_test_data_atid_inputs_and_colonless_url_userinfo(self) -> None:
        html_in = (
            '<input type="text" data-test="user-password" value="LeakPass1">'
            '<input type="hidden" data-atid="csrf-token" value="LeakCsrf1">'
            '<input type="text" data-test="betslip-payin-input" value="15">'
            '<input type="text" data-atid="te-simple-stake-input" value="15">'
        )
        html_out, _ = sanitize_dom_html(html_in)
        self.assertNotIn("LeakPass1", html_out)
        self.assertNotIn("LeakCsrf1", html_out)
        self.assertIn('data-test="user-password" value="<REDACTED>"', html_out)
        self.assertIn('data-atid="csrf-token" value="<REDACTED>"', html_out)
        # Benign FortunaSK & NikeSK stake inputs preserved.
        self.assertIn('data-test="betslip-payin-input" value="15"', html_out)
        self.assertIn('data-atid="te-simple-stake-input" value="15"', html_out)

        # Colonless URL userinfo (proxy token / single-token basic auth).
        u1 = sanitize_audit_text("http://secret_proxy_token@10.0.0.1:8080/path")
        self.assertEqual(u1, "http://<REDACTED>@10.0.0.1:8080/path")
        self.assertNotIn("secret_proxy_token", u1)

        u2 = sanitize_audit_text("socks5://onlytoken123@proxy.internal:1080/x")
        self.assertEqual(u2, "socks5://<REDACTED>@proxy.internal:1080/x")
        self.assertNotIn("onlytoken123", u2)


class TestRetentionPruning(unittest.TestCase):
    def test_prune_by_count_preserves_non_audit_files_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "audit"
            root.mkdir(mode=0o700)
            outside_dir = Path(td) / "outside_victim"
            outside_dir.mkdir()
            outside_file = outside_dir / "keep.txt"
            outside_file.write_text("precious", encoding="utf-8")

            # Non-audit file, non-audit directory, and symlink inside audit_root must NEVER be deleted.
            note_file = root / "operator_notes.txt"
            note_file.write_text("keep me", encoding="utf-8")
            other_dir = root / "unrelated_folder"
            other_dir.mkdir()
            (other_dir / "x.txt").write_text("ok", encoding="utf-8")
            evil_sym = root / "20260101-000000_symlink_escape"
            evil_sym.symlink_to(outside_dir)

            created_dirs: list[Path] = []
            base_ts = 1797400000.0
            for i in range(5):
                rec = AuditRecorder(
                    audit_root=root,
                    attempt_id=f"cnt_{i}",
                    max_attempts=3,
                    max_total_bytes=50_000_000,
                    created_at=base_ts + i * 10,
                )
                rec.record_step(action="open_match", ts=base_ts + i * 10 + 1)
                # Plant a symlink inside oldest attempt pointing to outside_file to verify no-follow rmtree!
                if i == 0:
                    (rec.attempt_dir / "sneaky_link").symlink_to(outside_file)
                rec.finish(finished_at=base_ts + i * 10 + 2)
                created_dirs.append(rec.attempt_dir)

            # Oldest 2 attempts pruned, newest 3 remain.
            self.assertFalse(created_dirs[0].exists())
            self.assertFalse(created_dirs[1].exists())
            self.assertTrue(created_dirs[2].exists())
            self.assertTrue(created_dirs[3].exists())
            self.assertTrue(created_dirs[4].exists())

            # Non-audit files, symlinks, and external targets completely untouched!
            self.assertTrue(note_file.is_file())
            self.assertTrue((other_dir / "x.txt").is_file())
            self.assertTrue(evil_sym.is_symlink())
            self.assertTrue(outside_file.is_file())
            self.assertEqual(outside_file.read_text(encoding="utf-8"), "precious")

            listed = list_attempts(root, newest_first=True)
            self.assertEqual([a.attempt_id for a in listed], [d.name for d in reversed(created_dirs[2:])])
            listed_asc = list_attempts(root, newest_first=False)
            self.assertEqual([a.attempt_id for a in listed_asc], [d.name for d in created_dirs[2:]])

    def test_prune_by_total_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "audit_bytes"
            base_ts = 1797410000.0
            big_dom = "<div>" + ("X" * 18_000) + "</div>"
            dirs: list[Path] = []

            for i in range(4):
                rec = AuditRecorder(
                    audit_root=root,
                    attempt_id=f"bytes_{i}",
                    max_attempts=100,
                    max_total_bytes=45_000,
                    created_at=base_ts + i * 10,
                )
                rec.record_step(action="read_odds", dom_html=big_dom, ts=base_ts + i * 10 + 1)
                rec.finish(finished_at=base_ts + i * 10 + 2)
                dirs.append(rec.attempt_dir)

            # 4 * ~20KB = ~80KB > 45KB -> oldest 2 pruned, newest 2 remain (~40KB <= 45KB).
            self.assertFalse(dirs[0].exists())
            self.assertFalse(dirs[1].exists())
            self.assertTrue(dirs[2].exists())
            self.assertTrue(dirs[3].exists())

            remaining = list_attempts(root)
            self.assertEqual(len(remaining), 2)
            self.assertLessEqual(sum(a.total_bytes for a in remaining), 45_000)

    def test_active_attempt_immunity_in_process_and_cross_process(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "audit_active"
            base_ts = 1797420000.0
            big_dom = "<div>" + ("A" * 20_000) + "</div>"

            # Oldest attempt stays ACTIVE (never finished yet).
            active_rec = AuditRecorder(
                audit_root=root,
                attempt_id="oldest_active",
                max_attempts=2,
                max_total_bytes=30_000,
                created_at=base_ts,
            )
            active_rec.record_step(action="open_match", dom_html=big_dom, ts=base_ts + 1)
            self.assertTrue(is_attempt_active(active_rec.attempt_dir))

            completed_dirs: list[Path] = []
            try:
                for i in range(1, 5):
                    rec = AuditRecorder(
                        audit_root=root,
                        attempt_id=f"done_{i}",
                        max_attempts=2,
                        max_total_bytes=30_000,
                        created_at=base_ts + i * 10,
                    )
                    rec.record_step(action="open_match", dom_html=big_dom, ts=base_ts + i * 10 + 1)
                    rec.finish(finished_at=base_ts + i * 10 + 2)
                    completed_dirs.append(rec.attempt_dir)

                # Oldest ACTIVE attempt MUST survive despite being oldest AND exceeding count/byte caps!
                self.assertTrue(active_rec.attempt_dir.is_dir())
                # Older completed attempts WERE pruned.
                self.assertFalse(completed_dirs[0].exists())
                self.assertFalse(completed_dirs[1].exists())
                self.assertFalse(completed_dirs[2].exists())

                report = prune_audit_root(root, max_attempts=1, max_total_bytes=1_000)
                self.assertIn(active_rec.dir_name, report.skipped_active)
                self.assertTrue(active_rec.attempt_dir.is_dir())
            finally:
                active_rec.finish()

            # Cross-process advisory flock test: spawn a child holding LOCK_EX on .active.lock.
            lock_path = active_rec.attempt_dir / ".active.lock"
            with subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    (
                        "import fcntl, sys; "
                        "f = open(sys.argv[1], 'w'); "
                        "fcntl.flock(f.fileno(), fcntl.LOCK_EX); "
                        "print('LOCKED', flush=True); "
                        "sys.stdin.readline()"
                    ),
                    str(lock_path),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
            ) as proc:
                try:
                    assert proc.stdout is not None
                    line = proc.stdout.readline().strip()
                    self.assertEqual(line, "LOCKED")
                    self.assertTrue(is_attempt_active(active_rec.attempt_dir))
                    rep_locked = prune_audit_root(root, max_attempts=1, max_total_bytes=100)
                    self.assertIn(active_rec.dir_name, rep_locked.skipped_active)
                    self.assertTrue(active_rec.attempt_dir.is_dir())
                finally:
                    if proc.stdin is not None:
                        proc.stdin.write("\n")
                        proc.stdin.flush()
                    proc.wait(timeout=5)

            # Once child exits, stale .active.lock does NOT permanently block pruning.
            self.assertFalse(is_attempt_active(active_rec.attempt_dir))

            # [P1-4(d)] Also recognize .audit.lock alias cross-process lock.
            alias_lock_path = active_rec.attempt_dir / ".audit.lock"
            with subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    (
                        "import fcntl, sys; "
                        "f = open(sys.argv[1], 'w'); "
                        "fcntl.flock(f.fileno(), fcntl.LOCK_EX); "
                        "print('LOCKED', flush=True); "
                        "sys.stdin.readline()"
                    ),
                    str(alias_lock_path),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
            ) as proc2:
                try:
                    assert proc2.stdout is not None
                    self.assertEqual(proc2.stdout.readline().strip(), "LOCKED")
                    self.assertTrue(is_attempt_active(active_rec.attempt_dir))
                    rep_alias = prune_audit_root(root, max_attempts=1, max_total_bytes=100)
                    self.assertIn(active_rec.dir_name, rep_alias.skipped_active)
                    self.assertTrue(active_rec.attempt_dir.is_dir())
                finally:
                    if proc2.stdin is not None:
                        proc2.stdin.write("\n")
                        proc2.stdin.flush()
                    proc2.wait(timeout=5)
            self.assertFalse(is_attempt_active(active_rec.attempt_dir))


class TestCrashAndPartialReadability(unittest.TestCase):
    def test_unfinished_attempt_and_corrupt_trailing_timeline_line_readable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rec = AuditRecorder(
                audit_root=td,
                attempt_id="crash_bundle",
                bookmaker="NikeSK",
                match="Kosice vs Zilina",
            )
            png = _make_solid_png(40, 30)
            rec.record_step(action="open_match", state="PLANNED", before_png=png)
            rec.record_step(action="click_selection", state="LEG1_PREPARING", click_xy=(10, 10), before_png=png)
            # Simulate process crash without calling finish().
            rec.close()

            # Append a truncated partial JSON line (power loss mid-write).
            with open(rec.timeline_path, "ab") as fh:
                fh.write(b'{"step_seq":3,"action":"submit_click","trunc')

            bundle = read_attempt(rec.attempt_dir)
            self.assertTrue(bundle.is_partial)
            self.assertEqual(bundle.corrupt_lines, 1)
            self.assertEqual(len(bundle.steps), 2)
            self.assertEqual(bundle.steps[0]["action"], "open_match")
            self.assertEqual(bundle.steps[1]["action"], "click_selection")
            self.assertEqual(bundle.summary.status, "IN_PROGRESS")
            self.assertTrue(any("corrupt_timeline_line:3" in w for w in bundle.warnings))
            self.assertGreaterEqual(len(bundle.artifacts), 3)
            # JSON-serializable viewer dict works cleanly.
            serialized = json.dumps(bundle.to_dict(), allow_nan=False)
            self.assertIn("Kosice vs Zilina", serialized)

    def test_missing_or_corrupt_attempt_json_still_readable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rec = AuditRecorder(audit_root=td, attempt_id="no_summary", bookmaker="FortunaSK")
            rec.record_step(action="read_receipt", ticket_id="FT-999111", outcome="accepted")
            rec.close()

            # Corrupt attempt.json
            rec.summary_path.write_text("{corrupt json", encoding="utf-8")
            bundle1 = read_attempt(rec.attempt_dir)
            self.assertTrue(bundle1.is_partial)
            self.assertIn("attempt_json_corrupt", bundle1.warnings)
            self.assertEqual(bundle1.summary.attempt_id, rec.attempt_dir.name)
            self.assertEqual(bundle1.summary.ticket_ids, ("FT-999111",))
            self.assertEqual(len(bundle1.steps), 1)

            # Delete attempt.json completely
            rec.summary_path.unlink()
            bundle2 = read_attempt(rec.attempt_dir)
            self.assertTrue(bundle2.is_partial)
            self.assertIn("attempt_json_missing", bundle2.warnings)
            self.assertEqual(bundle2.summary.bookmaker, "FortunaSK")
            self.assertEqual(bundle2.summary.leg1_ticket_id, "FT-999111")
            self.assertEqual(len(bundle2.steps), 1)

    def test_corrupt_field_types_in_attempt_json_fall_back_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            png = _make_solid_png(32, 32)
            rec = AuditRecorder(audit_root=td, attempt_id="bad_types", bookmaker="FortunaSK")
            rec.record_step(action="open_match", before_png=png)
            rec.finish()

            corrupt_summary = json.loads(rec.summary_path.read_text(encoding="utf-8"))
            corrupt_summary["step_count"] = "bad"
            corrupt_summary["screenshot_count"] = ["not", "an", "int"]
            corrupt_summary["schema_version"] = "v1-corrupt"
            corrupt_summary["duration_ms"] = -42
            corrupt_summary["total_stake_cents"] = True
            corrupt_summary["guaranteed_net_profit_cents"] = "NaN"
            rec.summary_path.write_text(json.dumps(corrupt_summary), encoding="utf-8")

            bundle = read_attempt(rec.attempt_dir)
            self.assertTrue(bundle.is_partial)
            self.assertEqual(bundle.summary.step_count, 1)
            self.assertEqual(bundle.summary.screenshot_count, 1)
            self.assertEqual(bundle.summary.schema_version, AUDIT_SCHEMA_VERSION)
            self.assertIsNone(bundle.summary.duration_ms)
            self.assertIsNone(bundle.summary.total_stake_cents)
            self.assertIsNone(bundle.summary.guaranteed_net_profit_cents)
            for field_name in (
                "step_count",
                "screenshot_count",
                "schema_version",
                "duration_ms",
                "total_stake_cents",
                "guaranteed_net_profit_cents",
            ):
                self.assertIn(f"attempt_json_invalid_field:{field_name}", bundle.warnings)

    def test_p1_4d_read_attempt_accepts_both_float_and_iso_timestamps(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # 1. Float-only attempt.json (AG-PILOT-CORE pilot_audit.py style).
            rec1 = AuditRecorder(audit_root=td, attempt_id="ts_float", created_at=1797463800.0)
            rec1.finish(finished_at=1797463805.5)
            raw1 = json.loads(rec1.summary_path.read_text(encoding="utf-8"))
            raw1.pop("started_at_utc", None)
            raw1.pop("finished_at_utc", None)
            raw1.pop("created_at", None)
            rec1.summary_path.write_text(json.dumps(raw1), encoding="utf-8")

            b1 = read_attempt(rec1.attempt_dir)
            self.assertFalse(b1.is_partial)
            self.assertAlmostEqual(b1.summary.started_at, 1797463800.0, places=3)
            self.assertAlmostEqual(b1.summary.finished_at or 0.0, 1797463805.5, places=3)
            self.assertEqual(b1.summary.started_at_utc, "2026-12-16T23:30:00.000000Z")
            self.assertEqual(b1.summary.finished_at_utc, "2026-12-16T23:30:05.500000Z")

            # 2. ISO-string-only attempt.json (legacy style).
            rec2 = AuditRecorder(audit_root=td, attempt_id="ts_iso", created_at=1797463900.0)
            rec2.finish(finished_at=1797463903.25)
            raw2 = json.loads(rec2.summary_path.read_text(encoding="utf-8"))
            raw2["started_at"] = "2026-12-16T23:31:40.000000Z"
            raw2["finished_at"] = "2026-12-16T23:31:43.250000Z"
            raw2.pop("started_at_utc", None)
            raw2.pop("finished_at_utc", None)
            rec2.summary_path.write_text(json.dumps(raw2), encoding="utf-8")

            b2 = read_attempt(rec2.attempt_dir)
            self.assertFalse(b2.is_partial)
            self.assertAlmostEqual(b2.summary.started_at, 1797463900.0, places=3)
            self.assertAlmostEqual(b2.summary.finished_at or 0.0, 1797463903.25, places=3)
            self.assertEqual(b2.summary.started_at_utc, "2026-12-16T23:31:40.000000Z")
            self.assertEqual(b2.summary.finished_at_utc, "2026-12-16T23:31:43.250000Z")

            # 3. Invalid started_at / finished_at falls back cleanly with warnings.
            rec3 = AuditRecorder(audit_root=td, attempt_id="ts_bad", created_at=1797464000.0)
            rec3.finish(finished_at=1797464001.0)
            raw3 = json.loads(rec3.summary_path.read_text(encoding="utf-8"))
            raw3["started_at"] = "not-a-date"
            raw3["finished_at"] = True
            raw3.pop("finished_at_utc", None)
            rec3.summary_path.write_text(json.dumps(raw3), encoding="utf-8")

            b3 = read_attempt(rec3.attempt_dir)
            self.assertTrue(b3.is_partial)
            self.assertIn("attempt_json_invalid_field:started_at", b3.warnings)
            self.assertIn("attempt_json_invalid_field:finished_at", b3.warnings)
            self.assertIsInstance(b3.summary.started_at, float)
            self.assertIsNone(b3.summary.finished_at)


if __name__ == "__main__":
    unittest.main()
