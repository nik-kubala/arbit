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
import threading
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from .pilot_contracts import (
    PILOT_AUDITS_LIST_SCHEMA,
    PILOT_AUDIT_DETAIL_SCHEMA,
    PILOT_LEG1_BOOKMAKER,
    PILOT_LEG2_BOOKMAKER,
    PilotNotFoundError,
    PilotUnavailableError,
    PilotValidationError,
    format_eur_exact,
    parse_timestamp_float,
    require_finite_ts,
    safe_decimal_str,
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

ATTEMPT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,127}$")
SCREENSHOT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}\.png$")
_ACTION_SLUG_RE = re.compile(r"[^a-z0-9_]+")
_VALID_PHASES: frozenset[str] = frozenset({"before", "after", "marked", "error", "proof"})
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
    ) -> None:
        self._attempt_id = validate_attempt_id(attempt_id)
        self._audit_root = Path(audit_root)
        self._attempt_dir = self._audit_root / self._attempt_id
        self._started_at = require_finite_ts(started_at, "started_at")
        self._lock = threading.RLock()
        self._step_seq = 0
        self._screenshots: list[str] = []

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

    @property
    def attempt_id(self) -> str:
        return self._attempt_id

    @property
    def attempt_dir(self) -> Path:
        return self._attempt_dir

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
        if isinstance(step_seq, bool) or not isinstance(step_seq, int) or step_seq < 0 or step_seq > 9999:
            raise PilotValidationError("invalid_request", f"Invalid step_seq for screenshot: {step_seq!r}")
        phase_norm = str(phase).strip().lower()
        if phase_norm not in _VALID_PHASES:
            raise PilotValidationError("invalid_request", f"Invalid screenshot phase: {phase!r}")
        if not isinstance(png_bytes, (bytes, bytearray)) or len(png_bytes) < len(PNG_MAGIC):
            raise PilotValidationError("invalid_request", "Screenshot payload must be non-empty PNG bytes")
        if not bytes(png_bytes[: len(PNG_MAGIC)]) == PNG_MAGIC:
            raise PilotValidationError("invalid_request", "Screenshot payload lacks valid PNG magic header")
        if len(png_bytes) > MAX_SCREENSHOT_BYTES:
            raise PilotValidationError("invalid_request", f"Screenshot exceeds {MAX_SCREENSHOT_BYTES} bytes")

        slug = _ACTION_SLUG_RE.sub("_", str(action).strip().lower()).strip("_")[:48] or "step"
        filename = f"{step_seq:04d}_{slug}_{phase_norm}.png"
        validate_screenshot_filename(filename)

        dest = self._attempt_dir / filename
        tmp = self._attempt_dir / f".tmp_{secrets.token_hex(6)}_{filename}"
        with self._lock:
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
            try:
                os.write(fd, bytes(png_bytes))
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, dest)
            try:
                os.chmod(dest, 0o600)
            except OSError:
                pass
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
    ) -> str:
        """Save redacted DOM snapshot metadata (``NNNN_<action>_dom.html``, 0600; NEVER served as PNG)."""
        payload = dom_html if dom_html is not None else html
        if isinstance(step_seq, bool) or not isinstance(step_seq, int) or step_seq < 0 or step_seq > 9999:
            raise PilotValidationError("invalid_request", f"Invalid step_seq for dom_snapshot: {step_seq!r}")
        if isinstance(payload, (bytes, bytearray)):
            text = bytes(payload).decode("utf-8", errors="replace")
        elif isinstance(payload, str):
            text = payload
        else:
            raise PilotValidationError("invalid_request", "dom_snapshot payload must be str or bytes")
        clean_text = sanitize_pilot_text(text)
        raw_bytes = clean_text.encode("utf-8")
        if len(raw_bytes) > MAX_DOM_SNAPSHOT_BYTES:
            raw_bytes = raw_bytes[:MAX_DOM_SNAPSHOT_BYTES]

        slug = _ACTION_SLUG_RE.sub("_", str(action).strip().lower()).strip("_")[:48] or "step"
        filename = f"{step_seq:04d}_{slug}_dom.html"
        if _sanitize_dom_ref(filename) is None:
            raise PilotValidationError("invalid_request", "Invalid DOM snapshot filename")

        dest = self._attempt_dir / filename
        tmp = self._attempt_dir / f".tmp_{secrets.token_hex(6)}_{filename}"
        with self._lock:
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
            try:
                os.write(fd, raw_bytes)
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, dest)
            try:
                os.chmod(dest, 0o600)
            except OSError:
                pass
        return filename

    def _ingest_screenshot_input(
        self,
        raw: Any,
        *,
        step_seq: int,
        action: str,
        phase: str,
    ) -> str | None:
        if raw is None:
            return None
        if isinstance(raw, (bytes, bytearray)):
            return self.save_screenshot(step_seq=step_seq, action=action, phase=phase, png_bytes=bytes(raw))
        if isinstance(raw, Path):
            if raw.parent == self._attempt_dir and not raw.is_symlink():
                return _sanitize_screenshot_ref(raw.name)
            return None
        if isinstance(raw, str):
            s = raw.strip()
            if not s:
                return None
            direct = _sanitize_screenshot_ref(s)
            if direct is not None:
                return direct
            # Tolerate full path strictly inside attempt_dir (normalize to flat basename)
            p = Path(s)
            if p.parent == self._attempt_dir and not p.is_symlink():
                return _sanitize_screenshot_ref(p.name)
            return None
        return None

    def _ingest_dom_input(self, raw: Any, *, step_seq: int, action: str, is_html_content: bool = False) -> str | None:
        if raw is None:
            return None
        if isinstance(raw, (bytes, bytearray)):
            return self.save_dom_snapshot(step_seq=step_seq, action=action, dom_html=bytes(raw))
        if isinstance(raw, Path):
            if raw.parent == self._attempt_dir and not raw.is_symlink():
                return _sanitize_dom_ref(raw.name)
            return None
        if isinstance(raw, str):
            s = raw.strip()
            if not s:
                return None
            if not is_html_content:
                direct = _sanitize_dom_ref(s)
                if direct is not None:
                    return direct
                p = Path(s)
                if p.parent == self._attempt_dir and not p.is_symlink():
                    ref = _sanitize_dom_ref(p.name)
                    if ref is not None:
                        return ref
                if "<" not in s:
                    return None
            return self.save_dom_snapshot(step_seq=step_seq, action=action, dom_html=raw)
        return None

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

        with self._lock:
            self._step_seq += 1
            seq = self._step_seq
            b_ref = self._ingest_screenshot_input(
                before_screenshot if before_screenshot is not None else before_png,
                step_seq=seq,
                action=str(action),
                phase="before",
            )
            a_ref = self._ingest_screenshot_input(
                after_screenshot if after_screenshot is not None else after_png,
                step_seq=seq,
                action=str(action),
                phase="after",
            )
            m_ref = self._ingest_screenshot_input(
                marked_screenshot if marked_screenshot is not None else marked_png,
                step_seq=seq,
                action=str(action),
                phase="marked",
            )
            d_ref = (
                self._ingest_dom_input(dom_snapshot, step_seq=seq, action=str(action), is_html_content=False)
                if dom_snapshot is not None
                else self._ingest_dom_input(dom_html, step_seq=seq, action=str(action), is_html_content=True)
            )
            row: dict[str, Any] = {
                "step_seq": seq,
                "ts_utc": format_utc_iso(step_ts),
                "ts": step_ts,
                "elapsed_ms": elapsed_ms,
                "bookmaker": sanitize_pilot_text(str(bookmaker)),
                "leg": str(leg) if leg is not None else None,
                "state": str(state),
                "action": sanitize_pilot_text(str(action)),
                "selector": sanitize_pilot_text(selector) if selector is not None else None,
                "frame_url": strip_url_query(frame_url) if frame_url is not None else None,
                "element_text": sanitize_pilot_text(element_text)[:256] if element_text is not None else None,
                "click_xy": _normalize_click_xy(click_xy),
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
                "marked_screenshot": m_ref,
                "dom_snapshot": d_ref,
                "meta": sanitize_pilot_payload(dict(meta or {})),
            }
            line = json.dumps(sanitize_pilot_payload(row), ensure_ascii=False, separators=(",", ":")) + "\n"
            fd = os.open(
                str(self._timeline_path),
                os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            try:
                os.write(fd, line.encode("utf-8"))
                os.fsync(fd)
            finally:
                os.close(fd)
            try:
                os.chmod(self._timeline_path, 0o600)
            except OSError:
                pass
            return row

    def write_summary(self, summary: Mapping[str, Any]) -> dict[str, Any]:
        """Atomically write sanitized ``attempt.json`` summary (0600)."""
        with self._lock:
            clean = sanitize_pilot_payload(dict(summary))
            assert isinstance(clean, dict)
            clean["attempt_id"] = self._attempt_id
            clean["step_count"] = self._step_seq
            pngs = sorted(
                p.name
                for p in self._attempt_dir.iterdir()
                if p.is_file() and not p.is_symlink() and SCREENSHOT_NAME_RE.fullmatch(p.name)
            )
            clean["screenshot_count"] = len(pngs)
            data = json.dumps(clean, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
            tmp = self._attempt_dir / f".tmp_{secrets.token_hex(6)}_attempt.json"
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
            try:
                os.write(fd, data)
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, self._summary_path)
            try:
                os.chmod(self._summary_path, 0o600)
            except OSError:
                pass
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

    def start_attempt(self, *, attempt_id: str | None = None, started_at: float | None = None) -> AuditAttemptSession:
        ts = time.time() if started_at is None else require_finite_ts(started_at, "started_at")
        aid = generate_attempt_id(ts) if attempt_id is None else validate_attempt_id(attempt_id)
        return AuditAttemptSession(self.ensure_root(), aid, started_at=ts)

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
