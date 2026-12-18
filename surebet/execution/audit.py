"""Forensic step-by-step click, screenshot & DOM audit trail recorder (Phase B).

Provides per-attempt isolated audit directories (``0700`` dirs, ``0600`` files),
append-only fsync-safe ``timeline.jsonl``, atomic ``attempt.json`` summaries
aligned with ``AG-PILOT-CORE`` and ``AG-UI-SESSIONS``, raw before/after PNG
screenshots, red-ring ``(x, y)`` click marker overlays rendered strictly on
saved PNG copies (NEVER mutating bookmaker DOM, with both Pillow and pure-Python
stdlib PNG codec support), fail-closed DOM/text/metadata secret & PII redaction
with bounded snapshot truncation, and bounded retention pruning (count and
total-byte caps) with strict active-attempt immunity and path-traversal /
symlink protection.
"""
from __future__ import annotations

import errno
import fcntl
import io
import json
import math
import os
import re
import stat
import struct
import threading
import time
import uuid
import zlib
from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
from fractions import Fraction
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .journal import ExecutionError, ExecutionState
from .storno import canonical_bookmaker

try:
    from PIL import Image as _PILImage
    from PIL import ImageDraw as _PILImageDraw

    HAS_PILLOW: bool = True
except Exception:  # pragma: no cover - optional dependency fallback
    _PILImage = None  # type: ignore[assignment]
    _PILImageDraw = None  # type: ignore[assignment]
    HAS_PILLOW = False

AUDIT_SCHEMA_VERSION: int = 1
DEFAULT_AUDIT_ROOT: Path = Path("/var/lib/surebet-phase-b/audit")
DEFAULT_MAX_ATTEMPTS: int = 200
DEFAULT_MAX_TOTAL_BYTES: int = 500 * 1024 * 1024  # 500 MiB
DEFAULT_MAX_DOM_BYTES: int = 512 * 1024  # 512 KiB
MAX_PNG_FILE_BYTES: int = 8 * 1024 * 1024  # 8 MiB
DIR_MODE: int = 0o700
FILE_MODE: int = 0o600
TRUNCATED_MARKER: str = "\n<!-- [TRUNCATED] -->"
BRATISLAVA_TZ: ZoneInfo = ZoneInfo("Europe/Bratislava")

_PNG_SIGNATURE: bytes = b"\x89PNG\r\n\x1a\n"
_MAX_PNG_PIXELS: int = 64_000_000  # 64 MP decompression guard
_MAX_PNG_RAW_BYTES: int = 256 * 1024 * 1024  # 256 MiB raw decompressed guard
_ACTIVE_LOCK_FILENAME: str = ".active.lock"
_ACTIVE_LOCK_FILENAMES: tuple[str, ...] = (".active.lock", ".audit.lock")
_TIMELINE_FILENAME: str = "timeline.jsonl"
_SUMMARY_FILENAME: str = "attempt.json"

SAFE_ATTEMPT_ID_RE: re.Pattern[str] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,127}$")
_RAW_ATTEMPT_SUFFIX_RE: re.Pattern[str] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,111}$")
_ATTEMPT_DIR_NAME_RE: re.Pattern[str] = re.compile(
    r"^(\d{8}-\d{6})_([A-Za-z0-9][A-Za-z0-9_-]{0,111})$"
)
SAFE_PNG_FILENAME_RE: re.Pattern[str] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}\.png$")
SAFE_DOM_FILENAME_RE: re.Pattern[str] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}_dom\.html$")
SAFE_ARTIFACT_FILENAME_RE: re.Pattern[str] = re.compile(r"^[A-Za-z0-9_.-]+$")

_ACTIVE_DIRS_LOCK = threading.Lock()
_ACTIVE_ATTEMPT_DIRS: set[Path] = set()


class AuditError(ExecutionError):
    """Base exception for forensic audit trail errors."""


class InvalidAuditActionError(AuditError, ValueError):
    """Raised when a step action is outside the strict ``AuditAction`` allowlist."""


class InvalidAttemptIdError(AuditError, ValueError):
    """Raised when ``attempt_id`` fails strict path-safety / character validation."""


class AuditPathSafetyError(AuditError, ValueError):
    """Raised when a path escapes ``audit_root``, traverses symlinks, or collides unsafely."""


class AuditImageError(AuditError, ValueError):
    """Raised when PNG screenshot bytes or click marker rendering parameters are invalid."""


class AuditAction(str, Enum):
    """Strictly validated forensic audit trail step action types."""

    OPEN_MATCH = "open_match"
    CHECK_LOGIN = "check_login"
    READ_ODDS = "read_odds"
    CLICK_SELECTION = "click_selection"
    FILL_STAKE = "fill_stake"
    PRE_SUBMIT_CHECK = "pre_submit_check"
    SUBMIT_CLICK = "submit_click"
    READ_RECEIPT = "read_receipt"
    OPEN_TICKETS = "open_tickets"
    STORNO_CLICK = "storno_click"
    STORNO_CONFIRM = "storno_confirm"
    DRY_RUN_HALT = "dry_run_halt"
    CLEAR_BETSLIP = "clear_betslip"
    DISMISS_OVERLAY = "dismiss_overlay"
    ERROR = "error"

    def __str__(self) -> str:
        return self.value


class AttemptStatus(str, Enum):
    """Canonical ``attempt.json`` status values aligned with AG-PILOT-CORE & AG-UI-SESSIONS."""

    IN_PROGRESS = "IN_PROGRESS"
    DRY_RUN_COMPLETE = "DRY_RUN_COMPLETE"
    HEDGED = "HEDGED"
    STORNO_CONFIRMED = "STORNO_CONFIRMED"
    ABORTED = "ABORTED"
    MANUAL_INTERVENTION_REQUIRED = "MANUAL_INTERVENTION_REQUIRED"
    FAILED = "FAILED"

    def __str__(self) -> str:
        return self.value


VALID_AUDIT_ACTIONS: frozenset[str] = frozenset(action.value for action in AuditAction)
VALID_ATTEMPT_STATUSES: frozenset[str] = frozenset(status.value for status in AttemptStatus)

_STATUS_ALIASES: dict[str, str] = {
    "in_progress": AttemptStatus.IN_PROGRESS.value,
    "dry_run_complete": AttemptStatus.DRY_RUN_COMPLETE.value,
    "halted_dry_run": AttemptStatus.DRY_RUN_COMPLETE.value,
    "dry_run_halt": AttemptStatus.DRY_RUN_COMPLETE.value,
    "hedged": AttemptStatus.HEDGED.value,
    "storno_confirmed": AttemptStatus.STORNO_CONFIRMED.value,
    "aborted": AttemptStatus.ABORTED.value,
    "manual_intervention_required": AttemptStatus.MANUAL_INTERVENTION_REQUIRED.value,
    "failed": AttemptStatus.FAILED.value,
}


def validate_audit_action(action: AuditAction | str) -> AuditAction:
    """Strictly validate ``action`` against ``AuditAction`` (fail-closed)."""
    if isinstance(action, AuditAction):
        return action
    if not isinstance(action, str):
        raise InvalidAuditActionError(
            f"Audit action must be an AuditAction or str, got {type(action).__name__}"
        )
    if action not in VALID_AUDIT_ACTIONS:
        raise InvalidAuditActionError(
            f"Invalid audit action {action!r}; allowed: {sorted(VALID_AUDIT_ACTIONS)}"
        )
    return AuditAction(action)


def validate_attempt_id(attempt_id: str) -> str:
    """Strictly validate full ``attempt_id`` (``^[A-Za-z0-9][A-Za-z0-9_-]{1,127}$``, zero dots/slashes)."""
    if not isinstance(attempt_id, str):
        raise InvalidAttemptIdError(
            f"attempt_id must be a string, got {type(attempt_id).__name__}"
        )
    if not attempt_id or attempt_id != attempt_id.strip():
        raise InvalidAttemptIdError("attempt_id must be non-empty with no leading/trailing whitespace")
    if "\x00" in attempt_id or "/" in attempt_id or "\\" in attempt_id or "." in attempt_id:
        raise InvalidAttemptIdError(
            f"attempt_id must not contain dots, slashes, or NUL bytes: {attempt_id!r}"
        )
    if not SAFE_ATTEMPT_ID_RE.fullmatch(attempt_id):
        raise InvalidAttemptIdError(
            f"attempt_id {attempt_id!r} must match {SAFE_ATTEMPT_ID_RE.pattern}"
        )
    return attempt_id


def _validate_attempt_suffix(raw_id: str) -> str:
    """Validate a caller-provided raw attempt suffix (zero dots/slashes, <= 112 chars)."""
    if not isinstance(raw_id, str):
        raise InvalidAttemptIdError(
            f"attempt_id must be a string, got {type(raw_id).__name__}"
        )
    if not raw_id or raw_id != raw_id.strip():
        raise InvalidAttemptIdError("attempt_id must be non-empty with no leading/trailing whitespace")
    if "\x00" in raw_id or "/" in raw_id or "\\" in raw_id or "." in raw_id:
        raise InvalidAttemptIdError(
            f"attempt_id must not contain dots, slashes, or NUL bytes: {raw_id!r}"
        )
    if not _RAW_ATTEMPT_SUFFIX_RE.fullmatch(raw_id):
        raise InvalidAttemptIdError(
            f"attempt_id {raw_id!r} must match {_RAW_ATTEMPT_SUFFIX_RE.pattern}"
        )
    return raw_id


def validate_artifact_filename(filename: str) -> str:
    """Strictly validate a single relative artifact filename (strictly ``^[A-Za-z0-9_.-]+$``, no traversal)."""
    if not isinstance(filename, str) or not filename:
        raise AuditPathSafetyError("Artifact filename must be a non-empty string")
    if "/" in filename or "\\" in filename or "\x00" in filename:
        raise AuditPathSafetyError(f"Artifact filename must be a plain basename: {filename!r}")
    if filename in (".", "..") or ".." in filename or filename.startswith("."):
        raise AuditPathSafetyError(f"Artifact filename contains forbidden dot pattern: {filename!r}")
    if not SAFE_ARTIFACT_FILENAME_RE.fullmatch(filename):
        raise AuditPathSafetyError(
            f"Artifact filename {filename!r} does not match {SAFE_ARTIFACT_FILENAME_RE.pattern}"
        )
    if filename.endswith(".png") and not SAFE_PNG_FILENAME_RE.fullmatch(filename):
        raise AuditPathSafetyError(
            f"PNG filename {filename!r} does not match {SAFE_PNG_FILENAME_RE.pattern}"
        )
    if filename.endswith(".html") and not SAFE_DOM_FILENAME_RE.fullmatch(filename):
        raise AuditPathSafetyError(
            f"DOM snapshot filename {filename!r} does not match {SAFE_DOM_FILENAME_RE.pattern}"
        )
    return filename


def _utc_iso(ts: float | None = None) -> str:
    val = time.time() if ts is None else _require_finite_ts(ts, "ts")
    dt = datetime.fromtimestamp(val, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _utc_dir_prefix(ts: float | None = None) -> str:
    val = time.time() if ts is None else _require_finite_ts(ts, "ts")
    dt = datetime.fromtimestamp(val, tz=timezone.utc)
    return dt.strftime("%Y%m%d-%H%M%S")


def _bratislava_date(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=BRATISLAVA_TZ).strftime("%Y-%m-%d")


def _require_finite_ts(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite numeric timestamp, got {value!r}")
    try:
        fval = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} overflows float: {value!r}") from exc
    if not math.isfinite(fval):
        raise ValueError(f"{name} must be a finite numeric timestamp, got {value!r}")
    return fval


def _validate_positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive int, got {value!r}")
    return value


def _validate_optional_int(value: Any, name: str, *, allow_negative: bool = False) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int or None, got {type(value).__name__}")
    if not allow_negative and value < 0:
        raise ValueError(f"{name} must be >= 0, got {value}")
    return value


def _normalize_numeric_or_str(value: Any, name: str) -> int | float | str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise TypeError(f"{name} must not be a bool")
    if isinstance(value, int):
        return value
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f"{name} must be a finite Decimal, got {value!r}")
        return format(value, "f")
    if isinstance(value, Fraction):
        return f"{value.numerator}/{value.denominator}"
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{name} must be a finite float, got {value!r}")
        return 0.0 if value == 0.0 else value
    if isinstance(value, str):
        return sanitize_audit_text(value)
    raise TypeError(f"{name} has unsupported type {type(value).__name__}")


def _derive_stake_pair(
    stake_eur: Decimal | Fraction | int | float | str | None,
    stake_cents: int | None,
) -> tuple[int | float | str | None, int | None]:
    """Normalize ``(stake_eur, stake_cents)`` preserving exact Decimal/int arithmetic."""
    norm_cents = _validate_optional_int(stake_cents, "stake_cents", allow_negative=False)
    norm_eur = _normalize_numeric_or_str(stake_eur, "stake_eur")

    if norm_cents is None and stake_eur is not None:
        try:
            if isinstance(stake_eur, Decimal):
                dec = stake_eur
            elif isinstance(stake_eur, int):
                dec = Decimal(stake_eur)
            elif isinstance(stake_eur, float):
                dec = Decimal(str(stake_eur))
            elif isinstance(stake_eur, str):
                dec = Decimal(stake_eur.strip().replace(",", "."))
            elif isinstance(stake_eur, Fraction):
                dec = Decimal(stake_eur.numerator) / Decimal(stake_eur.denominator)
            else:
                dec = None
            if dec is not None and dec.is_finite() and dec >= 0:
                scaled = dec * Decimal(100)
                if scaled == int(scaled):
                    norm_cents = int(scaled)
        except (InvalidOperation, ValueError):
            pass

    if norm_eur is None and norm_cents is not None:
        norm_eur = format((Decimal(norm_cents) / Decimal(100)).quantize(Decimal("0.01")), "f")

    return norm_eur, norm_cents


def _normalize_click_xy(
    click_xy: Sequence[int | float] | Mapping[str, Any] | None,
) -> dict[str, int] | None:
    """Accept tuple ``(x, y)``, list ``[x, y]``, or dict ``{"x": x, "y": y}``; emit ``{"x": int, "y": int}``."""
    if click_xy is None:
        return None
    if isinstance(click_xy, Mapping):
        if "x" not in click_xy or "y" not in click_xy:
            raise ValueError("click_xy mapping must contain 'x' and 'y' keys")
        raw_x, raw_y = click_xy["x"], click_xy["y"]
    elif isinstance(click_xy, (str, bytes)) or not isinstance(click_xy, Sequence) or len(click_xy) != 2:
        raise ValueError("click_xy must be a 2-element (x, y) sequence, {'x': x, 'y': y} dict, or None")
    else:
        raw_x, raw_y = click_xy[0], click_xy[1]

    coords: list[int] = []
    for label, coord in (("x", raw_x), ("y", raw_y)):
        if isinstance(coord, bool) or not isinstance(coord, (int, float)):
            raise TypeError(f"click_xy[{label!r}] must be int or float, got {type(coord).__name__}")
        fval = float(coord)
        if not math.isfinite(fval):
            raise ValueError(f"click_xy[{label!r}] must be finite, got {coord!r}")
        coords.append(int(round(fval)))
    return {"x": coords[0], "y": coords[1]}


def _normalize_attempt_status(status: AttemptStatus | str | None, *, dry_run: bool) -> str:
    if status is None:
        return AttemptStatus.DRY_RUN_COMPLETE.value if dry_run else AttemptStatus.HEDGED.value
    if isinstance(status, AttemptStatus):
        return status.value
    if not isinstance(status, str) or not status.strip():
        raise ValueError("status must be a non-empty string or AttemptStatus")
    stripped = status.strip()
    low = stripped.lower()
    if low == "completed":
        return AttemptStatus.DRY_RUN_COMPLETE.value if dry_run else AttemptStatus.HEDGED.value
    if low in _STATUS_ALIASES:
        return _STATUS_ALIASES[low]
    if stripped in VALID_ATTEMPT_STATUSES:
        return stripped
    return sanitize_audit_text(stripped)


def _normalize_leg(leg: int | str | Enum | None) -> int | str | None:
    if leg is None:
        return None
    if isinstance(leg, bool):
        raise TypeError("leg must not be a bool")
    if isinstance(leg, Enum):
        leg = leg.value
    if isinstance(leg, int):
        if leg in (1, 2):
            return leg
        raise ValueError(f"leg int must be 1 or 2, got {leg}")
    if isinstance(leg, str):
        cleaned = leg.strip()
        if not cleaned:
            return None
        return sanitize_audit_text(cleaned)
    raise TypeError(f"leg must be int, str, Enum, or None, got {type(leg).__name__}")


def _leg_bucket(leg: int | str | None, state: str) -> int | None:
    if leg == 1:
        return 1
    if leg == 2:
        return 2
    if isinstance(leg, str):
        up = leg.strip().upper()
        if up in ("1", "LEG1", "LEG_1"):
            return 1
        if up in ("2", "LEG2", "LEG_2"):
            return 2
    state_up = state.upper()
    if "LEG1" in state_up:
        return 1
    if "LEG2" in state_up or "HEDGED" in state_up:
        return 2
    return None


def _empty_leg_summary() -> dict[str, Any]:
    return {
        "bookmaker": None,
        "selection": None,
        "expected_odds": None,
        "observed_odds": None,
        "stake_eur": None,
        "ticket_id": None,
        "outcome": None,
    }


def _empty_storno_summary() -> dict[str, Any]:
    return {
        "triggered": False,
        "status": None,
        "dual_proof_confirmed": False,
        "ticket_id": None,
    }


# ---------------------------------------------------------------------------
# Fail-closed Redaction & Sanitization (DOM HTML, text, URLs, metadata)
# ---------------------------------------------------------------------------

_SENSITIVE_KEY_EXACT: frozenset[str] = frozenset(
    {
        "cookie",
        "cookies",
        "set-cookie",
        "set_cookie",
        "authorization",
        "proxy-authorization",
        "proxy_authorization",
        "token",
        "access_token",
        "accesstoken",
        "refresh_token",
        "refreshtoken",
        "id_token",
        "idtoken",
        "auth_token",
        "authtoken",
        "csrf",
        "csrf_token",
        "csrftoken",
        "xsrf",
        "xsrf_token",
        "xsrftoken",
        "session",
        "session_id",
        "sessionid",
        "sid",
        "ssid",
        "phpsessid",
        "jsessionid",
        "aspsessionid",
        "cf_clearance",
        "password",
        "passwd",
        "pwd",
        "pass",
        "heslo",
        "pin",
        "otp",
        "totp",
        "secret",
        "client_secret",
        "clientsecret",
        "api_key",
        "apikey",
        "x-api-key",
        "x-auth-token",
        "x-csrf-token",
        "x-xsrf-token",
        "private_key",
        "privatekey",
        "credential",
        "credentials",
        "proxy_password",
        "proxy_pass",
        "proxy_auth",
        "jwt",
        "bearer",
        "email",
        "e-mail",
        "phone",
        "telephone",
        "mobile",
        "mobil",
        "iban",
        "bic",
        "cvv",
        "cvc",
        "ssn",
        "telegram_bot_token",
        "bot_token",
        "telegram_token",
        "telegram_api_token",
        "rfbauth",
        "rfb_auth",
        "rfbpasswd",
        "rfb_password",
        "vnc_password",
        "vnc_pass",
        "vnc_passwd",
        "vnc_secret",
        "vnc_token",
    }
)

_SENSITIVE_KEY_TOKENS: frozenset[str] = frozenset(
    {
        "cookie",
        "cookies",
        "authorization",
        "token",
        "csrf",
        "xsrf",
        "password",
        "passwd",
        "pwd",
        "heslo",
        "secret",
        "apikey",
        "credential",
        "credentials",
        "sessionid",
        "phpsessid",
        "jsessionid",
        "aspsessionid",
        "clearance",
        "jwt",
        "bearer",
        "pin",
        "otp",
        "totp",
        "email",
        "phone",
        "tel",
        "mobile",
        "mobil",
        "iban",
        "cvv",
        "cvc",
        "ssn",
        "auth",
        "rfbauth",
        "rfbpasswd",
    }
)

_SENSITIVE_INPUT_TYPES: frozenset[str] = frozenset({"password", "email", "tel"})

_SECRET_KEY_ALT: str = (
    r"(?:"
    r"set[-_]cookie|cookies?|proxy[-_]authorization|authorization"
    r"|x[-_]api[-_]key|x[-_]auth[-_]token|x[-_]csrf[-_]token|x[-_]xsrf[-_]token"
    r"|telegram_?bot_?token|bot_?token|telegram_?token|telegram_?api_?token"
    r"|rfb_?auth|rfb_?passwd|rfb_?password|vnc_?pass(?:word|wd)?|vnc_?secret|vnc_?token"
    r"|access_?token|refresh_?token|id_?token|auth_?token|csrf_?token|xsrf_?token"
    r"|__requestverificationtoken|authenticity_?token"
    r"|session_?id|jsessionid|phpsessid|aspsessionid|cf_clearance|ssid|sid"
    r"|api_?key|client_?secret|private_?key|proxy_?pass(?:word)?|proxy_?auth"
    r"|password|passwd|pwd|heslo|secret|token|csrf|xsrf|jwt|credential(?:s)?|pin|otp|iban"
    r")"
)

_URL_CREDS_RE: re.Pattern[str] = re.compile(
    r"\b([a-zA-Z][a-zA-Z0-9+.-]*://)([^\s/?#<>\"']+)@"
)
_TELEGRAM_BOT_API_URL_RE: re.Pattern[str] = re.compile(
    r"(?i)(https?://api\.telegram\.org/(?:file/)?bot)\d+:[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])"
)
_TELEGRAM_BOT_PREFIX_TOKEN_RE: re.Pattern[str] = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])bot\d+:[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])"
)
_TELEGRAM_RAW_TOKEN_RE: re.Pattern[str] = re.compile(
    r"(?<![A-Za-z0-9_:-])\d{8,15}:[A-Za-z0-9_-]{30,}(?![A-Za-z0-9_-])"
)
_RFBAUTH_CLI_RE: re.Pattern[str] = re.compile(
    r"(?i)(--?rfbauth(?:\s*=\s*|\s+))([^\s\"'<>]+)"
)
_JWT_RE: re.Pattern[str] = re.compile(
    r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}={0,2}(?![A-Za-z0-9_=-])"
)
_AUTH_SCHEME_RE: re.Pattern[str] = re.compile(
    r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{4,}(?![A-Za-z0-9._~+/=-])",
    re.IGNORECASE,
)
_DOCUMENT_COOKIE_RE: re.Pattern[str] = re.compile(
    r"(?i)(\bdocument\.cookie\s*=\s*)(['\"])([^'\"\r\n]*)\2"
)
_QUOTED_SECRET_KV_RE: re.Pattern[str] = re.compile(
    rf"(?i)((?:['\"]{_SECRET_KEY_ALT}['\"]|\b{_SECRET_KEY_ALT})\s*[:=]\s*)(['\"])([^'\"\r\n]*)\2"
)
_HEADER_LINE_SECRET_RE: re.Pattern[str] = re.compile(
    r"(?im)^([ \t]*(?:set-cookie|cookie|authorization|proxy-authorization|x-auth-token|x-api-key|x-csrf-token|x-xsrf-token)\s*:\s*).+$"
)
_INLINE_HEADER_SECRET_RE: re.Pattern[str] = re.compile(
    r"(?i)\b((?:set-cookie|cookie|authorization|proxy-authorization)\s*:\s*)([^\r\n,}\"'<>]+)"
)
_QUERY_SECRET_RE: re.Pattern[str] = re.compile(
    rf"(?i)([?&#;]\s*(?:{_SECRET_KEY_ALT}|pass|session|auth|email|phone|tel)\s*=\s*)([^&#;\s\"'<>]+)"
)
_INLINE_KV_SECRET_RE: re.Pattern[str] = re.compile(
    rf"(?i)\b({_SECRET_KEY_ALT}\s*[:=]\s*)([^\s,;&\"'<>}}\])]+)"
)
_EMAIL_RE: re.Pattern[str] = re.compile(
    r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,24}\b"
)

_IBAN_COUNTRY_CODES: frozenset[str] = frozenset(
    {
        "AD", "AE", "AL", "AT", "AZ", "BA", "BE", "BG", "BH", "BI", "BR", "BY",
        "CH", "CR", "CY", "CZ", "DE", "DJ", "DK", "DO", "EE", "EG", "ES", "FI",
        "FK", "FO", "FR", "GB", "GE", "GI", "GL", "GR", "GT", "HN", "HR", "HU",
        "IE", "IL", "IQ", "IS", "IT", "JO", "KW", "KZ", "LB", "LC", "LI", "LT",
        "LU", "LV", "LY", "MC", "MD", "ME", "MK", "MN", "MR", "MT", "MU", "NI",
        "NL", "NO", "OM", "PK", "PL", "PS", "PT", "QA", "RO", "RS", "RU", "SA",
        "SC", "SD", "SE", "SI", "SK", "SM", "SO", "ST", "SV", "TL", "TN", "TR",
        "UA", "VA", "VG", "XK", "YE",
    }
)
_IBAN_CANDIDATE_RE: re.Pattern[str] = re.compile(
    r"\b([A-Za-z]{2})(\d{2})((?:[ -]?[A-Za-z0-9]{2,4}){3,8})\b"
)

_HTML_INPUT_TAG_RE: re.Pattern[str] = re.compile(
    r"<input\b(?:[^<>\"']|\"[^\"]*\"|'[^']*')*>",
    re.IGNORECASE,
)
_HTML_META_TAG_RE: re.Pattern[str] = re.compile(
    r"<meta\b(?:[^<>\"']|\"[^\"]*\"|'[^']*')*>",
    re.IGNORECASE,
)
_HTML_TEXTAREA_RE: re.Pattern[str] = re.compile(
    r"(<textarea\b(?:[^<>\"']|\"[^\"]*\"|'[^']*')*>)(.*?)(</textarea\s*>)",
    re.IGNORECASE | re.DOTALL,
)
_HTML_ATTR_RE: re.Pattern[str] = re.compile(
    r"""([A-Za-z_:][A-Za-z0-9_.:-]*)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|((?:[^\s"'=<>`/]|/(?!>))+)))?"""
)
_HTML_DATA_SECRET_ATTR_RE: re.Pattern[str] = re.compile(
    r"""(?i)\b(data-[A-Za-z0-9_-]*(?:token|secret|auth|csrf|xsrf|password|passwd|pwd|heslo|cookie|session|sid|jwt|apikey|api-key|email|phone|tel|iban|pin|otp|credential|rfbauth|rfb-auth|vnc[-_]?pass(?:word|wd)?|bot[-_]?token|telegram[-_]?token)[A-Za-z0-9_-]*\s*=\s*)(?:"[^"]*"|'[^']*'|((?:[^\s"'=<>`/]|/(?!>))+))"""
)


def _split_identifier_tokens(text: str) -> list[str]:
    """Split snake_case, kebab-case, and camelCase identifiers into lowercase tokens."""
    expanded = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", text)
    return [tok for tok in re.split(r"[^a-z0-9]+", expanded.lower()) if tok]


def _is_sensitive_key(key: str) -> bool:
    norm = key.strip().lower()
    if not norm:
        return False
    if norm in _SENSITIVE_KEY_EXACT:
        return True
    tokens = _split_identifier_tokens(key)
    if any(tok in _SENSITIVE_KEY_TOKENS for tok in tokens):
        return True
    if "session" in tokens and "id" in tokens:
        return True
    if "api" in tokens and "key" in tokens:
        return True
    if "private" in tokens and "key" in tokens:
        return True
    if "pass" in tokens and not any(t in ("passing", "compass", "bypass") for t in tokens):
        return True
    return False


def _replace_iban(match: re.Match[str]) -> str:
    country = match.group(1).upper()
    if country not in _IBAN_COUNTRY_CODES:
        return match.group(0)
    compact = re.sub(r"[ -]", "", match.group(0))
    if not (15 <= len(compact) <= 34):
        return match.group(0)
    digit_count = sum(1 for ch in compact if ch.isdigit())
    if digit_count < 8:
        return match.group(0)
    return "<REDACTED_IBAN>"


def _replace_html_attr_value(tag_html: str, attr_target: str, replacement: str = "<REDACTED>") -> str:
    """Replace the value of ``attr_target`` inside a single HTML tag while preserving structure."""
    target_low = attr_target.lower()
    attr_pattern = re.compile(
        rf"""(?i)(\b{re.escape(target_low)}\s*=\s*)(?:"[^"]*"|'[^']*'|((?:[^\s"'=<>`/]|/(?!>))+))"""
    )
    return attr_pattern.sub(lambda m: f'{m.group(1)}"{replacement}"', tag_html)


def _is_sensitive_tag_attrs(attrs: dict[str, str], *, check_input_type: bool = False) -> bool:
    if check_input_type:
        input_type = attrs.get("type", "").strip().lower()
        if input_type in _SENSITIVE_INPUT_TYPES:
            return True
    for attr_name, attr_val in attrs.items():
        name_low = attr_name.lower()
        if name_low in ("value", "type", "class", "style", "href", "src", "action", "method"):
            continue
        if _is_sensitive_key(name_low):
            return True
        if name_low in (
            "name",
            "id",
            "autocomplete",
            "placeholder",
            "aria-label",
            "property",
            "http-equiv",
            "data-name",
            "data-field",
            "data-test",
            "data-testid",
            "data-atid",
            "data-qa",
            "data-cy",
            "data-e2e",
        ):
            if _is_sensitive_key(attr_val):
                return True
    return False


def _parse_tag_attrs(tag_html: str) -> dict[str, str]:
    inner = re.sub(r"^<[A-Za-z0-9:-]+", "", tag_html).rstrip(">").rstrip("/").strip()
    attrs: dict[str, str] = {}
    for m in _HTML_ATTR_RE.finditer(inner):
        key = m.group(1).lower()
        val = m.group(2) if m.group(2) is not None else (
            m.group(3) if m.group(3) is not None else (m.group(4) or "")
        )
        attrs[key] = val
    return attrs


def _redact_input_tag(match: re.Match[str]) -> str:
    tag = match.group(0)
    attrs = _parse_tag_attrs(tag)
    # A missing or unfamiliar field identifier isn't evidence that a value is public.
    stake = (attrs.get("name") == "stake" or attrs.get("data-test") == "betslip-payin-input"
             or attrs.get("data-atid") == "te-simple-stake-input")
    if stake and not _is_sensitive_tag_attrs(attrs, check_input_type=True) and re.fullmatch(
        r"[0-9]+(?:[.,][0-9]{1,2})?", attrs.get("value", "")
    ):
        return tag
    return _replace_html_attr_value(tag, "value", "<REDACTED>")


def _redact_meta_tag(match: re.Match[str]) -> str:
    tag = match.group(0)
    attrs = _parse_tag_attrs(tag)
    if _is_sensitive_tag_attrs(attrs, check_input_type=False):
        return _replace_html_attr_value(tag, "content", "<REDACTED>")
    return tag


def _redact_textarea(match: re.Match[str]) -> str:
    open_tag, _body, close_tag = match.group(1), match.group(2), match.group(3)
    attrs = _parse_tag_attrs(open_tag)
    if _is_sensitive_tag_attrs(attrs, check_input_type=False):
        return f"{open_tag}<REDACTED>{close_tag}"
    return match.group(0)


def sanitize_audit_text(value: str) -> str:
    """Fail-closed text/URL/log redactor for credentials, cookies, tokens, JWTs, Telegram/VNC secrets, and PII."""
    if not isinstance(value, str) or not value:
        return value
    out = _URL_CREDS_RE.sub(r"\1<REDACTED>@", value)
    out = _TELEGRAM_BOT_API_URL_RE.sub(r"\1<REDACTED_TELEGRAM_TOKEN>", out)
    out = _TELEGRAM_BOT_PREFIX_TOKEN_RE.sub("<REDACTED_TELEGRAM_TOKEN>", out)
    out = _TELEGRAM_RAW_TOKEN_RE.sub("<REDACTED_TELEGRAM_TOKEN>", out)
    out = _RFBAUTH_CLI_RE.sub(r"\1<REDACTED>", out)
    out = _JWT_RE.sub("<REDACTED_JWT>", out)
    out = _AUTH_SCHEME_RE.sub(lambda m: f"{m.group(1)} <REDACTED>", out)
    out = _DOCUMENT_COOKIE_RE.sub(r"\1\2<REDACTED>\2", out)
    out = _QUOTED_SECRET_KV_RE.sub(r"\1\2<REDACTED>\2", out)
    out = _HEADER_LINE_SECRET_RE.sub(r"\1<REDACTED>", out)
    out = _INLINE_HEADER_SECRET_RE.sub(r"\1<REDACTED>", out)
    out = _QUERY_SECRET_RE.sub(r"\1<REDACTED>", out)
    out = _INLINE_KV_SECRET_RE.sub(r"\1<REDACTED>", out)
    out = _EMAIL_RE.sub("<REDACTED_EMAIL>", out)
    out = _IBAN_CANDIDATE_RE.sub(_replace_iban, out)
    return out


def _truncate_utf8_with_marker(text: str, max_bytes: int, marker: str = TRUNCATED_MARKER) -> tuple[str, bool]:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    marker_bytes = marker.encode("utf-8")
    if max_bytes <= len(marker_bytes):
        short_marker = b"[TRUNCATED]"
        if max_bytes <= len(short_marker):
            return short_marker[:max_bytes].decode("ascii", errors="ignore"), True
        marker_bytes = short_marker
    budget = max_bytes - len(marker_bytes)
    prefix = encoded[:budget]
    while prefix:
        try:
            prefix_str = prefix.decode("utf-8")
            break
        except UnicodeDecodeError:
            prefix = prefix[:-1]
    else:
        prefix_str = ""
    return prefix_str + marker_bytes.decode("utf-8"), True


def sanitize_dom_html(
    html: str,
    *,
    max_bytes: int = DEFAULT_MAX_DOM_BYTES,
) -> tuple[str, bool]:
    """Fail-closed DOM/HTML snapshot redactor with safe UTF-8 byte truncation.

    Returns ``(sanitized_html, was_truncated)``.
    """
    if not isinstance(html, str):
        raise TypeError(f"dom_html must be a str, got {type(html).__name__}")
    _validate_positive_int(max_bytes, "max_bytes")

    out = _HTML_INPUT_TAG_RE.sub(_redact_input_tag, html)
    out = _HTML_META_TAG_RE.sub(_redact_meta_tag, out)
    out = _HTML_TEXTAREA_RE.sub(_redact_textarea, out)
    out = _HTML_DATA_SECRET_ATTR_RE.sub(r'\1"<REDACTED>"', out)
    out = sanitize_audit_text(out)
    return _truncate_utf8_with_marker(out, max_bytes=max_bytes)


def sanitize_audit_meta(value: Any) -> Any:
    """Recursively convert and redact any metadata payload into JSON-safe secret-free data."""
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Decimal):
        return format(value, "f") if value.is_finite() else None
    if isinstance(value, Fraction):
        return f"{value.numerator}/{value.denominator}"
    if isinstance(value, Enum):
        return sanitize_audit_meta(value.value)
    if isinstance(value, str):
        return sanitize_audit_text(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "<REDACTED_BYTES>"
    if isinstance(value, Path):
        return sanitize_audit_text(str(value))
    if is_dataclass(value) and not isinstance(value, type):
        return sanitize_audit_meta(asdict(value))
    if isinstance(value, Mapping):
        clean: dict[str, Any] = {}
        for k, v in value.items():
            ks = str(k)
            if _is_sensitive_key(ks):
                clean[ks] = "<REDACTED>"
            else:
                clean[ks] = sanitize_audit_meta(v)
        return clean
    if isinstance(value, (list, tuple, set, frozenset)):
        return [sanitize_audit_meta(item) for item in value]
    return sanitize_audit_text(str(value))


# ---------------------------------------------------------------------------
# PNG Red-Ring Marker Overlay (Pillow + Pure-Python stdlib PNG codec fallback)
# ---------------------------------------------------------------------------

def _validate_png_bytes(png_bytes: bytes) -> bytes:
    if isinstance(png_bytes, bytearray):
        png_bytes = bytes(png_bytes)
    if not isinstance(png_bytes, bytes) or len(png_bytes) < 24 or not png_bytes.startswith(_PNG_SIGNATURE):
        raise AuditImageError("Screenshot bytes are not a valid PNG image")
    if len(png_bytes) > MAX_PNG_FILE_BYTES:
        raise AuditImageError(
            f"PNG screenshot exceeds {MAX_PNG_FILE_BYTES} bytes limit (got {len(png_bytes)})"
        )
    return png_bytes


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


def _make_png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type)
    crc = zlib.crc32(data, crc) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def encode_png_bytes(width: int, height: int, pixels: bytes | bytearray, *, channels: int = 4) -> bytes:
    """Encode flat 8-bit RGB (``channels=3``) or RGBA (``channels=4``) pixel buffer to PNG bytes."""
    if channels not in (3, 4):
        raise AuditImageError(f"Unsupported PNG channel count: {channels}")
    if width <= 0 or height <= 0:
        raise AuditImageError(f"Invalid PNG dimensions: {width}x{height}")
    expected_len = width * height * channels
    if len(pixels) != expected_len:
        raise AuditImageError(f"Pixel buffer length {len(pixels)} != expected {expected_len}")
    color_type = 2 if channels == 3 else 6
    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    stride = width * channels
    raw = bytearray(height * (1 + stride))
    mv = memoryview(pixels)
    for y in range(height):
        dst_off = y * (1 + stride)
        raw[dst_off] = 0  # Filter type 0 (None)
        src_off = y * stride
        raw[dst_off + 1 : dst_off + 1 + stride] = mv[src_off : src_off + stride]
    compressed = zlib.compress(bytes(raw), level=6)
    return (
        _PNG_SIGNATURE
        + _make_png_chunk(b"IHDR", ihdr)
        + _make_png_chunk(b"IDAT", compressed)
        + _make_png_chunk(b"IEND", b"")
    )


def decode_png_bytes(png_bytes: bytes) -> tuple[int, int, int, bytearray]:
    """Pure-Python stdlib decoder for standard 8-bit non-interlaced PNGs (RGB/RGBA/Gray/PLTE).

    Returns ``(width, height, channels, pixels_bytearray)`` where ``channels`` is 3 (RGB) or 4 (RGBA).
    """
    data = _validate_png_bytes(png_bytes)
    pos = 8
    length_total = len(data)
    ihdr_parsed = False
    width = height = bit_depth = color_type = compression = filter_method = interlace = 0
    idat_parts: list[bytes] = []
    palette: bytes | None = None
    trns: bytes | None = None

    while pos + 12 <= length_total:
        chunk_len = struct.unpack(">I", data[pos : pos + 4])[0]
        chunk_type = data[pos + 4 : pos + 8]
        chunk_end = pos + 8 + chunk_len
        if chunk_end + 4 > length_total:
            raise AuditImageError(f"Truncated PNG chunk {chunk_type!r}")
        chunk_data = data[pos + 8 : chunk_end]
        expected_crc = struct.unpack(">I", data[chunk_end : chunk_end + 4])[0]
        actual_crc = zlib.crc32(chunk_data, zlib.crc32(chunk_type)) & 0xFFFFFFFF
        if actual_crc != expected_crc:
            raise AuditImageError(f"Corrupt PNG CRC in chunk {chunk_type!r}")
        pos = chunk_end + 4

        if chunk_type == b"IHDR":
            if chunk_len != 13:
                raise AuditImageError("Invalid PNG IHDR chunk length")
            width, height, bit_depth, color_type, compression, filter_method, interlace = (
                struct.unpack(">IIBBBBB", chunk_data)
            )
            ihdr_parsed = True
        elif chunk_type == b"PLTE":
            palette = chunk_data
        elif chunk_type == b"tRNS":
            trns = chunk_data
        elif chunk_type == b"IDAT":
            idat_parts.append(chunk_data)
        elif chunk_type == b"IEND":
            break

    if not ihdr_parsed:
        raise AuditImageError("PNG missing IHDR chunk")
    if width <= 0 or height <= 0:
        raise AuditImageError(f"Invalid PNG dimensions: {width}x{height}")
    if width * height > _MAX_PNG_PIXELS:
        raise AuditImageError(f"PNG dimensions exceed safety limit: {width}x{height}")
    if bit_depth != 8:
        raise AuditImageError(f"Pure-Python PNG decoder supports 8-bit depth only, got {bit_depth}")
    if compression != 0 or filter_method != 0:
        raise AuditImageError("Unsupported PNG compression or filter method")
    if interlace != 0:
        raise AuditImageError("Pure-Python PNG decoder supports non-interlaced PNGs only")

    color_to_bpp = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
    if color_type not in color_to_bpp:
        raise AuditImageError(f"Unsupported PNG color_type: {color_type}")
    bpp = color_to_bpp[color_type]
    stride = width * bpp
    expected_raw = height * (1 + stride)
    if expected_raw > _MAX_PNG_RAW_BYTES:
        raise AuditImageError("PNG decoded size exceeds safety limit")

    compressed_stream = b"".join(idat_parts)
    try:
        decomp = zlib.decompressobj()
        raw = decomp.decompress(compressed_stream, expected_raw + 1)
        if not decomp.eof:
            raw += decomp.flush()
    except zlib.error as exc:
        raise AuditImageError(f"Failed to decompress PNG IDAT: {exc}") from exc
    if len(raw) < expected_raw:
        raise AuditImageError(f"PNG IDAT decompressed too short: {len(raw)} < {expected_raw}")

    unfiltered = bytearray(height * stride)
    prev_row = bytearray(stride)
    for y in range(height):
        src_row_start = y * (1 + stride)
        ftype = raw[src_row_start]
        src_off = src_row_start + 1
        recon = bytearray(stride)
        if ftype == 0:
            recon[:] = raw[src_off : src_off + stride]
        elif ftype == 1:
            for i in range(stride):
                a = recon[i - bpp] if i >= bpp else 0
                recon[i] = (raw[src_off + i] + a) & 0xFF
        elif ftype == 2:
            for i in range(stride):
                recon[i] = (raw[src_off + i] + prev_row[i]) & 0xFF
        elif ftype == 3:
            for i in range(stride):
                a = recon[i - bpp] if i >= bpp else 0
                b = prev_row[i]
                recon[i] = (raw[src_off + i] + ((a + b) >> 1)) & 0xFF
        elif ftype == 4:
            for i in range(stride):
                a = recon[i - bpp] if i >= bpp else 0
                b = prev_row[i]
                c = prev_row[i - bpp] if i >= bpp else 0
                recon[i] = (raw[src_off + i] + _paeth_predictor(a, b, c)) & 0xFF
        else:
            raise AuditImageError(f"Unknown PNG scanline filter type: {ftype}")
        dst_off = y * stride
        unfiltered[dst_off : dst_off + stride] = recon
        prev_row = recon

    if color_type == 2:
        return width, height, 3, unfiltered
    if color_type == 6:
        return width, height, 4, unfiltered
    if color_type == 0:
        rgb = bytearray(width * height * 3)
        for idx, g in enumerate(unfiltered):
            base = idx * 3
            rgb[base] = g
            rgb[base + 1] = g
            rgb[base + 2] = g
        return width, height, 3, rgb
    if color_type == 4:
        rgba = bytearray(width * height * 4)
        for idx in range(width * height):
            g = unfiltered[idx * 2]
            a = unfiltered[idx * 2 + 1]
            base = idx * 4
            rgba[base] = g
            rgba[base + 1] = g
            rgba[base + 2] = g
            rgba[base + 3] = a
        return width, height, 4, rgba

    if palette is None or len(palette) % 3 != 0:
        raise AuditImageError("Indexed PNG missing valid PLTE chunk")
    num_entries = len(palette) // 3
    if trns is not None:
        rgba = bytearray(width * height * 4)
        for idx, pidx in enumerate(unfiltered):
            if pidx >= num_entries:
                raise AuditImageError("PNG palette index out of range")
            base = idx * 4
            pbase = pidx * 3
            rgba[base] = palette[pbase]
            rgba[base + 1] = palette[pbase + 1]
            rgba[base + 2] = palette[pbase + 2]
            rgba[base + 3] = trns[pidx] if pidx < len(trns) else 255
        return width, height, 4, rgba
    rgb = bytearray(width * height * 3)
    for idx, pidx in enumerate(unfiltered):
        if pidx >= num_entries:
            raise AuditImageError("PNG palette index out of range")
        base = idx * 3
        pbase = pidx * 3
        rgb[base] = palette[pbase]
        rgb[base + 1] = palette[pbase + 1]
        rgb[base + 2] = palette[pbase + 2]
    return width, height, 3, rgb


def _draw_red_marker_on_buffer(
    pixels: bytearray,
    width: int,
    height: int,
    channels: int,
    cx: int,
    cy: int,
    *,
    radius: int = 18,
) -> None:
    """Draw a crisp red concentric ring + crosshair + center dot directly on RGB/RGBA buffer."""
    red_r, red_g, red_b, red_a = 255, 0, 0, 255

    def _set_px(px: int, py: int) -> None:
        if 0 <= px < width and 0 <= py < height:
            off = (py * width + px) * channels
            pixels[off] = red_r
            pixels[off + 1] = red_g
            pixels[off + 2] = red_b
            if channels == 4:
                pixels[off + 3] = red_a

    r_outer = max(4, int(radius))
    r_inner = max(2, r_outer // 2)
    cross_len = r_outer + 6

    min_x = max(0, cx - r_outer - 2)
    max_x = min(width - 1, cx + r_outer + 2)
    min_y = max(0, cy - r_outer - 2)
    max_y = min(height - 1, cy + r_outer + 2)

    outer_lo_sq = (r_outer - 1.5) ** 2
    outer_hi_sq = (r_outer + 1.5) ** 2
    inner_lo_sq = (r_inner - 1.0) ** 2
    inner_hi_sq = (r_inner + 1.0) ** 2

    for py in range(min_y, max_y + 1):
        dy = py - cy
        dy_sq = dy * dy
        for px in range(min_x, max_x + 1):
            dx = px - cx
            dist_sq = dx * dx + dy_sq
            if (outer_lo_sq <= dist_sq <= outer_hi_sq) or (inner_lo_sq <= dist_sq <= inner_hi_sq):
                _set_px(px, py)

    for px in range(max(0, cx - cross_len), min(width, cx + cross_len + 1)):
        _set_px(px, cy)
    for py in range(max(0, cy - cross_len), min(height, cy + cross_len + 1)):
        _set_px(cx, py)

    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            _set_px(cx + dx, cy + dy)


def _render_click_marker_pillow(png_bytes: bytes, x: int, y: int, *, radius: int) -> bytes:
    if not HAS_PILLOW or _PILImage is None or _PILImageDraw is None:
        raise AuditImageError("Pillow backend requested but PIL is not installed")
    try:
        with _PILImage.open(io.BytesIO(png_bytes)) as img:
            img.load()
            width, height = img.size
            if width <= 0 or height <= 0:
                raise AuditImageError(f"Invalid PNG dimensions: {width}x{height}")
            mode = "RGBA" if "A" in img.getbands() else "RGB"
            canvas = img.convert(mode)
    except AuditImageError:
        raise
    except Exception as exc:
        raise AuditImageError(f"Pillow failed to open PNG: {exc}") from exc

    cx = max(0, min(width - 1, x))
    cy = max(0, min(height - 1, y))
    r_outer = max(4, int(radius))
    r_inner = max(2, r_outer // 2)
    cross_len = r_outer + 6
    color: tuple[int, ...] = (255, 0, 0, 255) if mode == "RGBA" else (255, 0, 0)

    draw = _PILImageDraw.Draw(canvas)
    draw.ellipse(
        [cx - r_outer, cy - r_outer, cx + r_outer, cy + r_outer],
        outline=color,
        width=3,
    )
    draw.ellipse(
        [cx - r_inner, cy - r_inner, cx + r_inner, cy + r_inner],
        outline=color,
        width=2,
    )
    draw.line(
        [(max(0, cx - cross_len), cy), (min(width - 1, cx + cross_len), cy)],
        fill=color,
        width=1,
    )
    draw.line(
        [(cx, max(0, cy - cross_len)), (cx, min(height - 1, cy + cross_len))],
        fill=color,
        width=1,
    )
    draw.rectangle(
        [max(0, cx - 1), max(0, cy - 1), min(width - 1, cx + 1), min(height - 1, cy + 1)],
        fill=color,
    )

    out = io.BytesIO()
    canvas.save(out, format="PNG")
    result = out.getvalue()
    return _validate_png_bytes(result)


def _render_click_marker_pure_python(png_bytes: bytes, x: int, y: int, *, radius: int) -> bytes:
    width, height, channels, pixels = decode_png_bytes(png_bytes)
    cx = max(0, min(width - 1, x))
    cy = max(0, min(height - 1, y))
    _draw_red_marker_on_buffer(pixels, width, height, channels, cx, cy, radius=radius)
    return _validate_png_bytes(encode_png_bytes(width, height, pixels, channels=channels))


def render_click_marker_png(
    png_bytes: bytes,
    click_xy: Sequence[int | float] | Mapping[str, Any],
    *,
    backend: str = "auto",
    radius: int = 18,
) -> bytes:
    """Render a red concentric ring + crosshair overlay onto a COPY of ``png_bytes``.

    NEVER mutates bookmaker DOM. Accepts ``(x, y)``, ``[x, y]``, or ``{"x": x, "y": y}``
    and clamps safely inside image bounds. Supports ``backend`` in ``{"auto", "pillow", "pure_python"}``.
    """
    validated_png = _validate_png_bytes(png_bytes)
    coords = _normalize_click_xy(click_xy)
    assert coords is not None
    x, y = coords["x"], coords["y"]
    _validate_positive_int(radius, "radius")

    if backend not in ("auto", "pillow", "pure_python"):
        raise AuditImageError(f"Unsupported marker backend: {backend!r}")

    if backend == "pillow":
        return _render_click_marker_pillow(validated_png, x, y, radius=radius)
    if backend == "pure_python":
        return _render_click_marker_pure_python(validated_png, x, y, radius=radius)

    if HAS_PILLOW:
        try:
            return _render_click_marker_pillow(validated_png, x, y, radius=radius)
        except Exception:
            return _render_click_marker_pure_python(validated_png, x, y, radius=radius)
    return _render_click_marker_pure_python(validated_png, x, y, radius=radius)


# ---------------------------------------------------------------------------
# Filesystem Security & Atomic 0700 / 0600 Write Helpers
# ---------------------------------------------------------------------------

def _o_nofollow_flag() -> int:
    return getattr(os, "O_NOFOLLOW", 0)


def _ensure_secure_root(audit_root: Path | str) -> Path:
    """Create/verify ``audit_root`` as a non-symlink ``0700`` directory and return its real path."""
    raw = Path(audit_root)
    if os.path.islink(raw):
        raise AuditPathSafetyError(f"audit_root must not be a symlink: {raw}")
    if raw.exists():
        st = os.lstat(raw)
        if stat.S_ISLNK(st.st_mode):
            raise AuditPathSafetyError(f"audit_root must not be a symlink: {raw}")
        if not stat.S_ISDIR(st.st_mode):
            raise AuditPathSafetyError(f"audit_root exists and is not a directory: {raw}")
    else:
        raw.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)
    if os.path.islink(raw):
        raise AuditPathSafetyError(f"audit_root became a symlink: {raw}")
    os.chmod(raw, DIR_MODE)
    return raw.resolve(strict=True)


def _ensure_child_dir_secure(root_real: Path, dir_name: str) -> Path:
    """Create a fresh ``0700`` attempt subdirectory strictly beneath ``root_real``."""
    validate_attempt_id(dir_name)
    target = root_real / dir_name
    if os.path.lexists(target):
        raise AuditPathSafetyError(f"Attempt directory already exists: {target}")
    os.mkdir(target, DIR_MODE)
    if os.path.islink(target):
        raise AuditPathSafetyError(f"Attempt directory is a symlink: {target}")
    os.chmod(target, DIR_MODE)
    resolved = target.resolve(strict=True)
    if resolved.parent != root_real:
        raise AuditPathSafetyError(f"Attempt directory escaped audit_root: {resolved}")
    return resolved


def _fsync_dir(dir_path: Path) -> None:
    try:
        fd = os.open(dir_path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    total = len(view)
    while written < total:
        n = os.write(fd, view[written:])
        if n <= 0:
            raise OSError("Short write returned 0 bytes")
        written += n


def _atomic_write_file_0600(attempt_dir: Path, filename: str, content: bytes) -> Path:
    """Atomically write ``content`` to ``attempt_dir / filename`` with strict ``0600`` mode."""
    validate_artifact_filename(filename)
    attempt_real = attempt_dir.resolve(strict=True)
    final_path = attempt_real / filename
    if os.path.islink(final_path):
        raise AuditPathSafetyError(f"Refusing to overwrite symlink: {final_path}")

    tmp_name = f".tmp_{os.getpid()}_{uuid.uuid4().hex[:10]}_{filename}"
    tmp_path = attempt_real / tmp_name
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _o_nofollow_flag()
    fd = os.open(tmp_path, flags, FILE_MODE)
    try:
        os.fchmod(fd, FILE_MODE)
        _write_all(fd, content)
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    os.close(fd)
    os.replace(tmp_path, final_path)
    os.chmod(final_path, FILE_MODE)
    _fsync_dir(attempt_real)
    return final_path


def _append_line_fsync_0600(attempt_dir: Path, filename: str, line_bytes: bytes) -> Path:
    """Append a single durable fsync-safe line to ``attempt_dir / filename`` with ``0600`` mode."""
    validate_artifact_filename(filename)
    attempt_real = attempt_dir.resolve(strict=True)
    target = attempt_real / filename
    if os.path.islink(target):
        raise AuditPathSafetyError(f"Refusing to append to symlink: {target}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | _o_nofollow_flag()
    fd = os.open(target, flags, FILE_MODE)
    try:
        os.fchmod(fd, FILE_MODE)
        _write_all(fd, line_bytes)
        os.fsync(fd)
    finally:
        os.close(fd)
    return target


def resolve_artifact_path(attempt_dir: Path | str, filename: str) -> Path:
    """Safely resolve a single artifact file strictly inside ``attempt_dir`` (no traversal/symlinks)."""
    validate_artifact_filename(filename)
    base = Path(attempt_dir)
    if os.path.islink(base):
        raise AuditPathSafetyError(f"attempt_dir must not be a symlink: {base}")
    if not base.is_dir():
        raise AuditPathSafetyError(f"attempt_dir does not exist: {base}")
    base_real = base.resolve(strict=True)
    candidate = base_real / filename
    if os.path.islink(candidate):
        raise AuditPathSafetyError(f"Artifact path must not be a symlink: {candidate}")
    if not candidate.exists():
        raise FileNotFoundError(f"Artifact not found: {filename}")
    resolved = candidate.resolve(strict=True)
    if resolved.parent != base_real:
        raise AuditPathSafetyError(f"Artifact path escaped attempt_dir: {filename!r}")
    return resolved


# ---------------------------------------------------------------------------
# Active-Attempt Locking & Safe Retention Pruning
# ---------------------------------------------------------------------------

def _is_recognized_attempt_dir(entry_path: Path) -> bool:
    """Return True only for recognized audit attempt directories (never arbitrary user dirs/files)."""
    if os.path.islink(entry_path):
        return False
    try:
        st = os.lstat(entry_path)
    except OSError:
        return False
    if not stat.S_ISDIR(st.st_mode):
        return False
    if _ATTEMPT_DIR_NAME_RE.fullmatch(entry_path.name):
        return True
    has_summary = (entry_path / _SUMMARY_FILENAME).is_file() and not os.path.islink(
        entry_path / _SUMMARY_FILENAME
    )
    has_timeline = (entry_path / _TIMELINE_FILENAME).is_file() and not os.path.islink(
        entry_path / _TIMELINE_FILENAME
    )
    return has_summary or has_timeline


def _dir_size_no_follow(dir_path: Path) -> int:
    """Compute exact total byte size of regular files inside ``dir_path`` without following symlinks."""
    total = 0
    stack: list[Path] = [dir_path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _safe_rmtree_no_follow(target: Path, *, audit_root_real: Path) -> int:
    """Delete ``target`` strictly beneath ``audit_root_real`` without ever following symlinks."""
    if os.path.islink(target):
        raise AuditPathSafetyError(f"Refusing to delete symlink: {target}")
    resolved = target.resolve(strict=True)
    if resolved.parent != audit_root_real:
        raise AuditPathSafetyError(
            f"Refusing to delete directory outside audit_root: {resolved} (root={audit_root_real})"
        )
    if not _is_recognized_attempt_dir(resolved):
        raise AuditPathSafetyError(f"Refusing to delete non-audit directory: {resolved}")

    freed_bytes = 0

    def _walk_delete(path: Path) -> None:
        nonlocal freed_bytes
        with os.scandir(path) as it:
            entries = list(it)
        for entry in entries:
            entry_path = Path(entry.path)
            if entry.is_symlink():
                os.unlink(entry_path)
            elif entry.is_dir(follow_symlinks=False):
                _walk_delete(entry_path)
                os.rmdir(entry_path)
            else:
                try:
                    freed_bytes += entry.stat(follow_symlinks=False).st_size
                except OSError:
                    pass
                os.unlink(entry_path)

    _walk_delete(resolved)
    os.rmdir(resolved)
    return freed_bytes


def is_attempt_active(attempt_dir: Path | str) -> bool:
    """Return True if ``attempt_dir`` is currently held active in-process or via advisory lock.

    Recognizes both ``.active.lock`` (canonical) and ``.audit.lock`` (AG-PILOT-CORE alias).
    """
    path = Path(attempt_dir)
    if os.path.islink(path) or not path.exists():
        return False
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        return False
    with _ACTIVE_DIRS_LOCK:
        if resolved in _ACTIVE_ATTEMPT_DIRS:
            return True

    for lock_name in _ACTIVE_LOCK_FILENAMES:
        lock_path = resolved / lock_name
        if os.path.islink(lock_path) or not lock_path.exists():
            continue
        try:
            fd = os.open(lock_path, os.O_RDWR | _o_nofollow_flag())
        except OSError:
            continue
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                    return True
            else:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
    return False


def _attempt_sort_key(attempt_dir: Path) -> tuple[str, str, int, str]:
    """Deterministic chronological ordering key (oldest first)."""
    m = _ATTEMPT_DIR_NAME_RE.fullmatch(attempt_dir.name)
    dir_prefix = m.group(1) if m else "99999999-999999"
    created_iso = ""
    summary_path = attempt_dir / _SUMMARY_FILENAME
    if summary_path.is_file() and not os.path.islink(summary_path):
        try:
            raw = json.loads(summary_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                val = raw.get("started_at_utc") or raw.get("created_at")
                if isinstance(val, str) and val:
                    created_iso = val
                else:
                    s_val = raw.get("started_at")
                    if isinstance(s_val, str) and s_val:
                        created_iso = s_val
                    elif isinstance(s_val, (int, float)) and not isinstance(s_val, bool) and math.isfinite(float(s_val)):
                        created_iso = _utc_iso(float(s_val))
        except Exception:
            pass
    try:
        mtime_ns = os.lstat(attempt_dir).st_mtime_ns
    except OSError:
        mtime_ns = 0
    return (dir_prefix, created_iso, mtime_ns, attempt_dir.name)


@dataclass(frozen=True)
class PruneReport:
    """Result summary emitted by ``prune_audit_root``."""

    pruned_dirs: tuple[str, ...]
    pruned_bytes: int
    remaining_attempts: int
    remaining_bytes: int
    skipped_active: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "pruned_dirs": list(self.pruned_dirs),
            "pruned_bytes": self.pruned_bytes,
            "remaining_attempts": self.remaining_attempts,
            "remaining_bytes": self.remaining_bytes,
            "skipped_active": list(self.skipped_active),
        }


def prune_audit_root(
    audit_root: Path | str = DEFAULT_AUDIT_ROOT,
    *,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
    protected_dirs: Collection[Path | str] = (),
) -> PruneReport:
    """Enforce bounded count and byte retention on completed attempts inside ``audit_root``.

    NEVER deletes active attempts, symlinks, non-audit files, or anything outside ``audit_root``.
    """
    _validate_positive_int(max_attempts, "max_attempts")
    _validate_positive_int(max_total_bytes, "max_total_bytes")

    raw_root = Path(audit_root)
    if os.path.islink(raw_root):
        raise AuditPathSafetyError(f"audit_root must not be a symlink: {raw_root}")
    if not raw_root.exists():
        return PruneReport((), 0, 0, 0, ())
    if not raw_root.is_dir():
        raise AuditPathSafetyError(f"audit_root is not a directory: {raw_root}")
    root_real = raw_root.resolve(strict=True)

    protected_resolved: set[Path] = set()
    for p in protected_dirs:
        pp = Path(p)
        if not os.path.islink(pp) and pp.exists():
            try:
                protected_resolved.add(pp.resolve(strict=True))
            except OSError:
                pass

    entries: list[tuple[Path, int]] = []
    with os.scandir(root_real) as it:
        for entry in it:
            if entry.is_symlink():
                continue
            p = Path(entry.path)
            if not _is_recognized_attempt_dir(p):
                continue
            try:
                resolved = p.resolve(strict=True)
            except OSError:
                continue
            if resolved.parent != root_real:
                continue
            entries.append((resolved, _dir_size_no_follow(resolved)))

    entries.sort(key=lambda item: _attempt_sort_key(item[0]))
    total_attempts = len(entries)
    total_bytes = sum(sz for _, sz in entries)

    pruned_dirs: list[str] = []
    skipped_active: list[str] = []
    pruned_bytes = 0

    for attempt_path, dir_bytes in entries:
        if total_attempts <= max_attempts and total_bytes <= max_total_bytes:
            break
        if attempt_path in protected_resolved or is_attempt_active(attempt_path):
            skipped_active.append(attempt_path.name)
            continue
        freed = _safe_rmtree_no_follow(attempt_path, audit_root_real=root_real)
        pruned_dirs.append(attempt_path.name)
        pruned_bytes += freed
        total_attempts -= 1
        total_bytes = max(0, total_bytes - dir_bytes)

    return PruneReport(
        pruned_dirs=tuple(pruned_dirs),
        pruned_bytes=pruned_bytes,
        remaining_attempts=total_attempts,
        remaining_bytes=total_bytes,
        skipped_active=tuple(skipped_active),
    )


# ---------------------------------------------------------------------------
# Forensic Audit Dataclasses
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class AuditStepRecord:
    """Single immutable forensic step entry written to ``timeline.jsonl``."""

    step_seq: int
    ts_utc: str
    elapsed_ms: int
    bookmaker: str | None
    leg: int | str | None
    state: str
    action: str
    selector: str | None
    frame_url: str | None
    element_text: str | None
    click_xy: dict[str, int] | None
    expected_odds: int | float | str | None
    observed_odds: int | float | str | None
    stake_cents: int | None
    stake_eur: int | float | str | None
    ticket_id: str | None
    outcome: str | None
    error_code: str | None
    error: str | None
    before_screenshot: str | None
    after_screenshot: str | None
    marked_screenshot: str | None
    dom_snapshot: str | None
    meta: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_seq": self.step_seq,
            "ts_utc": self.ts_utc,
            "elapsed_ms": self.elapsed_ms,
            "bookmaker": self.bookmaker,
            "leg": self.leg,
            "state": self.state,
            "action": self.action,
            "selector": self.selector,
            "frame_url": self.frame_url,
            "element_text": self.element_text,
            "click_xy": dict(self.click_xy) if self.click_xy is not None else None,
            "expected_odds": self.expected_odds,
            "observed_odds": self.observed_odds,
            "stake_cents": self.stake_cents,
            "stake_eur": self.stake_eur,
            "ticket_id": self.ticket_id,
            "outcome": self.outcome,
            "error_code": self.error_code,
            "error": self.error,
            "before_screenshot": self.before_screenshot,
            "after_screenshot": self.after_screenshot,
            "marked_screenshot": self.marked_screenshot,
            "dom_snapshot": self.dom_snapshot,
            "meta": dict(self.meta),
        }


@dataclass(frozen=True)
class AuditAttemptSummary:
    """Per-attempt forensic manifest stored in ``attempt.json`` (AG-PILOT-CORE & AG-UI-SESSIONS contract)."""

    schema_version: int
    attempt_id: str
    dir_name: str
    started_at: float
    created_at: str
    started_at_utc: str
    updated_at_utc: str
    finished_at: float | None
    finished_at_utc: str | None
    duration_ms: int | None
    date_bratislava: str
    mode: str
    dry_run: bool
    status: str
    execution_state: str | None
    match: str | None
    sport: str | None
    market: str | None
    roi_pct: int | float | str | None
    unverified_pilot_override: bool
    unverified_override_reasons: tuple[str, ...]
    total_stake_eur: int | float | str | None
    total_stake_cents: int | None
    guaranteed_net_profit_eur: int | float | str | None
    guaranteed_net_profit_cents: int | None
    leg1: dict[str, Any]
    leg2: dict[str, Any]
    leg1_ticket_id: str | None
    leg2_ticket_id: str | None
    storno: dict[str, Any]
    error_code: str | None
    error_message: str | None
    step_count: int
    screenshot_count: int
    bookmaker: str | None
    bookmakers: tuple[str, ...]
    last_action: str | None
    ticket_ids: tuple[str, ...]
    artifact_counts: dict[str, int]
    meta: dict[str, Any]
    total_bytes: int = 0
    is_partial: bool = False
    warnings: tuple[str, ...] = ()
    attempt_dir: Path | None = None
    latency_waterfall: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "schema_version": self.schema_version,
            "attempt_id": self.attempt_id,
            "dir_name": self.dir_name,
            "started_at": self.started_at,
            "created_at": self.created_at,
            "started_at_utc": self.started_at_utc,
            "updated_at_utc": self.updated_at_utc,
            "finished_at": self.finished_at,
            "finished_at_utc": self.finished_at_utc,
            "duration_ms": self.duration_ms,
            "date_bratislava": self.date_bratislava,
            "mode": self.mode,
            "dry_run": self.dry_run,
            "status": self.status,
            "execution_state": self.execution_state,
            "match": self.match,
            "sport": self.sport,
            "market": self.market,
            "roi_pct": self.roi_pct,
            "unverified_pilot_override": self.unverified_pilot_override,
            "unverified_override_reasons": list(self.unverified_override_reasons),
            "total_stake_eur": self.total_stake_eur,
            "total_stake_cents": self.total_stake_cents,
            "guaranteed_net_profit_eur": self.guaranteed_net_profit_eur,
            "guaranteed_net_profit_cents": self.guaranteed_net_profit_cents,
            "leg1": dict(self.leg1),
            "leg2": dict(self.leg2),
            "leg1_ticket_id": self.leg1_ticket_id,
            "leg2_ticket_id": self.leg2_ticket_id,
            "storno": dict(self.storno),
            "error_code": self.error_code,
            "error_message": self.error_message,
            "step_count": self.step_count,
            "screenshot_count": self.screenshot_count,
            "bookmaker": self.bookmaker,
            "bookmakers": list(self.bookmakers),
            "last_action": self.last_action,
            "ticket_ids": list(self.ticket_ids),
            "artifact_counts": dict(self.artifact_counts),
            "meta": dict(self.meta),
        }
        if self.latency_waterfall is not None:
            out["latency_waterfall"] = dict(self.latency_waterfall)
        return out

    def to_viewer_dict(self) -> dict[str, Any]:
        """Extended JSON summary for ``AG-UI-SESSIONS`` / ``AG-PILOT-CORE`` API responses."""
        data = self.to_dict()
        data["total_bytes"] = self.total_bytes
        data["is_partial"] = self.is_partial
        data["warnings"] = list(self.warnings)
        return data


@dataclass(frozen=True)
class AuditAttemptBundle:
    """Complete read-back view of a forensic attempt directory (tolerant of partial/crash bundles)."""

    summary: AuditAttemptSummary
    steps: tuple[dict[str, Any], ...]
    artifacts: tuple[str, ...]
    total_bytes: int
    is_partial: bool
    corrupt_lines: int
    warnings: tuple[str, ...]
    attempt_dir: Path

    def to_dict(self) -> dict[str, Any]:
        return {
            "summary": self.summary.to_viewer_dict(),
            "steps": list(self.steps),
            "artifacts": list(self.artifacts),
            "total_bytes": self.total_bytes,
            "is_partial": self.is_partial,
            "corrupt_lines": self.corrupt_lines,
            "warnings": list(self.warnings),
        }


# ---------------------------------------------------------------------------
# Forensic Audit Recorder
# ---------------------------------------------------------------------------

def _normalize_bookmaker(bookmaker: str | None) -> str | None:
    if bookmaker is None:
        return None
    if not isinstance(bookmaker, str):
        raise TypeError(f"bookmaker must be a str or None, got {type(bookmaker).__name__}")
    stripped = bookmaker.strip()
    if not stripped:
        return None
    return sanitize_audit_text(canonical_bookmaker(stripped))


def _normalize_state(state: str | ExecutionState | None) -> str:
    if state is None:
        return ""
    if isinstance(state, ExecutionState):
        return state.value
    if not isinstance(state, str):
        raise TypeError(f"state must be str or ExecutionState, got {type(state).__name__}")
    return sanitize_audit_text(state)


def _merge_leg_dict(base: dict[str, Any], patch: Mapping[str, Any]) -> None:
    for key in ("bookmaker", "selection", "expected_odds", "observed_odds", "stake_eur", "ticket_id", "outcome"):
        if key not in patch:
            continue
        val = patch[key]
        if val is None:
            base[key] = None
        elif key == "bookmaker":
            base[key] = _normalize_bookmaker(str(val))
        elif key in ("expected_odds", "observed_odds", "stake_eur"):
            base[key] = _normalize_numeric_or_str(val, f"leg.{key}")
        else:
            base[key] = sanitize_audit_text(str(val))


def _merge_storno_dict(base: dict[str, Any], patch: Mapping[str, Any]) -> None:
    if "triggered" in patch:
        base["triggered"] = bool(patch["triggered"])
    if "dual_proof_confirmed" in patch:
        base["dual_proof_confirmed"] = bool(patch["dual_proof_confirmed"])
    if "status" in patch:
        base["status"] = sanitize_audit_text(str(patch["status"])) if patch["status"] is not None else None
    if "ticket_id" in patch:
        base["ticket_id"] = sanitize_audit_text(str(patch["ticket_id"])) if patch["ticket_id"] is not None else None


class AuditRecorder:
    """Per-attempt forensic recorder for clicks, screenshots, click markers, and sanitized DOMs."""

    def __init__(
        self,
        *,
        attempt_id: str | None = None,
        audit_root: Path | str = DEFAULT_AUDIT_ROOT,
        bookmaker: str | None = None,
        match: str | None = None,
        sport: str | None = None,
        market: str | None = None,
        roi_pct: Decimal | Fraction | int | float | str | None = None,
        dry_run: bool = True,
        mode: str | None = None,
        unverified_pilot_override: bool = False,
        unverified_override_reasons: Sequence[str] = (),
        total_stake_eur: Decimal | Fraction | int | float | str | None = None,
        total_stake_cents: int | None = None,
        guaranteed_net_profit_eur: Decimal | Fraction | int | float | str | None = None,
        guaranteed_net_profit_cents: int | None = None,
        leg1: Mapping[str, Any] | None = None,
        leg2: Mapping[str, Any] | None = None,
        leg1_ticket_id: str | None = None,
        leg2_ticket_id: str | None = None,
        storno: Mapping[str, Any] | None = None,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
        max_dom_bytes: int = DEFAULT_MAX_DOM_BYTES,
        marker_backend: str = "auto",
        marker_radius: int = 18,
        meta: Mapping[str, Any] | None = None,
        created_at: float | None = None,
        auto_prune: bool = True,
    ) -> None:
        if type(dry_run) is not bool:
            raise TypeError("dry_run must be a bool")
        if type(auto_prune) is not bool:
            raise TypeError("auto_prune must be a bool")
        if type(unverified_pilot_override) is not bool:
            raise TypeError("unverified_pilot_override must be a bool")
        if mode is not None:
            if mode not in ("DRY_RUN", "LIVE"):
                raise ValueError(f"mode must be 'DRY_RUN' or 'LIVE', got {mode!r}")
            dry_run = mode == "DRY_RUN"
        resolved_mode = "DRY_RUN" if dry_run else "LIVE"

        _validate_positive_int(max_attempts, "max_attempts")
        _validate_positive_int(max_total_bytes, "max_total_bytes")
        _validate_positive_int(max_dom_bytes, "max_dom_bytes")
        _validate_positive_int(marker_radius, "marker_radius")
        if marker_backend not in ("auto", "pillow", "pure_python"):
            raise AuditImageError(f"Unsupported marker_backend: {marker_backend!r}")

        created_ts = time.time() if created_at is None else _require_finite_ts(created_at, "created_at")
        self._created_ts: float = created_ts
        dir_prefix = _utc_dir_prefix(created_ts)

        if attempt_id is None:
            resolved_dir_name = f"{dir_prefix}_{uuid.uuid4().hex[:8]}"
        elif _ATTEMPT_DIR_NAME_RE.fullmatch(attempt_id):
            resolved_dir_name = validate_attempt_id(attempt_id)
        else:
            suffix = _validate_attempt_suffix(attempt_id)
            resolved_dir_name = validate_attempt_id(f"{dir_prefix}_{suffix}")

        # Contract (#16): attempt_id in attempt.json ALWAYS equals directory basename.
        self._attempt_id: str = resolved_dir_name
        self._dir_name: str = resolved_dir_name
        self._max_attempts: int = max_attempts
        self._max_total_bytes: int = max_total_bytes
        self._max_dom_bytes: int = max_dom_bytes
        self._marker_backend: str = marker_backend
        self._marker_radius: int = marker_radius
        self._auto_prune: bool = auto_prune
        self._lock = threading.Lock()
        self._closed: bool = False
        self._finished: bool = False
        self._lock_fd: int | None = None

        self._started_at_utc: str = _utc_iso(created_ts)
        self._updated_at_utc: str = self._started_at_utc
        self._finished_ts: float | None = None
        self._finished_at_utc: str | None = None
        self._duration_ms: int | None = None
        self._date_bratislava: str = _bratislava_date(created_ts)
        self._mode: str = resolved_mode
        self._dry_run: bool = dry_run
        self._status: str = AttemptStatus.IN_PROGRESS.value
        self._execution_state: str | None = None

        self._default_bookmaker: str | None = _normalize_bookmaker(bookmaker)
        self._bookmakers: list[str] = [self._default_bookmaker] if self._default_bookmaker else []
        self._match: str | None = sanitize_audit_text(match) if match is not None else None
        self._sport: str | None = sanitize_audit_text(sport) if sport is not None else None
        self._market: str | None = sanitize_audit_text(market) if market is not None else None
        self._roi_pct: int | float | str | None = _normalize_numeric_or_str(roi_pct, "roi_pct")
        self._unverified_pilot_override: bool = unverified_pilot_override
        self._unverified_override_reasons: list[str] = [
            sanitize_audit_text(str(r)) for r in unverified_override_reasons
        ]

        t_eur, t_cents = _derive_stake_pair(total_stake_eur, total_stake_cents)
        self._total_stake_eur: int | float | str | None = t_eur
        self._total_stake_cents: int | None = t_cents

        p_cents = _validate_optional_int(
            guaranteed_net_profit_cents, "guaranteed_net_profit_cents", allow_negative=True
        )
        p_eur = _normalize_numeric_or_str(guaranteed_net_profit_eur, "guaranteed_net_profit_eur")
        if p_eur is None and p_cents is not None:
            p_eur = format((Decimal(p_cents) / Decimal(100)).quantize(Decimal("0.01")), "f")
        self._guaranteed_net_profit_eur: int | float | str | None = p_eur
        self._guaranteed_net_profit_cents: int | None = p_cents

        self._leg1: dict[str, Any] = _empty_leg_summary()
        self._leg2: dict[str, Any] = _empty_leg_summary()
        if leg1 is not None:
            if not isinstance(leg1, Mapping):
                raise TypeError("leg1 must be a Mapping")
            _merge_leg_dict(self._leg1, leg1)
        if leg2 is not None:
            if not isinstance(leg2, Mapping):
                raise TypeError("leg2 must be a Mapping")
            _merge_leg_dict(self._leg2, leg2)
        if leg1_ticket_id is not None:
            self._leg1["ticket_id"] = sanitize_audit_text(leg1_ticket_id)
        if leg2_ticket_id is not None:
            self._leg2["ticket_id"] = sanitize_audit_text(leg2_ticket_id)

        self._storno: dict[str, Any] = _empty_storno_summary()
        if storno is not None:
            if not isinstance(storno, Mapping):
                raise TypeError("storno must be a Mapping")
            _merge_storno_dict(self._storno, storno)

        self._ticket_ids: list[str] = []
        for tid in (self._leg1["ticket_id"], self._leg2["ticket_id"], self._storno["ticket_id"]):
            if tid and tid not in self._ticket_ids:
                self._ticket_ids.append(tid)
        for leg_dict in (self._leg1, self._leg2):
            bm = leg_dict.get("bookmaker")
            if isinstance(bm, str) and bm and bm not in self._bookmakers:
                self._bookmakers.append(bm)

        self._error_code: str | None = None
        self._error_message: str | None = None
        self._step_seq: int = 0
        self._last_action: str | None = None
        self._artifact_counts: dict[str, int] = {
            "before_screenshots": 0,
            "after_screenshots": 0,
            "marked_screenshots": 0,
            "dom_snapshots": 0,
        }
        self._meta: dict[str, Any] = (
            dict(sanitize_audit_meta(meta)) if isinstance(meta, Mapping) else {}
        )
        self._latency_waterfall: dict[str, Any] | None = None

        self._audit_root: Path = _ensure_secure_root(audit_root)
        self._attempt_dir: Path = _ensure_child_dir_secure(self._audit_root, self._dir_name)
        self._timeline_path: Path = self._attempt_dir / _TIMELINE_FILENAME
        self._summary_path: Path = self._attempt_dir / _SUMMARY_FILENAME

        self._acquire_active_lock()
        try:
            _append_line_fsync_0600(self._attempt_dir, _TIMELINE_FILENAME, b"")
            self._write_summary_locked()
            if self._auto_prune:
                prune_audit_root(
                    self._audit_root,
                    max_attempts=self._max_attempts,
                    max_total_bytes=self._max_total_bytes,
                    protected_dirs=(self._attempt_dir,),
                )
        except BaseException:
            self._release_active_lock()
            raise

    def _acquire_active_lock(self) -> None:
        lock_path = self._attempt_dir / _ACTIVE_LOCK_FILENAME
        flags = os.O_RDWR | os.O_CREAT | _o_nofollow_flag()
        fd = os.open(lock_path, flags, FILE_MODE)
        try:
            os.fchmod(fd, FILE_MODE)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        except BaseException:
            os.close(fd)
            raise
        self._lock_fd = fd
        with _ACTIVE_DIRS_LOCK:
            _ACTIVE_ATTEMPT_DIRS.add(self._attempt_dir)

    def _release_active_lock(self) -> None:
        with _ACTIVE_DIRS_LOCK:
            _ACTIVE_ATTEMPT_DIRS.discard(self._attempt_dir)
        fd = self._lock_fd
        self._lock_fd = None
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass
        lock_path = self._attempt_dir / _ACTIVE_LOCK_FILENAME
        try:
            if not os.path.islink(lock_path) and lock_path.exists():
                os.unlink(lock_path)
        except OSError:
            pass

    @property
    def attempt_id(self) -> str:
        return self._attempt_id

    @property
    def dir_name(self) -> str:
        return self._dir_name

    @property
    def audit_root(self) -> Path:
        return self._audit_root

    @property
    def attempt_dir(self) -> Path:
        return self._attempt_dir

    @property
    def timeline_path(self) -> Path:
        return self._timeline_path

    @property
    def summary_path(self) -> Path:
        return self._summary_path

    @property
    def step_count(self) -> int:
        with self._lock:
            return self._step_seq

    @property
    def is_closed(self) -> bool:
        with self._lock:
            return self._closed

    def __enter__(self) -> AuditRecorder:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if not self._closed:
            if exc_type is not None:
                self.finish(
                    status=AttemptStatus.FAILED,
                    error_code="UNHANDLED_EXCEPTION",
                    error_message=f"{exc_type.__name__}: {exc}",
                )
            else:
                self.finish()

    def _screenshot_count_locked(self) -> int:
        return (
            self._artifact_counts["before_screenshots"]
            + self._artifact_counts["after_screenshots"]
            + self._artifact_counts["marked_screenshots"]
        )

    def _build_summary_locked(self) -> AuditAttemptSummary:
        return AuditAttemptSummary(
            schema_version=AUDIT_SCHEMA_VERSION,
            attempt_id=self._attempt_id,
            dir_name=self._dir_name,
            started_at=self._created_ts,
            created_at=self._started_at_utc,
            started_at_utc=self._started_at_utc,
            updated_at_utc=self._updated_at_utc,
            finished_at=self._finished_ts,
            finished_at_utc=self._finished_at_utc,
            duration_ms=self._duration_ms,
            date_bratislava=self._date_bratislava,
            mode=self._mode,
            dry_run=self._dry_run,
            status=self._status,
            execution_state=self._execution_state,
            match=self._match,
            sport=self._sport,
            market=self._market,
            roi_pct=self._roi_pct,
            unverified_pilot_override=self._unverified_pilot_override,
            unverified_override_reasons=tuple(self._unverified_override_reasons),
            total_stake_eur=self._total_stake_eur,
            total_stake_cents=self._total_stake_cents,
            guaranteed_net_profit_eur=self._guaranteed_net_profit_eur,
            guaranteed_net_profit_cents=self._guaranteed_net_profit_cents,
            leg1=dict(self._leg1),
            leg2=dict(self._leg2),
            leg1_ticket_id=self._leg1.get("ticket_id"),
            leg2_ticket_id=self._leg2.get("ticket_id"),
            storno=dict(self._storno),
            error_code=self._error_code,
            error_message=self._error_message,
            step_count=self._step_seq,
            screenshot_count=self._screenshot_count_locked(),
            bookmaker=self._default_bookmaker or (self._bookmakers[0] if self._bookmakers else None),
            bookmakers=tuple(self._bookmakers),
            last_action=self._last_action,
            ticket_ids=tuple(self._ticket_ids),
            artifact_counts=dict(self._artifact_counts),
            meta=dict(self._meta),
            attempt_dir=self._attempt_dir,
            latency_waterfall=dict(self._latency_waterfall) if self._latency_waterfall is not None else None,
        )

    def _write_summary_locked(self) -> AuditAttemptSummary:
        summary = self._build_summary_locked()
        payload = json.dumps(
            summary.to_dict(),
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
            allow_nan=False,
        ) + "\n"
        _atomic_write_file_0600(self._attempt_dir, _SUMMARY_FILENAME, payload.encode("utf-8"))
        return summary

    def _apply_summary_updates_locked(
        self,
        *,
        execution_state: str | ExecutionState | None = None,
        match: str | None = None,
        sport: str | None = None,
        market: str | None = None,
        roi_pct: Decimal | Fraction | int | float | str | None = None,
        unverified_pilot_override: bool | None = None,
        unverified_override_reasons: Sequence[str] | None = None,
        total_stake_eur: Decimal | Fraction | int | float | str | None = None,
        total_stake_cents: int | None = None,
        guaranteed_net_profit_eur: Decimal | Fraction | int | float | str | None = None,
        guaranteed_net_profit_cents: int | None = None,
        leg1: Mapping[str, Any] | None = None,
        leg2: Mapping[str, Any] | None = None,
        leg1_ticket_id: str | None = None,
        leg2_ticket_id: str | None = None,
        storno: Mapping[str, Any] | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        meta: Mapping[str, Any] | None = None,
        latency_waterfall: Mapping[str, Any] | None = None,
    ) -> None:
        if execution_state is not None:
            self._execution_state = _normalize_state(execution_state)
        if match is not None:
            self._match = sanitize_audit_text(match)
        if sport is not None:
            self._sport = sanitize_audit_text(sport)
        if market is not None:
            self._market = sanitize_audit_text(market)
        if roi_pct is not None:
            self._roi_pct = _normalize_numeric_or_str(roi_pct, "roi_pct")
        if unverified_pilot_override is not None:
            if type(unverified_pilot_override) is not bool:
                raise TypeError("unverified_pilot_override must be a bool")
            self._unverified_pilot_override = unverified_pilot_override
        if unverified_override_reasons is not None:
            self._unverified_override_reasons = [
                sanitize_audit_text(str(r)) for r in unverified_override_reasons
            ]
        if total_stake_eur is not None or total_stake_cents is not None:
            t_eur, t_cents = _derive_stake_pair(total_stake_eur, total_stake_cents)
            if t_eur is not None:
                self._total_stake_eur = t_eur
            if t_cents is not None:
                self._total_stake_cents = t_cents
        if guaranteed_net_profit_eur is not None or guaranteed_net_profit_cents is not None:
            p_cents = _validate_optional_int(
                guaranteed_net_profit_cents, "guaranteed_net_profit_cents", allow_negative=True
            )
            p_eur = _normalize_numeric_or_str(guaranteed_net_profit_eur, "guaranteed_net_profit_eur")
            if p_eur is None and p_cents is not None:
                p_eur = format((Decimal(p_cents) / Decimal(100)).quantize(Decimal("0.01")), "f")
            if p_eur is not None:
                self._guaranteed_net_profit_eur = p_eur
            if p_cents is not None:
                self._guaranteed_net_profit_cents = p_cents
        if leg1 is not None:
            if not isinstance(leg1, Mapping):
                raise TypeError("leg1 must be a Mapping")
            _merge_leg_dict(self._leg1, leg1)
        if leg2 is not None:
            if not isinstance(leg2, Mapping):
                raise TypeError("leg2 must be a Mapping")
            _merge_leg_dict(self._leg2, leg2)
        if leg1_ticket_id is not None:
            self._leg1["ticket_id"] = sanitize_audit_text(leg1_ticket_id)
        if leg2_ticket_id is not None:
            self._leg2["ticket_id"] = sanitize_audit_text(leg2_ticket_id)
        if storno is not None:
            if not isinstance(storno, Mapping):
                raise TypeError("storno must be a Mapping")
            _merge_storno_dict(self._storno, storno)
        if error_code is not None:
            self._error_code = sanitize_audit_text(error_code)
        if error_message is not None:
            self._error_message = sanitize_audit_text(error_message)
        if meta is not None:
            if not isinstance(meta, Mapping):
                raise TypeError("meta must be a Mapping")
            self._meta.update(sanitize_audit_meta(meta))
        if latency_waterfall is not None:
            if not isinstance(latency_waterfall, Mapping):
                raise TypeError("latency_waterfall must be a Mapping")
            self._latency_waterfall = sanitize_audit_meta(dict(latency_waterfall))

        for tid in (self._leg1.get("ticket_id"), self._leg2.get("ticket_id"), self._storno.get("ticket_id")):
            if isinstance(tid, str) and tid and tid not in self._ticket_ids:
                self._ticket_ids.append(tid)
        for leg_dict in (self._leg1, self._leg2):
            bm = leg_dict.get("bookmaker")
            if isinstance(bm, str) and bm and bm not in self._bookmakers:
                self._bookmakers.append(bm)

    def update_summary(
        self,
        *,
        execution_state: str | ExecutionState | None = None,
        match: str | None = None,
        sport: str | None = None,
        market: str | None = None,
        roi_pct: Decimal | Fraction | int | float | str | None = None,
        unverified_pilot_override: bool | None = None,
        unverified_override_reasons: Sequence[str] | None = None,
        total_stake_eur: Decimal | Fraction | int | float | str | None = None,
        total_stake_cents: int | None = None,
        guaranteed_net_profit_eur: Decimal | Fraction | int | float | str | None = None,
        guaranteed_net_profit_cents: int | None = None,
        leg1: Mapping[str, Any] | None = None,
        leg2: Mapping[str, Any] | None = None,
        leg1_ticket_id: str | None = None,
        leg2_ticket_id: str | None = None,
        storno: Mapping[str, Any] | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        meta: Mapping[str, Any] | None = None,
    ) -> AuditAttemptSummary:
        """Update attempt-level metadata fields and atomically persist ``attempt.json``."""
        with self._lock:
            if self._closed:
                raise AuditError("Cannot update summary on a closed AuditRecorder")
            self._apply_summary_updates_locked(
                execution_state=execution_state,
                match=match,
                sport=sport,
                market=market,
                roi_pct=roi_pct,
                unverified_pilot_override=unverified_pilot_override,
                unverified_override_reasons=unverified_override_reasons,
                total_stake_eur=total_stake_eur,
                total_stake_cents=total_stake_cents,
                guaranteed_net_profit_eur=guaranteed_net_profit_eur,
                guaranteed_net_profit_cents=guaranteed_net_profit_cents,
                leg1=leg1,
                leg2=leg2,
                leg1_ticket_id=leg1_ticket_id,
                leg2_ticket_id=leg2_ticket_id,
                storno=storno,
                error_code=error_code,
                error_message=error_message,
                meta=meta,
            )
            self._updated_at_utc = _utc_iso()
            return self._write_summary_locked()

    def record_step(
        self,
        *,
        action: AuditAction | str,
        state: str | ExecutionState = "",
        bookmaker: str | None = None,
        leg: int | str | Enum | None = None,
        leg_role: str | Enum | None = None,
        selector: str | None = None,
        frame_url: str | None = None,
        element_text: str | None = None,
        click_xy: Sequence[int | float] | Mapping[str, Any] | None = None,
        expected_odds: Decimal | Fraction | int | float | str | None = None,
        observed_odds: Decimal | Fraction | int | float | str | None = None,
        stake_cents: int | None = None,
        stake_eur: Decimal | Fraction | int | float | str | None = None,
        ticket_id: str | None = None,
        outcome: str | None = None,
        error_code: str | None = None,
        error: str | None = None,
        before_png: bytes | None = None,
        after_png: bytes | None = None,
        dom_html: str | None = None,
        mark_click: bool = True,
        marker_source: str = "before",
        meta: Mapping[str, Any] | None = None,
        ts: float | None = None,
    ) -> AuditStepRecord:
        """Record a single forensic step, write artifacts (``0600``), and fsync ``timeline.jsonl``."""
        validated_action = validate_audit_action(action)
        if type(mark_click) is not bool:
            raise TypeError("mark_click must be a bool")
        if marker_source not in ("before", "after"):
            raise ValueError(f"marker_source must be 'before' or 'after', got {marker_source!r}")
        if meta is not None and not isinstance(meta, Mapping):
            raise TypeError(f"meta must be a Mapping or None, got {type(meta).__name__}")

        step_ts = time.time() if ts is None else _require_finite_ts(ts, "ts")
        ts_utc = _utc_iso(step_ts)
        elapsed_ms = max(0, int(round((step_ts - self._created_ts) * 1000.0)))

        step_bookmaker = _normalize_bookmaker(bookmaker) if bookmaker is not None else self._default_bookmaker
        step_state = _normalize_state(state)
        step_leg = _normalize_leg(leg if leg is not None else leg_role)
        coords = _normalize_click_xy(click_xy)
        exp_odds = _normalize_numeric_or_str(expected_odds, "expected_odds")
        obs_odds = _normalize_numeric_or_str(observed_odds, "observed_odds")
        norm_stake_eur, norm_stake_cents = _derive_stake_pair(stake_eur, stake_cents)

        clean_selector = sanitize_audit_text(selector) if selector is not None else None
        clean_frame_url = sanitize_audit_text(frame_url) if frame_url is not None else None
        clean_elem_text = sanitize_audit_text(element_text) if element_text is not None else None
        clean_ticket_id = sanitize_audit_text(ticket_id) if ticket_id is not None else None
        clean_outcome = sanitize_audit_text(outcome) if outcome is not None else None
        clean_error_code = sanitize_audit_text(error_code) if error_code is not None else None
        clean_error = sanitize_audit_text(error) if error is not None else None
        clean_meta: dict[str, Any] = dict(sanitize_audit_meta(meta)) if meta is not None else {}

        if step_leg is None and "leg_role" in clean_meta and clean_meta["leg_role"] is not None:
            step_leg = _normalize_leg(str(clean_meta["leg_role"]))

        validated_before = _validate_png_bytes(before_png) if before_png is not None else None
        validated_after = _validate_png_bytes(after_png) if after_png is not None else None
        sanitized_dom: str | None = None
        if dom_html is not None:
            sanitized_dom, dom_truncated = sanitize_dom_html(dom_html, max_bytes=self._max_dom_bytes)
            if dom_truncated:
                clean_meta["dom_truncated"] = True

        marked_png_bytes: bytes | None = None
        if mark_click and coords is not None:
            source_png = (
                validated_after
                if (marker_source == "after" and validated_after is not None) or validated_before is None
                else validated_before
            )
            if source_png is not None:
                marked_png_bytes = render_click_marker_png(
                    source_png,
                    coords,
                    backend=self._marker_backend,
                    radius=self._marker_radius,
                )

        with self._lock:
            if self._closed:
                raise AuditError("Cannot record steps on a closed AuditRecorder")

            seq = self._step_seq + 1
            prefix = f"{seq:04d}_{validated_action.value}"

            before_ref: str | None = None
            after_ref: str | None = None
            marked_ref: str | None = None
            dom_ref: str | None = None

            if validated_before is not None:
                before_ref = validate_artifact_filename(f"{prefix}_before.png")
                _atomic_write_file_0600(self._attempt_dir, before_ref, validated_before)
                self._artifact_counts["before_screenshots"] += 1

            if validated_after is not None:
                after_ref = validate_artifact_filename(f"{prefix}_after.png")
                _atomic_write_file_0600(self._attempt_dir, after_ref, validated_after)
                self._artifact_counts["after_screenshots"] += 1

            if marked_png_bytes is not None:
                marked_ref = validate_artifact_filename(f"{prefix}_marked.png")
                _atomic_write_file_0600(self._attempt_dir, marked_ref, marked_png_bytes)
                self._artifact_counts["marked_screenshots"] += 1

            if sanitized_dom is not None:
                dom_ref = validate_artifact_filename(f"{prefix}_dom.html")
                _atomic_write_file_0600(self._attempt_dir, dom_ref, sanitized_dom.encode("utf-8"))
                self._artifact_counts["dom_snapshots"] += 1

            record = AuditStepRecord(
                step_seq=seq,
                ts_utc=ts_utc,
                elapsed_ms=elapsed_ms,
                bookmaker=step_bookmaker,
                leg=step_leg,
                state=step_state,
                action=validated_action.value,
                selector=clean_selector,
                frame_url=clean_frame_url,
                element_text=clean_elem_text,
                click_xy=coords,
                expected_odds=exp_odds,
                observed_odds=obs_odds,
                stake_cents=norm_stake_cents,
                stake_eur=norm_stake_eur,
                ticket_id=clean_ticket_id,
                outcome=clean_outcome,
                error_code=clean_error_code,
                error=clean_error,
                before_screenshot=before_ref,
                after_screenshot=after_ref,
                marked_screenshot=marked_ref,
                dom_snapshot=dom_ref,
                meta=clean_meta,
            )

            line_bytes = (
                json.dumps(
                    record.to_dict(),
                    ensure_ascii=False,
                    separators=(",", ":"),
                    allow_nan=False,
                )
                + "\n"
            ).encode("utf-8")
            _append_line_fsync_0600(self._attempt_dir, _TIMELINE_FILENAME, line_bytes)

            self._step_seq = seq
            self._updated_at_utc = ts_utc
            self._last_action = validated_action.value
            if step_state:
                self._execution_state = step_state
            if clean_error_code is not None:
                self._error_code = clean_error_code
            if clean_error is not None:
                self._error_message = clean_error
            if step_bookmaker and step_bookmaker not in self._bookmakers:
                self._bookmakers.append(step_bookmaker)
            if clean_ticket_id and clean_ticket_id not in self._ticket_ids:
                self._ticket_ids.append(clean_ticket_id)

            bucket = _leg_bucket(step_leg, step_state)
            if bucket in (1, 2):
                target_leg = self._leg1 if bucket == 1 else self._leg2
                if step_bookmaker is not None:
                    target_leg["bookmaker"] = step_bookmaker
                if exp_odds is not None:
                    target_leg["expected_odds"] = exp_odds
                if obs_odds is not None:
                    target_leg["observed_odds"] = obs_odds
                if norm_stake_eur is not None:
                    target_leg["stake_eur"] = norm_stake_eur
                if clean_ticket_id is not None:
                    target_leg["ticket_id"] = clean_ticket_id
                if clean_outcome is not None:
                    target_leg["outcome"] = clean_outcome

            if validated_action in (AuditAction.STORNO_CLICK, AuditAction.STORNO_CONFIRM):
                # A blocked first press is evidence about this step only, not a prior trigger.
                if validated_action == AuditAction.STORNO_CONFIRM or clean_meta.get("zero_storno_click") is not True:
                    self._storno["triggered"] = True
                if clean_ticket_id is not None:
                    self._storno["ticket_id"] = clean_ticket_id
                if clean_outcome is not None:
                    self._storno["status"] = clean_outcome
                if validated_action == AuditAction.STORNO_CONFIRM and clean_meta.get("dual_proof_confirmed") is True:
                    self._storno["dual_proof_confirmed"] = True

            self._write_summary_locked()

        if self._auto_prune:
            prune_audit_root(
                self._audit_root,
                max_attempts=self._max_attempts,
                max_total_bytes=self._max_total_bytes,
                protected_dirs=(self._attempt_dir,),
            )

        return record

    def prune(self) -> PruneReport:
        """Manually enforce retention limits while protecting this active attempt."""
        return prune_audit_root(
            self._audit_root,
            max_attempts=self._max_attempts,
            max_total_bytes=self._max_total_bytes,
            protected_dirs=(self._attempt_dir,),
        )

    def finish(
        self,
        *,
        status: AttemptStatus | str | None = None,
        execution_state: str | ExecutionState | None = None,
        final_state: str | ExecutionState | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        error: str | None = None,
        match: str | None = None,
        sport: str | None = None,
        market: str | None = None,
        roi_pct: Decimal | Fraction | int | float | str | None = None,
        unverified_pilot_override: bool | None = None,
        unverified_override_reasons: Sequence[str] | None = None,
        total_stake_eur: Decimal | Fraction | int | float | str | None = None,
        total_stake_cents: int | None = None,
        guaranteed_net_profit_eur: Decimal | Fraction | int | float | str | None = None,
        guaranteed_net_profit_cents: int | None = None,
        leg1: Mapping[str, Any] | None = None,
        leg2: Mapping[str, Any] | None = None,
        leg1_ticket_id: str | None = None,
        leg2_ticket_id: str | None = None,
        storno: Mapping[str, Any] | None = None,
        meta: Mapping[str, Any] | None = None,
        latency_waterfall: Mapping[str, Any] | None = None,
        finished_at: float | None = None,
    ) -> AuditAttemptSummary:
        """Finalize ``attempt.json``, release active lock, and enforce bounded retention."""
        fin_ts = time.time() if finished_at is None else _require_finite_ts(finished_at, "finished_at")
        fin_utc = _utc_iso(fin_ts)
        duration_ms = max(0, int(round((fin_ts - self._created_ts) * 1000.0)))
        resolved_status = _normalize_attempt_status(status, dry_run=self._dry_run)
        resolved_state = execution_state if execution_state is not None else final_state
        resolved_err_msg = error_message if error_message is not None else error

        with self._lock:
            if not self._finished:
                self._status = resolved_status
                self._finished_ts = fin_ts
                self._finished_at_utc = fin_utc
                self._updated_at_utc = fin_utc
                self._duration_ms = duration_ms
                self._apply_summary_updates_locked(
                    execution_state=resolved_state,
                    match=match,
                    sport=sport,
                    market=market,
                    roi_pct=roi_pct,
                    unverified_pilot_override=unverified_pilot_override,
                    unverified_override_reasons=unverified_override_reasons,
                    total_stake_eur=total_stake_eur,
                    total_stake_cents=total_stake_cents,
                    guaranteed_net_profit_eur=guaranteed_net_profit_eur,
                    guaranteed_net_profit_cents=guaranteed_net_profit_cents,
                    leg1=leg1,
                    leg2=leg2,
                    leg1_ticket_id=leg1_ticket_id,
                    leg2_ticket_id=leg2_ticket_id,
                    storno=storno,
                    error_code=error_code,
                    error_message=resolved_err_msg,
                    meta=meta,
                    latency_waterfall=latency_waterfall,
                )
                summary = self._write_summary_locked()
                self._finished = True
                self._closed = True
            else:
                summary = self._build_summary_locked()
            self._release_active_lock()

        if self._auto_prune:
            prune_audit_root(
                self._audit_root,
                max_attempts=self._max_attempts,
                max_total_bytes=self._max_total_bytes,
                protected_dirs=(self._attempt_dir,),
            )
        return summary

    def close(self) -> None:
        """Release active lock without marking finished (useful for teardown/crash simulation)."""
        with self._lock:
            self._closed = True
            self._release_active_lock()


# ---------------------------------------------------------------------------
# Forensic Bundle Readers (AG-UI-SESSIONS & AG-PILOT-CORE Viewer Helpers)
# ---------------------------------------------------------------------------

def _parse_dir_timestamp(dir_name: str) -> tuple[float, str, str]:
    m = _ATTEMPT_DIR_NAME_RE.fullmatch(dir_name)
    if m:
        ts_part = m.group(1)
        try:
            dt = datetime.strptime(ts_part, "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc)
            return (
                float(dt.timestamp()),
                dt.strftime("%Y-%m-%dT%H:%M:%S.000000Z"),
                dt.astimezone(BRATISLAVA_TZ).strftime("%Y-%m-%d"),
            )
        except ValueError:
            pass
    return 0.0, "", ""


def _parse_timestamp_value(value: Any) -> tuple[float | None, str | None, bool]:
    """Parse an epoch float/int OR ISO-8601 UTC string into ``(epoch_float, iso_utc, is_invalid)``."""
    if value is None:
        return None, None, False
    if isinstance(value, bool):
        return None, None, True
    if isinstance(value, (int, float)):
        try:
            fval = float(value)
        except OverflowError:
            return None, None, True
        if not math.isfinite(fval) or fval < 0.0:
            return None, None, True
        try:
            return fval, _utc_iso(fval), False
        except (OverflowError, OSError, ValueError):
            return None, None, True
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None, None, True
        try:
            iso_norm = cleaned[:-1] + "+00:00" if cleaned.endswith(("Z", "z")) else cleaned
            dt = datetime.fromisoformat(iso_norm)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            epoch = float(dt.timestamp())
            return epoch, cleaned if cleaned.endswith("Z") else _utc_iso(epoch), False
        except ValueError:
            return None, None, True
    return None, None, True


def read_attempt(attempt_dir: Path | str) -> AuditAttemptBundle:
    """Read a complete or partial/crashed forensic attempt directory safely."""
    raw_dir = Path(attempt_dir)
    if os.path.islink(raw_dir):
        raise AuditPathSafetyError(f"attempt_dir must not be a symlink: {raw_dir}")
    if not raw_dir.is_dir():
        raise FileNotFoundError(f"Attempt directory does not exist: {raw_dir}")
    dir_real = raw_dir.resolve(strict=True)

    warnings: list[str] = []
    steps: list[dict[str, Any]] = []
    corrupt_lines = 0

    timeline_path = dir_real / _TIMELINE_FILENAME
    if os.path.islink(timeline_path):
        warnings.append("timeline_jsonl_is_symlink")
    elif timeline_path.is_file():
        raw_bytes = timeline_path.read_bytes()
        for line_no, raw_line in enumerate(raw_bytes.splitlines(), start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped.decode("utf-8"))
            except Exception:
                corrupt_lines += 1
                warnings.append(f"corrupt_timeline_line:{line_no}")
                continue
            if not isinstance(parsed, dict):
                corrupt_lines += 1
                warnings.append(f"non_object_timeline_line:{line_no}")
                continue
            steps.append(parsed)
    else:
        warnings.append("timeline_jsonl_missing")

    artifacts: list[str] = []
    with os.scandir(dir_real) as it:
        for entry in it:
            if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                continue
            name = entry.name
            if name in (_SUMMARY_FILENAME, _TIMELINE_FILENAME, *_ACTIVE_LOCK_FILENAMES) or name.startswith("."):
                continue
            if SAFE_ARTIFACT_FILENAME_RE.fullmatch(name):
                artifacts.append(name)
    artifacts.sort()
    total_bytes = _dir_size_no_follow(dir_real)

    summary_raw: dict[str, Any] | None = None
    summary_path = dir_real / _SUMMARY_FILENAME
    if os.path.islink(summary_path):
        warnings.append("attempt_json_is_symlink")
    elif summary_path.is_file():
        try:
            loaded = json.loads(summary_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                summary_raw = loaded
            else:
                warnings.append("attempt_json_not_object")
        except Exception:
            warnings.append("attempt_json_corrupt")
    else:
        warnings.append("attempt_json_missing")

    fallback_epoch, fallback_iso, fallback_date_ba = _parse_dir_timestamp(dir_real.name)
    derived_bookmakers: list[str] = []
    derived_tickets: list[str] = []
    for st in steps:
        bm = st.get("bookmaker")
        if isinstance(bm, str) and bm and bm not in derived_bookmakers:
            derived_bookmakers.append(bm)
        tid = st.get("ticket_id")
        if isinstance(tid, str) and tid and tid not in derived_tickets:
            derived_tickets.append(tid)

    derived_counts = {
        "before_screenshots": sum(1 for a in artifacts if a.endswith("_before.png")),
        "after_screenshots": sum(1 for a in artifacts if a.endswith("_after.png")),
        "marked_screenshots": sum(1 for a in artifacts if a.endswith("_marked.png")),
        "dom_snapshots": sum(1 for a in artifacts if a.endswith("_dom.html")),
    }
    derived_screenshot_count = (
        derived_counts["before_screenshots"]
        + derived_counts["after_screenshots"]
        + derived_counts["marked_screenshots"]
    )

    has_invalid_summary_field = False

    def _read_int_field(
        source: Mapping[str, Any],
        key: str,
        default: int | None,
        *,
        allow_negative: bool = False,
    ) -> int | None:
        nonlocal has_invalid_summary_field
        if key not in source or source[key] is None:
            return default
        val = source[key]
        if isinstance(val, int) and not isinstance(val, bool):
            if allow_negative or val >= 0:
                return val
        has_invalid_summary_field = True
        warnings.append(f"attempt_json_invalid_field:{key}")
        return default

    last_step = steps[-1] if steps else None
    if summary_raw is not None:
        att_id = str(summary_raw.get("attempt_id") or dir_real.name)

        started_epoch_parsed, started_iso_parsed, started_invalid = _parse_timestamp_value(
            summary_raw.get("started_at")
        )
        if started_invalid:
            has_invalid_summary_field = True
            warnings.append("attempt_json_invalid_field:started_at")
        iso_fallback_raw = summary_raw.get("started_at_utc") or summary_raw.get("created_at")
        if started_epoch_parsed is None and iso_fallback_raw is not None:
            fb_ep, fb_iso, fb_inv = _parse_timestamp_value(iso_fallback_raw)
            if not fb_inv and fb_ep is not None:
                started_epoch_parsed = fb_ep
                started_iso_parsed = fb_iso
        started_at_epoch = started_epoch_parsed if started_epoch_parsed is not None else fallback_epoch
        started_at_utc = (
            str(iso_fallback_raw)
            if isinstance(iso_fallback_raw, str) and iso_fallback_raw.strip()
            else (started_iso_parsed or fallback_iso)
        )
        updated_utc = str(
            summary_raw.get("updated_at_utc")
            or (last_step.get("ts_utc") if last_step else None)
            or started_at_utc
        )

        fin_epoch_parsed, fin_iso_parsed, fin_invalid = _parse_timestamp_value(
            summary_raw.get("finished_at")
        )
        if fin_invalid:
            has_invalid_summary_field = True
            warnings.append("attempt_json_invalid_field:finished_at")
        fin_utc_raw = summary_raw.get("finished_at_utc")
        if fin_epoch_parsed is None and fin_utc_raw is not None:
            fb_fin_ep, fb_fin_iso, fb_fin_inv = _parse_timestamp_value(fin_utc_raw)
            if fb_fin_inv:
                has_invalid_summary_field = True
                warnings.append("attempt_json_invalid_field:finished_at_utc")
            else:
                fin_epoch_parsed = fb_fin_ep
                fin_iso_parsed = fb_fin_iso
        finished_at_epoch = fin_epoch_parsed
        finished_at_utc = (
            str(fin_utc_raw)
            if isinstance(fin_utc_raw, str) and fin_utc_raw.strip() and not fin_invalid
            else fin_iso_parsed
        )

        duration_ms = _read_int_field(summary_raw, "duration_ms", None, allow_negative=False)
        derived_date_ba = (
            _bratislava_date(started_at_epoch)
            if started_at_epoch > 0.0
            else fallback_date_ba
        )
        date_ba = str(summary_raw.get("date_bratislava") or derived_date_ba)
        mode = str(summary_raw.get("mode") or ("DRY_RUN" if summary_raw.get("dry_run", True) else "LIVE"))
        dry_run = bool(summary_raw.get("dry_run", mode == "DRY_RUN"))
        status = str(summary_raw.get("status") or AttemptStatus.IN_PROGRESS.value)
        exec_state = summary_raw.get("execution_state") or (
            last_step.get("state") if last_step else None
        )
        match_val = summary_raw.get("match")
        sport_val = summary_raw.get("sport")
        market_val = summary_raw.get("market")
        roi_val = summary_raw.get("roi_pct")
        override_flag = bool(summary_raw.get("unverified_pilot_override", False))
        override_reasons_raw = summary_raw.get("unverified_override_reasons")
        override_reasons = (
            tuple(str(r) for r in override_reasons_raw)
            if isinstance(override_reasons_raw, list)
            else ()
        )
        tot_stake_eur = summary_raw.get("total_stake_eur")
        tot_stake_cents = _read_int_field(summary_raw, "total_stake_cents", None, allow_negative=False)
        net_profit_eur = summary_raw.get("guaranteed_net_profit_eur")
        net_profit_cents = _read_int_field(
            summary_raw, "guaranteed_net_profit_cents", None, allow_negative=True
        )
        leg1_raw = summary_raw.get("leg1")
        leg1 = dict(leg1_raw) if isinstance(leg1_raw, dict) else _empty_leg_summary()
        leg2_raw = summary_raw.get("leg2")
        leg2 = dict(leg2_raw) if isinstance(leg2_raw, dict) else _empty_leg_summary()
        leg1_tid = summary_raw.get("leg1_ticket_id") or leg1.get("ticket_id")
        leg2_tid = summary_raw.get("leg2_ticket_id") or leg2.get("ticket_id")
        storno_raw = summary_raw.get("storno")
        storno = dict(storno_raw) if isinstance(storno_raw, dict) else _empty_storno_summary()
        err_code = summary_raw.get("error_code")
        err_msg = summary_raw.get("error_message")
        parsed_step_count = _read_int_field(summary_raw, "step_count", 0, allow_negative=False)
        step_count = max(len(steps), parsed_step_count if parsed_step_count is not None else 0)
        counts_raw = summary_raw.get("artifact_counts")
        artifact_counts = dict(counts_raw) if isinstance(counts_raw, dict) else derived_counts
        parsed_screenshot_count = _read_int_field(
            summary_raw, "screenshot_count", 0, allow_negative=False
        )
        screenshot_count = max(
            derived_screenshot_count,
            parsed_screenshot_count if parsed_screenshot_count is not None else 0,
        )
        bookmaker_val = summary_raw.get("bookmaker") or (
            derived_bookmakers[0] if derived_bookmakers else None
        )
        bms_raw = summary_raw.get("bookmakers")
        bookmakers = (
            tuple(str(b) for b in bms_raw if isinstance(b, str) and b)
            if isinstance(bms_raw, list) and bms_raw
            else tuple(derived_bookmakers)
        )
        last_action = summary_raw.get("last_action") or (
            last_step.get("action") if last_step else None
        )
        tids_raw = summary_raw.get("ticket_ids")
        ticket_ids = (
            tuple(str(t) for t in tids_raw if isinstance(t, str) and t)
            if isinstance(tids_raw, list) and tids_raw
            else tuple(derived_tickets)
        )
        meta_raw = summary_raw.get("meta")
        meta = dict(meta_raw) if isinstance(meta_raw, dict) else {}
        wf_raw = summary_raw.get("latency_waterfall")
        latency_waterfall = sanitize_audit_meta(dict(wf_raw)) if isinstance(wf_raw, Mapping) else None
        parsed_schema_ver = _read_int_field(
            summary_raw, "schema_version", AUDIT_SCHEMA_VERSION, allow_negative=False
        )
        schema_ver = parsed_schema_ver if parsed_schema_ver else AUDIT_SCHEMA_VERSION
    else:
        att_id = dir_real.name
        first_step_ts = steps[0].get("ts_utc") if steps else None
        st_ep, st_iso, _st_inv = _parse_timestamp_value(first_step_ts)
        started_at_epoch = st_ep if st_ep is not None else fallback_epoch
        started_at_utc = st_iso or fallback_iso
        updated_utc = (last_step.get("ts_utc") if last_step else None) or started_at_utc
        finished_at_epoch = None
        finished_at_utc = None
        duration_ms = None
        date_ba = _bratislava_date(started_at_epoch) if started_at_epoch > 0.0 else fallback_date_ba
        mode = "DRY_RUN"
        dry_run = True
        status = AttemptStatus.IN_PROGRESS.value
        exec_state = last_step.get("state") if last_step else None
        match_val = None
        sport_val = None
        market_val = None
        roi_val = None
        override_flag = False
        override_reasons = ()
        tot_stake_eur = None
        tot_stake_cents = None
        net_profit_eur = None
        net_profit_cents = None
        leg1 = _empty_leg_summary()
        leg2 = _empty_leg_summary()
        if len(derived_tickets) >= 1:
            leg1["ticket_id"] = derived_tickets[0]
        if len(derived_tickets) >= 2:
            leg2["ticket_id"] = derived_tickets[1]
        leg1_tid = leg1["ticket_id"]
        leg2_tid = leg2["ticket_id"]
        storno = _empty_storno_summary()
        err_code = last_step.get("error_code") if last_step else None
        err_msg = last_step.get("error") if last_step else None
        step_count = len(steps)
        artifact_counts = derived_counts
        screenshot_count = derived_screenshot_count
        bookmaker_val = derived_bookmakers[0] if derived_bookmakers else None
        bookmakers = tuple(derived_bookmakers)
        last_action = last_step.get("action") if last_step else None
        ticket_ids = tuple(derived_tickets)
        meta = {}
        latency_waterfall = None
        schema_ver = AUDIT_SCHEMA_VERSION

    is_partial = (
        status == AttemptStatus.IN_PROGRESS.value
        or finished_at_epoch is None
        or corrupt_lines > 0
        or summary_raw is None
        or has_invalid_summary_field
    )

    summary = AuditAttemptSummary(
        schema_version=schema_ver,
        attempt_id=att_id,
        dir_name=dir_real.name,
        started_at=started_at_epoch,
        created_at=started_at_utc,
        started_at_utc=started_at_utc,
        updated_at_utc=updated_utc,
        finished_at=finished_at_epoch,
        finished_at_utc=finished_at_utc,
        duration_ms=duration_ms,
        date_bratislava=date_ba,
        mode=mode,
        dry_run=dry_run,
        status=status,
        execution_state=exec_state if isinstance(exec_state, str) else None,
        match=match_val if isinstance(match_val, str) else None,
        sport=sport_val if isinstance(sport_val, str) else None,
        market=market_val if isinstance(market_val, str) else None,
        roi_pct=roi_val,
        unverified_pilot_override=override_flag,
        unverified_override_reasons=override_reasons,
        total_stake_eur=tot_stake_eur,
        total_stake_cents=tot_stake_cents if isinstance(tot_stake_cents, int) else None,
        guaranteed_net_profit_eur=net_profit_eur,
        guaranteed_net_profit_cents=net_profit_cents if isinstance(net_profit_cents, int) else None,
        leg1=leg1,
        leg2=leg2,
        leg1_ticket_id=leg1_tid if isinstance(leg1_tid, str) else None,
        leg2_ticket_id=leg2_tid if isinstance(leg2_tid, str) else None,
        storno=storno,
        error_code=err_code if isinstance(err_code, str) else None,
        error_message=err_msg if isinstance(err_msg, str) else None,
        step_count=step_count,
        screenshot_count=screenshot_count,
        bookmaker=bookmaker_val if isinstance(bookmaker_val, str) else None,
        bookmakers=bookmakers,
        last_action=last_action if isinstance(last_action, str) else None,
        ticket_ids=ticket_ids,
        artifact_counts=artifact_counts,
        meta=meta,
        total_bytes=total_bytes,
        is_partial=is_partial,
        warnings=tuple(warnings),
        attempt_dir=dir_real,
        latency_waterfall=latency_waterfall,
    )

    return AuditAttemptBundle(
        summary=summary,
        steps=tuple(steps),
        artifacts=tuple(artifacts),
        total_bytes=total_bytes,
        is_partial=is_partial,
        corrupt_lines=corrupt_lines,
        warnings=tuple(warnings),
        attempt_dir=dir_real,
    )


def list_attempts(
    audit_root: Path | str = DEFAULT_AUDIT_ROOT,
    *,
    newest_first: bool = True,
) -> list[AuditAttemptSummary]:
    """List recognized forensic attempt summaries inside ``audit_root`` (ignoring symlinks/non-audit files)."""
    raw_root = Path(audit_root)
    if os.path.islink(raw_root):
        raise AuditPathSafetyError(f"audit_root must not be a symlink: {raw_root}")
    if not raw_root.exists():
        return []
    if not raw_root.is_dir():
        raise AuditPathSafetyError(f"audit_root is not a directory: {raw_root}")
    root_real = raw_root.resolve(strict=True)

    dirs: list[Path] = []
    with os.scandir(root_real) as it:
        for entry in it:
            if entry.is_symlink():
                continue
            p = Path(entry.path)
            if not _is_recognized_attempt_dir(p):
                continue
            try:
                resolved = p.resolve(strict=True)
            except OSError:
                continue
            if resolved.parent != root_real:
                continue
            dirs.append(resolved)

    dirs.sort(key=_attempt_sort_key, reverse=newest_first)
    return [read_attempt(d).summary for d in dirs]


def find_attempt_dir(
    audit_root: Path | str,
    attempt_id: str,
) -> Path | None:
    """O(1) path-traversal-safe lookup for ``attempt_id`` (equals directory basename) inside ``audit_root``."""
    validate_attempt_id(attempt_id)
    raw_root = Path(audit_root)
    if os.path.islink(raw_root):
        raise AuditPathSafetyError(f"audit_root must not be a symlink: {raw_root}")
    if not raw_root.exists() or not raw_root.is_dir():
        return None
    root_real = raw_root.resolve(strict=True)

    direct = root_real / attempt_id
    if not os.path.islink(direct) and _is_recognized_attempt_dir(direct):
        resolved = direct.resolve(strict=True)
        if resolved.parent == root_real:
            return resolved
    return None


__all__ = [
    "AUDIT_SCHEMA_VERSION",
    "AttemptStatus",
    "AuditAction",
    "AuditAttemptBundle",
    "AuditAttemptSummary",
    "AuditError",
    "AuditImageError",
    "AuditPathSafetyError",
    "AuditRecorder",
    "AuditStepRecord",
    "BRATISLAVA_TZ",
    "DEFAULT_AUDIT_ROOT",
    "DEFAULT_MAX_ATTEMPTS",
    "DEFAULT_MAX_DOM_BYTES",
    "DEFAULT_MAX_TOTAL_BYTES",
    "DIR_MODE",
    "FILE_MODE",
    "HAS_PILLOW",
    "InvalidAttemptIdError",
    "InvalidAuditActionError",
    "MAX_PNG_FILE_BYTES",
    "PruneReport",
    "SAFE_ARTIFACT_FILENAME_RE",
    "SAFE_ATTEMPT_ID_RE",
    "SAFE_DOM_FILENAME_RE",
    "SAFE_PNG_FILENAME_RE",
    "TRUNCATED_MARKER",
    "VALID_ATTEMPT_STATUSES",
    "VALID_AUDIT_ACTIONS",
    "decode_png_bytes",
    "encode_png_bytes",
    "find_attempt_dir",
    "is_attempt_active",
    "list_attempts",
    "prune_audit_root",
    "read_attempt",
    "render_click_marker_png",
    "resolve_artifact_path",
    "sanitize_audit_meta",
    "sanitize_audit_text",
    "sanitize_dom_html",
    "validate_artifact_filename",
    "validate_attempt_id",
    "validate_audit_action",
]
