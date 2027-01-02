"""Authenticated HTTP API boundary for the R21 Micro-Pilot (`/api/pilot/*`).

Strict security invariants:
- Every `/api/pilot/*` GET and POST endpoint is gated behind the existing
  BetTracker v2 owner key / session auth (`Authorization: Bearer <64-hex>`
  verified against the `0600` SHA-256 file on every request), exact `Host`,
  exact `Origin` (mandatory on POST, optional/exact on GET), zero CORS,
  and rejection of all `X-Forwarded-*` / `Forwarded` headers.
- Auth check executes FIRST on every path (before path parameter validation)
  so unauthenticated probes receive a uniform `403 {"error":"forbidden"}`.
- Mutating POST endpoints enforce double-auth (in preflight and again right
  before state mutation or side effects) so mid-request key revocation fails
  closed with zero writes.
- Strict bookmaker allowlist: exact canonical `"FortunaSK"` and `"NikeSK"` ONLY.
- Strict path-traversal & symlink defense-in-depth on `/api/pilot/audits*`
  and `/api/pilot/audits/{attempt_id}/screenshot/{filename}` (`.png` only,
  PNG magic verification, `O_NOFOLLOW`, bounded size).
- Zero secrets, cookies, passwords, tokens, proxy credentials, or raw auth
  env values are ever returned by any endpoint or written to logs.
"""
from __future__ import annotations

import base64
import calendar
from dataclasses import asdict
import copy
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
import hashlib
import hmac
import json
import logging
import math
import os
from pathlib import Path
import re
import socket
import stat
import threading
import time
from typing import Any, Callable, Mapping, Protocol, runtime_checkable
from urllib.parse import parse_qsl, urlsplit
from zoneinfo import ZoneInfo

from ..bookmaker_registry import DISPLAY_NAMES, SK_BOOKS, account_access_stopped
from ..session_balance import display_balance
from . import analytics_overview
from ..proxy_probe import ERRORS as PROBE_ERRORS
from ..execution.live_policy import pilot_pairs_from_wire
from ..execution.pilot_contracts import (
    LIVE_CAPABILITIES,
    has_accessible_live_pair,
    AUTO_RELOGIN_BOOKMAKERS,
    AUTO_RELOGIN_BOOKMAKERS_SET,
    PILOT_ACTIVE_HOURS_START_LOCAL,
    PILOT_POLICY_LEGACY, PILOT_POLICY_V2, PILOT_V2_LIMITS,
    PILOT_KEEPALIVE_STATUSES,
    PilotConflictError,
    SESSION_BOOKMAKERS,
    SESSION_BOOKMAKERS_SET,
    _session_verdict,
    session_observation_time,
    session_reason_code,
    active_hours_window_for_service_day,
    effective_keepalive_interval_sec,
    compute_desired_warm,
    normalize_warm_pool,
    pilot_service_day,
    sanitize_latency_waterfall,
)
from ..execution.pilot_exec_bridge import PILOT_BROKER_MAX_CPU_PSI_AVG10
from ..execution.pilot_outcome import OUTCOME_CATEGORIES, classify_attempt
from ..execution.pilot_session_keeper import SessionObservation
from ..execution.pilot_store import _SyncRead
from .bettracker_http import _KEY_RE, _load_hash, _parse_json_object
from .server import validate_operator_origin

BRATISLAVA_TZ = ZoneInfo("Europe/Bratislava")

log = logging.getLogger("surebet.inspector.pilot")

PREFIX = "/api/pilot"
PREFIX_SLASH = "/api/pilot/"

_BROKER_HARD_MAX_CPU_PSI_AVG10: float = float(PILOT_BROKER_MAX_CPU_PSI_AVG10)
_BROKER_HARD_MIN_MEM_GIB: float = 9.0
_CLOSE_UNCONFIRMED_REASON: str = "browser_close_unconfirmed"


def _finite_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    fv = float(val)
    return fv if math.isfinite(fv) else None


def _warm_pool_close_unconfirmed(raw_wp: Mapping[str, Any] | None) -> bool:
    if not isinstance(raw_wp, Mapping):
        return False
    if str(raw_wp.get("reason") or "").strip().lower() == _CLOSE_UNCONFIRMED_REASON:
        return True
    browsers = raw_wp.get("browsers")
    if isinstance(browsers, Mapping):
        for slot in browsers.values():
            if isinstance(slot, Mapping) and str(slot.get("last_error") or "").strip().lower() == _CLOSE_UNCONFIRMED_REASON:
                return True
    return False


def _broker_resource_block_reason(
    eb_health: Mapping[str, Any] | None,
    raw_wp: Mapping[str, Any] | None,
) -> str | None:
    if _warm_pool_close_unconfirmed(raw_wp):
        return _CLOSE_UNCONFIRMED_REASON
    wp_reason = str(raw_wp.get("reason") or "").strip().lower() if isinstance(raw_wp, Mapping) else ""
    psi = _finite_float(eb_health.get("cpu_psi_avg10")) if isinstance(eb_health, Mapping) else None
    if (psi is not None and psi >= _BROKER_HARD_MAX_CPU_PSI_AVG10) or wp_reason == "cpu_psi_guard":
        return "cpu_psi_guard"
    mem = _finite_float(eb_health.get("mem_avail_gib")) if isinstance(eb_health, Mapping) else None
    if (mem is not None and mem < _BROKER_HARD_MIN_MEM_GIB) or wp_reason == "mem_guard":
        return "mem_guard"
    return None

ALLOWED_BOOKMAKERS: tuple[str, str] = ("FortunaSK", "NikeSK")
ALLOWED_BOOKMAKER_SET: frozenset[str] = frozenset(ALLOWED_BOOKMAKERS)
WARM_POOL_BOOKMAKERS: tuple[str, ...] = SESSION_BOOKMAKERS
WARM_POOL_BOOKMAKER_SET: frozenset[str] = frozenset(WARM_POOL_BOOKMAKERS)
ALLOWED_SESSION_ACTIONS: frozenset[str] = frozenset(("login-start", "login-stop", "check", "logout"))
ALLOWED_BRIDGE_SESSION_ACTIONS: frozenset[str] = frozenset(
    ("login-start", "login-stop", "check", "logout", "keepalive", "relogin", "login-status")
)
KEEPALIVE_STATUSES = PILOT_KEEPALIVE_STATUSES
AUTO_RELOGIN_STATUSES: frozenset[str] = frozenset(("idle", "ok", "failed", "manual_vnc_required", "cooldown"))
DEFAULT_KEEPALIVE_INTERVAL_SEC: int = 1200
MIN_KEEPALIVE_INTERVAL_SEC: int = 300
MAX_KEEPALIVE_INTERVAL_SEC: int = 3600
DEFAULT_KEEPALIVE_STAGGER_SEC: int = 25
DEFAULT_RELOGIN_COOLDOWN_SEC: int = 1200

PILOT_MODES: frozenset[str] = frozenset(("off", "dry_run", "live", "halted"))
CONFIG_MODES: frozenset[str] = frozenset(("off", "dry_run", "live"))
MODE_LABELS_SK: dict[str, str] = {
    "off": "VYPNUTÝ",
    "dry_run": "DRY-RUN",
    "live": "AKTÍVNY",
    "halted": "ZASTAVENÝ CHYBOU",
}
_MODE_NORMALIZE_MAP: dict[str, str] = {
    "off": "off",
    "dry_run": "dry_run",
    "dry-run": "dry_run",
    "live": "live",
    "active": "live",
    "halted": "halted",
}

SESSION_STATUSES: frozenset[str] = frozenset(("logged_in", "logged_out", "needs_attention", "login_in_progress"))
SESSION_STATUS_LABELS_SK: dict[str, str] = {
    "logged_in": "Prihlásený",
    "logged_out": "Odhlásený",
    "needs_attention": "Vyžaduje kontrolu",
    "login_in_progress": "Prebieha prihlásenie (VNC)",
}

AUDIT_STATUS_FILTERS: frozenset[str] = frozenset(
    (
        "all",
        "HEDGED",
        "STORNO_CONFIRMED",
        "ABORTED",
        "MANUAL_INTERVENTION_REQUIRED",
        "DRY_RUN_COMPLETE",
        "IN_PROGRESS",
        "FAILED",
    )
)
AUDIT_MODE_FILTERS: frozenset[str] = frozenset(("all", "ALL", "live", "LIVE", "dry_run", "DRY_RUN"))

HARD_MAX_STAKE_EUR: int = 15
MIN_STAKE_EUR: int = 2
HARD_DAILY_LIMIT: int = 3
DEFAULT_SESSION_CHECK_MAX_AGE_SEC: float = 900.0  # 15 min (safely below ~22 min live idle expiry)

MAX_POST_BYTES: int = 8 * 1024
MAX_SESSION_POST_BYTES: int = 4 * 1024
MAX_SCREENSHOT_BYTES: int = 8 * 1024 * 1024
MAX_TIMELINE_STEPS: int = 500
MAX_TIMELINE_BYTES: int = 4 * 1024 * 1024
MAX_ATTEMPT_JSON_BYTES: int = 512 * 1024
MAX_BRIDGE_RESPONSE_BYTES: int = 64 * 1024
MAX_AUDIT_IPC_JSON_BYTES: int = 6 * 1024 * 1024
MAX_AUDIT_IPC_SCREENSHOT_BYTES: int = 12 * 1024 * 1024
_AUDIT_IPC_ACTIONS: frozenset[str] = frozenset(
    ("count_attempts", "list_attempts", "read_attempt", "read_screenshot")
)

DEFAULT_VNC_PORT: int = 5999
RESERVED_VNC_PORTS: frozenset[int] = frozenset((5901, 5902, 5903))
DEFAULT_VNC_IDLE_TIMEOUT_SEC: int = 300
DEFAULT_SSH_TARGET: str = "proxmox2"
PNG_MAGIC: bytes = b"\x89PNG\r\n\x1a\n"

_ALLOWED_ERROR_STATUSES: frozenset[int] = frozenset((400, 401, 403, 404, 409, 413, 422, 429, 503))
_FORWARDED_HEADERS: tuple[str, ...] = ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "Forwarded")

_CONFIG_ALLOWED_KEYS: frozenset[str] = frozenset(
    (
        "mode",
        "pilot_policy",
        "live_enabled",
        "dry_run",
        "max_stake_eur",
        "allow_unverified_pilot",
        "acknowledge_halt",
        "acknowledge_reason",
        "auto_keepalive_enabled",
        "auto_relogin_enabled",
        "keepalive_interval_sec",
        "active_hours_enabled",
    )
)
_IMMUTABLE_CAP_KEYS: frozenset[str] = frozenset(
    ("daily_limit", "hard_max_stake_eur", "allowed_pair", "leg_order", "whole_euro_only")
)
_STOP_ALLOWED_KEYS: frozenset[str] = frozenset(("reason",))
_KEEPALIVE_ALLOWED_KEYS: frozenset[str] = frozenset(("bookmaker",))

_ATTEMPT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,127}$")
_SCREENSHOT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}\.png$")
_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_SAFE_SSH_CMD_RE = re.compile(
    r"\Assh (?:-N )?-L (?:127\.0\.0\.1:)?(?P<p1>\d{4}):127\.0\.0\.1:(?P=p1) "
    r"(?:[A-Za-z0-9][A-Za-z0-9._-]{0,31}@)?[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z"
)
_VNC_BIND_RE = re.compile(r"^127\.0\.0\.1:(\d{4})$")
_VNC_URL_RE = re.compile(r"^vnc://127\.0\.0\.1:(\d{4})$")

_SECRET_KEY_EXACT: frozenset[str] = frozenset(
    (
        "token",
        "bot_token",
        "telegram_token",
        "telegram_bot_token",
        "chat_id",
        "telegram_chat_id",
        "password",
        "passwd",
        "vnc_password",
        "vnc_passwd",
        "rfbauth",
        "secret",
        "active_hours_seed",
        "bearer",
        "authorization",
        "api_key",
        "apikey",
        "cookie",
        "cookies",
        "set_cookie",
        "set-cookie",
        "auth_key",
        "auth_file",
        "owner_key",
        "private_key",
        "proxy_auth",
        "proxy_user",
        "proxy_username",
        "proxy_pass",
        "proxy_password",
        "proxy_url",
        "session_id",
        "sessionid",
        "session_cookie",
        "session_token",
        "csrf",
        "csrf_token",
        "raw_headers",
        "headers",
        "raw_env",
        "env",
        "credentials",
        "creds",
    )
)
_SECRET_KEY_RE = re.compile(
    r"(?:token|chat_?id|password|passwd|secret|bearer|authorization|api_?key|cookie|private_?key|"
    r"auth_?key|auth_?file|owner_?key|proxy_(?:auth|user|pass|url)|session_(?:id|cookie|token)|"
    r"set[-_]?cookie|rfbauth|vnc_?pass|csrf|raw_?headers|raw_?env|credential)",
    re.IGNORECASE,
)

_BEARER_BASIC_VAL_RE = re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{4,}(?![A-Za-z0-9._~+/=-])", re.IGNORECASE)
_JWT_VAL_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}(?![A-Za-z0-9_-])")
_TG_BOT_URL_RE = re.compile(r"https?://api\.telegram\.org/bot[^\s\"'<>]+", re.IGNORECASE)
_TG_BOT_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_-])(?:bot)?\d{6,15}:[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])")
_HEX64_VAL_RE = re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{64}(?![0-9a-fA-F])")
_URL_USERINFO_RE = re.compile(
    r"(https?|socks5h?|socks4a?|socks5|socks4|ftp|wss?|vnc)://[^\s/@]+@",
    re.IGNORECASE,
)
_COOKIE_HDR_VAL_RE = re.compile(
    r"(?i)\b(cookie|set-cookie|authorization|proxy-authorization|x-api-key|x-auth-token)\s*:\s*[^\r\n]+"
)
_COOKIE_PAIR_VAL_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])((?:set-)?cookie)\s*[:=]\s*[^;\r\n]+(?:\s*;\s*[^;\r\n]+)*"
)
_SENSITIVE_KV_RE = re.compile(
    r"(?i)\b(token|password|passwd|secret|cookie|session_?id|api_?key|auth_?key|csrf|access_token)\s*=\s*[^\s&;\"',]+"
)

_JSON_HEADERS: dict[str, str] = {"Referrer-Policy": "no-referrer"}


class PilotApiError(Exception):
    """Typed HTTP error raised by pilot route handlers or bridges."""

    def __init__(
        self,
        status: int,
        code: str,
        detail: str | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(detail or code)
        self.status = int(status)
        self.code = str(code)
        self.detail = detail
        self.extra: dict[str, Any] = dict(extra or {})


@runtime_checkable
class PilotService(Protocol):
    """Duck-typed protocol implemented by `PilotEngine` / `PilotStore`."""

    def get_status(self) -> dict[str, Any]: ...

    def update_config(
        self,
        patch: dict[str, Any],
        *,
        authorize: Callable[[], None] | None = None,
    ) -> dict[str, Any]: ...

    def emergency_stop(
        self,
        reason: str | None = None,
        *,
        authorize: Callable[[], None] | None = None,
    ) -> dict[str, Any]: ...

    def force_pilot_off(self, reason: str) -> None: ...

    def update_session_state(
        self, bookmaker: str, session_snapshot: dict[str, Any], *, session_action_owner: str | None = None,
        observation: _SyncRead | None = None,
    ) -> None: ...


@runtime_checkable
class PilotSessionBridge(Protocol):
    """Loopback-only bridge for VNC login start/stop, session check, and logout."""

    def login_start(self, bookmaker: str) -> dict[str, Any]: ...

    def login_stop(self, bookmaker: str) -> dict[str, Any]: ...

    def login_status(self, bookmaker: str) -> dict[str, Any]: ...

    def check(self, bookmaker: str) -> dict[str, Any]: ...

    def logout(self, bookmaker: str) -> dict[str, Any]: ...


@runtime_checkable
class PilotAuditReader(Protocol):
    """Read-only forensic audit reader protocol."""

    def list_attempts(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        status: str | None = None,
        mode: str | None = None,
        date: str | None = None,
    ) -> dict[str, Any]: ...

    def read_attempt(self, attempt_id: str) -> dict[str, Any] | None: ...

    def read_screenshot_bytes(self, attempt_id: str, filename: str) -> bytes | None: ...


# ------------------------------------------------------------------ Helpers: headers, auth & replies


def _header_values(headers: Any, name: str) -> list[str]:
    if headers is None:
        return []
    get_all = getattr(headers, "get_all", None)
    if callable(get_all):
        vals = get_all(name)
        return [str(v) for v in vals] if vals else []
    target = name.lower()
    out: list[str] = []
    if isinstance(headers, Mapping):
        for k, v in headers.items():
            if str(k).lower() == target and v is not None:
                if isinstance(v, (list, tuple)):
                    out.extend(str(item) for item in v)
                else:
                    out.append(str(v))
    return out


def _no_forwarded(headers: Any) -> bool:
    return all(not _header_values(headers, name) for name in _FORWARDED_HEADERS)


def _is_authorized(headers: Any, netloc: str, origin: str, auth_file: Path, *, post: bool) -> bool:
    """Strict BetTracker v2 owner auth + exact Host + Origin + zero X-Forwarded-*."""
    try:
        if not _no_forwarded(headers):
            return False
        if _header_values(headers, "Host") != [netloc]:
            return False
        origins = _header_values(headers, "Origin")
        if post:
            if origins != [origin]:
                return False
        elif origins not in ([], [origin]):
            return False
        auth = _header_values(headers, "Authorization")
        if len(auth) != 1 or not auth[0].startswith("Bearer "):
            return False
        candidate = auth[0][len("Bearer ") :]
        if not _KEY_RE.fullmatch(candidate):
            return False
        expected = _load_hash(auth_file)
        if expected is None:
            return False
        digest = hashlib.sha256(candidate.encode("ascii")).hexdigest()
        return hmac.compare_digest(digest, expected)
    except Exception:
        return False


def _json_reply(code: int, payload: Mapping[str, Any]) -> tuple[int, bytes, str, dict[str, str]]:
    safe = _sanitize_payload(dict(payload)) if code != 403 else {"error": "forbidden"}
    raw = json.dumps(safe, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return int(code), raw, "application/json; charset=utf-8", dict(_JSON_HEADERS)


def _forbidden_reply() -> tuple[int, bytes, str, dict[str, str]]:
    return 403, b'{"error":"forbidden"}', "application/json; charset=utf-8", dict(_JSON_HEADERS)


def _error_from_exc(exc: Exception) -> tuple[int, bytes, str, dict[str, str]]:
    if isinstance(exc, PilotApiError):
        status = exc.status if exc.status in _ALLOWED_ERROR_STATUSES else 503
        if status == 403:
            return _forbidden_reply()
        body: dict[str, Any] = {"error": exc.code}
        if exc.detail:
            body["detail"] = _redact_text(str(exc.detail))
        for k, v in exc.extra.items():
            if k != "error" and not _is_secret_key(str(k)):
                body[k] = v
        return _json_reply(status, body)

    raw_status = getattr(exc, "http_status", None)
    if raw_status is None:
        raw_status = getattr(exc, "status", None)
    raw_code = getattr(exc, "code", None)
    if isinstance(raw_status, int) and not isinstance(raw_status, bool) and isinstance(raw_code, str) and raw_code:
        status = raw_status if raw_status in _ALLOWED_ERROR_STATUSES else 503
        if status == 403:
            return _forbidden_reply()
        to_dict = getattr(exc, "to_error_dict", None)
        if callable(to_dict):
            raw_body = to_dict()
            if isinstance(raw_body, Mapping):
                body = {k: v for k, v in raw_body.items() if not _is_secret_key(str(k))}
                body.setdefault("error", raw_code)
                return _json_reply(status, body)
        body = {"error": raw_code}
        detail = getattr(exc, "detail", None)
        if isinstance(detail, str) and detail.strip():
            body["detail"] = _redact_text(detail.strip())
        elif str(exc).strip() and str(exc).strip() != raw_code:
            body["detail"] = _redact_text(str(exc).strip()[:300])
        extra = getattr(exc, "extra", None)
        if isinstance(extra, Mapping):
            for k, v in extra.items():
                if k != "error" and not _is_secret_key(str(k)):
                    body[k] = v
        reasons = getattr(exc, "reasons", None)
        if isinstance(reasons, (list, tuple)) and reasons and "reasons" not in body:
            body["reasons"] = list(reasons)
        return _json_reply(status, body)

    return _json_reply(503, {"error": "unavailable", "detail": "Služba pilota je dočasne nedostupná."})


# ------------------------------------------------------------------ Helpers: sanitization


_NON_SECRET_FIELD_EXACT: frozenset[str] = frozenset(("cookies_wiped",))


def _is_secret_key(key: str) -> bool:
    low = str(key).strip().lower()
    if low in _NON_SECRET_FIELD_EXACT:
        return False
    return low in _SECRET_KEY_EXACT or bool(_SECRET_KEY_RE.search(low))


def _contains_secret_key(obj: Any) -> bool:
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if _is_secret_key(str(k)) or _contains_secret_key(v):
                return True
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            if _contains_secret_key(item):
                return True
    return False


def _redact_text(text: str) -> str:
    out = _TG_BOT_URL_RE.sub("https://api.telegram.org/bot[REDACTED]", text)
    out = _COOKIE_HDR_VAL_RE.sub(lambda m: f"{m.group(1)}: [REDACTED]", out)
    out = _COOKIE_PAIR_VAL_RE.sub(lambda m: f"{m.group(1)}: [REDACTED]", out)
    out = _URL_USERINFO_RE.sub(lambda m: f"{m.group(1)}://[REDACTED]@", out)
    out = _BEARER_BASIC_VAL_RE.sub(lambda m: f"{m.group(1)} [REDACTED]", out)
    out = _JWT_VAL_RE.sub("[REDACTED_JWT]", out)
    out = _TG_BOT_TOKEN_RE.sub("[REDACTED_TOKEN]", out)
    out = _HEX64_VAL_RE.sub("[REDACTED_KEY]", out)
    out = _SENSITIVE_KV_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", out)
    return out


def _sanitize_url_no_query(url: Any) -> str | None:
    if not isinstance(url, str) or not url.strip():
        return None
    cleaned = _redact_text(url.strip())
    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    port_s = f":{parts.port}" if parts.port is not None else ""
    return f"{parts.scheme}://{host}{port_s}{parts.path}"


def _enum_str(value: Any) -> str:
    """Safely extract Enum `.value` (Python 3.11+ `(str, Enum)` compatibility)."""
    if isinstance(value, Enum):
        value = value.value
    return "" if value is None else str(value)


def _sanitize_payload(obj: Any) -> Any:
    if isinstance(obj, Enum):
        return _sanitize_payload(obj.value)
    if isinstance(obj, Mapping):
        clean: dict[str, Any] = {}
        for k, v in obj.items():
            ks = _enum_str(k)
            if _is_secret_key(ks):
                continue
            if ks == "frame_url":
                clean[ks] = _sanitize_url_no_query(v)
            else:
                clean[ks] = _sanitize_payload(v)
        return clean
    if isinstance(obj, (list, tuple)):
        return [_sanitize_payload(item) for item in obj]
    if isinstance(obj, str):
        return _redact_text(obj)
    if isinstance(obj, Decimal):
        return str(obj) if obj.is_finite() else None
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    return obj


# ------------------------------------------------------------------ Helpers: money, time & normalization


def _parse_timestamp(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        fval = float(value)
        return fval if math.isfinite(fval) else None
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            fval = float(s)
            return fval if math.isfinite(fval) else None
        except ValueError:
            pass
        try:
            iso = s[:-1] + "+00:00" if s.endswith("Z") else s
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def _parse_balance(raw: Mapping[str, Any]) -> tuple[int | None, str | None, str | None]:
    """Only explicit adapter minor units may reach the account snapshot."""
    minor, eur, display = display_balance(raw, "€")
    if (type(raw.get("balance_minor")) is not int or raw.get("currency") != "EUR"
            or any(key in raw for key in ("balance_note", "mode", "schema", "probe_report_path",
                                          "account", "account_id", "session"))):
        minor = None
    return minor, eur, display


def _validate_vnc_port(port_raw: Any) -> int:
    if isinstance(port_raw, bool) or not isinstance(port_raw, int):
        raise PilotApiError(503, "vnc_unsafe_bind", "Neplatný VNC port.")
    if not (5900 <= port_raw <= 5999) or port_raw in RESERVED_VNC_PORTS:
        raise PilotApiError(503, "vnc_unsafe_bind", "VNC port je mimo povoleného loopback rozsahu.")
    return port_raw


def normalize_vnc_info(raw: Mapping[str, Any] | None, *, active: bool) -> dict[str, Any]:
    """Validate and normalize loopback-only VNC connection metadata (NEVER returns passwords)."""
    src = raw if isinstance(raw, Mapping) else {}
    ports_seen: list[int] = []
    for pkey in ("port", "vnc_port"):
        if src.get(pkey) is not None:
            raw_p = src[pkey]
            if isinstance(raw_p, str) and raw_p.strip().isdigit():
                raw_p = int(raw_p.strip())
            ports_seen.append(_validate_vnc_port(raw_p))
    for bkey in ("bind", "vnc_bind"):
        if src.get(bkey) is not None:
            bind_s = _enum_str(src[bkey]).strip()
            m = _VNC_BIND_RE.fullmatch(bind_s)
            if not m:
                raise PilotApiError(503, "vnc_unsafe_bind", "VNC musí počúvať výhradne na 127.0.0.1.")
            ports_seen.append(_validate_vnc_port(int(m.group(1))))
    if src.get("vnc_url") is not None:
        url_s = _enum_str(src["vnc_url"]).strip()
        m = _VNC_URL_RE.fullmatch(url_s)
        if not m:
            raise PilotApiError(503, "vnc_unsafe_bind", "VNC URL musí smerovať výhradne na 127.0.0.1.")
        ports_seen.append(_validate_vnc_port(int(m.group(1))))
    if len(set(ports_seen)) > 1:
        raise PilotApiError(503, "vnc_unsafe_bind", "Nekonzistentný VNC port v odpovedi helpera.")
    port = ports_seen[0] if ports_seen else DEFAULT_VNC_PORT

    idle_raw = src.get("idle_timeout_sec", DEFAULT_VNC_IDLE_TIMEOUT_SEC)
    idle_sec = (
        idle_raw
        if isinstance(idle_raw, int) and not isinstance(idle_raw, bool) and 30 <= idle_raw <= 1800
        else DEFAULT_VNC_IDLE_TIMEOUT_SEC
    )
    started_at = (
        _parse_timestamp(src.get("started_at"))
        or _parse_timestamp(src.get("started_at_utc"))
        if active
        else None
    )

    default_ssh = f"ssh -N -L 127.0.0.1:{port}:127.0.0.1:{port} {DEFAULT_SSH_TARGET}"
    raw_ssh = src.get("ssh_tunnel_cmd") if src.get("ssh_tunnel_cmd") is not None else src.get("ssh_tunnel")
    ssh_cmd = default_ssh
    if isinstance(raw_ssh, str) and "\n" not in raw_ssh and "\r" not in raw_ssh and "\t" not in raw_ssh:
        ssh_m = _SAFE_SSH_CMD_RE.fullmatch(raw_ssh)
        if ssh_m and int(ssh_m.group("p1")) == port:
            ssh_cmd = raw_ssh

    return {
        "active": bool(active),
        "bind": f"127.0.0.1:{port}",
        "port": port,
        "vnc_url": f"vnc://127.0.0.1:{port}" if active else None,
        "ssh_tunnel_cmd": ssh_cmd if active else None,
        "started_at": started_at,
        "idle_timeout_sec": idle_sec,
    }


def _extract_vnc_raw(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    vnc_src: dict[str, Any] = {}
    if isinstance(raw.get("vnc"), Mapping):
        vnc_src.update(raw["vnc"])
    for flat_k, vnc_k in (
        ("vnc_port", "port"),
        ("vnc_bind", "bind"),
        ("vnc_url", "vnc_url"),
        ("vnc_ssh_tunnel_cmd", "ssh_tunnel_cmd"),
        ("vnc_idle_timeout_sec", "idle_timeout_sec"),
        ("vnc_started_at", "started_at"),
    ):
        if raw.get(flat_k) is not None and vnc_src.get(vnc_k) is None:
            vnc_src[vnc_k] = raw[flat_k]
    return vnc_src or None


def _default_session_obj(bookmaker: str) -> dict[str, Any]:
    return {
        "bookmaker": bookmaker,
        "status": "logged_out",
        "status_label_sk": SESSION_STATUS_LABELS_SK["logged_out"],
        "logged_in": False,
        "needs_attention": False,
        "attention_reason": None,
        "balance_minor": None,
        "balance_eur": None,
        "balance_display": None,
        "currency": "EUR",
        "last_checked_at": None,
        "last_login_at": None,
        "login_active": False,
        "last_keepalive_at": None,
        "keepalive_status": "idle",
        "keepalive_reason": None,
        "auto_relogin_status": "idle",
        "auto_relogin_reason": None,
        "auto_relogin_attempted_at": None,
        "auto_relogin_cooldown_until": None,
        "auto_relogin_cooldown_remaining_sec": 0,
        "manual_vnc_required": False,
        "vnc": normalize_vnc_info(None, active=False),
    }


def normalize_check_session_payload(
    bookmaker: str,
    raw: Mapping[str, Any],
    *,
    now_ts: float | None = None,
    max_age_sec: float = DEFAULT_SESSION_CHECK_MAX_AGE_SEC,
) -> dict[str, Any]:
    """Normalize `check-session` CLI (`surebet.phase_b.check_session.v1`) or adapter health result fail-closed."""
    if bookmaker not in SESSION_BOOKMAKERS_SET:
        raise PilotApiError(400, "invalid_bookmaker", extra={"allowed": list(SESSION_BOOKMAKERS)})
    ts_now = time.time() if now_ts is None else float(now_ts)
    checked_at = session_observation_time(raw, ts_now, max_age_sec)
    last_login_at = _parse_timestamp(raw.get("last_login_at"))

    # The helper can also expose an HTTP denial outside the adapter's gate fields.
    evidence = {**raw, "gate_kind": "http_403_forbidden"} if raw.get("http_status") == 403 else raw
    if _enum_str(raw.get("status") or raw.get("session_state")).lower() == "login_in_progress":
        # The host's own VNC browser can hold the profile lock. Still evaluate all access gates.
        evidence = {**evidence, "status": "logged_out", "login_active": True}
        if raw.get("vnc_login_active") is True:
            evidence["active_browser_lock"] = False
    verdict, _, reason = _session_verdict(evidence)
    status = verdict.value
    if status in ("logged_in", "logged_out") and checked_at is None:
        status, reason = "needs_attention", "probe_inconclusive"
    vnc_active = bool(evidence.get("vnc_login_active") or evidence.get("login_active"))
    needs_attention = status == "needs_attention"
    if vnc_active and not needs_attention:
        status = "login_in_progress"
    logged_in = status == "logged_in"
    attention_reason = session_reason_code(reason) if needs_attention and reason else None
    if logged_in:
        if last_login_at is None:
            last_login_at = checked_at
        bal_minor, bal_eur, bal_display = _parse_balance(raw)
        if (raw.get("currency") != "EUR" or raw.get("bookmaker", bookmaker) != bookmaker
                or not (_parse_timestamp(raw.get("checked_at")) or _parse_timestamp(raw.get("last_checked_at")))):
            bal_minor = bal_eur = bal_display = None
        elif (raw.get("bookmaker") != bookmaker or "checked_at" not in raw
              or any(k in raw for k in ("metadata", "balance_cents", "balance_eur", "balance_display"))):
            # The broker's health response has one typed amount. The older CLI can
            # synthesize that field together with its display aliases and outer EUR.
            bal_minor = None
    else:
        bal_minor, bal_eur, bal_display = None, None, None

    vnc_obj = normalize_vnc_info(_extract_vnc_raw(raw), active=vnc_active)
    return {
        "bookmaker": bookmaker,
        "status": status,
        "status_label_sk": SESSION_STATUS_LABELS_SK[status],
        "logged_in": logged_in,
        "needs_attention": needs_attention,
        "attention_reason": attention_reason,
        "balance_minor": bal_minor,
        "balance_eur": bal_eur,
        "balance_display": bal_display,
        "currency": "EUR",
        "last_checked_at": checked_at,
        "last_login_at": last_login_at if logged_in else None,
        "login_active": vnc_active,
        "vnc": vnc_obj,
    }


def normalize_logout_payload(
    bookmaker: str,
    raw: Mapping[str, Any],
    *,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Normalize `logout-profile` CLI (`surebet.phase_b.logout_profile.v1`) response fail-closed."""
    if bookmaker not in SESSION_BOOKMAKERS_SET:
        raise PilotApiError(400, "invalid_bookmaker", extra={"allowed": list(SESSION_BOOKMAKERS)})
    exit_code = raw.get("exit_code")
    raw_err_code = raw.get("error_code")
    err_code = _enum_str(raw.get("error")).strip().lower()
    if (
        exit_code in (14, 15)
        or raw_err_code in (14, 15, "14", "15", "profile_locked")
        or err_code in ("profile_locked", "active_lock", "busy")
    ):
        raw_detail = raw.get("detail") or raw.get("reason")
        detail = (
            _redact_text(_enum_str(raw_detail).strip())[:256]
            if raw_detail
            else f"Profil {bookmaker} je momentálne zamknutý aktívnym procesom."
        )
        raise PilotApiError(409, "profile_locked", detail)
    status = _enum_str(raw.get("status")).strip().lower()
    if raw.get("ok") is False or (status and status not in ("logged_out", "already_clean", "ok")):
        detail = _redact_text(str(raw.get("detail") or raw.get("reason") or "Odhlásenie zlyhalo."))[:256]
        raise PilotApiError(503, err_code or "logout_failed", detail)
    ts_now = time.time() if now_ts is None else float(now_ts)
    sess = _default_session_obj(bookmaker)
    sess["last_checked_at"] = ts_now
    sess["detail"] = "logout"
    return sess


def _normalize_session_snapshot(bookmaker: str, raw: Any) -> dict[str, Any]:
    base = _default_session_obj(bookmaker)
    if not isinstance(raw, Mapping):
        return base
    status_raw = _enum_str(raw.get("status")).strip().lower()
    if status_raw in SESSION_STATUSES:
        status = status_raw
    elif raw.get("login_active"):
        status = "login_in_progress"
    elif raw.get("needs_attention"):
        status = "needs_attention"
    elif raw.get("logged_in") is True:
        status = "logged_in"
    else:
        status = "logged_out"

    login_active = status == "login_in_progress" or bool(raw.get("login_active"))
    logged_in = status == "logged_in" and not login_active and bool(raw.get("logged_in", True))
    needs_attention = status == "needs_attention" or bool(raw.get("needs_attention"))
    if needs_attention:
        status = "needs_attention"
        logged_in = False
    elif login_active:
        status = "login_in_progress"
        logged_in = False

    bal_minor, bal_eur, bal_display = _parse_balance(raw) if logged_in else (None, None, None)
    try:
        vnc = normalize_vnc_info(_extract_vnc_raw(raw), active=login_active)
    except PilotApiError:
        vnc = normalize_vnc_info(None, active=False)

    attn = raw.get("attention_reason")
    ka_st_raw = _enum_str(raw.get("keepalive_status")).strip().lower()
    ka_st = ka_st_raw if ka_st_raw in KEEPALIVE_STATUSES else "idle"
    ka_reason_raw = raw.get("keepalive_reason")
    ar_st_raw = _enum_str(raw.get("auto_relogin_status")).strip().lower()
    ar_st = ar_st_raw if ar_st_raw in AUTO_RELOGIN_STATUSES else "idle"
    ar_reason_raw = raw.get("auto_relogin_reason")
    cooldown_until = _parse_timestamp(raw.get("auto_relogin_cooldown_until"))
    raw_cd_rem = raw.get("auto_relogin_cooldown_remaining_sec")
    cd_rem = (
        raw_cd_rem
        if isinstance(raw_cd_rem, int) and not isinstance(raw_cd_rem, bool) and raw_cd_rem >= 0
        else 0
    )
    base.update(
        {
            "status": status,
            "status_label_sk": SESSION_STATUS_LABELS_SK[status],
            "logged_in": logged_in,
            "needs_attention": needs_attention,
            "attention_reason": session_reason_code(attn) if attn else None,
            "balance_minor": bal_minor,
            "balance_eur": bal_eur,
            "balance_display": bal_display,
            "currency": "EUR",
            "last_checked_at": _parse_timestamp(raw.get("last_checked_at")),
            "last_login_at": _parse_timestamp(raw.get("last_login_at")),
            "login_active": login_active,
            "last_keepalive_at": _parse_timestamp(raw.get("last_keepalive_at")),
            "keepalive_status": ka_st,
            "keepalive_reason": session_reason_code(ka_reason_raw) if ka_reason_raw else None,
            "auto_relogin_status": ar_st,
            "auto_relogin_reason": session_reason_code(ar_reason_raw) if ar_reason_raw else None,
            "auto_relogin_attempted_at": _parse_timestamp(raw.get("auto_relogin_attempted_at")),
            "auto_relogin_cooldown_until": cooldown_until,
            "auto_relogin_cooldown_remaining_sec": cd_rem,
            "manual_vnc_required": bool(raw.get("manual_vnc_required", False)),
            "auto_login_hold": raw.get("auto_login_hold") is True,
            "vnc": vnc,
        }
    )
    return base


def _sanitize_skip_entry(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        return None
    ts = _parse_timestamp(raw.get("skipped_at"))
    if ts is None:
        return None
    roi_raw = raw.get("roi_pct")
    roi_val = (
        round(float(roi_raw), 2)
        if isinstance(roi_raw, (int, float)) and not isinstance(roi_raw, bool) and math.isfinite(float(roi_raw))
        else None
    )
    return {
        "skipped_at": ts,
        "opportunity_key": _redact_text(str(raw.get("opportunity_key") or ""))[:160],
        "match": _redact_text(str(raw.get("match") or raw.get("match_name") or ""))[:160],
        "sport": _redact_text(str(raw.get("sport") or ""))[:64],
        "market": _redact_text(str(raw.get("market") or ""))[:96],
        "roi_pct": roi_val,
        "mode": "LIVE" if str(raw.get("mode") or "").upper() == "LIVE" else "DRY_RUN",
        "reason_code": _redact_text(str(raw.get("reason_code") or "other")).strip().lower()[:64] or "other",
        "reason_label_sk": _redact_text(str(raw.get("reason_label_sk") or raw.get("reason_code") or ""))[:160],
        "detail": _redact_text(str(raw.get("detail") or ""))[:240],
    }


_HHMM_RE = re.compile(r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")


def _normalize_active_hours(
    raw_ah: Any,
    *,
    enabled: bool,
    now_val: float,
) -> dict[str, Any]:
    """Normalize ``active_hours`` status payload with DST-safe fallback."""
    default_sd = pilot_service_day(now_val).isoformat()
    default_win = active_hours_window_for_service_day(default_sd, 60)
    src = raw_ah if isinstance(raw_ah, Mapping) else {}

    sd_raw = src.get("service_day")
    service_day = sd_raw.strip() if isinstance(sd_raw, str) and _DATE_RE.fullmatch(sd_raw.strip()) else default_sd

    start_raw = src.get("start_local")
    start_local = (
        start_raw.strip()
        if isinstance(start_raw, str) and _HHMM_RE.fullmatch(start_raw.strip())
        else PILOT_ACTIVE_HOURS_START_LOCAL
    )

    cutoff_raw = src.get("cutoff_local")
    cutoff_local = (
        cutoff_raw.strip()
        if isinstance(cutoff_raw, str) and _HHMM_RE.fullmatch(cutoff_raw.strip())
        else default_win["cutoff_local"]
    )

    cutoff_at = _parse_timestamp(src.get("cutoff_at"))
    if cutoff_at is None:
        cutoff_at = float(default_win["cutoff_ts"])

    raw_in_win = src.get("in_window")
    if isinstance(raw_in_win, bool):
        in_window = raw_in_win
    else:
        in_window = bool(float(default_win["start_ts"]) <= now_val < cutoff_at)

    next_open_at = None if in_window else (_parse_timestamp(src.get("next_open_at")) or float(default_win["next_open_ts"]))

    win_lbl_raw = src.get("window_label")
    window_label = (
        _redact_text(win_lbl_raw.strip())[:48]
        if isinstance(win_lbl_raw, str) and win_lbl_raw.strip()
        else f"{start_local} – {cutoff_local}"
    )

    return {
        "enabled": bool(enabled),
        "timezone": "Europe/Bratislava",
        "service_day": service_day,
        "start_local": start_local,
        "cutoff_local": cutoff_local,
        "cutoff_at": float(cutoff_at),
        "in_window": in_window,
        "next_open_at": None if next_open_at is None else float(next_open_at),
        "window_label": window_label,
    }


def _normalize_status_response(
    raw: Mapping[str, Any],
    *,
    audit_count: int | None = None,
    session_max_age_sec: float = DEFAULT_SESSION_CHECK_MAX_AGE_SEC,
    now_ts: float | None = None,
    access_check: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    now_val = float(now_ts) if now_ts is not None else (_parse_timestamp(raw.get("now")) or time.time())
    halted = bool(raw.get("halted", False))
    live_enabled = False if halted else bool(raw.get("live_enabled", False))
    dry_run = False if (halted or live_enabled) else bool(raw.get("dry_run", False))
    master_env_live = bool(raw.get("master_env_live_allowed", False))
    if live_enabled and not master_env_live:
        live_enabled = False

    raw_mode = _enum_str(raw.get("mode")).strip().lower()
    if halted:
        mode = "halted"
    elif live_enabled:
        mode = "live"
    elif dry_run:
        mode = "dry_run"
    else:
        mode = _MODE_NORMALIZE_MAP.get(raw_mode, "off")
        if mode == "live" and not (live_enabled and master_env_live):
            mode = "off"
        if mode == "halted" and not halted:
            mode = "off"

    raw_sessions = raw.get("sessions") if isinstance(raw.get("sessions"), Mapping) else {}
    sessions = {bk: _normalize_session_snapshot(bk, raw_sessions.get(bk)) for bk in SESSION_BOOKMAKERS}
    for bk, sess in sessions.items():
        sess["access_stopped"] = account_access_stopped(bk, access_check)
    max_age = float(session_max_age_sec)
    stale_books: list[str] = []
    enabled = raw.get('enabled_books', ALLOWED_BOOKMAKERS)
    for bk in enabled:
        sess = sessions[bk]
        lca = sess.get("last_checked_at")
        if isinstance(lca, (int, float)) and math.isfinite(lca):
            age_sec = round(now_val - float(lca), 1)
        else:
            age_sec = None
        is_stale = bool(
            sess["logged_in"]
            and (age_sec is None or age_sec > max_age or age_sec < -60.0)
        )
        sess["session_age_sec"] = age_sec
        sess["session_stale"] = is_stale
        cd_until = sess.get("auto_relogin_cooldown_until")
        if isinstance(cd_until, (int, float)) and math.isfinite(cd_until):
            sess["auto_relogin_cooldown_remaining_sec"] = max(0, int(math.ceil(float(cd_until) - now_val)))
        else:
            sess["auto_relogin_cooldown_remaining_sec"] = 0
        if is_stale:
            stale_books.append(bk)

    vnc_active_bk = raw.get("vnc_active_bookmaker")
    if vnc_active_bk not in SESSION_BOOKMAKERS_SET:
        vnc_active_bk = next((bk for bk in SESSION_BOOKMAKERS if sessions[bk]["login_active"]), None)

    today_count_raw = raw.get("today_count", 0)
    today_count = (
        today_count_raw
        if isinstance(today_count_raw, int) and not isinstance(today_count_raw, bool) and today_count_raw >= 0
        else 0
    )
    policy = raw.get("pilot_policy", PILOT_POLICY_LEGACY)
    if type(policy) is not str or policy not in (PILOT_POLICY_LEGACY, PILOT_POLICY_V2):
        policy = "unknown"
    v2 = policy == PILOT_POLICY_V2
    counts = raw.get("pilot_tickets_today")
    max_stake_raw = raw.get("max_stake_eur", HARD_MAX_STAKE_EUR)
    max_stake_eur = (
        max_stake_raw
        if isinstance(max_stake_raw, int)
        and not isinstance(max_stake_raw, bool)
        and MIN_STAKE_EUR <= max_stake_raw <= HARD_MAX_STAKE_EUR
        else HARD_MAX_STAKE_EUR
    )

    blockers: list[str] = []
    if policy == "unknown":
        blockers.append("pilot_policy_unknown")
    if not master_env_live:
        blockers.append("master_env_disabled")
    if halted:
        blockers.append("halted")
    if vnc_active_bk is not None:
        blockers.append("vnc_login_active")
    if not has_accessible_live_pair(bk for bk in enabled if not sessions[bk]["access_stopped"]):
        blockers.append("insufficient_live_books")
    ready_pairs = []
    if v2:
        for pair in pilot_pairs_from_wire(raw.get("pilot_live_pairs")):
            if all(b in enabled and sessions[b]["logged_in"] and not sessions[b]["access_stopped"]
                   and not sessions[b].get("auto_login_hold") and not sessions[b].get("needs_attention")
                   and not sessions[b].get("manual_vnc_required") and b not in stale_books
                   and sessions[b]["last_checked_at"] <= now_val for b in pair):
                ready_pairs.append(list(pair))
        if not ready_pairs and "insufficient_live_books" not in blockers:
            blockers.append("insufficient_live_books")
    if not ready_pairs:
        for bk in enabled:
            if not sessions[bk]["logged_in"]:
                blockers.append(f"session_{bk}_not_logged_in")
            elif bk in stale_books:
                blockers.append(f"session_{bk}_stale")


    if isinstance(raw.get("enable_live_blockers"), list):
        for item in raw["enable_live_blockers"]:
            if isinstance(item, str) and item and item not in blockers:
                blockers.append(item)

    can_enable_live = not blockers

    raw_recent = raw.get("recent_audit_count")
    raw_recent_int = (
        raw_recent if isinstance(raw_recent, int) and not isinstance(raw_recent, bool) and raw_recent >= 0 else 0
    )
    recent_audits = audit_count if isinstance(audit_count, int) and audit_count >= 0 else raw_recent_int

    ka_int_raw = raw.get("keepalive_interval_sec", DEFAULT_KEEPALIVE_INTERVAL_SEC)
    keepalive_interval_sec = (
        ka_int_raw
        if isinstance(ka_int_raw, int)
        and not isinstance(ka_int_raw, bool)
        and MIN_KEEPALIVE_INTERVAL_SEC <= ka_int_raw <= MAX_KEEPALIVE_INTERVAL_SEC
        else DEFAULT_KEEPALIVE_INTERVAL_SEC
    )
    ka_stag_raw = raw.get("keepalive_stagger_sec", DEFAULT_KEEPALIVE_STAGGER_SEC)
    keepalive_stagger_sec = (
        ka_stag_raw
        if isinstance(ka_stag_raw, int) and not isinstance(ka_stag_raw, bool) and ka_stag_raw >= 20
        else DEFAULT_KEEPALIVE_STAGGER_SEC
    )
    rl_cd_raw = raw.get("relogin_cooldown_sec", DEFAULT_RELOGIN_COOLDOWN_SEC)
    relogin_cooldown_sec = (
        rl_cd_raw
        if isinstance(rl_cd_raw, int) and not isinstance(rl_cd_raw, bool) and rl_cd_raw >= 60
        else DEFAULT_RELOGIN_COOLDOWN_SEC
    )

    raw_ah_enabled = raw.get("active_hours_enabled")
    if isinstance(raw_ah_enabled, bool):
        active_hours_enabled = raw_ah_enabled
    elif isinstance(raw.get("active_hours"), Mapping) and isinstance(raw["active_hours"].get("enabled"), bool):
        active_hours_enabled = bool(raw["active_hours"]["enabled"])
    else:
        active_hours_enabled = True
    active_hours = _normalize_active_hours(
        raw.get("active_hours"),
        enabled=active_hours_enabled,
        now_val=now_val,
    )

    out = {
        "schema": "surebet.pilot.status.v1",
        "now": now_val,
        "mode": mode,
        "mode_label_sk": MODE_LABELS_SK[mode],
        "live_enabled": live_enabled,
        "dry_run": dry_run,
        "master_env_live_allowed": master_env_live,
        "allow_unverified_pilot": bool(raw.get("allow_unverified_pilot", False)),
        "auto_keepalive_enabled": bool(raw.get("auto_keepalive_enabled", True)),
        "auto_relogin_enabled": bool(raw.get("auto_relogin_enabled", False)),
        "keepalive_interval_sec": keepalive_interval_sec,
        "effective_keepalive_interval_sec": effective_keepalive_interval_sec(keepalive_interval_sec, max_age),
        "keepalive_stagger_sec": keepalive_stagger_sec,
        "relogin_cooldown_sec": relogin_cooldown_sec,
        "active_hours_enabled": active_hours_enabled,
        "active_hours": active_hours,
        "halted": halted,
        "halted_code": (_enum_str(raw["halted_code"]).strip().upper() or None) if raw.get("halted_code") else None,
        "halted_reason": _redact_text(str(raw["halted_reason"]))[:256] if raw.get("halted_reason") else None,
        "halted_at": _parse_timestamp(raw.get("halted_at")),
        "halted_attempt_id": str(raw["halted_attempt_id"]) if raw.get("halted_attempt_id") else None,
        "active_attempt_id": str(raw["active_attempt_id"]) if raw.get("active_attempt_id") else None,
        "session_action_active": bool(raw.get("session_action_active")),
        "session_action_started_at": _parse_timestamp(raw.get("session_action_started_at")),
        "allowed_pair": list(ALLOWED_BOOKMAKERS),
        "leg_order": list(ALLOWED_BOOKMAKERS),
        "session_books": list(SESSION_BOOKMAKERS),
        "sk_books": list(SK_BOOKS),
        "live_books": list(LIVE_CAPABILITIES),
        "leg_roles": {b: caps.max_leg_order_role for b, caps in LIVE_CAPABILITIES.items()},
        "auto_relogin_books": list(AUTO_RELOGIN_BOOKMAKERS),
        "book_labels": dict(DISPLAY_NAMES),
        "timezone": "Europe/Bratislava",
        "today_date": str(
            raw.get("today_date") or datetime.fromtimestamp(now_val, tz=BRATISLAVA_TZ).strftime("%Y-%m-%d")
        ),
        "today_count": today_count,
        "daily_limit": HARD_DAILY_LIMIT,
        "pilot_policy": policy,
        "pilot_policy_limits": asdict(PILOT_V2_LIMITS) if v2 else None,
        "pilot_tickets_today": {book: counts.get(book, 0) for book in LIVE_CAPABILITIES
                                if type(counts) is dict and type(counts.get(book, 0)) is int and counts.get(book, 0) >= 0},
        "max_stake_eur": PILOT_V2_LIMITS.total_cents // 100 if v2 else max_stake_eur,
        "hard_max_stake_eur": PILOT_V2_LIMITS.total_cents // 100 if v2 else HARD_MAX_STAKE_EUR,
        "whole_euro_only": True,
        "can_enable_live": can_enable_live,
        "enable_live_blockers": blockers,
        "pilot_live_pairs": ready_pairs,
        "vnc_active_bookmaker": vnc_active_bk,
        "sessions": sessions,
        "recent_audit_count": recent_audits,
    }
    for opt_int_key in ("today_dry_run_count", "today_storno_count"):
        opt_val = raw.get(opt_int_key)
        if isinstance(opt_val, int) and not isinstance(opt_val, bool) and opt_val >= 0:
            out[opt_int_key] = opt_val
    raw_skips = raw.get("recent_skips")
    clean_skips: list[dict[str, Any]] = []
    if isinstance(raw_skips, list):
        for entry in raw_skips[:10]:
            norm_s = _sanitize_skip_entry(entry)
            if norm_s is not None:
                clean_skips.append(norm_s)
    last_skip = _sanitize_skip_entry(raw.get("last_skip")) if raw.get("last_skip") is not None else (clean_skips[0] if clean_skips else None)
    out["last_skip"] = last_skip
    out["recent_skips"] = clean_skips
    desired_warm, desired_reason = compute_desired_warm(out)
    raw_wp = raw.get("warm_pool") if isinstance(raw.get("warm_pool"), Mapping) else None
    out["warm_pool"] = normalize_warm_pool(
        raw_wp,
        desired_warm=desired_warm,
        reason=desired_reason,
    )
    return out


# ------------------------------------------------------------------ Loopback Session Bridges


class UnconfiguredSessionBridge:
    """Fail-closed default session bridge when no loopback VNC helper socket is configured."""

    def login_start(self, bookmaker: str) -> dict[str, Any]:
        raise PilotApiError(503, "vnc_helper_unavailable", "VNC prihlasovací helper nie je nakonfigurovaný.")

    def login_stop(self, bookmaker: str) -> dict[str, Any]:
        raise PilotApiError(503, "vnc_helper_unavailable", "VNC prihlasovací helper nie je nakonfigurovaný.")

    def login_status(self, bookmaker: str) -> dict[str, Any]:
        raise PilotApiError(503, "vnc_helper_unavailable", "VNC prihlasovací helper nie je nakonfigurovaný.")

    def check(self, bookmaker: str) -> dict[str, Any]:
        raise PilotApiError(503, "vnc_helper_unavailable", "Helper na kontrolu relácie nie je nakonfigurovaný.")

    def logout(self, bookmaker: str) -> dict[str, Any]:
        raise PilotApiError(503, "vnc_helper_unavailable", "Helper na odhlásenie nie je nakonfigurovaný.")

    def keepalive(self, bookmaker: str) -> dict[str, Any]:
        raise PilotApiError(503, "vnc_helper_unavailable", "Helper na keep-alive relácie nie je nakonfigurovaný.")

    def relogin(self, bookmaker: str) -> dict[str, Any]:
        raise PilotApiError(503, "vnc_helper_unavailable", "Helper na auto-relogin nie je nakonfigurovaný.")


class UnixSocketSessionBridge:
    """Loopback-only `AF_UNIX` broker client for `vnc-login-profile` / `check-session` / `keepalive` / `relogin` / `logout-profile`.

    Mirrors `collection_routes.py`: unprivileged Inspector never invokes `sudo` or
    shells out directly; it sends strictly allowlisted `{action, bookmaker}` JSON
    lines to the local broker socket and validates every response field fail-closed.
    """

    def __init__(self, socket_path: str | os.PathLike[str], *, timeout_sec: float = 45.0) -> None:
        self._path = str(socket_path)
        self._timeout = float(timeout_sec)

    @staticmethod
    def access_stopped(bookmaker: str) -> bool:
        return account_access_stopped(bookmaker)

    def _call(
        self,
        action: str,
        bookmaker: str,
        *,
        extra: Mapping[str, Any] | None = None,
        timeout_sec: float | None = None,
        before_send: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        if action not in ALLOWED_BRIDGE_SESSION_ACTIONS:
            raise PilotApiError(400, "invalid_request", "Nepovolená akcia relácie.")
        if action in ALLOWED_SESSION_ACTIONS or action == "login-status":
            if bookmaker not in SESSION_BOOKMAKERS_SET:
                raise PilotApiError(400, "invalid_bookmaker", extra={"allowed": list(SESSION_BOOKMAKERS)})
        elif action in ("keepalive", "relogin"):
            if bookmaker not in AUTO_RELOGIN_BOOKMAKERS_SET:
                raise PilotApiError(400, "invalid_bookmaker", extra={"allowed": list(AUTO_RELOGIN_BOOKMAKERS)})
        elif bookmaker not in ALLOWED_BOOKMAKER_SET:
            raise PilotApiError(400, "invalid_bookmaker", extra={"allowed": list(ALLOWED_BOOKMAKERS)})
        if self.access_stopped(bookmaker) and action not in ("login-status", "login-stop"):
            raise PilotApiError(409, "access_stop", "Prístup k relácii je pozastavený.")
        payload_obj: dict[str, Any] = {"action": action, "bookmaker": bookmaker}
        if extra:
            for k, v in extra.items():
                if k not in payload_obj and not _is_secret_key(str(k)):
                    payload_obj[k] = v
        wire = json.dumps(payload_obj, separators=(",", ":")).encode("utf-8") + b"\n"
        eff_timeout = self._timeout if timeout_sec is None else float(timeout_sec)
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(2.0)
                client.connect(self._path)
                if action not in ("login-status", "login-stop") and self.access_stopped(bookmaker):
                    raise PilotApiError(409, "access_stop", "Prístup k relácii je pozastavený.")
                if before_send is not None:
                    before_send()
                client.sendall(wire)
                client.settimeout(eff_timeout)
                with client.makefile("rb") as reader:
                    reply = reader.readline(MAX_BRIDGE_RESPONSE_BYTES + 1)
        except OSError:
            raise PilotApiError(
                503,
                "vnc_helper_unavailable",
                "Lokálny VNC/session helper nie je dostupný.",
            ) from None
        if not reply or len(reply) > MAX_BRIDGE_RESPONSE_BYTES or not reply.endswith(b"\n"):
            raise PilotApiError(503, "vnc_helper_unavailable", "Neplatná odpoveď lokálneho helpera.")
        try:
            parsed = json.loads(reply.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise PilotApiError(503, "vnc_helper_unavailable", "Neplatný JSON z lokálneho helpera.") from None
        if not isinstance(parsed, dict):
            raise PilotApiError(503, "vnc_helper_unavailable", "Neplatná štruktúra odpovede helpera.")
        reply_bookmaker = _enum_str(parsed.get("bookmaker")).strip()
        if reply_bookmaker and reply_bookmaker != bookmaker:
            raise PilotApiError(503, "wrong_bookmaker_reply", "Helper vrátil odpoveď inej stávkovky.")
        status = parsed.get("http_status")
        if isinstance(status, int) and not isinstance(status, bool) and status != 200:
            code = str(parsed.get("error") or "vnc_helper_error")
            detail = _redact_text(str(parsed.get("detail") or parsed.get("reason") or ""))[:256] or None
            extra_out = {k: v for k, v in parsed.items() if k in ("active_bookmaker", "reasons") and not _is_secret_key(k)}
            raise PilotApiError(status if status in _ALLOWED_ERROR_STATUSES else 503, code, detail, extra_out)
        return _sanitize_payload(parsed)

    def login_start(self, bookmaker: str, *, before_send: Callable[[], None] | None = None) -> dict[str, Any]:
        return self._call("login-start", bookmaker, before_send=before_send)

    def login_status(self, bookmaker: str) -> dict[str, Any]:
        return self._call("login-status", bookmaker, timeout_sec=8.0)

    def login_stop(self, bookmaker: str) -> dict[str, Any]:
        return self._call("login-stop", bookmaker)

    def check(self, bookmaker: str) -> dict[str, Any]:
        return self._call("check", bookmaker, extra={"mode": "probe"})

    def logout(self, bookmaker: str) -> dict[str, Any]:
        return self._call("logout", bookmaker)

    def keepalive(self, bookmaker: str) -> dict[str, Any]:
        return self._call("keepalive", bookmaker)

    def relogin(self, bookmaker: str) -> dict[str, Any]:
        return self._call("relogin", bookmaker, timeout_sec=max(self._timeout, 55.0))


# ------------------------------------------------------------------ Hardened Filesystem Audit Reader


def _has_unsafe_path_chars(raw_path: str) -> bool:
    if not isinstance(raw_path, str) or not raw_path:
        return True
    if "%" in raw_path or "\\" in raw_path or ".." in raw_path or "//" in raw_path:
        return True
    return any(ord(c) < 32 or ord(c) == 127 for c in raw_path)


def _validate_attempt_id(attempt_id: str) -> str:
    if not isinstance(attempt_id, str) or not _ATTEMPT_ID_RE.fullmatch(attempt_id):
        raise PilotApiError(400, "invalid_request", "Neplatný identifikátor auditu.")
    return attempt_id


def _validate_screenshot_name(filename: str) -> str:
    if not isinstance(filename, str) or not _SCREENSHOT_NAME_RE.fullmatch(filename):
        raise PilotApiError(400, "invalid_request", "Neplatný názov snímky.")
    return filename


def _open_dir_nofollow(path: Path) -> int | None:
    """Open an existing non-symlink directory as a file descriptor."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode):
            os.close(fd)
            return None
        return fd
    except OSError:
        os.close(fd)
        return None


def _open_child_dir_nofollow(parent_fd: int, name: str) -> int | None:
    """Open a single-segment non-symlink child directory via `dir_fd` (TOCTOU-safe)."""
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        return None
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(name, flags, dir_fd=parent_fd)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode):
            os.close(fd)
            return None
        return fd
    except OSError:
        os.close(fd)
        return None


def _read_regular_fd(fd: int, max_bytes: int) -> bytes | None:
    """Read a bounded regular file from an already-opened fd and always close it."""
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            return None
        chunks: list[bytes] = []
        total = 0
        while True:
            buf = os.read(fd, min(65536, max_bytes - total + 1))
            if not buf:
                break
            total += len(buf)
            if total > max_bytes:
                return None
            chunks.append(buf)
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)


def _open_regular_nofollow(path: Path, max_bytes: int) -> bytes | None:
    """Read a bounded regular file strictly without following symlinks on the leaf."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return None
    return _read_regular_fd(fd, max_bytes)


def _open_regular_nofollow_at(dir_fd: int, filename: str, max_bytes: int) -> bytes | None:
    """Read a bounded single-segment regular file relative to `dir_fd` without following symlinks."""
    if not filename or "/" in filename or "\\" in filename or filename in (".", ".."):
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(filename, flags, dir_fd=dir_fd)
    except OSError:
        return None
    return _read_regular_fd(fd, max_bytes)


def _normalize_click_xy(raw: Any) -> dict[str, int] | None:
    if isinstance(raw, Mapping):
        x, y = raw.get("x"), raw.get("y")
        if (
            isinstance(x, (int, float))
            and not isinstance(x, bool)
            and math.isfinite(x)
            and isinstance(y, (int, float))
            and not isinstance(y, bool)
            and math.isfinite(y)
        ):
            return {"x": int(round(x)), "y": int(round(y))}
        return None
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        x, y = raw[0], raw[1]
        if (
            isinstance(x, (int, float))
            and not isinstance(x, bool)
            and math.isfinite(x)
            and isinstance(y, (int, float))
            and not isinstance(y, bool)
            and math.isfinite(y)
        ):
            return {"x": int(round(x)), "y": int(round(y))}
    return None


def _safe_screenshot_ref(attempt_id: str, raw_name: Any) -> tuple[str | None, str | None]:
    if not isinstance(raw_name, str) or not _SCREENSHOT_NAME_RE.fullmatch(raw_name.strip()):
        return None, None
    clean = raw_name.strip()
    return clean, f"/api/pilot/audits/{attempt_id}/screenshot/{clean}"


def _normalize_timeline_row(attempt_id: str, row: Mapping[str, Any], fallback_seq: int) -> dict[str, Any]:
    clean = _sanitize_payload(dict(row))
    seq_raw = clean.get("step_seq", clean.get("seq", fallback_seq))
    step_seq = seq_raw if isinstance(seq_raw, int) and not isinstance(seq_raw, bool) and seq_raw >= 1 else fallback_seq

    before_name, before_url = _safe_screenshot_ref(attempt_id, clean.get("before_screenshot"))
    after_name, after_url = _safe_screenshot_ref(attempt_id, clean.get("after_screenshot"))
    marked_name, marked_url = _safe_screenshot_ref(attempt_id, clean.get("marked_screenshot"))

    dom_raw = clean.get("dom_snapshot")
    dom_name = (
        dom_raw.strip()
        if isinstance(dom_raw, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\.html", dom_raw.strip())
        else None
    )

    ts_utc_raw = clean.get("ts_utc")
    if isinstance(ts_utc_raw, (int, float)) and not isinstance(ts_utc_raw, bool) and math.isfinite(ts_utc_raw):
        ts_utc_out: str | None = (
            datetime.fromtimestamp(float(ts_utc_raw), tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        )
    elif ts_utc_raw is not None:
        ts_utc_out = _enum_str(ts_utc_raw)
    elif (ts_fallback := _parse_timestamp(clean.get("ts"))) is not None:
        ts_utc_out = (
            datetime.fromtimestamp(ts_fallback, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        )
    else:
        ts_utc_out = None

    raw_stake_cents = clean.get("stake_cents")
    stake_cents = (
        raw_stake_cents
        if isinstance(raw_stake_cents, int) and not isinstance(raw_stake_cents, bool) and raw_stake_cents >= 0
        else None
    )
    raw_stake_eur = clean.get("stake_eur")
    if isinstance(raw_stake_eur, int) and not isinstance(raw_stake_eur, bool) and raw_stake_eur >= 0:
        stake_eur: int | str | None = raw_stake_eur
    elif isinstance(raw_stake_eur, str) and raw_stake_eur.strip():
        stake_eur = raw_stake_eur.strip()[:32]
    elif stake_cents is not None and stake_cents % 100 == 0:
        stake_eur = stake_cents // 100
    else:
        stake_eur = None

    out: dict[str, Any] = {
        "step_seq": step_seq,
        "ts_utc": ts_utc_out,
        "elapsed_ms": (
            clean["elapsed_ms"]
            if isinstance(clean.get("elapsed_ms"), int) and not isinstance(clean.get("elapsed_ms"), bool)
            else None
        ),
        "bookmaker": clean.get("bookmaker") if clean.get("bookmaker") in ALLOWED_BOOKMAKER_SET else None,
        "leg": clean.get("leg") if clean.get("leg") in ("LEG1", "LEG2", "STORNO") else None,
        "state": str(clean["state"]) if clean.get("state") is not None else None,
        "action": str(clean.get("action") or clean.get("step") or ""),
        "selector": str(clean["selector"])[:256] if isinstance(clean.get("selector"), str) else None,
        "frame_url": clean.get("frame_url"),
        "element_text": str(clean["element_text"])[:256] if isinstance(clean.get("element_text"), str) else None,
        "click_xy": _normalize_click_xy(clean.get("click_xy")),
        "expected_odds": str(clean["expected_odds"]) if clean.get("expected_odds") is not None else None,
        "observed_odds": str(clean["observed_odds"]) if clean.get("observed_odds") is not None else None,
        "stake_cents": stake_cents,
        "stake_eur": stake_eur,
        "ticket_id": str(clean["ticket_id"])[:128] if clean.get("ticket_id") is not None else None,
        "outcome": str(clean["outcome"]) if clean.get("outcome") is not None else None,
        "error_code": str(clean["error_code"]) if clean.get("error_code") is not None else None,
        "error": str(clean["error"])[:512] if clean.get("error") is not None else None,
        "before_screenshot": before_name,
        "after_screenshot": after_name,
        "marked_screenshot": marked_name,
        "before_screenshot_url": before_url,
        "after_screenshot_url": after_url,
        "marked_screenshot_url": marked_url,
        "dom_snapshot": dom_name,
        "meta": clean["meta"] if isinstance(clean.get("meta"), Mapping) else {},
    }
    return _sanitize_payload(out)


def _normalize_attempt_summary(attempt_id: str, raw: Mapping[str, Any]) -> dict[str, Any]:
    clean = _sanitize_payload(dict(raw))
    clean["attempt_id"] = attempt_id
    for ts_key, utc_alias in (("started_at", "started_at_utc"), ("finished_at", "finished_at_utc")):
        raw_ts = clean.get(ts_key)
        if raw_ts is None and clean.get(utc_alias) is not None:
            raw_ts = clean.get(utc_alias)
        parsed = _parse_timestamp(raw_ts)
        if parsed is not None:
            clean[ts_key] = parsed
    raw_wf = raw.get("latency_waterfall")
    if raw_wf is None and isinstance(raw.get("meta"), Mapping):
        raw_wf = raw["meta"].get("latency_waterfall")
    if isinstance(raw_wf, Mapping):
        wf_clean = sanitize_latency_waterfall(raw_wf)
        if wf_clean is not None:
            clean["latency_waterfall"] = wf_clean
    # Audits written before R34c carry the balance in this one reason.
    if str(clean.get("error_message") or "").startswith("insufficient_balance:"):
        clean["error_message"] = "insufficient_balance"
    clean["outcome"] = classify_attempt(clean, clean.get("latency_waterfall"))
    return clean


class FilesystemAuditReader:
    """Hardened read-only forensic audit directory reader (`dir_fd`, `O_NOFOLLOW`, PNG-only)."""

    def __init__(self, audit_root: str | os.PathLike[str]) -> None:
        self._root = Path(audit_root)

    def _open_root_fd(self) -> int | None:
        return _open_dir_nofollow(self._root)

    def _list_png_names_fd(self, attempt_fd: int) -> list[str]:
        names: list[str] = []
        try:
            entries = os.listdir(attempt_fd)
        except OSError:
            return []
        for name in entries:
            if not _SCREENSHOT_NAME_RE.fullmatch(name):
                continue
            try:
                st = os.lstat(name, dir_fd=attempt_fd)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                continue
            names.append(name)
        names.sort()
        return names

    def _read_summary_fd(self, attempt_fd: int, attempt_id: str) -> dict[str, Any] | None:
        raw = _open_regular_nofollow_at(attempt_fd, "attempt.json", MAX_ATTEMPT_JSON_BYTES)
        if raw is None:
            return None
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
        if not isinstance(parsed, dict):
            return None
        summary = _normalize_attempt_summary(attempt_id, parsed)
        if "screenshot_count" not in summary:
            summary["screenshot_count"] = len(self._list_png_names_fd(attempt_fd))
        return summary

    def count_attempts(self) -> int:
        root_fd = self._open_root_fd()
        if root_fd is None:
            return 0
        count = 0
        try:
            for name in os.listdir(root_fd):
                if not _ATTEMPT_ID_RE.fullmatch(name):
                    continue
                try:
                    st = os.lstat(name, dir_fd=root_fd)
                except OSError:
                    continue
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                    continue
                count += 1
        except OSError:
            return 0
        finally:
            os.close(root_fd)
        return count

    def list_attempts(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        status: str | None = None,
        mode: str | None = None,
        date: str | None = None,
    ) -> dict[str, Any]:
        root_fd = self._open_root_fd()
        if root_fd is None:
            return {
                "schema": "surebet.pilot.audits.list.v1",
                "total": 0,
                "limit": limit,
                "offset": offset,
                "items": [],
            }
        items: list[dict[str, Any]] = []
        try:
            for name in os.listdir(root_fd):
                if not _ATTEMPT_ID_RE.fullmatch(name):
                    continue
                attempt_fd = _open_child_dir_nofollow(root_fd, name)
                if attempt_fd is None:
                    continue
                try:
                    summary = self._read_summary_fd(attempt_fd, name)
                finally:
                    os.close(attempt_fd)
                if summary is None:
                    continue
                if status and status != "all" and str(summary.get("status") or "") != status:
                    continue
                if mode and mode.lower() != "all" and str(summary.get("mode") or "").upper() != mode.upper():
                    continue
                if date and str(summary.get("date_bratislava") or "") != date:
                    continue
                items.append(summary)
        except OSError:
            items = []
        finally:
            os.close(root_fd)

        items.sort(
            key=lambda x: (
                _parse_timestamp(x.get("started_at")) or 0.0,
                str(x.get("attempt_id") or ""),
            ),
            reverse=True,
        )
        total = len(items)
        page = items[offset : offset + limit]
        return {
            "schema": "surebet.pilot.audits.list.v1",
            "total": total,
            "limit": limit,
            "offset": offset,
            "items": page,
        }

    def read_attempt(self, attempt_id: str) -> dict[str, Any] | None:
        aid = _validate_attempt_id(attempt_id)
        root_fd = self._open_root_fd()
        if root_fd is None:
            return None
        attempt_fd: int | None = None
        try:
            attempt_fd = _open_child_dir_nofollow(root_fd, aid)
            if attempt_fd is None:
                return None
            summary = self._read_summary_fd(attempt_fd, aid)
            if summary is None:
                return None
            screenshots = self._list_png_names_fd(attempt_fd)
            timeline: list[dict[str, Any]] = []
            truncated = False
            raw_tl = _open_regular_nofollow_at(attempt_fd, "timeline.jsonl", MAX_TIMELINE_BYTES)
        finally:
            if attempt_fd is not None:
                os.close(attempt_fd)
            os.close(root_fd)

        if raw_tl is not None:
            for idx, line in enumerate(raw_tl.splitlines(), start=1):
                stripped = line.strip()
                if not stripped:
                    continue
                if len(timeline) >= MAX_TIMELINE_STEPS:
                    truncated = True
                    break
                try:
                    row = json.loads(stripped.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    continue
                if isinstance(row, dict):
                    timeline.append(_normalize_timeline_row(aid, row, idx))
        if "step_count" not in summary:
            summary["step_count"] = len(timeline)
        summary["screenshot_count"] = len(screenshots)
        return {
            "schema": "surebet.pilot.audit.detail.v1",
            "attempt_id": aid,
            "summary": summary,
            "screenshots": screenshots,
            "timeline_truncated": truncated,
            "timeline": timeline,
        }

    def read_screenshot_bytes(self, attempt_id: str, filename: str) -> bytes | None:
        aid = _validate_attempt_id(attempt_id)
        fname = _validate_screenshot_name(filename)
        root_fd = self._open_root_fd()
        if root_fd is None:
            return None
        attempt_fd: int | None = None
        try:
            attempt_fd = _open_child_dir_nofollow(root_fd, aid)
            if attempt_fd is None:
                return None
            raw = _open_regular_nofollow_at(attempt_fd, fname, MAX_SCREENSHOT_BYTES)
        finally:
            if attempt_fd is not None:
                os.close(attempt_fd)
            os.close(root_fd)
        if raw is None or len(raw) < len(PNG_MAGIC) or not raw.startswith(PNG_MAGIC):
            return None
        return raw


class UnixSocketAuditReader:
    """Read-only `AF_UNIX` IPC audit reader for cross-user `0700` audit directories.

    Enforces strict client-side `attempt_id`/`filename` regex validation before
    IPC, secret sanitization on JSON responses, bounded replies, and strict
    base64 + PNG magic + `<= 8 MiB` verification on screenshots.
    """

    def __init__(self, socket_path: str | os.PathLike[str], *, timeout_sec: float = 15.0) -> None:
        self._path = str(socket_path)
        self._timeout = float(timeout_sec)

    def _call(
        self,
        action: str,
        params: Mapping[str, Any] | None = None,
        *,
        max_reply_bytes: int = MAX_AUDIT_IPC_JSON_BYTES,
        sanitize_response: bool = True,
    ) -> dict[str, Any]:
        if action not in _AUDIT_IPC_ACTIONS:
            raise PilotApiError(400, "invalid_request", "Nepovolená akcia audit brokera.")
        req: dict[str, Any] = {"action": action}
        if params:
            for k, v in params.items():
                if k != "action" and not _is_secret_key(str(k)):
                    req[k] = v
        wire = json.dumps(req, separators=(",", ":")).encode("utf-8") + b"\n"
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(2.0)
                client.connect(self._path)
                client.sendall(wire)
                client.settimeout(self._timeout)
                with client.makefile("rb") as reader:
                    reply = reader.readline(max_reply_bytes + 1)
        except OSError:
            raise PilotApiError(
                503,
                "audit_broker_unavailable",
                "Lokálny audit broker nie je dostupný.",
            ) from None
        if not reply or len(reply) > max_reply_bytes or not reply.endswith(b"\n"):
            raise PilotApiError(503, "audit_broker_unavailable", "Neplatná odpoveď audit brokera.")
        try:
            parsed = json.loads(reply.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise PilotApiError(503, "audit_broker_unavailable", "Neplatný JSON z audit brokera.") from None
        if not isinstance(parsed, dict):
            raise PilotApiError(503, "audit_broker_unavailable", "Neplatná štruktúra odpovede audit brokera.")
        http_status = parsed.get("http_status")
        if isinstance(http_status, int) and not isinstance(http_status, bool) and http_status not in (200, 404):
            code = str(parsed.get("error") or "audit_broker_error")
            detail = _redact_text(str(parsed.get("detail") or parsed.get("reason") or ""))[:256] or None
            raise PilotApiError(http_status if http_status in _ALLOWED_ERROR_STATUSES else 503, code, detail)
        if sanitize_response:
            return _sanitize_payload(parsed)
        return parsed

    def count_attempts(self) -> int:
        parsed = self._call("count_attempts")
        for key in ("total", "count"):
            val = parsed.get(key)
            if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                return val
        raise PilotApiError(503, "audit_broker_unavailable", "Neplatný počet auditov z brokera.")

    def list_attempts(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        status: str | None = None,
        mode: str | None = None,
        date: str | None = None,
    ) -> dict[str, Any]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= 200):
            raise PilotApiError(400, "invalid_request", "limit musí byť 1..200.")
        if isinstance(offset, bool) or not isinstance(offset, int) or not (0 <= offset <= 100_000):
            raise PilotApiError(400, "invalid_request", "offset musí byť 0..100000.")
        st_clean = status or "all"
        if st_clean not in AUDIT_STATUS_FILTERS:
            raise PilotApiError(400, "invalid_request", "Neplatný filter status.")
        mode_clean = "all" if not mode or mode.lower() == "all" else mode.upper()
        if mode is not None and mode not in AUDIT_MODE_FILTERS:
            raise PilotApiError(400, "invalid_request", "Neplatný filter mode.")
        date_clean = _validate_iso_date(date) if date is not None else None

        parsed = self._call(
            "list_attempts",
            {
                "limit": limit,
                "offset": offset,
                "status": st_clean,
                "mode": mode_clean,
                "date": date_clean,
            },
        )
        if parsed.get("ok") is False:
            detail = _redact_text(str(parsed.get("detail") or "Chyba audit brokera."))[:256]
            raise PilotApiError(503, str(parsed.get("error") or "audit_broker_error"), detail)
        raw_items = parsed.get("items")
        if not isinstance(raw_items, list):
            raise PilotApiError(503, "audit_broker_unavailable", "Neplatný zoznam auditov z brokera.")
        items: list[dict[str, Any]] = []
        for it in raw_items[:limit]:
            if not isinstance(it, Mapping):
                continue
            aid = str(it.get("attempt_id") or "")
            if not _ATTEMPT_ID_RE.fullmatch(aid):
                continue
            items.append(_normalize_attempt_summary(aid, it))
        raw_total = parsed.get("total", len(items))
        total = raw_total if isinstance(raw_total, int) and not isinstance(raw_total, bool) and raw_total >= 0 else len(items)
        return {
            "schema": "surebet.pilot.audits.list.v1",
            "total": total,
            "limit": limit,
            "offset": offset,
            "items": items,
        }

    def read_attempt(self, attempt_id: str) -> dict[str, Any] | None:
        aid = _validate_attempt_id(attempt_id)
        parsed = self._call("read_attempt", {"attempt_id": aid})
        if (
            parsed.get("http_status") == 404
            or parsed.get("found") is False
            or parsed.get("error") == "not_found"
        ):
            return None
        if parsed.get("ok") is False:
            detail = _redact_text(str(parsed.get("detail") or "Chyba audit brokera."))[:256]
            raise PilotApiError(503, str(parsed.get("error") or "audit_broker_error"), detail)
        summary_raw = parsed.get("summary")
        if not isinstance(summary_raw, Mapping):
            return None
        screenshots_raw = parsed.get("screenshots") if isinstance(parsed.get("screenshots"), list) else []
        screenshots = sorted(
            s for s in screenshots_raw if isinstance(s, str) and _SCREENSHOT_NAME_RE.fullmatch(s)
        )
        tl_raw = parsed.get("timeline") if isinstance(parsed.get("timeline"), list) else []
        timeline = [
            _normalize_timeline_row(aid, row, idx)
            for idx, row in enumerate(tl_raw[:MAX_TIMELINE_STEPS], start=1)
            if isinstance(row, Mapping)
        ]
        truncated = bool(parsed.get("timeline_truncated")) or len(tl_raw) > MAX_TIMELINE_STEPS
        summary = _normalize_attempt_summary(aid, summary_raw)
        if "step_count" not in summary:
            summary["step_count"] = len(timeline)
        summary["screenshot_count"] = len(screenshots)
        return {
            "schema": "surebet.pilot.audit.detail.v1",
            "attempt_id": aid,
            "summary": summary,
            "screenshots": screenshots,
            "timeline_truncated": truncated,
            "timeline": timeline,
        }

    def read_screenshot_bytes(self, attempt_id: str, filename: str) -> bytes | None:
        aid = _validate_attempt_id(attempt_id)
        fname = _validate_screenshot_name(filename)
        parsed = self._call(
            "read_screenshot",
            {"attempt_id": aid, "filename": fname},
            max_reply_bytes=MAX_AUDIT_IPC_SCREENSHOT_BYTES,
            sanitize_response=False,
        )
        if (
            parsed.get("http_status") == 404
            or parsed.get("found") is False
            or parsed.get("error") == "not_found"
        ):
            return None
        if parsed.get("ok") is False:
            return None
        raw_b64 = (
            parsed.get("png_base64")
            if parsed.get("png_base64") is not None
            else (
                parsed.get("data_base64")
                if parsed.get("data_base64") is not None
                else parsed.get("content_base64")
            )
        )
        max_b64_len = ((MAX_SCREENSHOT_BYTES + 2) // 3) * 4 + 16
        if not isinstance(raw_b64, str) or not raw_b64 or len(raw_b64) > max_b64_len:
            return None
        try:
            raw_bytes = base64.b64decode(raw_b64.encode("ascii"), validate=True)
        except (ValueError, UnicodeEncodeError):
            return None
        if len(raw_bytes) < len(PNG_MAGIC) or len(raw_bytes) > MAX_SCREENSHOT_BYTES or not raw_bytes.startswith(PNG_MAGIC):
            return None
        return raw_bytes


# ------------------------------------------------------------------ Request Validators


def _parse_strict_query(raw_query: str, allowed: frozenset[str]) -> dict[str, str]:
    if not raw_query:
        return {}
    if len(raw_query) > 1024:
        raise PilotApiError(400, "invalid_request", "Query reťazec je príliš dlhý.")
    try:
        pairs = parse_qsl(raw_query, strict_parsing=True, keep_blank_values=True, max_num_fields=12, errors="strict")
    except ValueError:
        raise PilotApiError(400, "invalid_request", "Neplatné query parametre.") from None
    out: dict[str, str] = {}
    for k, v in pairs:
        if k in out or k not in allowed or not v or not v.isprintable() or len(v) > 128:
            raise PilotApiError(400, "invalid_request", "Neplatné alebo duplicitné query parametre.")
        out[k] = v
    return out


def _validate_iso_date(value: str) -> str:
    m = _DATE_RE.fullmatch(value)
    if not m:
        raise PilotApiError(400, "invalid_request", "Parameter date musí mať formát YYYY-MM-DD.")
    year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if not (2020 <= year <= 2100 and 1 <= month <= 12 and 1 <= day <= calendar.monthrange(year, month)[1]):
        raise PilotApiError(400, "invalid_request", "Neplatný kalendárny dátum.")
    return value


def _validate_config_patch(payload: dict[str, Any]) -> dict[str, Any]:
    if not payload:
        raise PilotApiError(400, "invalid_request", "Požiadavka musí obsahovať aspoň jedno pole.")
    if _contains_secret_key(payload):
        raise PilotApiError(400, "secret_field_disallowed", "Citlivé polia nie sú cez API povolené.")

    keys = set(payload)
    immutable = sorted(keys & _IMMUTABLE_CAP_KEYS)
    if immutable:
        raise PilotApiError(
            400,
            "immutable_cap_field",
            "Tvrdé limity pilota nemožno meniť cez API.",
            {"fields": immutable},
        )
    unknown = sorted(keys - _CONFIG_ALLOWED_KEYS)
    if unknown:
        raise PilotApiError(400, "unknown_field", "Neznáme konfiguračné polia.", {"fields": unknown})

    out: dict[str, Any] = {}

    if "pilot_policy" in payload:
        value = payload["pilot_policy"]
        if keys != {"pilot_policy"} or type(value) is not str or value not in (PILOT_POLICY_LEGACY, PILOT_POLICY_V2):
            raise PilotApiError(400, "invalid_field", "Politiku zmeňte samostatne.", {"field": "pilot_policy"})
        return {"pilot_policy": value}
    if "mode" in payload:
        m = payload["mode"]
        if not isinstance(m, str) or m not in CONFIG_MODES:
            raise PilotApiError(400, "invalid_field", "Povolené režimy sú: off, dry_run, live.", {"field": "mode"})
        out["mode"] = m

    for bfield in (
        "live_enabled",
        "dry_run",
        "allow_unverified_pilot",
        "acknowledge_halt",
        "auto_keepalive_enabled",
        "auto_relogin_enabled",
        "active_hours_enabled",
    ):
        if bfield in payload:
            val = payload[bfield]
            if not isinstance(val, bool):
                raise PilotApiError(400, "invalid_field", f"Pole {bfield} musí byť boolean.", {"field": bfield})
            out[bfield] = val

    if "keepalive_interval_sec" in payload:
        val = payload["keepalive_interval_sec"]
        if (
            isinstance(val, bool)
            or not isinstance(val, int)
            or not (MIN_KEEPALIVE_INTERVAL_SEC <= val <= MAX_KEEPALIVE_INTERVAL_SEC)
        ):
            raise PilotApiError(
                400,
                "invalid_field",
                f"keepalive_interval_sec musí byť celé číslo ({MIN_KEEPALIVE_INTERVAL_SEC}..{MAX_KEEPALIVE_INTERVAL_SEC} s).",
                {"field": "keepalive_interval_sec"},
            )
        out["keepalive_interval_sec"] = val

    if "max_stake_eur" in payload:
        val = payload["max_stake_eur"]
        if isinstance(val, bool) or not isinstance(val, int):
            raise PilotApiError(
                400,
                "invalid_field",
                "max_stake_eur musí byť celé číslo (2..15 EUR).",
                {"field": "max_stake_eur"},
            )
        if val < MIN_STAKE_EUR:
            raise PilotApiError(
                400,
                "invalid_field",
                f"Minimálny vklad je {MIN_STAKE_EUR} EUR.",
                {"field": "max_stake_eur"},
            )
        if val > HARD_MAX_STAKE_EUR:
            raise PilotApiError(
                422,
                "cap_exceeded",
                f"Tvrdý strop pilota je {HARD_MAX_STAKE_EUR} EUR.",
                {"field": "max_stake_eur", "max_allowed": HARD_MAX_STAKE_EUR},
            )
        out["max_stake_eur"] = val

    if "acknowledge_reason" in payload:
        reason = payload["acknowledge_reason"]
        if not isinstance(reason, str) or len(reason) > 256 or not reason.isprintable():
            raise PilotApiError(
                400,
                "invalid_field",
                "acknowledge_reason musí byť tlačiteľný text do 256 znakov.",
                {"field": "acknowledge_reason"},
            )
        if out.get("acknowledge_halt") is not True:
            raise PilotApiError(
                400,
                "invalid_field",
                "acknowledge_reason vyžaduje acknowledge_halt=true.",
                {"field": "acknowledge_reason"},
            )
        out["acknowledge_reason"] = _redact_text(reason.strip())

    # Contradictory mode / boolean combinations
    mode_val = out.get("mode")
    live_val = out.get("live_enabled")
    dry_val = out.get("dry_run")
    if live_val is True and dry_val is True:
        raise PilotApiError(400, "conflicting_fields", "live_enabled a dry_run nemôžu byť súčasne true.")
    if mode_val == "live" and (live_val is False or dry_val is True):
        raise PilotApiError(400, "conflicting_fields", "mode='live' je v rozpore s live_enabled/dry_run.")
    if mode_val == "dry_run" and (live_val is True or dry_val is False):
        raise PilotApiError(400, "conflicting_fields", "mode='dry_run' je v rozpore s live_enabled/dry_run.")
    if mode_val == "off" and (live_val is True or dry_val is True):
        raise PilotApiError(400, "conflicting_fields", "mode='off' je v rozpore s live_enabled/dry_run.")

    # Force 2-step safety interlock: never clear HALTED and arm LIVE in one request
    if out.get("acknowledge_halt") is True and (mode_val == "live" or live_val is True):
        raise PilotApiError(
            400,
            "cannot_resume_and_enable_together",
            "Najprv potvrď a odomkni zastavenie (acknowledge_halt), až potom zapni živý režim.",
        )

    # Expand explicit mode -> booleans cleanly
    if mode_val == "live":
        out["live_enabled"] = True
        out["dry_run"] = False
    elif mode_val == "dry_run":
        out["live_enabled"] = False
        out["dry_run"] = True
    elif mode_val == "off":
        out["live_enabled"] = False
        out["dry_run"] = False
    elif live_val is True and "dry_run" not in out:
        out["dry_run"] = False
        out["mode"] = "live"
    elif dry_val is True and "live_enabled" not in out:
        out["live_enabled"] = False
        out["mode"] = "dry_run"

    return out


def _validate_stop_body(payload: dict[str, Any]) -> str | None:
    if _contains_secret_key(payload):
        raise PilotApiError(400, "secret_field_disallowed", "Citlivé polia nie sú cez API povolené.")
    unknown = sorted(set(payload) - _STOP_ALLOWED_KEYS)
    if unknown:
        raise PilotApiError(400, "unknown_field", "Neznáme polia.", {"fields": unknown})
    if "reason" not in payload or payload["reason"] is None:
        return None
    reason = payload["reason"]
    if not isinstance(reason, str) or len(reason) > 256 or not reason.isprintable():
        raise PilotApiError(400, "invalid_field", "reason musí byť tlačiteľný text do 256 znakov.", {"field": "reason"})
    cleaned = _redact_text(reason.strip())
    return cleaned or None


def _validate_empty_session_body(payload: dict[str, Any], *, include_fields: bool = True) -> None:
    if _contains_secret_key(payload):
        raise PilotApiError(400, "secret_field_disallowed", "Citlivé polia nie sú cez API povolené.")
    if payload:
        extra = {"fields": sorted(payload)} if include_fields else None
        raise PilotApiError(400, "unknown_field", "Tento endpoint neprijíma polia tela.", extra)


def _validate_keepalive_body(payload: dict[str, Any]) -> list[str]:
    if _contains_secret_key(payload):
        raise PilotApiError(400, "secret_field_disallowed", "Citlivé polia nie sú cez API povolené.")
    unknown = sorted(set(payload) - _KEEPALIVE_ALLOWED_KEYS)
    if unknown:
        raise PilotApiError(400, "unknown_field", "Neznáme polia.", {"fields": unknown})
    if "bookmaker" not in payload or payload["bookmaker"] is None:
        return list(ALLOWED_BOOKMAKERS)
    bm = payload["bookmaker"]
    if not isinstance(bm, str) or bm not in ALLOWED_BOOKMAKER_SET:
        raise PilotApiError(
            400,
            "invalid_bookmaker",
            "Povolené stávkovky sú výhradne FortunaSK a NikeSK.",
            {"allowed": list(ALLOWED_BOOKMAKERS)},
        )
    return [bm]


# ------------------------------------------------------------------ Route Registration


def _flat_vnc_fields(vnc_info: Mapping[str, Any] | None, *, active: bool) -> dict[str, Any]:
    if not active or not isinstance(vnc_info, Mapping):
        return {
            "vnc_port": None,
            "vnc_bind": None,
            "vnc_url": None,
            "vnc_ssh_tunnel_cmd": None,
            "vnc_idle_timeout_sec": None,
            "vnc_started_at": None,
        }
    return {
        "vnc_port": vnc_info.get("port"),
        "vnc_bind": vnc_info.get("bind"),
        "vnc_url": vnc_info.get("vnc_url"),
        "vnc_ssh_tunnel_cmd": vnc_info.get("ssh_tunnel_cmd"),
        "vnc_idle_timeout_sec": vnc_info.get("idle_timeout_sec"),
        "vnc_started_at": vnc_info.get("started_at"),
    }


def register_pilot_routes(
    routes: Any,
    pilot_service: Any,
    operator_origin: str,
    auth_file: str | os.PathLike[str],
    *,
    session_bridge: Any = None,
    session_keeper: Any = None,
    session_lock: threading.Lock | None = None,
    audit_reader: Any = None,
    audit_root: str | os.PathLike[str] | None = None,
    telegram_notifier: Any = None,
    exec_client: Any = None,
    dispatcher_running: Callable[[], bool] | None = None,
    search_running: Callable[[], bool] | None = None,
    session_max_age_sec: float = DEFAULT_SESSION_CHECK_MAX_AGE_SEC,
    clock: Callable[[], float] = time.time,
) -> None:
    """Register all `/api/pilot/*` authenticated endpoints on `RouteRegistry`.

    `dispatcher_running` and `search_running` are optional fail-closed probes
    wired by the caller (``__main__``): they must return ``True`` only while
    the automatic arb dispatcher thread and ``ArbSearch`` worker really run.
    Missing callback, non-``True`` result or an exception never count as
    running, so the status UI cannot show a successful automation run that is
    not really happening.
    """
    if pilot_service is None:
        raise ValueError("pilot_service je povinný")
    origin = validate_operator_origin(operator_origin)
    netloc = origin.split("://", 1)[1]
    auth_path = Path(auth_file)
    bridge = session_bridge if session_bridge is not None else UnconfiguredSessionBridge()
    if audit_reader is not None:
        audits = audit_reader
    elif audit_root is not None:
        audits = FilesystemAuditReader(audit_root)
    else:
        audits = None

    session_lock = session_lock if session_lock is not None else threading.Lock()
    store = getattr(pilot_service, "store", pilot_service)

    def _access_stopped(bookmaker: str) -> bool:
        return account_access_stopped(bookmaker, getattr(session_keeper, "access_stopped", None),
                                      getattr(bridge, "access_stopped", None))

    @contextmanager
    def _manual_session(action: str, bookmaker: str):
        # The keeper shares this process lock. Only the store can exclude an engine reservation.
        if not session_lock.acquire(blocking=action == "login-stop"):
            raise PilotApiError(409, "execution_in_progress", "Prebieha iná akcia relácie.")
        try:
            with ExitStack() as reservation:
                owner = None
                if action == "login-stop":
                    reservation.enter_context(store.session_io())
                else:
                    try:
                        owner = reservation.enter_context(store.session_action())
                    except PilotConflictError as exc:
                        active = exc.extra.get("active_bookmaker")
                        if action == "login-start" and exc.code == "vnc_login_active" and active != bookmaker:
                            raise PilotApiError(
                                409, "vnc_session_already_active",
                                f"VNC prihlásenie už beží pre {active}. Najprv ho ukonči.",
                                extra={"active_bookmaker": active},
                            ) from exc
                        raise
                    if not isinstance(owner, str) or not owner:
                        raise PilotApiError(503, "unavailable", "Rezervácia relácie nebola potvrdená.")
                # Release before rendering status so the response doesn't report its own busy flag.
                yield owner, reservation.close
        finally:
            session_lock.release()

    vnc_cache_lock = threading.Lock()
    active_vnc_cache: dict[str, dict[str, Any]] = {}
    # No route-side session state: successful PilotStore persistence is required
    # for every canonical session book, and failures fail closed.
    exec_health_cache: dict[str, Any] = {"ts": 0.0, "data": None}
    warm_sync_debounce: dict[str, Any] = {"ts": 0.0}

    def _invalidate_exec_health_cache() -> None:
        exec_health_cache["ts"] = 0.0
        exec_health_cache["data"] = None

    def _get_exec_broker_health() -> dict[str, Any] | None:
        if exec_client is None:
            return None
        now_m = time.monotonic()
        cached = exec_health_cache.get("data")
        if cached is not None and (now_m - float(exec_health_cache.get("ts", 0.0))) < 4.0:
            return cached
        fn = getattr(exec_client, "health", None)
        if not callable(fn):
            return None
        try:
            res = fn(timeout_sec=1.0)
            if isinstance(res, Mapping):
                snap = {
                    "ok": res.get("ok") is True,
                    "exec_broker_live_allowed": res.get("exec_broker_live_allowed") is True,
                    "pilot_live_pairs": res.get("pilot_live_pairs") if res.get("halted") is False else [],
                    # Broker starts with halted=True until a PilotStore sync
                    # (warm_sync with halted=False and a newer halted_read_at)
                    # arrives. This is a transient connection wait, NOT a pilot
                    # HALT; it is only surfaced in the status, never written back.
                    "halted": bool(res.get("halted")),
                    "cpu_psi_avg10": _finite_float(res.get("cpu_psi_avg10")),
                    "mem_avail_gib": _finite_float(res.get("mem_avail_gib")),
                    "warm_pool": res.get("warm_pool") if isinstance(res.get("warm_pool"), Mapping) else None,
                }
                exec_health_cache["ts"] = now_m
                exec_health_cache["data"] = snap
                return snap
        except Exception:
            pass
        snap = {
            "ok": False,
            "exec_broker_live_allowed": False,
            "halted": False,
            "cpu_psi_avg10": None,
            "mem_avail_gib": None,
            "warm_pool": None,
        }
        exec_health_cache["ts"] = now_m
        exec_health_cache["data"] = snap
        return snap

    def _dispatcher_running_safe() -> bool:
        # Fail closed: no callback, a non-True result or any exception means
        # the automatic dispatcher is NOT running. Never assume functionality.
        if dispatcher_running is None:
            return False
        try:
            return dispatcher_running() is True
        except Exception:
            return False

    def _search_running_safe() -> bool:
        # Fail closed: no callback, a non-True result or any exception means
        # ArbSearch is NOT running. Never assume functionality.
        if search_running is None:
            return False
        try:
            return search_running() is True
        except Exception:
            return False

    def _sync_warm_pool_async(
        status_dict: Mapping[str, Any],
        *,
        force: bool = False,
        clear_holdoff: bool = False,
    ) -> None:
        if exec_client is None:
            return
        sync_fn = getattr(exec_client, "warm_sync", None)
        if not callable(sync_fn):
            return
        now_m = time.monotonic()
        if not force and (now_m - float(warm_sync_debounce.get("ts", 0.0))) < 5.0:
            return
        warm_sync_debounce["ts"] = now_m
        desired, reason = compute_desired_warm(status_dict)

        def _run() -> None:
            try:
                read_at = time.monotonic()  # Before the read: the broker orders halt states by it.
                status_snap = store.build_status(now_ts=float(clock()))
                # A GET can have captured its snapshot before the action, then waited on broker health.
                if desired and not compute_desired_warm(status_snap)[0]:
                    return
                sessions_map = status_snap.get("sessions") if isinstance(status_snap.get("sessions"), Mapping) else {}
                logged_in_bks = [
                    bk
                    for bk in SESSION_BOOKMAKERS
                    if isinstance(sessions_map.get(bk), Mapping) and sessions_map[bk].get("logged_in") is True
                    and not sessions_map[bk].get("auto_login_hold") and not _access_stopped(bk)
                ]
                halted_now = bool(status_snap.get("halted")) or bool(store.get_config().halted)
                if clear_holdoff:
                    try:
                        sync_fn(desired, reason=reason, blocking=False, clear_holdoff=True, logged_in_bookmakers=logged_in_bks, halted=halted_now, halted_read_at=read_at)
                    except TypeError:
                        try:
                            sync_fn(desired, reason=reason, blocking=False, clear_holdoff=True, logged_in_bookmakers=logged_in_bks)
                        except TypeError:
                            try:
                                sync_fn(desired, reason=reason, blocking=False, clear_holdoff=True)
                            except TypeError:
                                sync_fn(desired, reason=reason, blocking=False)
                else:
                    try:
                        sync_fn(desired, reason=reason, blocking=False, logged_in_bookmakers=logged_in_bks, halted=halted_now, halted_read_at=read_at)
                    except TypeError:
                        try:
                            sync_fn(desired, reason=reason, blocking=False, logged_in_bookmakers=logged_in_bks)
                        except TypeError:
                            sync_fn(desired, reason=reason, blocking=False)
                _invalidate_exec_health_cache()
            except Exception:
                pass

        threading.Thread(target=_run, name="pilot-routes-warm-sync", daemon=True).start()

    def _teardown_warm_before_session_action(reason: str) -> None:
        """A third browser does not fit the slice, even for a non-pair profile."""
        if exec_client is None:
            return
        try:
            res = exec_client.warm_teardown(bookmaker=None, reason=reason, holdoff_sec=45.0, timeout_sec=25.0)
        except Exception as exc:
            code = str(getattr(exc, "code", "") or "")
            if code == "single_flight_busy" or getattr(exc, "http_status", None) == 409:
                raise PilotApiError(
                    409,
                    "execution_in_progress",
                    "Aktívny pokus práve beží v exec-brokeri — akciu relácie nemožno spustiť.",
                ) from exc
            raise PilotApiError(
                503,
                "warm_teardown_failed",
                "Nepodarilo sa bezpečne ukončiť predhriaty prehliadač pred akciou relácie (fail-closed).",
            ) from exc
        finally:
            _invalidate_exec_health_cache()
        if isinstance(res, Mapping):
            if res.get("error") == "single_flight_busy" or res.get("http_status") == 409:
                raise PilotApiError(
                    409, "execution_in_progress",
                    "Aktívny pokus práve beží v exec-brokeri — akciu relácie nemožno spustiť.",
                )
            torn = res.get("torn_down")
            torn_ok = (
                res.get("ok") is True
                and isinstance(torn, list)
                and all(isinstance(bk, str) and bk in WARM_POOL_BOOKMAKER_SET for bk in torn)
                and len(torn) == len(set(torn))
                and all(bk in torn for bk in ALLOWED_BOOKMAKERS)
            )
            if torn_ok:
                if "warm_pool" not in res:
                    return
                pool = res["warm_pool"]
                slots = pool.get("browsers") if isinstance(pool, Mapping) else None
                if (
                    isinstance(slots, Mapping)
                    and pool.get("state") == "off"
                    and pool.get("desired_warm") is False
                    and all(isinstance(slots.get(bk), Mapping) and slots[bk].get("state") == "off" for bk in torn)
                    and all(
                        isinstance(slots.get(bk), Mapping) and slots[bk].get("state") == "off"
                        for bk in slots
                        if bk in WARM_POOL_BOOKMAKER_SET
                    )
                ):
                    return
        raise PilotApiError(
            503, "warm_teardown_failed",
            "Exec-broker nepotvrdil bezpečné ukončenie všetkých predhriatych prehliadačov.",
        )

    def _service_handles_telegram() -> bool:
        """Return True iff `pilot_service` itself dispatches urgent Telegram STOP alerts."""
        if not callable(getattr(pilot_service, "emergency_stop", None)):
            return False
        svc_tg = getattr(pilot_service, "telegram", None)
        if svc_tg is None:
            svc_tg = getattr(pilot_service, "telegram_notifier", None)
        if svc_tg is None:
            return False
        if svc_tg is telegram_notifier:
            return True
        if type(svc_tg).__name__ == "NullPilotTelegramNotifier":
            return False
        return callable(getattr(svc_tg, "notify_anomaly_stop", None)) and bool(getattr(svc_tg, "enabled", True))

    def _safe_notify_stop(
        anomaly_kind: str,
        reason: str,
        *,
        bookmaker: str | None = None,
    ) -> None:
        """Fire urgent STOP alert via `telegram_notifier` when `pilot_service` does not already send one."""
        if telegram_notifier is None or _service_handles_telegram():
            return
        fn = getattr(telegram_notifier, "notify_anomaly_stop", None)
        if not callable(fn):
            return
        try:
            kwargs: dict[str, Any] = {}
            if bookmaker is not None:
                kwargs["bookmaker"] = bookmaker
            fn(
                anomaly_kind=str(anomaly_kind).strip().upper() or "OPERATOR_EMERGENCY_STOP",
                reason=_redact_text(str(reason or ""))[:256] or "Manuálny STOP operátorom",
                **kwargs,
            )
        except Exception as exc:
            log.warning("pilot telegram notify error %s", type(exc).__name__)

    def _authorize_for(headers: Any) -> Callable[[], None]:
        def _authorize() -> None:
            if not _is_authorized(headers, netloc, origin, auth_path, post=True):
                log.warning("pilot POST auth denied")
                raise PilotApiError(403, "forbidden")

        return _authorize

    def _audit_count() -> int | None:
        if audits is None:
            return None
        cnt_fn = getattr(audits, "count_attempts", None)
        if callable(cnt_fn):
            try:
                val = cnt_fn()
                return int(val) if isinstance(val, int) and not isinstance(val, bool) and val >= 0 else None
            except Exception:
                return None
        list_fn = getattr(audits, "list_attempts", None)
        if callable(list_fn):
            try:
                res = list_fn(limit=1, offset=0)
                if isinstance(res, Mapping) and isinstance(res.get("total"), int):
                    return int(res["total"])
            except Exception:
                return None
        return None

    def _automation_status(
        status: Mapping[str, Any],
        *,
        broker_block: str | None = None,
    ) -> dict[str, Any]:
        """Real readiness of the automatic dispatcher, fail closed.

        Distinguishes a merely SAVED mode (``dry_run``/``live`` persisted in
        config) from automation that is actually prepared to run. Reuses the
        exec-broker health already fetched for this status (no extra I/O) and
        honors HALT, effective mode, dispatcher liveness, broker resource/close
        blocks and ArbSearch liveness.

        ``health.halted=True`` from a reachable broker while the PilotStore is
        NOT halted means the broker started halted and is still waiting for its
        first store sync — a temporary connection wait ("connecting"), never a
        pilot HALT. Missing dispatcher or broker/search blocks take priority
        over "connecting". This read-only status path never writes to the DB.
        """
        disp_running = _dispatcher_running_safe()
        srch_running = _search_running_safe()
        exec_available = bool(status.get("exec_broker_configured")) and bool(status.get("exec_broker_ok"))
        broker_halted = bool(status.get("exec_broker_halted"))
        mode = _enum_str(status.get("mode")).strip().lower()
        halted = bool(status.get("halted"))
        saved = "DRY-RUN" if mode == "dry_run" else "LIVE"
        if halted or mode == "halted":
            state, reason, label = "halted", "halted", "Automatika zastavená chybou"
        elif mode not in ("dry_run", "live"):
            state, reason, label = "off", "mode_off", "Automatika vypnutá"
        elif not disp_running:
            state, reason = "saved_not_running", "dispatcher_not_running"
            label = f"{saved} iba uložený — automatika nebeží"
        elif not exec_available:
            state, reason = "saved_not_running", "exec_unavailable"
            label = f"{saved} iba uložený — automatika nebeží"
        elif broker_block == _CLOSE_UNCONFIRMED_REASON:
            state, reason = "saved_not_running", _CLOSE_UNCONFIRMED_REASON
            label = f"{saved} iba uložený — ukončenie prehliadača nie je potvrdené"
        elif broker_block == "cpu_psi_guard":
            state, reason = "saved_not_running", "cpu_psi_guard"
            label = f"{saved} iba uložený — ochrana zaťaženia CPU"
        elif broker_block == "mem_guard":
            state, reason = "saved_not_running", "mem_guard"
            label = f"{saved} iba uložený — ochrana dostupnej pamäte RAM"
        elif not srch_running:
            state, reason = "saved_not_running", "search_stopped"
            label = f"{saved} iba uložený — vyhľadávanie arbitráží nebeží"
        elif broker_halted:
            # Reachable broker that has not yet been synced from the PilotStore
            # (it boots with halted=True). Temporary wait for connection — do not
            # confuse it with a pilot HALT and never persist it.
            state, reason, label = "connecting", "broker_sync_pending", "Čaká sa na pripojenie exekúcie"
        elif mode == "live" and not (
            bool(status.get("exec_broker_live_allowed")) and bool(status.get("can_enable_live"))
        ):
            state, reason = "saved_not_running", "live_blocked"
            label = "LIVE iba uložený — automatika nebeží"
        else:
            state, reason = "ready", None
            label = "DRY-RUN pripravený" if mode == "dry_run" else "LIVE pripravený"
        return {
            "dispatcher_running": disp_running,
            "search_running": srch_running,
            "exec_available": exec_available,
            "broker_halted": broker_halted,
            "ready": state == "ready",
            "state": state,
            "reason": reason,
            "label_sk": label,
        }

    def _format_status(raw: Mapping[str, Any]) -> dict[str, Any]:
        store = getattr(pilot_service, 'store', None)
        eb_health = _get_exec_broker_health()
        if raw.get("pilot_policy") == PILOT_POLICY_V2:
            ready = getattr(pilot_service, "pilot_ready_pairs", None)
            pairs = ready(eb_health) if callable(ready) else ()
            raw = dict(raw, pilot_live_pairs=[list(pair) for pair in pairs])
        policy = None
        if hasattr(store, 'live_policy'):
            policy = store.live_policy()
            raw = dict(raw, enabled_books=[b for b,v in policy['books'].items() if v['enabled']])
            if hasattr(pilot_service, 'ledger_blockers'):
                raw['enable_live_blockers'] = list(raw.get('enable_live_blockers', [])) + pilot_service.ledger_blockers()
        status = _normalize_status_response(
            raw,
            audit_count=_audit_count(),
            session_max_age_sec=session_max_age_sec,
            now_ts=float(clock()),
            access_check=_access_stopped,
        )
        if policy:
            if status["pilot_policy"] == PILOT_POLICY_V2:
                # Project the hard ceilings without overwriting the stored legacy policy.
                policy = copy.deepcopy(policy)
                for limits in policy["books"].values():
                    limits["daily"] = min(limits["daily"], PILOT_V2_LIMITS.daily_tickets)
                    limits["max_eur"] = min(limits["max_eur"], PILOT_V2_LIMITS.total_cents // 100)
            status['live_policy'] = policy
            status['enabled_books'] = raw['enabled_books']
            status.pop('daily_limit', None)
        raw_sessions = raw.get("sessions") if isinstance(raw.get("sessions"), Mapping) else {}
        with vnc_cache_lock:
            for bk in SESSION_BOOKMAKERS:
                sess = status["sessions"][bk]
                if sess["access_stopped"] and not sess["login_active"]:
                    sess.update(status="needs_attention", status_label_sk="Prístup pozastavený",
                                logged_in=False, needs_attention=True, attention_reason="access_stop",
                                balance_minor=None, balance_eur=None, balance_display=None,
                                auto_login_hold=True, manual_vnc_required=False)
                if not sess["login_active"]:
                    active_vnc_cache.pop(bk, None)
                    continue
                cached = active_vnc_cache.get(bk)
                if cached is None:
                    continue
                raw_bk = raw_sessions.get(bk) if isinstance(raw_sessions.get(bk), Mapping) else {}
                raw_vnc_map = raw_bk.get("vnc") if isinstance(raw_bk.get("vnc"), Mapping) else {}
                explicit_non_default = (
                    raw_bk.get("vnc_port") is not None
                    or raw_bk.get("vnc_ssh_tunnel_cmd") is not None
                    or raw_bk.get("vnc_idle_timeout_sec") is not None
                    or (
                        raw_vnc_map
                        and (
                            raw_vnc_map.get("port") not in (None, DEFAULT_VNC_PORT)
                            or raw_vnc_map.get("idle_timeout_sec") not in (None, DEFAULT_VNC_IDLE_TIMEOUT_SEC)
                            or (
                                isinstance(raw_vnc_map.get("ssh_tunnel_cmd"), str)
                                and raw_vnc_map["ssh_tunnel_cmd"]
                                != f"ssh -N -L 127.0.0.1:{DEFAULT_VNC_PORT}:127.0.0.1:{DEFAULT_VNC_PORT} {DEFAULT_SSH_TARGET}"
                            )
                        )
                    )
                )
                if not explicit_non_default:
                    cur_started = sess["vnc"].get("started_at")
                    cached_started = cached.get("started_at")
                    if cur_started is None or cached_started == cur_started:
                        sess["vnc"] = copy.deepcopy(cached)
                    else:
                        active_vnc_cache.pop(bk, None)
        desired_warm, desired_reason = compute_desired_warm(status)
        broker_block: str | None = None
        if eb_health is not None:
            status["exec_broker_configured"] = True
            status["exec_broker_ok"] = bool(eb_health.get("ok"))
            status["exec_broker_live_allowed"] = bool(eb_health.get("exec_broker_live_allowed"))
            # Broker-side halt flag (boots halted until the first PilotStore sync).
            # Read-only surface for the UI; never latched into the PilotStore here.
            status["exec_broker_halted"] = bool(eb_health.get("halted"))
            raw_wp = eb_health.get("warm_pool") if isinstance(eb_health.get("warm_pool"), Mapping) else None
            broker_reason = str(raw_wp.get("reason") or "").strip() if isinstance(raw_wp, Mapping) else ""
            close_unconfirmed = status["exec_broker_ok"] and _warm_pool_close_unconfirmed(raw_wp)
            broker_block = _broker_resource_block_reason(eb_health, raw_wp) if status["exec_broker_ok"] else None
            if not status["exec_broker_ok"]:
                eff_wp_reason = "exec_broker_unavailable"
            elif close_unconfirmed:
                eff_wp_reason = _CLOSE_UNCONFIRMED_REASON
            elif broker_reason in ("cpu_psi_guard", "mem_guard", "teardown_requested"):
                eff_wp_reason = broker_reason
            else:
                eff_wp_reason = desired_reason
            status["warm_pool"] = normalize_warm_pool(
                raw_wp,
                desired_warm=desired_warm,
                reason=eff_wp_reason,
            )
            if close_unconfirmed:
                status["warm_pool"]["state"] = "degraded"
            if status["exec_broker_ok"] and raw_wp is not None and not close_unconfirmed:
                if bool(raw_wp.get("desired_warm", False)) != desired_warm:
                    _sync_warm_pool_async(status, force=False)
            if close_unconfirmed:
                if _CLOSE_UNCONFIRMED_REASON not in status["enable_live_blockers"]:
                    status["enable_live_blockers"].append(_CLOSE_UNCONFIRMED_REASON)
                status["can_enable_live"] = False
            if not status["exec_broker_ok"]:
                if "exec_broker_unavailable" not in status["enable_live_blockers"]:
                    status["enable_live_blockers"].append("exec_broker_unavailable")
                status["can_enable_live"] = False
            elif not status["exec_broker_live_allowed"]:
                if "exec_broker_live_disabled" not in status["enable_live_blockers"]:
                    status["enable_live_blockers"].append("exec_broker_live_disabled")
                status["can_enable_live"] = False
        else:
            status["exec_broker_configured"] = False
            status["exec_broker_halted"] = False
            if desired_warm:
                status["warm_pool"] = normalize_warm_pool(
                    None,
                    desired_warm=False,
                    reason="exec_broker_not_configured",
                )
        status["automation"] = _automation_status(status, broker_block=broker_block)
        return status

    def _store_session_state(bookmaker: str, snapshot: Mapping[str, Any], *, owner: str | None = None,
                             observation: _SyncRead | None = None) -> None:
        state = copy.deepcopy(dict(snapshot))
        if owner is not None:
            pilot_service.update_session_state(bookmaker, state, session_action_owner=owner)
        elif observation is not None:
            pilot_service.update_session_state(bookmaker, state, observation=observation)
        else:
            pilot_service.update_session_state(bookmaker, state)

    def _read_status() -> dict[str, Any]:
        get_fn = getattr(pilot_service, "get_status", None)
        if callable(get_fn):
            raw = get_fn()
        else:
            build_fn = getattr(pilot_service, "build_status", None)
            if not callable(build_fn):
                raise PilotApiError(503, "unavailable", "Stav pilota nie je dostupný.")
            raw = build_fn()
        if not isinstance(raw, Mapping):
            raise PilotApiError(503, "unavailable", "Stav pilota nie je dostupný.")
        return _format_status(raw)

    def _proxy_status(action, data):
        if exec_client is None:
            raise PilotApiError(503, 'unavailable')
        if action in ('save', 'recycle'):
            affected = data.get('affected')
            if not isinstance(affected, list) or not all(isinstance(b, str) for b in affected):
                raise PilotApiError(400, 'invalid_request')
            if any(_access_stopped(b) for b in [data.get('book'), *affected]):
                raise PilotApiError(409, 'access_stop', 'Prístup k relácii je pozastavený.')
        if action != 'status':
            data['blocked'] = [b for b in SESSION_BOOKMAKERS if (s := store.get_session(b)).needs_attention
                               or s.manual_vnc_required or s.login_active or _access_stopped(b)]
        response = exec_client.call({'op': 'chrome_proxy', 'action': action, 'data': data}, timeout_sec=280)
        if not response.get('ok'):
            code = response.get('error')
            if isinstance(code, str) and code in PROBE_ERRORS:
                raise PilotApiError(409, code, PROBE_ERRORS[code])
            raise PilotApiError(409, 'proxy_refused', 'Operácia odmietnutá. Skontroluj stav slotu a revíziu.')
        # Only the broker sees the decrypted route. Join slot liveness with persisted session gates.
        for book, row in response['routes'].items():
            session = store.get_session(book)
            if _access_stopped(book):
                reason = 'access_stop'
            elif session.manual_vnc_required or session.needs_attention:
                reason = session.attention_reason
                reason = reason if reason in ('challenge_2fa','captcha','waf','transport_error','access_denied') else 'needs_attention'
            elif session.login_active or not session.logged_in:
                reason = 'logged_out'
            elif (not session.checked_at or session.checked_at <= row['observed_after']
                  or not 0 <= clock() - session.checked_at <= session_max_age_sec):
                reason = 'stale_session'
            else:
                reason = ''
            row['session'] = reason or 'logged_in'
            row['ready'] = not reason and row['slot'] == 'ready' and not row['stopped']
        return response

    def _proxy(action, data):
        return _json_reply(200, _proxy_status(action, data))

    def _handle_get(path: str, raw_query: str, q: dict[str, str], headers: Any):
        # 1) Auth ALWAYS runs first (uniform 403 on any /api/pilot/* path).
        if not _is_authorized(headers, netloc, origin, auth_path, post=False):
            log.warning("pilot GET auth denied")
            return _forbidden_reply()

        try:
            if _has_unsafe_path_chars(path):
                return _json_reply(400, {"error": "invalid_request", "detail": "Neplatná cesta."})

            if path == f'{PREFIX}/chrome-proxy' and not raw_query and not q:
                return _proxy('status', {})

            # GET /api/pilot/status
            if path == f"{PREFIX}/status":
                if raw_query or q:
                    return _json_reply(400, {"error": "invalid_request", "detail": "Tento endpoint neprijíma parametre."})
                status = _read_status()
                return _json_reply(200, status)

            if path == f"{PREFIX}/analytics":
                try:
                    window = analytics_overview.window_from_query(raw_query)
                except ValueError:
                    raise PilotApiError(400, "invalid_query") from None
                return _json_reply(200, analytics_overview.automation(
                    getattr(store, "db_path", None), window, float(clock())))

            if path == f'{PREFIX}/history':
                params = _parse_strict_query(raw_query, frozenset(('bookmaker','match','reason','status','offset','include_revalidations')))
                if not re.fullmatch(r'[0-9]{1,9}', params.get('offset','0')) or any(len(v)>128 for v in params.values()):
                    raise PilotApiError(400, 'invalid_query')
                if params.get("include_revalidations", "0") not in ("0", "1"):
                    raise PilotApiError(400, 'invalid_query')
                params["include_revalidations"] = params.get("include_revalidations") == "1"
                return _json_reply(200, pilot_service.store.history(**params))

            # GET /api/pilot/attempts: classified history with summary metrics
            if path == f"{PREFIX}/attempts":
                params = _parse_strict_query(raw_query, frozenset(("limit", "offset", "category", "bookmaker", "hours")))
                bounds = {"limit": (50, 1, 200), "offset": (0, 0, 100_000), "hours": (0, 0, 24 * 366)}
                nums = {}
                for key, (default, low, high) in bounds.items():
                    raw_num = params.get(key, str(default))
                    if not re.fullmatch(r"[0-9]{1,6}", raw_num) or not low <= int(raw_num) <= high:
                        raise PilotApiError(400, "invalid_request", f"Neplatný parameter {key}.")
                    nums[key] = int(raw_num)
                category, bookmaker = params.get("category"), params.get("bookmaker")
                if category is not None and category not in OUTCOME_CATEGORIES:
                    raise PilotApiError(400, "invalid_request", "Neplatný filter category.")
                if bookmaker is not None and bookmaker not in SESSION_BOOKMAKERS_SET:
                    raise PilotApiError(400, "invalid_request", "Neplatný filter bookmaker.")
                overview = getattr(store, "attempts_overview", None)
                if not callable(overview):
                    raise PilotApiError(503, "unavailable", "História pokusov nie je dostupná.")
                res = overview(limit=nums["limit"], offset=nums["offset"], category=category, bookmaker=bookmaker,
                               since=float(clock()) - nums["hours"] * 3600 if nums["hours"] else None)
                for item in res["items"]:
                    item["latency_waterfall"] = sanitize_latency_waterfall(item["latency_waterfall"])
                return _json_reply(200, {
                    "schema": "surebet.pilot.attempts.list.v1", "limit": nums["limit"], "offset": nums["offset"],
                    "categories": OUTCOME_CATEGORIES, **_sanitize_payload(res),
                })

            # GET /api/pilot/audits
            if path == f"{PREFIX}/audits":
                params = _parse_strict_query(raw_query, frozenset(("limit", "offset", "status", "mode", "date")))
                limit = 50
                offset = 0
                if "limit" in params:
                    if not re.fullmatch(r"[0-9]{1,4}", params["limit"]):
                        raise PilotApiError(400, "invalid_request", "Neplatný parameter limit.")
                    limit = int(params["limit"])
                    if not (1 <= limit <= 200):
                        raise PilotApiError(400, "invalid_request", "limit musí byť 1..200.")
                if "offset" in params:
                    if not re.fullmatch(r"[0-9]{1,7}", params["offset"]):
                        raise PilotApiError(400, "invalid_request", "Neplatný parameter offset.")
                    offset = int(params["offset"])
                    if not (0 <= offset <= 100_000):
                        raise PilotApiError(400, "invalid_request", "offset musí byť 0..100000.")
                st_filter = params.get("status")
                if st_filter is not None and st_filter not in AUDIT_STATUS_FILTERS:
                    raise PilotApiError(400, "invalid_request", "Neplatný filter status.")
                mode_filter = params.get("mode")
                if mode_filter is not None and mode_filter not in AUDIT_MODE_FILTERS:
                    raise PilotApiError(400, "invalid_request", "Neplatný filter mode.")
                mode_norm = "all" if not mode_filter or mode_filter.lower() == "all" else mode_filter.upper()
                date_filter = _validate_iso_date(params["date"]) if "date" in params else None

                if audits is None:
                    return _json_reply(
                        200,
                        {
                            "schema": "surebet.pilot.audits.list.v1",
                            "total": 0,
                            "limit": limit,
                            "offset": offset,
                            "items": [],
                        },
                    )
                res = audits.list_attempts(
                    limit=limit,
                    offset=offset,
                    status=st_filter or "all",
                    mode=mode_norm,
                    date=date_filter,
                )
                if not isinstance(res, Mapping):
                    raise PilotApiError(503, "unavailable")
                items = [
                    _normalize_attempt_summary(str(it.get("attempt_id") or ""), it)
                    for it in (res.get("items") or [])
                    if isinstance(it, Mapping)
                ]
                return _json_reply(
                    200,
                    {
                        "schema": "surebet.pilot.audits.list.v1",
                        "total": int(res.get("total", len(items))),
                        "limit": limit,
                        "offset": offset,
                        "items": items,
                    },
                )

            # GET /api/pilot/audits/{attempt_id}[/screenshot/{filename}]
            if path.startswith(f"{PREFIX}/audits/"):
                if raw_query or q:
                    return _json_reply(400, {"error": "invalid_request", "detail": "Tento endpoint neprijíma parametre."})
                rest = path[len(f"{PREFIX}/audits/") :]
                parts = rest.split("/")
                if len(parts) == 1:
                    attempt_id = _validate_attempt_id(parts[0])
                    if audits is None:
                        return _json_reply(404, {"error": "not_found"})
                    detail = audits.read_attempt(attempt_id)
                    if detail is None:
                        return _json_reply(404, {"error": "not_found"})
                    if not isinstance(detail, Mapping):
                        raise PilotApiError(503, "unavailable")
                    summary_raw = detail.get("summary") if isinstance(detail.get("summary"), Mapping) else {}
                    screenshots_raw = detail.get("screenshots") if isinstance(detail.get("screenshots"), list) else []
                    screenshots = sorted(
                        s for s in screenshots_raw if isinstance(s, str) and _SCREENSHOT_NAME_RE.fullmatch(s)
                    )
                    tl_raw = detail.get("timeline") if isinstance(detail.get("timeline"), list) else []
                    timeline = [
                        _normalize_timeline_row(attempt_id, row, idx)
                        for idx, row in enumerate(tl_raw[:MAX_TIMELINE_STEPS], start=1)
                        if isinstance(row, Mapping)
                    ]
                    truncated = bool(detail.get("timeline_truncated")) or len(tl_raw) > MAX_TIMELINE_STEPS
                    return _json_reply(
                        200,
                        {
                            "schema": "surebet.pilot.audit.detail.v1",
                            "attempt_id": attempt_id,
                            "summary": _normalize_attempt_summary(attempt_id, summary_raw),
                            "screenshots": screenshots,
                            "timeline_truncated": truncated,
                            "timeline": timeline,
                        },
                    )
                if len(parts) == 3 and parts[1] == "screenshot":
                    attempt_id = _validate_attempt_id(parts[0])
                    filename = _validate_screenshot_name(parts[2])
                    if audits is None:
                        return _json_reply(404, {"error": "not_found"})
                    read_fn = getattr(audits, "read_screenshot_bytes", None)
                    if callable(read_fn):
                        png_bytes = read_fn(attempt_id, filename)
                    else:
                        resolve_fn = getattr(audits, "resolve_screenshot_path", None)
                        if not callable(resolve_fn):
                            return _json_reply(404, {"error": "not_found"})
                        resolved_path = resolve_fn(attempt_id, filename)
                        if resolved_path is not None:
                            rp = Path(resolved_path)
                            try:
                                rst = os.lstat(str(rp))
                                png_bytes = (
                                    _open_regular_nofollow(rp, MAX_SCREENSHOT_BYTES)
                                    if (not stat.S_ISLNK(rst.st_mode) and stat.S_ISREG(rst.st_mode))
                                    else None
                                )
                            except OSError:
                                png_bytes = None
                        else:
                            png_bytes = None
                    if (
                        not isinstance(png_bytes, (bytes, bytearray))
                        or len(png_bytes) < len(PNG_MAGIC)
                        or len(png_bytes) > MAX_SCREENSHOT_BYTES
                        or not bytes(png_bytes).startswith(PNG_MAGIC)
                    ):
                        return _json_reply(404, {"error": "not_found"})
                    hdrs = {
                        "Referrer-Policy": "no-referrer",
                        "Content-Disposition": f'inline; filename="{filename}"',
                    }
                    return 200, bytes(png_bytes), "image/png", hdrs
                return _json_reply(400, {"error": "invalid_request", "detail": "Neplatná cesta auditu."})

            return _json_reply(404, {"error": "not_found"})
        except Exception as exc:
            safe_seg = (
                "status"
                if path == f"{PREFIX}/status"
                else ("audits" if path == f"{PREFIX}/audits" or path.startswith(f"{PREFIX}/audits/") else "other")
            )
            log.warning("pilot GET %s error %s", safe_seg, type(exc).__name__)
            return _error_from_exc(exc)

    def _preflight_post(path: str, raw_query: str, q: dict[str, str], headers: Any):
        # 1) Auth ALWAYS runs first (uniform 403 before header/query/path validation).
        if not _is_authorized(headers, netloc, origin, auth_path, post=True):
            log.warning("pilot POST auth denied")
            return _forbidden_reply()
        if raw_query or q:
            return _json_reply(400, {"error": "invalid_request", "detail": "Query parametre nie sú povolené."})
        if _header_values(headers, "Transfer-Encoding"):
            return _json_reply(400, {"error": "invalid_request", "detail": "Transfer-Encoding nie je povolený."})
        cts = _header_values(headers, "Content-Type")
        if len(cts) != 1 or cts[0].split(";", 1)[0].strip().lower() != "application/json":
            return _json_reply(400, {"error": "invalid_request", "detail": "Vyžaduje Content-Type: application/json."})
        cls = _header_values(headers, "Content-Length")
        if len(cls) != 1:
            return _json_reply(400, {"error": "invalid_request", "detail": "Chýba alebo duplicitná Content-Length."})
        raw_cl = cls[0].strip()
        if not re.fullmatch(r"[0-9]{1,12}", raw_cl):
            return _json_reply(400, {"error": "invalid_request"})
        cl_val = int(raw_cl)
        max_len = (
            MAX_SESSION_POST_BYTES
            if (path.startswith(f"{PREFIX}/session/") or path == f"{PREFIX}/sessions/keepalive")
            else MAX_POST_BYTES
        )
        if cl_val > max_len:
            return _json_reply(413, {"error": "size"})
        return None

    def _handle_post(path: str, raw_query: str, raw_bytes: bytes, q: dict[str, str], headers: Any):
        auth_cb = _authorize_for(headers)
        try:
            auth_cb()
            if _has_unsafe_path_chars(path):
                return _json_reply(400, {"error": "invalid_request", "detail": "Neplatná cesta."})
            if raw_query or q:
                return _json_reply(400, {"error": "invalid_request"})

            # Route match BEFORE parsing body only for unknown paths? Parse strict JSON first for valid endpoints.
            if path in (f'{PREFIX}/sync-accounts', f'{PREFIX}/chrome-proxy'):
                try:
                    body = _parse_json_object(raw_bytes)
                except (ValueError, RecursionError):
                    raise PilotApiError(400, 'invalid_request') from None
                with _manual_session('maintenance', '') as (owner, _):
                    auth_cb()
                    cfg = store.get_config()
                    if cfg.live_enabled or not cfg.dry_run or store.pending_submits():
                        raise PilotApiError(409, 'live_armed')
                    if path.endswith('/chrome-proxy'):
                        action = body.pop('action', None)
                        if action not in ('save','validate','recycle') or not body.keys() <= {
                                'book','affected','revision','sealed','shared'}:
                            raise PilotApiError(400, 'invalid_request')
                        _invalidate_exec_health_cache()
                        return _proxy(action, body)
                    if body and (body.keys() != {'book'} or not isinstance(body['book'], str)
                                 or body['book'] not in LIVE_CAPABILITIES):
                        raise PilotApiError(400, 'invalid_bookmaker')
                    current = _proxy_status('status', {})['routes']
                    result = {}
                    for book in ([body['book']] if body else LIVE_CAPABILITIES):
                        auth_cb()
                        try:
                            route = current.get(book)
                            session = store.get_session(book)
                            if (not route or route['stopped'] or route['session'] != 'logged_in' or _access_stopped(book)
                                    or not session.checked_at or session.checked_at <= store.sync_epoch):
                                raise ValueError
                            proof = store.sync_proof(session, owner, route['observed_after'])
                            pilot_service.ledger_bridge.sync_live_account(
                                session, max_age_sec=session_max_age_sec, proof=proof)
                            result[book] = 'active'
                        except ValueError:
                            result[book] = 'skipped'
                        except Exception:
                            log.warning('pilot ledger sync unavailable book=%s', book)
                            result[book] = 'unavailable'
                    return _json_reply(200, {'results': result})
            if path == f'{PREFIX}/live-policy':
                with session_lock:
                    auth_cb()
                    try:
                        pilot_service.store.set_live_policy(_parse_json_object(raw_bytes))
                    except (ValueError, RecursionError):
                        raise PilotApiError(400, 'invalid_live_policy') from None
                    return _json_reply(200, _read_status())
            if path == f"{PREFIX}/config":
                try:
                    payload = _parse_json_object(bytes(raw_bytes or b""))
                except (ValueError, UnicodeDecodeError, RecursionError):
                    return _json_reply(400, {"error": "invalid_request", "detail": "Neplatný JSON objekt."})
                patch = _validate_config_patch(payload)
                arming_live = patch.get("live_enabled") is True or patch.get("mode") == "live"
                if arming_live:
                    with session_lock:
                        auth_cb()
                        cur = _read_status()
                        if cur["halted"]:
                            return _json_reply(
                                409,
                                {
                                    "error": "pilot_halted",
                                    "detail": "Pilot je zastavený chybou. Najprv potvrď a odomkni zastavenie.",
                                    "reasons": ["halted"],
                                },
                            )
                        if not cur["master_env_live_allowed"]:
                            return _json_reply(
                                422,
                                {
                                    "error": "live_locked_by_env",
                                    "detail": "Živý režim je uzamknutý konfiguráciou servera (PHASE_B_LIVE_EXECUTION=0).",
                                    "reasons": ["master_env_disabled"],
                                },
                            )
                        if cur["enable_live_blockers"]:
                            return _json_reply(
                                422,
                                {
                                    "error": "precondition_failed",
                                    "detail": "Nie sú splnené podmienky na zapnutie živého režimu.",
                                    "reasons": list(cur["enable_live_blockers"]),
                                },
                            )
                        updated = pilot_service.update_config(patch, authorize=auth_cb)
                else:
                    auth_cb()
                    updated = pilot_service.update_config(patch, authorize=auth_cb)
                _invalidate_exec_health_cache()
                status = _format_status(updated) if isinstance(updated, Mapping) else _read_status()
                _sync_warm_pool_async(
                    status,
                    force=True,
                    clear_holdoff=bool(status.get("dry_run") or status.get("live_enabled"))
                    and not status.get("halted")
                    and status.get("vnc_active_bookmaker") is None,
                )
                log.info("pilot config updated mode=%s", status["mode"])
                return _json_reply(200, {"ok": True, "status": status})

            if path == f"{PREFIX}/emergency-stop":
                try:
                    payload = _parse_json_object(bytes(raw_bytes or b"{}"))
                except (ValueError, UnicodeDecodeError, RecursionError):
                    return _json_reply(400, {"error": "invalid_request", "detail": "Neplatný JSON objekt."})
                reason = _validate_stop_body(payload)
                auth_cb()
                stop_fn = getattr(pilot_service, "emergency_stop", None)
                stop_reason = reason or "Manuálny STOP operátorom"
                if callable(stop_fn):
                    updated = stop_fn(reason, authorize=auth_cb)
                else:
                    latch_fn = getattr(pilot_service, "latch_halt", None)
                    if not callable(latch_fn):
                        raise PilotApiError(503, "unavailable", "Emergency stop nie je podporovaný.")
                    updated = latch_fn(
                        code="OPERATOR_EMERGENCY_STOP",
                        reason=stop_reason,
                        preserve_existing_if_more_severe=True,
                        authorize=auth_cb,
                    )
                _safe_notify_stop("OPERATOR_EMERGENCY_STOP", stop_reason)
                _invalidate_exec_health_cache()
                status = _format_status(updated) if isinstance(updated, Mapping) else _read_status()
                _sync_warm_pool_async(status, force=True)
                log.info("pilot emergency-stop latched")
                return _json_reply(200, {"ok": True, "halted": True, "status": status})

            if path == f"{PREFIX}/sessions/recover-action":
                try:
                    body = _parse_json_object(raw_bytes)
                except (ValueError, RecursionError):
                    raise PilotApiError(400, "invalid_request") from None
                if (body.keys() != {"expected_started_at", "operator_confirmed"}
                        or type(body["expected_started_at"]) not in (int, float)
                        or body["operator_confirmed"] is not True):
                    raise PilotApiError(400, "invalid_request")
                auth_cb()
                store.recover_orphan_session_action(**body)
                return _json_reply(200, {"ok": True})

            if path == f"{PREFIX}/sessions/keepalive":
                try:
                    payload = _parse_json_object(bytes(raw_bytes or b"{}"))
                except (ValueError, UnicodeDecodeError, RecursionError):
                    return _json_reply(400, {"error": "invalid_request", "detail": "Neplatný JSON objekt."})
                target_books = _validate_keepalive_body(payload)
                with session_lock:
                    auth_cb()
                    cur = _read_status()
                    if cur["active_attempt_id"] is not None:
                        return _json_reply(
                            409,
                            {
                                "error": "execution_in_progress",
                                "detail": "Nemožno spustiť keep-alive počas aktívneho pokusu.",
                            },
                        )
                    if cur["vnc_active_bookmaker"] is not None:
                        return _json_reply(
                            409,
                            {
                                "error": "vnc_session_active",
                                "active_bookmaker": cur["vnc_active_bookmaker"],
                                "detail": f"Najprv ukonči aktívne VNC prihlásenie pre {cur['vnc_active_bookmaker']}.",
                            },
                        )
                    if isinstance(bridge, UnconfiguredSessionBridge) and session_keeper is None:
                        raise PilotApiError(
                            503,
                            "vnc_helper_unavailable",
                            "Helper na keep-alive relácie nie je nakonfigurovaný.",
                        )
                    keeper = session_keeper
                    if keeper is None:
                        from ..execution.pilot_session_keeper import PilotSessionKeeper

                        if not callable(getattr(store, "get_config", None)) or not callable(
                            getattr(store, "record_keepalive_defer", None)
                        ):
                            raise PilotApiError(503, "unavailable", "Session keeper nie je dostupný.")
                        keeper = PilotSessionKeeper(
                            store,
                            bridge,
                            exec_client=exec_client,
                            telegram_notifier=telegram_notifier,
                            session_lock=session_lock,
                            manual_stagger_sec=0.0,
                            clock=clock,
                        )
                    auth_cb()
                    results = keeper.run_cycle(
                        now_ts=float(clock()),
                        force=True,
                        bookmakers=target_books,
                        acquire_lock=False,
                    )
                    fresh = _read_status()
                    log.info("pilot sessions keepalive done books=%s", ",".join(target_books))
                    return _json_reply(
                        200,
                        {
                            "ok": True,
                            "action": "keepalive",
                            "results": results,
                            "status": fresh,
                        },
                    )

            if path.startswith(f"{PREFIX}/session/"):
                rest = path[len(f"{PREFIX}/session/") :]
                parts = rest.split("/")
                if len(parts) != 2:
                    return _json_reply(404, {"error": "not_found"})
                bookmaker, action = parts[0], parts[1]
                if action not in ALLOWED_SESSION_ACTIONS:
                    return _json_reply(404, {"error": "not_found"})
                if bookmaker not in SESSION_BOOKMAKERS_SET:
                    return _json_reply(
                        400,
                        {
                            "error": "invalid_bookmaker",
                            "detail": "Povolené stávkovky: " + ", ".join(DISPLAY_NAMES[b] for b in SESSION_BOOKMAKERS) + ".",
                            "allowed": list(SESSION_BOOKMAKERS),
                        },
                    )
                try:
                    payload = _parse_json_object(bytes(raw_bytes or b"{}"))
                except (ValueError, UnicodeDecodeError, RecursionError):
                    return _json_reply(400, {"error": "invalid_request", "detail": "Neplatný JSON objekt."})
                _validate_empty_session_body(payload, include_fields=action != "login-stop")
                if _access_stopped(bookmaker) and action != "login-stop":
                    raise PilotApiError(409, "access_stop", "Prístup k relácii je pozastavený.")

                with _manual_session(action, bookmaker) as (owner, release_action):
                    auth_cb()
                    # Local snapshot only: _read_status also contacts the broker and can schedule warm sync.
                    now_ts = float(clock())
                    cur = store.build_status(now_ts=now_ts)
                    if action == "login-start":
                        if isinstance(bridge, UnconfiguredSessionBridge) or not callable(getattr(bridge, "login_start", None)):
                            raise PilotApiError(503, "vnc_helper_unavailable", "VNC prihlasovací helper nie je dostupný.")
                        _teardown_warm_before_session_action(f"vnc_login_start:{bookmaker}")

                        def promote_login() -> None:
                            auth_cb()
                            if _access_stopped(bookmaker):
                                raise PilotApiError(409, "access_stop")
                            if bookmaker in ALLOWED_BOOKMAKER_SET:
                                pilot_service.force_pilot_off(f"vnc_login_start:{bookmaker}")
                                auth_cb()
                            _store_session_state(
                                bookmaker, {"status": "login_in_progress", "login_active": True}, owner=owner,
                            )
                            with vnc_cache_lock:
                                active_vnc_cache.pop(bookmaker, None)

                        # No VNC on failed connect. Once dispatch is possible only a confirmed stop can release it.
                        if isinstance(bridge, UnixSocketSessionBridge):
                            auth_cb()
                            res = bridge.login_start(bookmaker, before_send=promote_login)
                        else:
                            promote_login()
                            res = bridge.login_start(bookmaker)
                        if not isinstance(res, Mapping) or not res or res.get("ok") is False:
                            raise PilotApiError(503, "vnc_start_unconfirmed", "Helper nepotvrdil spustenie VNC.")
                        res_map = res
                        reply_bookmaker = _enum_str(res_map.get("bookmaker")).strip()
                        if reply_bookmaker and reply_bookmaker != bookmaker:
                            raise PilotApiError(503, "wrong_bookmaker_reply", "Helper vrátil odpoveď inej stávkovky.")
                        vnc_raw = res_map.get("vnc") if isinstance(res_map.get("vnc"), Mapping) else res_map
                        vnc_info = normalize_vnc_info(vnc_raw, active=True)
                        if vnc_info["started_at"] is None:
                            vnc_info["started_at"] = now_ts
                        sess_snap = {
                            "status": "login_in_progress",
                            "status_label_sk": SESSION_STATUS_LABELS_SK["login_in_progress"],
                            "logged_in": False,
                            "needs_attention": False,
                            "login_active": True,
                            "last_checked_at": now_ts,
                            "vnc": copy.deepcopy(vnc_info),
                            **_flat_vnc_fields(vnc_info, active=True),
                        }
                        _store_session_state(bookmaker, sess_snap)
                        with vnc_cache_lock:
                            active_vnc_cache[bookmaker] = copy.deepcopy(vnc_info)
                        fresh = _read_status()
                        log.info("pilot session login-start ok bookmaker=%s", bookmaker)
                        return _json_reply(
                            200,
                            {
                                "ok": True,
                                "bookmaker": bookmaker,
                                "action": "login-start",
                                "vnc": vnc_info,
                                "session": fresh["sessions"][bookmaker],
                                "status": fresh,
                            },
                        )

                    if action == "login-stop":
                        if cur["vnc_active_bookmaker"] is not None and cur["vnc_active_bookmaker"] != bookmaker:
                            return _json_reply(
                                409,
                                {
                                    "error": "vnc_session_active",
                                    "active_bookmaker": cur["vnc_active_bookmaker"],
                                    "detail": f"VNC prihlásenie beží pre {cur['vnc_active_bookmaker']}. Najprv ho ukonči.",
                                },
                            )
                        auth_cb()
                        stop_started = float(clock())
                        try:
                            stop_reply = bridge.login_stop(bookmaker)
                        except Exception as exc:
                            status = exc.status if isinstance(exc, PilotApiError) else 503
                            raise PilotApiError(status, "vnc_stop_unconfirmed") from None
                        stop_map = stop_reply if isinstance(stop_reply, Mapping) else {}
                        stop_reply_bookmaker = _enum_str(stop_map.get("bookmaker")).strip()
                        if stop_reply_bookmaker and stop_reply_bookmaker != bookmaker:
                            raise PilotApiError(503, "wrong_bookmaker_reply", "Helper vrátil odpoveď inej stávkovky.")
                        from ..execution.pilot_session_keeper import PilotSessionKeeper, vnc_receipt_time

                        stopped_at = vnc_receipt_time(stop_map, bookmaker, stopped=True,
                                                     start=stop_started, end=float(clock()))
                        if stopped_at is None:
                            raise PilotApiError(503, "vnc_stop_unconfirmed", "Helper nepotvrdil ukončenie VNC.")
                        # The VNC reservation remains active across the read. A crash here
                        # leaves a recoverable inactive VNC, never a fabricated logout.
                        keeper = session_keeper or PilotSessionKeeper(
                            store, bridge, session_lock=session_lock, telegram_notifier=telegram_notifier, clock=clock)
                        checked = keeper.finish_vnc(bookmaker, stopped_at=stopped_at)
                        with vnc_cache_lock:
                            active_vnc_cache.pop(bookmaker, None)
                        # The protected status read is separate. Never copy a session
                        # snapshot, broker diagnostics or another book into this receipt.
                        access_stopped = _access_stopped(bookmaker)
                        if access_stopped:
                            checked = None
                        verdict = {
                            "bookmaker": bookmaker,
                            "status": checked.status.value if checked else "needs_attention",
                            "logged_in": checked is not None and checked.logged_in,
                            "login_active": False,
                            "needs_attention": checked is None or checked.needs_attention,
                            "auto_login_hold": checked is None or bool(checked.auto_login_hold),
                            "manual_vnc_required": checked is not None and checked.manual_vnc_required,
                            "access_stopped": access_stopped,
                            "vnc": {"active": False, "started_at": None, "vnc_url": None, "ssh_tunnel_cmd": None},
                        }
                        log.info("pilot session login-stop ok bookmaker=%s", bookmaker)
                        return _json_reply(
                            200,
                            {
                                "ok": True,
                                "bookmaker": bookmaker,
                                "action": "login-stop",
                                "check_completed": checked is not None,
                                "stopped": True,
                                "session": verdict,
                                "status": {"vnc_active_bookmaker": None, "dry_run": store.get_config().dry_run},
                            },
                        )

                    if action == "check":
                        auth_cb()
                        observation = SessionObservation(store, bookmaker, clock)
                        raw_check: Any = None
                        # R24 P0-3: Reuse warm exec-broker slot directly when ready (0 2nd Chromium, 0 SingletonLock!).
                        used_warm_check = False
                        if (
                            exec_client is not None
                            and callable(getattr(exec_client, "check_session_health", None))
                        ):
                            health = _get_exec_broker_health() or {}
                            ws_wp = health.get("warm_pool") if isinstance(health.get("warm_pool"), Mapping) else {}
                            ws_b = (
                                ws_wp.get("browsers", {}).get(bookmaker)
                                if isinstance(ws_wp.get("browsers"), Mapping)
                                else None
                            )
                            if isinstance(ws_b, Mapping) and str(ws_b.get("state") or "").lower() == "ready":
                                if _access_stopped(bookmaker):
                                    raise PilotApiError(409, "access_stop")
                                try:
                                    w_resp = observation.call(exec_client.check_session_health, warm=True, timeout_sec=45.0)
                                except Exception as w_exc:
                                    if observation.claim_failed:
                                        raise
                                    w_code = str(getattr(w_exc, "code", "") or "")
                                    if w_code == "single_flight_busy" or getattr(w_exc, "http_status", None) == 409:
                                        if observation.read is not None:
                                            store.skip_sync_read(observation.read)
                                        raise PilotApiError(
                                            409,
                                            "execution_in_progress",
                                            "Aktívny pokus práve beží v exec-brokeri — kontrolu relácie nemožno spustiť.",
                                        ) from w_exc
                                    w_resp = None
                                finally:
                                    _invalidate_exec_health_cache()
                                if isinstance(w_resp, Mapping):
                                    if w_resp.get("ok") is True and isinstance(w_resp.get("health"), Mapping):
                                        raw_check = dict(w_resp["health"])
                                        used_warm_check = True
                                    elif w_resp.get("error") == "single_flight_busy" or w_resp.get("http_status") == 409:
                                        store.skip_sync_read(observation.read)
                                        raise PilotApiError(
                                            409,
                                            "execution_in_progress",
                                            "Aktívny pokus práve beží v exec-brokeri — kontrolu relácie nemožno spustiť.",
                                        )
                        if not used_warm_check:
                            auth_cb()
                            _teardown_warm_before_session_action(f"session_check:{bookmaker}")
                            auth_cb()
                            if _access_stopped(bookmaker):
                                raise PilotApiError(409, "access_stop")
                            try:
                                raw_check = observation.call(bridge.check)
                            except PilotApiError:
                                if observation.read is not None and observation.read.clean_skip:
                                    store.skip_sync_read(observation.read)
                                raise
                        if isinstance(raw_check, Mapping):
                            reply_bookmaker = _enum_str(raw_check.get("bookmaker")).strip()
                            if reply_bookmaker and reply_bookmaker != bookmaker:
                                raise PilotApiError(503, "wrong_bookmaker_reply", "Helper vrátil kontrolu inej stávkovky.")
                        if not isinstance(raw_check, Mapping):
                            raise PilotApiError(503, "vnc_helper_unavailable", "Neplatná odpoveď kontroly relácie.")
                        observation.verify(raw_check)
                        norm_sess = normalize_check_session_payload(
                            bookmaker, raw_check, now_ts=now_ts, max_age_sec=session_max_age_sec)
                        sess_to_store = copy.deepcopy(norm_sess)
                        if norm_sess["needs_attention"]:
                            sess_to_store.update(keepalive_status="needs_attention",
                                                 keepalive_reason=norm_sess["attention_reason"])
                        sess_to_store.update(_flat_vnc_fields(norm_sess["vnc"], active=bool(norm_sess["login_active"])))
                        if raw_check.get("profile_exists") is False:
                            sess_to_store["profile_exists"] = False
                            if norm_sess["status"] == "logged_out":
                                sess_to_store["guest_detected"] = True
                        _store_session_state(bookmaker, sess_to_store, owner=owner if norm_sess["login_active"] else None,
                                             observation=observation.read)
                        with vnc_cache_lock:
                            if norm_sess["login_active"]:
                                active_vnc_cache[bookmaker] = copy.deepcopy(norm_sess["vnc"])
                            else:
                                active_vnc_cache.pop(bookmaker, None)
                        if norm_sess["logged_in"] and session_keeper is not None:
                            clr_fn = getattr(session_keeper, "clear_alerted", None)
                            if callable(clr_fn):
                                clr_fn(bookmaker)
                        # Defense-in-depth (#17): if pilot was armed LIVE and probe sees logout/guest/needs_attention,
                        # guarantee live_enabled=False + HALTED + urgent Telegram alert even with minimal services.
                        latched_halt_now = False
                        if bookmaker in ALLOWED_BOOKMAKER_SET and cur["live_enabled"] and not norm_sess["logged_in"]:
                            halt_code = (
                                "CHALLENGE_2FA_CAPTCHA"
                                if norm_sess["status"] == "needs_attention"
                                else "LOGGED_OUT"
                            )
                            halt_reason = (
                                norm_sess.get("attention_reason")
                                or f"Relácia {bookmaker} prestala byť prihlásená ({norm_sess['status']})."
                            )
                            pilot_service.force_pilot_off(f"session_check_failed:{bookmaker}:{norm_sess['status']}")
                            post_chk = _read_status()
                            if not post_chk["halted"]:
                                latch_fn = getattr(pilot_service, "latch_halt", None)
                                stop_fn = getattr(pilot_service, "emergency_stop", None)
                                if callable(latch_fn):
                                    latch_fn(
                                        code=halt_code,
                                        reason=halt_reason,
                                        preserve_existing_if_more_severe=True,
                                    )
                                elif callable(stop_fn):
                                    stop_fn(halt_reason)
                            _safe_notify_stop(halt_code, halt_reason, bookmaker=bookmaker)
                            latched_halt_now = True
                        _invalidate_exec_health_cache()
                        release_action()
                        fresh = _read_status()
                        if latched_halt_now or (fresh.get("halted") and not cur.get("halted")):
                            _sync_warm_pool_async(fresh, force=True)
                        log.info(
                            "pilot session check ok bookmaker=%s status=%s",
                            bookmaker,
                            fresh["sessions"][bookmaker]["status"],
                        )
                        return _json_reply(
                            200,
                            {
                                "ok": True,
                                "bookmaker": bookmaker,
                                "action": "check",
                                "checked_at": norm_sess["last_checked_at"],
                                "session": fresh["sessions"][bookmaker],
                                "status": fresh,
                            },
                        )

                    # Logout is never an implicit VNC stop. Only the execution pair forces pilot OFF.
                    _teardown_warm_before_session_action(f"session_logout:{bookmaker}")
                    auth_cb()
                    if bookmaker in ALLOWED_BOOKMAKER_SET:
                        pilot_service.force_pilot_off(f"session_logout:{bookmaker}")
                        auth_cb()
                    store.begin_sync_read(bookmaker)
                    raw_logout = bridge.logout(bookmaker)
                    logout_map = raw_logout if isinstance(raw_logout, Mapping) else {}
                    logout_reply_bookmaker = _enum_str(logout_map.get("bookmaker")).strip()
                    if logout_reply_bookmaker and logout_reply_bookmaker != bookmaker:
                        raise PilotApiError(503, "wrong_bookmaker_reply", "Helper vrátil odpoveď inej stávkovky.")
                    logged_out_sess = normalize_logout_payload(bookmaker, logout_map, now_ts=now_ts)
                    logout_to_store = copy.deepcopy(logged_out_sess)
                    logout_to_store.update(_flat_vnc_fields(None, active=False))
                    _store_session_state(bookmaker, logout_to_store)
                    with vnc_cache_lock:
                        active_vnc_cache.pop(bookmaker, None)
                    if session_keeper is not None:
                        clr_fn = getattr(session_keeper, "clear_alerted", None)
                        if callable(clr_fn):
                            clr_fn(bookmaker)
                    release_action()
                    fresh = _read_status()
                    log.info("pilot session logout ok bookmaker=%s", bookmaker)
                    return _json_reply(
                        200,
                        {
                            "ok": True,
                            "bookmaker": bookmaker,
                            "action": "logout",
                            "cookies_wiped": True,
                            "pilot_disabled": bookmaker in ALLOWED_BOOKMAKER_SET,
                            "session": fresh["sessions"][bookmaker],
                            "status": fresh,
                        },
                    )

            return _json_reply(404, {"error": "not_found"})
        except Exception as exc:
            log.warning("pilot POST error %s", type(exc).__name__)
            return _error_from_exc(exc)

    routes.add_get_prefix(PREFIX_SLASH, _handle_get)
    routes.add_post_prefix(
        PREFIX_SLASH,
        _handle_post,
        raw_body=True,
        max_bytes=MAX_POST_BYTES,
        preflight=_preflight_post,
    )
