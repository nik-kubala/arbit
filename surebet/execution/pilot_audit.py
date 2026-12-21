"""Forensic audit bundle writer, retention manager, and path-traversal-hardened reader (R21).

Bundle layout (unified with AG-ADAPTERS-FN #8 and pilot-api #10):
  <audit_root>/
    <YYYYMMDD-HHMMSS>_<hex8>/       (0700; directory name == attempt_id)
      attempt.json                  (0600; atomic summary matching /api/pilot/audits items[])
      timeline.jsonl                (0600; 1 sanitized JSON object per step)
      0001_<action>_before.png      (0600; sanitized PNG, valid magic bytes, <= 8 MiB)
      0001_<action>_after.png
      0001_<action>_marked.png
      0001_<action>_dom.html        (optional redacted DOM metadata; NEVER served as PNG)

Pure Python stdlib only. Zero network calls, zero secret leakage.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import stat
import struct
import threading
import time
import zlib
from collections import deque
from collections.abc import Mapping
from datetime import datetime, timezone
from decimal import Decimal
from itertools import islice
from pathlib import Path
from typing import Any

from .audit import _truncate_utf8_with_marker, sanitize_dom_html
from .pilot_contracts import (
    PILOT_AUDITS_LIST_SCHEMA,
    PILOT_AUDIT_DETAIL_SCHEMA,
    PILOT_LEG1_BOOKMAKER,
    PILOT_LEG2_BOOKMAKER,
    PilotNotFoundError,
    PilotUnavailableError,
    PilotValidationError,
    _HEX64_KEY_RE,
    _INLINE_COOKIE_HEADER_RE,
    _JSON_SECRET_KV_RE,
    _TG_API_BOT_URL_RE,
    _TG_BOT_TOKEN_RE,
    format_eur_exact,
    parse_timestamp_float,
    require_finite_ts,
    safe_decimal_str,
    sanitize_latency_waterfall,
    sanitize_pilot_payload,
    sanitize_pilot_text,
    strip_url_query,
)
from .policy import bratislava_local_dt

PNG_MAGIC: bytes = b"\x89PNG\r\n\x1a\n"
MAX_SCREENSHOT_BYTES: int = 8 * 1024 * 1024  # 8 MiB
MAX_DOM_SNAPSHOT_BYTES: int = 512 * 1024     # 512 KiB
MAX_ATTEMPT_JSON_BYTES: int = 512 * 1024     # 512 KiB
MAX_TIMELINE_BYTES: int = 4 * 1024 * 1024    # 4 MiB
DEFAULT_MAX_ATTEMPTS: int = 200
DEFAULT_MAX_TOTAL_BYTES: int = 500 * 1024 * 1024  # 500 MiB
DEFAULT_MAX_TIMELINE_STEPS: int = 500
DEFAULT_ASYNC_QUEUE_MAXSIZE: int = 128
_MAX_WORKER_ERRORS: int = 50

ATTEMPT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,127}$")
SCREENSHOT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}\.png$")
_ACTION_SLUG_RE = re.compile(r"[^a-z0-9_]+")
_DOM_TAG = re.compile(r"<(/?(?:div|span|button|input|label|svg|use|section|header|ul|li|p|a))(?=[\s/>])")
_VALID_PHASES: frozenset[str] = frozenset({"before", "after", "marked", "error", "proof"})


def _apply_pilot_dom_residuals(text: str) -> str:
    """Apply pilot-specific patterns not already covered by ``sanitize_dom_html``."""
    out = _TG_API_BOT_URL_RE.sub("https://api.telegram.org/bot<REDACTED>", text)
    out = _TG_BOT_TOKEN_RE.sub("<REDACTED_TG_TOKEN>", out)
    out = _INLINE_COOKIE_HEADER_RE.sub(r"\1<REDACTED>", out)
    out = _JSON_SECRET_KV_RE.sub(r"\1<REDACTED>\3", out)
    out = _HEX64_KEY_RE.sub("<REDACTED_KEY>", out)
    return out


def _sanitize_dom_html_once(text: str, *, already_sanitized: bool = False) -> bytes:
    """Single-pass DOM redaction with safe UTF-8 truncation to ``MAX_DOM_SNAPSHOT_BYTES``."""
    # Run inline cookie and residual secret regexes before truncation so multi-pair
    # ``cookie=a=1; b=2`` isn't split and secrets straddling ``MAX_DOM_SNAPSHOT_BYTES``
    # never leave a truncated prefix.
    pre = _apply_pilot_dom_residuals(text)
    if already_sanitized:
        out, _ = _truncate_utf8_with_marker(pre, max_bytes=MAX_DOM_SNAPSHOT_BYTES)
    else:
        out, _ = sanitize_dom_html(pre, max_bytes=MAX_DOM_SNAPSHOT_BYTES)
    return out.encode("utf-8")


def _validate_screenshot_meta(step_seq: int, action: str, phase: str, png_bytes: Any) -> str:
    """Validate screenshot step_seq, phase, PNG magic & size cap; return safe basename."""
    if isinstance(step_seq, bool) or not isinstance(step_seq, int) or step_seq < 0 or step_seq > 9999:
        raise PilotValidationError("invalid_request", f"Invalid step_seq for screenshot: {step_seq!r}")
    phase_norm = str(phase).strip().lower()
    if phase_norm not in _VALID_PHASES:
        raise PilotValidationError("invalid_request", f"Invalid screenshot phase: {phase!r}")
    if not isinstance(png_bytes, (bytes, bytearray)) or len(png_bytes) < len(PNG_MAGIC):
        raise PilotValidationError("invalid_request", "Screenshot payload must be non-empty PNG bytes")
    if bytes(png_bytes[: len(PNG_MAGIC)]) != PNG_MAGIC:
        raise PilotValidationError("invalid_request", "Screenshot payload lacks valid PNG magic header")
    if len(png_bytes) > MAX_SCREENSHOT_BYTES:
        raise PilotValidationError("invalid_request", f"Screenshot exceeds {MAX_SCREENSHOT_BYTES} bytes")
    slug = _ACTION_SLUG_RE.sub("_", str(action).strip().lower()).strip("_")[:48] or "step"
    filename = f"{step_seq:04d}_{slug}_{phase_norm}.png"
    validate_screenshot_filename(filename)
    return filename


def _predict_dom_filename(step_seq: int, action: str) -> str:
    if isinstance(step_seq, bool) or not isinstance(step_seq, int) or step_seq < 0 or step_seq > 9999:
        raise PilotValidationError("invalid_request", f"Invalid step_seq for dom_snapshot: {step_seq!r}")
    slug = _ACTION_SLUG_RE.sub("_", str(action).strip().lower()).strip("_")[:48] or "step"
    filename = f"{step_seq:04d}_{slug}_dom.html"
    if _sanitize_dom_ref(filename) is None:
        raise PilotValidationError("invalid_request", "Invalid DOM snapshot filename")
    return filename


def _write_all_fd(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    while written < len(view):
        n = os.write(fd, view[written:])
        if n <= 0:
            raise OSError("Short write while persisting audit artifact")
        written += n


def _atomic_write_0600(attempt_dir: Path, filename: str, data: bytes) -> None:
    dest = attempt_dir / filename
    tmp = attempt_dir / f".tmp_{secrets.token_hex(6)}_{filename}"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        _write_all_fd(fd, data)
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.close(fd)
    os.replace(tmp, dest)
    try:
        os.chmod(dest, 0o600)
    except OSError:
        pass
_VALID_STATUS_FILTERS: frozenset[str] = frozenset(
    {
        "all",
        "HEDGED",
        "STORNO_CONFIRMED",
        "ABORTED",
        "MANUAL_INTERVENTION_REQUIRED",
        "DRY_RUN_COMPLETE",
        "IN_PROGRESS",
        "FAILED",
    }
)
_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")


def _reject_unsafe_raw_token(raw: Any, label: str) -> str:
    if not isinstance(raw, str) or not raw:
        raise PilotValidationError("invalid_request", f"{label} must be a non-empty string")
    if any(tok in raw for tok in ("%", "..", "/", "\\", "\x00")):
        raise PilotValidationError("invalid_request", f"Unsafe characters in {label}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise PilotValidationError("invalid_request", f"Control characters forbidden in {label}")
    return raw


def validate_attempt_id(attempt_id: Any) -> str:
    raw = _reject_unsafe_raw_token(attempt_id, "attempt_id")
    if not ATTEMPT_ID_RE.fullmatch(raw):
        raise PilotValidationError("invalid_request", "Invalid attempt_id format")
    return raw


def validate_screenshot_filename(filename: Any) -> str:
    raw = _reject_unsafe_raw_token(filename, "filename")
    if not SCREENSHOT_NAME_RE.fullmatch(raw):
        raise PilotValidationError("invalid_request", "Invalid PNG screenshot filename")
    return raw


def generate_attempt_id(ts: float | None = None) -> str:
    """Generate path-safe chronologically sortable attempt ID ``YYYYMMDD-HHMMSS_<hex8>``."""
    now = time.time() if ts is None else require_finite_ts(ts, "ts")
    dt = datetime.fromtimestamp(now, tz=timezone.utc)
    return f"{dt.strftime('%Y%m%d-%H%M%S')}_{secrets.token_hex(4)}"


def format_utc_iso(ts: float) -> str:
    dt = datetime.fromtimestamp(float(ts), tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _png_chunk(ctype: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(ctype)
    crc = zlib.crc32(data, crc) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)


def _paeth_predictor(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _render_red_ring_png(png_bytes: bytes, x: int, y: int) -> bytes | None:
    """Pure-stdlib red click-ring renderer for 8-bit RGB/RGBA PNG screenshots (zip-bomb safe)."""
    if (
        not isinstance(png_bytes, (bytes, bytearray))
        or len(png_bytes) < len(PNG_MAGIC) + 25
        or len(png_bytes) > MAX_SCREENSHOT_BYTES
        or bytes(png_bytes[: len(PNG_MAGIC)]) != PNG_MAGIC
    ):
        return None

    pos = len(PNG_MAGIC)
    total_len = len(png_bytes)
    width = height = bit_depth = color_type = compression = filter_method = interlace = -1
    idat_parts: list[bytes] = []
    seen_ihdr = False
    while pos + 12 <= total_len:
        length = struct.unpack(">I", png_bytes[pos : pos + 4])[0]
        ctype = bytes(png_bytes[pos + 4 : pos + 8])
        data_start = pos + 8
        data_end = data_start + length
        if data_end + 4 > total_len:
            return None
        if zlib.crc32(memoryview(png_bytes)[pos + 4:data_end]) != struct.unpack_from(">I", png_bytes, data_end)[0]:
            return None
        if ctype == b"IHDR":
            if pos != len(PNG_MAGIC) or length != 13:
                return None
            width, height, bit_depth, color_type, compression, filter_method, interlace = struct.unpack(
                ">IIBBBBB", png_bytes[data_start:data_end]
            )
            seen_ihdr = True
        elif ctype == b"IDAT":
            idat_parts.append(bytes(png_bytes[data_start:data_end]))
        elif ctype == b"IEND":
            if length or data_end + 4 != total_len:
                return None
            break
        pos = data_end + 4
    else:
        return None

    if (
        not seen_ihdr
        or not idat_parts
        or bit_depth != 8
        or color_type not in (2, 6)
        or compression != 0
        or filter_method != 0
        or interlace != 0
        or width < 1
        or height < 1
        or width > 8192
        or height > 8192
    ):
        return None

    bpp = 3 if color_type == 2 else 4
    stride = width * bpp
    expected_raw = height * (1 + stride)
    if expected_raw > 64 * 1024 * 1024:
        return None

    try:
        decomp = zlib.decompressobj()
        raw = decomp.decompress(b"".join(idat_parts), expected_raw + 1)
        if len(raw) != expected_raw or not decomp.eof or decomp.unused_data:
            return None
    except zlib.error:
        return None

    pixels = bytearray(height * stride)
    zero_row = bytes(stride)
    for row in range(height):
        src_off = row * (1 + stride)
        ftype = raw[src_off]
        src_row = src_off + 1
        dst_off = row * stride
        prev_off = dst_off - stride
        if ftype == 0:
            pixels[dst_off : dst_off + stride] = raw[src_row : src_row + stride]
        elif ftype == 1:
            for i in range(stride):
                a = pixels[dst_off + i - bpp] if i >= bpp else 0
                pixels[dst_off + i] = (raw[src_row + i] + a) & 0xFF
        elif ftype == 2:
            # PNG Up: a zero delta repeats the decoded row, not its filtered bytes.
            if raw.startswith(zero_row, src_row):
                if row:
                    pixels[dst_off : dst_off + stride] = pixels[prev_off:dst_off]
                continue
            for i in range(stride):
                b = pixels[prev_off + i] if row > 0 else 0
                pixels[dst_off + i] = (raw[src_row + i] + b) & 0xFF
        elif ftype == 3:
            for i in range(stride):
                a = pixels[dst_off + i - bpp] if i >= bpp else 0
                b = pixels[prev_off + i] if row > 0 else 0
                pixels[dst_off + i] = (raw[src_row + i] + ((a + b) >> 1)) & 0xFF
        elif ftype == 4:
            for i in range(stride):
                a = pixels[dst_off + i - bpp] if i >= bpp else 0
                b = pixels[prev_off + i] if row > 0 else 0
                c = pixels[prev_off + i - bpp] if (row > 0 and i >= bpp) else 0
                pixels[dst_off + i] = (raw[src_row + i] + _paeth_predictor(a, b, c)) & 0xFF
        else:
            return None

    cx = max(0, min(width - 1, int(x)))
    cy = max(0, min(height - 1, int(y)))

    def _paint_red(px: int, py: int) -> None:
        if 0 <= px < width and 0 <= py < height:
            off = py * stride + px * bpp
            pixels[off] = 255
            pixels[off + 1] = 32
            pixels[off + 2] = 32
            if bpp == 4:
                pixels[off + 3] = 255

    if width <= 4 or height <= 4:
        _paint_red(cx, cy)
    else:
        outer_r = min(18, max(3, min(width, height) // 3))
        inner_r = max(1, outer_r - 3)
        outer_r2 = outer_r * outer_r
        inner_r2 = inner_r * inner_r
        for dy in range(-outer_r, outer_r + 1):
            py = cy + dy
            if py < 0 or py >= height:
                continue
            dy2 = dy * dy
            for dx in range(-outer_r, outer_r + 1):
                d2 = dx * dx + dy2
                if (inner_r2 <= d2 <= outer_r2) or d2 <= 4:
                    _paint_red(cx + dx, py)

    out_scanlines = bytearray(expected_raw)
    for row in range(height):
        dst_off = row * (1 + stride)
        out_scanlines[dst_off] = 0
        src_off = row * stride
        out_scanlines[dst_off + 1 : dst_off + 1 + stride] = pixels[src_off : src_off + stride]

    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    idat = zlib.compress(bytes(out_scanlines), level=6)
    out_png = PNG_MAGIC + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")
    if len(out_png) > MAX_SCREENSHOT_BYTES:
        return None
    return out_png


def _normalize_click_xy(click_xy: Any) -> dict[str, int] | None:
    if click_xy is None:
        return None
    if isinstance(click_xy, Mapping):
        x, y = click_xy.get("x"), click_xy.get("y")
        if isinstance(x, int) and not isinstance(x, bool) and isinstance(y, int) and not isinstance(y, bool):
            return {"x": x, "y": y}
        return None
    if isinstance(click_xy, (list, tuple)) and len(click_xy) == 2:
        x, y = click_xy[0], click_xy[1]
        if isinstance(x, int) and not isinstance(x, bool) and isinstance(y, int) and not isinstance(y, bool):
            return {"x": x, "y": y}
    return None


def _sanitize_screenshot_ref(name: Any) -> str | None:
    if not isinstance(name, str) or not name.strip():
        return None
    base = name.strip()
    if SCREENSHOT_NAME_RE.fullmatch(base):
        return base
    return None


def _sanitize_dom_ref(name: Any) -> str | None:
    if not isinstance(name, str) or not name.strip():
        return None
    base = name.strip()
    if re.fullmatch(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}\.html$", base):
        return base
    return None


def _dir_size_bytes(path: Path) -> int:
    total = 0
    try:
        for entry in path.iterdir():
            try:
                st = os.lstat(entry)
                if stat.S_ISREG(st.st_mode):
                    total += st.st_size
            except OSError:
                continue
    except OSError:
        return 0
    return total


def _open_nofollow_dir(path: Path) -> int:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    return os.open(str(path), flags)


def _open_nofollow_child_dir(parent_fd: int, name: str) -> int:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    return os.open(name, flags, dir_fd=parent_fd)


def _open_nofollow_child_file(parent_fd: int, name: str) -> int:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    return os.open(name, flags, dir_fd=parent_fd)


class AuditAttemptSession:
    """Writable per-attempt forensic audit recorder (implements ``AuditStepRecorder``)."""

    def __init__(
        self,
        audit_root: Path,
        attempt_id: str,
        *,
        started_at: float,
        async_artifacts: bool = False,
    ) -> None:
        self._attempt_id = validate_attempt_id(attempt_id)
        self._audit_root = Path(audit_root)
        self._attempt_dir = self._audit_root / self._attempt_id
        self._started_at = require_finite_ts(started_at, "started_at")
        self._async_artifacts = bool(async_artifacts)
        self._lock = threading.RLock()
        self._step_seq = 0
        self._screenshots: list[str] = []
        self._closed = False
        self._worker_lock = threading.Lock()
        self._worker_cond = threading.Condition(self._worker_lock)
        self._job_queue: deque[tuple[Any, ...]] = deque()
        self._in_flight = 0
        self._stop_worker = False
        self._worker_thread: threading.Thread | None = None
        self._worker_errors: list[str] = []
        self._deferred_red_rings: list[tuple[int, str, bytes, int, int]] = []
        self._deferred_flush_lock = threading.Lock()
        self._max_queue_size = DEFAULT_ASYNC_QUEUE_MAXSIZE

        if self._audit_root.is_symlink():
            raise PilotUnavailableError("unavailable", "Audit root must not be a symlink")
        self._audit_root.mkdir(parents=True, exist_ok=True)
        if self._audit_root.is_symlink():
            raise PilotUnavailableError("unavailable", "Audit root must not be a symlink")
        try:
            os.chmod(self._audit_root, 0o700)
        except OSError:
            pass

        if self._attempt_dir.is_symlink():
            raise PilotUnavailableError("unavailable", "Attempt audit directory must not be a symlink")
        self._attempt_dir.mkdir(parents=True, exist_ok=True)
        if self._attempt_dir.is_symlink():
            raise PilotUnavailableError("unavailable", "Attempt audit directory must not be a symlink")
        try:
            os.chmod(self._attempt_dir, 0o700)
        except OSError:
            pass

        self._timeline_path = self._attempt_dir / "timeline.jsonl"
        self._summary_path = self._attempt_dir / "attempt.json"
        self._active_lock_path = self._attempt_dir / ".active.lock"
        # Create 0600 O_NOFOLLOW .active.lock so enforce_retention() never prunes an active attempt
        lfd = os.open(
            str(self._active_lock_path),
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        try:
            os.write(lfd, f"{os.getpid()}\n".encode("ascii"))
            os.fsync(lfd)
        finally:
            os.close(lfd)
        try:
            os.chmod(self._active_lock_path, 0o600)
        except OSError:
            pass

    def _record_worker_error(self, seq: int, exc: BaseException) -> None:
        msg = f"step={seq}:{type(exc).__name__}:{sanitize_pilot_text(str(exc))[:200]}"
        with self._worker_lock:
            if len(self._worker_errors) < _MAX_WORKER_ERRORS:
                self._worker_errors.append(msg)

    def _ensure_worker_locked(self) -> bool:
        if self._stop_worker:
            return False
        if self._worker_thread is not None and self._worker_thread.is_alive():
            return True
        thread = threading.Thread(
            target=self._worker_loop,
            name=f"pilot-audit-{self._attempt_id[-8:]}",
            daemon=True,
        )
        self._worker_thread = thread
        thread.start()
        return True

    def _worker_loop(self) -> None:
        while True:
            with self._worker_cond:
                while not self._job_queue and not self._stop_worker:
                    self._worker_cond.wait()
                if not self._job_queue and self._stop_worker:
                    return
                job = self._job_queue.popleft()
            try:
                self._execute_step_job(job)
            except Exception as exc:
                self._record_worker_error(job[0], exc)
            finally:
                with self._worker_cond:
                    self._in_flight -= 1
                    if self._in_flight == 0:
                        self._worker_cond.notify_all()

    def flush_artifacts(self, timeout_s: float = 15.0) -> bool:
        """Drain and fsync all queued background audit artifacts.

        Returns ``True`` iff the queue drained completely within ``timeout_s``
        AND zero background worker errors were recorded (fail-closed).
        """
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        with self._worker_cond:
            while self._in_flight > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._worker_cond.wait(timeout=remaining)
        with self._deferred_flush_lock:
            with self._worker_cond:
                deferred = list(self._deferred_red_rings)
                self._deferred_red_rings.clear()
            for seq, action_str, src_bytes, rx, ry in deferred:
                if time.monotonic() >= deadline:
                    self._record_worker_error(seq, TimeoutError("deferred_red_ring_timeout"))
                    return False
                try:
                    marked_bytes = _render_red_ring_png(src_bytes, rx, ry)
                    if marked_bytes is None:
                        self._record_worker_error(seq, ValueError("deferred_red_ring_render_failed"))
                        continue
                    self.save_screenshot(
                        step_seq=seq,
                        action=action_str,
                        phase="marked",
                        png_bytes=marked_bytes,
                    )
                except Exception as exc:
                    self._record_worker_error(seq, exc)
        with self._worker_cond:
            return len(self._worker_errors) == 0

    def _stop_and_join_worker(self, timeout_s: float = 15.0) -> bool:
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        flushed = self.flush_artifacts(timeout_s=max(0.0, deadline - time.monotonic()))
        with self._worker_cond:
            self._stop_worker = True
            self._worker_cond.notify_all()
            thread = self._worker_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
            if thread.is_alive():
                return False
        return flushed

    def close(self, *, timeout_s: float = 15.0) -> None:
        """Flush queued artifacts, stop worker thread, and release ``.active.lock``."""
        with self._lock:
            self._closed = True
        self._stop_and_join_worker(timeout_s=timeout_s)
        with self._lock:
            try:
                if not self._active_lock_path.is_symlink():
                    self._active_lock_path.unlink(missing_ok=True)
            except OSError:
                pass

    def finalize(
        self,
        summary: Mapping[str, Any] | None = None,
        *,
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        """Deterministically flush all artifacts, optionally write ``attempt.json``, and close."""
        if summary is not None:
            return self.write_summary(summary, timeout_s=timeout_s)
        flushed = self.flush_artifacts(timeout_s=timeout_s)
        with self._worker_lock:
            timed_out = self._in_flight > 0
            errs = list(self._worker_errors)
        if timed_out and "flush_timeout" not in errs:
            errs.append("flush_timeout")
        self.close(timeout_s=timeout_s)
        with self._lock:
            step_count = self._step_seq
        return {
            "attempt_id": self._attempt_id,
            "step_count": step_count,
            "flushed": flushed,
            "audit_worker_errors": errs,
        }

    def __enter__(self) -> AuditAttemptSession:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    @property
    def attempt_id(self) -> str:
        return self._attempt_id

    @property
    def attempt_dir(self) -> Path:
        return self._attempt_dir

    @property
    def async_artifacts(self) -> bool:
        return self._async_artifacts

    @property
    def audit_worker_errors(self) -> tuple[str, ...]:
        with self._worker_lock:
            return tuple(self._worker_errors)

    @property
    def step_count(self) -> int:
        with self._lock:
            return self._step_seq

    @property
    def screenshots(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._screenshots)

    def save_screenshot(
        self,
        *,
        step_seq: int,
        action: str,
        phase: str,
        png_bytes: bytes,
    ) -> str:
        """Validate PNG magic & size cap, save sanitized PNG with 0600 perms, return basename."""
        filename = _validate_screenshot_meta(step_seq, action, phase, png_bytes)
        payload = bytes(png_bytes)
        with self._lock:
            _atomic_write_0600(self._attempt_dir, filename, payload)
            if filename not in self._screenshots:
                self._screenshots.append(filename)
        return filename

    def save_dom_snapshot(
        self,
        *,
        step_seq: int,
        action: str,
        dom_html: str | bytes | None = None,
        html: str | bytes | None = None,
        already_sanitized: bool = False,
    ) -> str:
        """Save redacted DOM snapshot metadata (``NNNN_<action>_dom.html``, 0600; NEVER served as PNG)."""
        payload = dom_html if dom_html is not None else html
        filename = _predict_dom_filename(step_seq, action)
        if isinstance(payload, (bytes, bytearray)):
            text = bytes(payload).decode("utf-8", errors="replace")
        elif isinstance(payload, str):
            text = payload
        else:
            raise PilotValidationError("invalid_request", "dom_snapshot payload must be str or bytes")
        raw_bytes = _sanitize_dom_html_once(text, already_sanitized=already_sanitized)
        with self._lock:
            _atomic_write_0600(self._attempt_dir, filename, raw_bytes)
        return filename

    def _resolve_screenshot_plan(
        self,
        raw: Any,
        *,
        step_seq: int,
        action: str,
        phase: str,
    ) -> tuple[str | None, bytes | None]:
        if raw is None:
            return None, None
        if isinstance(raw, (bytes, bytearray)):
            snap = bytes(raw)
            filename = _validate_screenshot_meta(step_seq, action, phase, snap)
            return filename, snap
        if isinstance(raw, Path):
            if raw.parent == self._attempt_dir and not raw.is_symlink():
                return _sanitize_screenshot_ref(raw.name), None
            return None, None
        if isinstance(raw, str):
            s = raw.strip()
            if not s:
                return None, None
            direct = _sanitize_screenshot_ref(s)
            if direct is not None:
                return direct, None
            p = Path(s)
            if p.parent == self._attempt_dir and not p.is_symlink():
                return _sanitize_screenshot_ref(p.name), None
            return None, None
        return None, None

    def _resolve_dom_plan(
        self,
        raw: Any,
        *,
        step_seq: int,
        action: str,
        is_html_content: bool = False,
    ) -> tuple[str | None, str | bytes | None]:
        if raw is None:
            return None, None
        if isinstance(raw, (bytes, bytearray)):
            return _predict_dom_filename(step_seq, action), bytes(raw)
        if isinstance(raw, Path):
            if raw.parent == self._attempt_dir and not raw.is_symlink():
                return _sanitize_dom_ref(raw.name), None
            return None, None
        if isinstance(raw, str):
            s = raw.strip()
            if not s:
                return None, None
            if not is_html_content:
                direct = _sanitize_dom_ref(s)
                if direct is not None:
                    return direct, None
                p = Path(s)
                if p.parent == self._attempt_dir and not p.is_symlink():
                    ref = _sanitize_dom_ref(p.name)
                    if ref is not None:
                        return ref, None
                if "<" not in s:
                    return None, None
            return _predict_dom_filename(step_seq, action), raw
        return None, None

    def _execute_step_job(self, job: tuple[Any, ...]) -> dict[str, Any]:
        (
            seq,
            action_str,
            b_ref,
            b_bytes,
            a_ref,
            a_bytes,
            m_ref,
            m_bytes,
            want_mark,
            norm_click_xy,
            marker_source_str,
            d_ref,
            d_payload,
            dom_already_sanitized,
            row_snapshot,
        ) = job
        row_out = dict(row_snapshot)
        saved_b = b_ref
        saved_a = a_ref
        saved_m = m_ref
        saved_d = d_ref
        if b_bytes is not None:
            saved_b = self.save_screenshot(step_seq=seq, action=action_str, phase="before", png_bytes=b_bytes)
        if a_bytes is not None:
            saved_a = self.save_screenshot(step_seq=seq, action=action_str, phase="after", png_bytes=a_bytes)
        if m_bytes is not None:
            saved_m = self.save_screenshot(step_seq=seq, action=action_str, phase="marked", png_bytes=m_bytes)
        if saved_m is None and want_mark and norm_click_xy is not None:
            src_bytes: bytes | None = None
            if marker_source_str == "after":
                primary_bytes, fallback_bytes = a_bytes, b_bytes
                primary_ref, fallback_ref = saved_a, saved_b
            else:
                primary_bytes, fallback_bytes = b_bytes, a_bytes
                primary_ref, fallback_ref = saved_b, saved_a
            for cand in (primary_bytes, fallback_bytes):
                if cand is not None:
                    src_bytes = cand
                    break
            if src_bytes is None:
                for ref_name in (primary_ref, fallback_ref):
                    if ref_name is not None:
                        ref_path = self._attempt_dir / ref_name
                        if ref_path.is_file() and not ref_path.is_symlink():
                            try:
                                src_bytes = ref_path.read_bytes()
                                break
                            except OSError:
                                pass
            if src_bytes is not None:
                if self._async_artifacts:
                    # Defer pure-Python Paeth decode/encode out of the betting hot path
                    # so it cannot contend on the GIL mid-prepare_leg; flush_artifacts()
                    # drains and fsyncs all deferred marked PNGs before attempt.json.
                    slug = _ACTION_SLUG_RE.sub("_", action_str.strip().lower()).strip("_")[:48] or "step"
                    cand_m = f"{seq:04d}_{slug}_marked.png"
                    if SCREENSHOT_NAME_RE.fullmatch(cand_m):
                        saved_m = cand_m
                    with self._worker_lock:
                        self._deferred_red_rings.append(
                            (seq, action_str, src_bytes, norm_click_xy["x"], norm_click_xy["y"])
                        )
                else:
                    marked_bytes = _render_red_ring_png(src_bytes, norm_click_xy["x"], norm_click_xy["y"])
                    if marked_bytes is not None:
                        saved_m = self.save_screenshot(
                            step_seq=seq,
                            action=action_str,
                            phase="marked",
                            png_bytes=marked_bytes,
                        )
        if d_payload is not None:
            saved_d = self.save_dom_snapshot(
                step_seq=seq,
                action=action_str,
                dom_html=d_payload,
                already_sanitized=dom_already_sanitized,
            )
        row_out["before_screenshot"] = saved_b
        row_out["after_screenshot"] = saved_a
        row_out["marked_screenshot"] = saved_m
        row_out["dom_snapshot"] = saved_d
        line = json.dumps(sanitize_pilot_payload(row_out), ensure_ascii=False, separators=(",", ":")) + "\n"
        line_bytes = line.encode("utf-8")
        with self._lock:
            fd = os.open(
                str(self._timeline_path),
                os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            try:
                _write_all_fd(fd, line_bytes)
                os.fsync(fd)
            finally:
                os.close(fd)
            try:
                os.chmod(self._timeline_path, 0o600)
            except OSError:
                pass
        return row_out

    def record_step(
        self,
        *,
        bookmaker: str,
        state: str,
        action: str,
        outcome: str,
        leg: str | None = None,
        selector: str | None = None,
        frame_url: str | None = None,
        element_text: str | None = None,
        click_xy: tuple[int, int] | Mapping[str, int] | None = None,
        expected_odds: Decimal | str | None = None,
        observed_odds: Decimal | str | None = None,
        stake_cents: int | None = None,
        ticket_id: str | None = None,
        error_code: str | None = None,
        error: str | None = None,
        before_screenshot: str | bytes | Path | None = None,
        after_screenshot: str | bytes | Path | None = None,
        marked_screenshot: str | bytes | Path | None = None,
        before_png: str | bytes | Path | None = None,
        after_png: str | bytes | Path | None = None,
        marked_png: str | bytes | Path | None = None,
        dom_snapshot: str | bytes | Path | None = None,
        dom_html: str | bytes | None = None,
        dom_sanitized: bool = False,
        mark_click: bool | None = None,
        marker_source: str | None = None,
        meta: Mapping[str, Any] | None = None,
        ts: float | str | None = None,
    ) -> dict[str, Any]:
        """Append one sanitized step object to ``timeline.jsonl`` (preserving PNGs & redacted DOMs)."""
        if ts is None:
            step_ts = self._started_at
        else:
            parsed_ts = parse_timestamp_float(ts)
            if parsed_ts is None:
                raise ValueError(f"ts must be a finite numeric or ISO-8601 timestamp, got {ts!r}")
            step_ts = parsed_ts
        elapsed_ms = max(0, int(round((step_ts - self._started_at) * 1000)))
        stake_eur_val: int | str | None = None
        if isinstance(stake_cents, int) and not isinstance(stake_cents, bool):
            stake_eur_val = stake_cents // 100 if stake_cents % 100 == 0 else format_eur_exact(stake_cents)[0]

        action_str = str(action)
        norm_click_xy = _normalize_click_xy(click_xy)
        before_in = before_screenshot if before_screenshot is not None else before_png
        after_in = after_screenshot if after_screenshot is not None else after_png
        marked_in = marked_screenshot if marked_screenshot is not None else marked_png
        marker_source_str = str(marker_source or "before").strip().lower()

        with self._lock:
            seq = self._step_seq + 1
            b_ref, b_bytes = self._resolve_screenshot_plan(before_in, step_seq=seq, action=action_str, phase="before")
            a_ref, a_bytes = self._resolve_screenshot_plan(after_in, step_seq=seq, action=action_str, phase="after")
            m_ref, m_bytes = self._resolve_screenshot_plan(marked_in, step_seq=seq, action=action_str, phase="marked")
            d_ref, d_payload = (
                self._resolve_dom_plan(dom_snapshot, step_seq=seq, action=action_str, is_html_content=False)
                if dom_snapshot is not None
                else self._resolve_dom_plan(dom_html, step_seq=seq, action=action_str, is_html_content=True)
            )
            self._step_seq = seq
            want_mark = bool(m_ref is None and mark_click is True and norm_click_xy is not None)
            predicted_m_ref = m_ref
            if want_mark and (b_ref is not None or a_ref is not None):
                slug = _ACTION_SLUG_RE.sub("_", action_str.strip().lower()).strip("_")[:48] or "step"
                cand_m = f"{seq:04d}_{slug}_marked.png"
                if SCREENSHOT_NAME_RE.fullmatch(cand_m):
                    predicted_m_ref = cand_m

            meta_dict = dict(meta or {})
            # The timeline can show structure, never page text, attributes or executable HTML.
            if d_ref and isinstance(dom_html, str):
                outline = "".join(f"<{m[1]}>" for m in islice(_DOM_TAG.finditer(dom_html), 128))
                meta_dict["dom_outline"] = outline

            row: dict[str, Any] = {
                "step_seq": seq,
                "ts_utc": format_utc_iso(step_ts),
                "ts": step_ts,
                "elapsed_ms": elapsed_ms,
                "bookmaker": sanitize_pilot_text(str(bookmaker)),
                "leg": str(leg) if leg is not None else None,
                "state": str(state),
                "action": sanitize_pilot_text(action_str),
                "selector": sanitize_pilot_text(selector) if selector is not None else None,
                "frame_url": strip_url_query(frame_url) if frame_url is not None else None,
                "element_text": sanitize_pilot_text(element_text)[:256] if element_text is not None else None,
                "click_xy": dict(norm_click_xy) if norm_click_xy is not None else None,
                "expected_odds": safe_decimal_str(expected_odds) if isinstance(expected_odds, Decimal) else (sanitize_pilot_text(str(expected_odds))[:64] if expected_odds is not None else None),
                "observed_odds": safe_decimal_str(observed_odds) if isinstance(observed_odds, Decimal) else (sanitize_pilot_text(str(observed_odds))[:64] if observed_odds is not None else None),
                "stake_cents": stake_cents if (isinstance(stake_cents, int) and not isinstance(stake_cents, bool)) else None,
                "stake_eur": stake_eur_val,
                "ticket_id": sanitize_pilot_text(ticket_id) if ticket_id is not None else None,
                "outcome": sanitize_pilot_text(str(outcome)),
                "error_code": sanitize_pilot_text(error_code) if error_code is not None else None,
                "error": sanitize_pilot_text(error)[:512] if error is not None else None,
                "before_screenshot": b_ref,
                "after_screenshot": a_ref,
                "marked_screenshot": predicted_m_ref,
                "dom_snapshot": d_ref,
                "mark_click": bool(mark_click) if isinstance(mark_click, bool) else None,
                "marker_source": sanitize_pilot_text(str(marker_source))[:64] if marker_source is not None else None,
                "meta": sanitize_pilot_payload(meta_dict),
            }
            job = (
                seq,
                action_str,
                b_ref,
                b_bytes,
                a_ref,
                a_bytes,
                m_ref,
                m_bytes,
                want_mark,
                dict(norm_click_xy) if norm_click_xy is not None else None,
                marker_source_str,
                d_ref,
                d_payload,
                bool(dom_sanitized),
                dict(row),
            )
            if not self._async_artifacts:
                return self._execute_step_job(job)

            enqueued = False
            with self._worker_cond:
                if (
                    not self._closed
                    and not self._stop_worker
                    and len(self._job_queue) < self._max_queue_size
                    and self._ensure_worker_locked()
                ):
                    self._job_queue.append(job)
                    self._in_flight += 1
                    self._worker_cond.notify()
                    enqueued = True
            if enqueued:
                return row

        # Queue full or closed: drain queued prior steps first so seq order stays strictly monotonic.
        self.flush_artifacts()
        return self._execute_step_job(job)

    def write_summary(self, summary: Mapping[str, Any], *, timeout_s: float = 15.0) -> dict[str, Any]:
        """Flush queued artifacts, atomically write sanitized ``attempt.json`` (0600), and close."""
        self.flush_artifacts(timeout_s=timeout_s)
        with self._worker_lock:
            timed_out = self._in_flight > 0
            worker_errs = list(self._worker_errors)
        if timed_out and "flush_timeout" not in worker_errs:
            worker_errs.append("flush_timeout")
        with self._lock:
            clean = sanitize_pilot_payload(dict(summary))
            assert isinstance(clean, dict)
            if isinstance(summary.get("latency_waterfall"), Mapping):
                clean["latency_waterfall"] = sanitize_latency_waterfall(summary["latency_waterfall"])
            clean["attempt_id"] = self._attempt_id
            clean["step_count"] = self._step_seq
            if self._async_artifacts or worker_errs:
                clean["audit_worker_errors"] = worker_errs
            pngs = sorted(
                p.name
                for p in self._attempt_dir.iterdir()
                if p.is_file() and not p.is_symlink() and SCREENSHOT_NAME_RE.fullmatch(p.name)
            )
            clean["screenshot_count"] = len(pngs)
            data = json.dumps(clean, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
            _atomic_write_0600(self._attempt_dir, "attempt.json", data)
        self.close(timeout_s=timeout_s)
        return clean


class PilotAuditStore:
    """Manager and hardened reader for ``/var/lib/surebet-phase-b/audit/<attempt_id>/`` bundles."""

    def __init__(
        self,
        audit_root: str | Path,
        *,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
    ) -> None:
        self.audit_root = Path(audit_root)
        self.max_attempts = int(max_attempts)
        self.max_total_bytes = int(max_total_bytes)
        self._lock = threading.RLock()

    def ensure_root(self) -> Path:
        if self.audit_root.is_symlink():
            raise PilotUnavailableError("unavailable", "Audit root must not be a symlink")
        self.audit_root.mkdir(parents=True, exist_ok=True)
        if self.audit_root.is_symlink():
            raise PilotUnavailableError("unavailable", "Audit root must not be a symlink")
        try:
            os.chmod(self.audit_root, 0o700)
        except OSError:
            pass
        return self.audit_root

    def start_attempt(
        self,
        *,
        attempt_id: str | None = None,
        started_at: float | None = None,
        dry_run: bool = True,
        async_artifacts: bool = False,
    ) -> AuditAttemptSession:
        del dry_run  # Local audit records both modes identically.
        ts = time.time() if started_at is None else require_finite_ts(started_at, "started_at")
        aid = generate_attempt_id(ts) if attempt_id is None else validate_attempt_id(attempt_id)
        return AuditAttemptSession(self.ensure_root(), aid, started_at=ts, async_artifacts=async_artifacts)

    def enforce_retention(self, *, protect_attempt_ids: set[str] | frozenset[str] = frozenset()) -> list[str]:
        """Evict oldest attempt bundles exceeding ``max_attempts`` or ``max_total_bytes``."""
        with self._lock:
            if not self.audit_root.exists() or self.audit_root.is_symlink():
                return []
            dirs: list[tuple[str, Path, int]] = []
            for entry in self.audit_root.iterdir():
                if not entry.is_dir() or entry.is_symlink():
                    continue
                if not ATTEMPT_ID_RE.fullmatch(entry.name):
                    continue
                dirs.append((entry.name, entry, _dir_size_bytes(entry)))
            # Chronological ascending (oldest first)
            dirs.sort(key=lambda item: item[0])
            total_bytes = sum(sz for _, _, sz in dirs)
            remaining = len(dirs)
            deleted: list[str] = []
            for name, path, sz in dirs:
                if remaining <= self.max_attempts and total_bytes <= self.max_total_bytes:
                    break
                if name in protect_attempt_ids:
                    continue
                if (path / ".active.lock").exists() or (path / ".audit.lock").exists():
                    continue
                try:
                    shutil.rmtree(path)
                    deleted.append(name)
                    remaining -= 1
                    total_bytes -= sz
                except OSError:
                    continue
            return deleted

    def _read_json_nofollow(self, attempt_dir_fd: int, filename: str, *, max_bytes: int = MAX_ATTEMPT_JSON_BYTES) -> Any:
        try:
            fd = _open_nofollow_child_file(attempt_dir_fd, filename)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise PilotNotFoundError("not_found", f"Unreadable audit file: {exc.strerror or 'error'}") from exc
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
                return None
            with os.fdopen(fd, "rb") as fh:
                raw = fh.read(max_bytes + 1)
                fd = -1
            if len(raw) > max_bytes:
                return None
            return json.loads(raw.decode("utf-8"))
        except (ValueError, OSError):
            return None
        finally:
            if fd >= 0:
                os.close(fd)

    def _list_png_names_in_dir(self, attempt_dir: Path) -> list[str]:
        out: list[str] = []
        try:
            for entry in attempt_dir.iterdir():
                if entry.is_symlink() or not entry.is_file():
                    continue
                if SCREENSHOT_NAME_RE.fullmatch(entry.name):
                    out.append(entry.name)
        except OSError:
            return []
        return sorted(out)

    def _normalize_summary(self, attempt_id: str, raw: Mapping[str, Any], pngs: list[str]) -> dict[str, Any]:
        clean = sanitize_pilot_payload(dict(raw))
        assert isinstance(clean, dict)
        clean["attempt_id"] = attempt_id
        started_f = parse_timestamp_float(clean.get("started_at"))
        finished_f = parse_timestamp_float(clean.get("finished_at"))
        clean["started_at"] = started_f
        clean["finished_at"] = finished_f
        clean.setdefault("duration_ms", None)
        if not clean.get("date_bratislava") and started_f is not None:
            clean["date_bratislava"] = bratislava_local_dt(started_f).strftime("%Y-%m-%d")
        clean.setdefault("mode", "DRY_RUN")
        clean.setdefault("status", "ABORTED")
        clean.setdefault("execution_state", None)
        clean.setdefault("match", "")
        clean.setdefault("sport", "")
        clean.setdefault("market", "")
        clean.setdefault("roi_pct", None)
        clean.setdefault("unverified_pilot_override", False)
        clean.setdefault("unverified_override_reasons", [])
        clean.setdefault("total_stake_eur", 0)
        clean.setdefault("guaranteed_net_profit_eur", None)
        clean.setdefault(
            "leg1",
            {
                "bookmaker": PILOT_LEG1_BOOKMAKER,
                "selection": None,
                "expected_odds": None,
                "observed_odds": None,
                "stake_eur": None,
                "ticket_id": None,
                "outcome": None,
            },
        )
        clean.setdefault(
            "leg2",
            {
                "bookmaker": PILOT_LEG2_BOOKMAKER,
                "selection": None,
                "expected_odds": None,
                "observed_odds": None,
                "stake_eur": None,
                "ticket_id": None,
                "outcome": None,
            },
        )
        clean.setdefault(
            "storno",
            {
                "triggered": False,
                "status": None,
                "dual_proof_confirmed": False,
                "ticket_id": None,
            },
        )
        clean.setdefault("error_code", None)
        clean.setdefault("error_message", None)
        clean.setdefault("step_count", 0)
        clean["screenshot_count"] = len(pngs)
        if isinstance(raw.get("latency_waterfall"), Mapping):
            clean["latency_waterfall"] = sanitize_latency_waterfall(raw["latency_waterfall"])
        return clean

    def count_attempts(self) -> int:
        if not self.audit_root.exists() or self.audit_root.is_symlink():
            return 0
        count = 0
        try:
            for entry in self.audit_root.iterdir():
                if entry.is_dir() and not entry.is_symlink() and ATTEMPT_ID_RE.fullmatch(entry.name):
                    count += 1
        except OSError:
            return 0
        return count

    def list_attempts(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        status: str = "all",
        mode: str = "all",
        date: str | None = None,
    ) -> dict[str, Any]:
        """List audit summaries newest-first (matches ``GET /api/pilot/audits``)."""
        if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= 200):
            raise PilotValidationError("invalid_request", "limit must be integer in 1..200")
        if isinstance(offset, bool) or not isinstance(offset, int) or not (0 <= offset <= 100_000):
            raise PilotValidationError("invalid_request", "offset must be integer in 0..100000")
        if status not in _VALID_STATUS_FILTERS:
            raise PilotValidationError("invalid_request", f"Invalid status filter: {status!r}")
        mode_norm = str(mode or "all").strip().upper()
        if mode_norm not in ("ALL", "LIVE", "DRY_RUN"):
            raise PilotValidationError("invalid_request", f"Invalid mode filter: {mode!r}")
        if date is not None:
            if not isinstance(date, str) or not _DATE_RE.fullmatch(date):
                raise PilotValidationError("invalid_request", "date must be YYYY-MM-DD")

        if not self.audit_root.exists() or self.audit_root.is_symlink():
            return {
                "schema": PILOT_AUDITS_LIST_SCHEMA,
                "total": 0,
                "limit": limit,
                "offset": offset,
                "items": [],
            }

        try:
            root_fd = _open_nofollow_dir(self.audit_root)
        except OSError as exc:
            raise PilotUnavailableError("unavailable", "Audit root unavailable") from exc

        items: list[dict[str, Any]] = []
        try:
            names = sorted(
                (
                    e.name
                    for e in self.audit_root.iterdir()
                    if e.is_dir() and not e.is_symlink() and ATTEMPT_ID_RE.fullmatch(e.name)
                ),
                reverse=True,
            )
            for aid in names:
                try:
                    dir_fd = _open_nofollow_child_dir(root_fd, aid)
                except OSError:
                    continue
                try:
                    raw = self._read_json_nofollow(dir_fd, "attempt.json")
                finally:
                    os.close(dir_fd)
                if not isinstance(raw, Mapping):
                    continue
                pngs = self._list_png_names_in_dir(self.audit_root / aid)
                summary = self._normalize_summary(aid, raw, pngs)
                if status != "all" and str(summary.get("status")) != status:
                    continue
                if mode_norm != "ALL" and str(summary.get("mode", "")).upper() != mode_norm:
                    continue
                if date is not None and str(summary.get("date_bratislava") or "") != date:
                    continue
                items.append(summary)
        finally:
            os.close(root_fd)

        # Sort newest started_at first, tie-break by attempt_id descending
        items.sort(key=lambda r: (float(r.get("started_at") or 0.0), str(r.get("attempt_id") or "")), reverse=True)
        total = len(items)
        sliced = items[offset : offset + limit]
        return {
            "schema": PILOT_AUDITS_LIST_SCHEMA,
            "total": total,
            "limit": limit,
            "offset": offset,
            "items": sliced,
        }

    def read_attempt(
        self,
        attempt_id: str,
        *,
        max_timeline_steps: int = DEFAULT_MAX_TIMELINE_STEPS,
    ) -> dict[str, Any]:
        """Read sanitized attempt detail + inline timeline (matches ``GET /api/pilot/audits/{attempt_id}``)."""
        aid = validate_attempt_id(attempt_id)
        if not self.audit_root.exists() or self.audit_root.is_symlink():
            raise PilotNotFoundError("not_found", "Audit attempt not found")

        try:
            root_fd = _open_nofollow_dir(self.audit_root)
        except OSError as exc:
            raise PilotUnavailableError("unavailable", "Audit root unavailable") from exc

        try:
            try:
                dir_fd = _open_nofollow_child_dir(root_fd, aid)
            except FileNotFoundError as exc:
                raise PilotNotFoundError("not_found", "Audit attempt not found") from exc
            except OSError as exc:
                raise PilotNotFoundError("not_found", "Audit attempt not accessible") from exc

            try:
                raw_summary = self._read_json_nofollow(dir_fd, "attempt.json")
                if not isinstance(raw_summary, Mapping):
                    raise PilotNotFoundError("not_found", "Audit summary missing")

                pngs = self._list_png_names_in_dir(self.audit_root / aid)
                summary = self._normalize_summary(aid, raw_summary, pngs)

                timeline: list[dict[str, Any]] = []
                truncated = False
                try:
                    tfd = _open_nofollow_child_file(dir_fd, "timeline.jsonl")
                except FileNotFoundError:
                    tfd = -1
                except OSError:
                    tfd = -1

                if tfd >= 0:
                    try:
                        st = os.fstat(tfd)
                        if stat.S_ISREG(st.st_mode):
                            with os.fdopen(tfd, "rb") as fh:
                                tfd = -1
                                raw_tl = fh.read(MAX_TIMELINE_BYTES + 1)
                            if len(raw_tl) > MAX_TIMELINE_BYTES:
                                truncated = True
                                raw_tl = raw_tl[:MAX_TIMELINE_BYTES]
                                # Drop potentially incomplete trailing line
                                last_nl = raw_tl.rfind(b"\n")
                                raw_tl = raw_tl[:last_nl] if last_nl >= 0 else b""
                            for line in raw_tl.decode("utf-8", errors="replace").splitlines():
                                s = line.strip()
                                if not s:
                                    continue
                                if len(timeline) >= max_timeline_steps:
                                    truncated = True
                                    break
                                try:
                                    parsed = json.loads(s)
                                except ValueError:
                                    continue
                                if not isinstance(parsed, Mapping):
                                    continue
                                clean_row = sanitize_pilot_payload(dict(parsed))
                                assert isinstance(clean_row, dict)
                                if isinstance(clean_row.get("frame_url"), str) and clean_row["frame_url"]:
                                    clean_row["frame_url"] = strip_url_query(clean_row["frame_url"])
                                clean_row["click_xy"] = _normalize_click_xy(clean_row.get("click_xy"))
                                for key in ("before_screenshot", "after_screenshot", "marked_screenshot"):
                                    ref = _sanitize_screenshot_ref(clean_row.get(key))
                                    clean_row[key] = ref
                                    clean_row[f"{key}_url"] = (
                                        f"/api/pilot/audits/{aid}/screenshot/{ref}" if ref else None
                                    )
                                clean_row["dom_snapshot"] = _sanitize_dom_ref(clean_row.get("dom_snapshot"))
                                timeline.append(clean_row)
                    finally:
                        if tfd >= 0:
                            os.close(tfd)
            finally:
                os.close(dir_fd)
        finally:
            os.close(root_fd)

        return {
            "schema": PILOT_AUDIT_DETAIL_SCHEMA,
            "attempt_id": aid,
            "summary": summary,
            "screenshots": pngs,
            "timeline_truncated": truncated,
            "timeline": timeline,
        }

    def read_screenshot_bytes(self, attempt_id: str, filename: str) -> bytes:
        """Read validated sanitized PNG bytes with O_NOFOLLOW defense-in-depth at every path component."""
        aid = validate_attempt_id(attempt_id)
        fname = validate_screenshot_filename(filename)

        if not self.audit_root.exists() or self.audit_root.is_symlink():
            raise PilotNotFoundError("not_found", "Screenshot not found")

        try:
            root_fd = _open_nofollow_dir(self.audit_root)
        except OSError as exc:
            raise PilotUnavailableError("unavailable", "Audit root unavailable") from exc

        try:
            try:
                dir_fd = _open_nofollow_child_dir(root_fd, aid)
            except FileNotFoundError as exc:
                raise PilotNotFoundError("not_found", "Attempt not found") from exc
            except OSError as exc:
                raise PilotValidationError("invalid_request", "Attempt path rejected") from exc

            try:
                # Double-check resolved containment as defense-in-depth alongside O_NOFOLLOW
                root_real = self.audit_root.resolve()
                attempt_real = (self.audit_root / aid).resolve()
                file_real = (self.audit_root / aid / fname).resolve()
                if attempt_real.parent != root_real or file_real.parent != attempt_real:
                    raise PilotValidationError("invalid_request", "Path traversal rejected")

                try:
                    ffd = _open_nofollow_child_file(dir_fd, fname)
                except FileNotFoundError as exc:
                    raise PilotNotFoundError("not_found", "Screenshot not found") from exc
                except OSError as exc:
                    raise PilotValidationError("invalid_request", "Screenshot path rejected") from exc

                try:
                    st = os.fstat(ffd)
                    if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > MAX_SCREENSHOT_BYTES:
                        raise PilotValidationError("invalid_request", "Invalid screenshot file size or type")
                    with os.fdopen(ffd, "rb") as fh:
                        ffd = -1
                        data = fh.read(MAX_SCREENSHOT_BYTES + 1)
                    if len(data) > MAX_SCREENSHOT_BYTES or not data.startswith(PNG_MAGIC):
                        raise PilotValidationError("invalid_request", "Screenshot failed PNG header verification")
                    return data
                finally:
                    if ffd >= 0:
                        os.close(ffd)
            finally:
                os.close(dir_fd)
        finally:
            os.close(root_fd)


__all__ = [
    "ATTEMPT_ID_RE",
    "AuditAttemptSession",
    "DEFAULT_MAX_ATTEMPTS",
    "DEFAULT_MAX_TIMELINE_STEPS",
    "DEFAULT_MAX_TOTAL_BYTES",
    "MAX_SCREENSHOT_BYTES",
    "PNG_MAGIC",
    "PilotAuditStore",
    "SCREENSHOT_NAME_RE",
    "format_utc_iso",
    "generate_attempt_id",
    "validate_attempt_id",
    "validate_screenshot_filename",
]
