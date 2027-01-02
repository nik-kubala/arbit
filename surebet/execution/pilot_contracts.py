"""Micro-pilot contracts, exact-math DTOs, Protocols, errors, and offline mock adapter (R21).

Pure Python stdlib + frozen ``surebet.execution`` core types only.
ZERO modifications to frozen Phase B modules, ZERO network I/O, ZERO float drift.
"""
from __future__ import annotations

import hashlib
import inspect
import math
import os
import re
import secrets
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field, is_dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum
from fractions import Fraction
from itertools import combinations
from pathlib import Path
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlsplit, urlunsplit

from ..bookmaker_registry import APPROVED_ADAPTERS, EXECUTION_ROLES, SESSION_BOOKS, SK_BOOKS, account_access_stopped
from .adapter import (
    CancelTicketRequest,
    DualProofCancellationEvidence,
    LegRole,
    PrepareStatus,
    TicketStatus,
    TicketStatusRequest,
    coerce_exact_odds,
)
from ..session_evidence import http_problem, is_session_gate_code, valid_http_status
from .journal import ExecutionError, ExecutionState
from .storno import CANONICAL_BOOKMAKERS, STORNO_MATRIX
from .policy import BRATISLAVA_TZ, EventIdentity
from .readers.models import AccessGateKind, LedgerCreditProof, TicketIdCancelledProof, refund_error_code
from .state_machine import (
    BalanceDeltaObservation,
    CancellationProof,
    CreditFinality,
    REFUND_SCHEMA,
    _SimulatorStatus,
    validate_refund_finality,
    LedgerRefundConfirmation,
    PHASE_B_LIVE_EXECUTION_ENV,
    ProviderOutcomeProof,
)

# ---------------------------------------------------------------------------
# Canonical R21 Micro-Pilot Constants (Immutable Hard Safety Bounds)
# ---------------------------------------------------------------------------

PILOT_LEG1_BOOKMAKER: str = "FortunaSK"
PILOT_LEG2_BOOKMAKER: str = "NikeSK"
PILOT_BOOKMAKERS: tuple[str, str] = (PILOT_LEG1_BOOKMAKER, PILOT_LEG2_BOOKMAKER)
PILOT_BOOKMAKERS_SET: frozenset[str] = frozenset(PILOT_BOOKMAKERS)

SESSION_BOOKMAKERS: tuple[str, ...] = SESSION_BOOKS
SESSION_BOOKMAKERS_SET: frozenset[str] = frozenset(SESSION_BOOKMAKERS)
NON_LIVE_BOOKMAKERS: frozenset[str] = frozenset(
    b for b in SESSION_BOOKMAKERS if b not in PILOT_BOOKMAKERS_SET
)
# Adding a session or a cancellation rule does not approve an execution adapter.
AUTO_RELOGIN_BOOKMAKERS: tuple[str, ...] = tuple(book for book in SK_BOOKS if book in APPROVED_ADAPTERS)
AUTO_RELOGIN_BOOKMAKERS_SET: frozenset[str] = frozenset(AUTO_RELOGIN_BOOKMAKERS)


@dataclass(frozen=True, slots=True)
class LiveCapability:
    online_cancel_supported: bool
    cancel_window_sec: int | None
    cancel_conditional: bool
    live_adapter_unlocked: bool
    max_leg_order_role: str


# An evidence snapshot, not an authorization. A conditional minimum is not a deadline.
LIVE_CAPABILITIES = MappingProxyType({
    book: LiveCapability(
        rule.is_verified_online_cancellable,
        rule.window_seconds if rule.is_verified_online_cancellable else None,
        rule.online_conditional,
        True,
        EXECUTION_ROLES[book] if rule.is_verified_online_cancellable else "LEG2_ONLY",
    )
    for book in SK_BOOKS
    if book in APPROVED_ADAPTERS and book in STORNO_MATRIX
    for rule in (STORNO_MATRIX[book],)
})

def permits_leg(bookmaker: str, *, first: bool) -> bool:
    """Static ceiling for a new attempt. LIVE still requires policy and current storno proof."""
    cap = LIVE_CAPABILITIES.get(bookmaker)
    if cap is None or not cap.live_adapter_unlocked:
        return False
    if first:
        return cap.max_leg_order_role == "EITHER" and cap.online_cancel_supported
    return cap.max_leg_order_role in ("EITHER", "LEG2_ONLY")


def _dry_pairs():
    # Keep the existing canonical order unless only the reverse direction is safe.
    for a, b in combinations(CANONICAL_BOOKMAKERS, 2):
        if permits_leg(a, first=True) and permits_leg(b, first=False):
            yield a, b
        elif permits_leg(b, first=True) and permits_leg(a, first=False):
            yield b, a


PILOT_DRY_PAIRS: tuple[tuple[str, str], ...] = tuple(_dry_pairs())


def is_dry_only_pair(pair: tuple[str, str] | list[str]) -> bool:
    """Compatibility grouping for extended rehearsal and manual-only reversal."""
    return any(b in NON_LIVE_BOOKMAKERS for b in pair)

def pilot_pair(books, *, dry_run: bool) -> tuple[str, str] | None:
    if len(books) != 2:
        return None
    for pair in PILOT_DRY_PAIRS:
        if pair[0] in books and pair[1] in books:
            return pair
    return None


def has_accessible_live_pair(enabled, access_check: Callable[[str], bool] | None = None) -> bool:
    """A policy entry is insufficient when the account cannot participate now."""
    available = {book for book in enabled if not account_access_stopped(book, access_check)}
    return any(pilot_pair(pair, dry_run=False) is not None for pair in combinations(available, 2))


PILOT_MIN_STAKE_EUR: int = 2
PILOT_HARD_MAX_STAKE_EUR: int = 15
PILOT_HARD_MAX_STAKE_CENTS: int = PILOT_HARD_MAX_STAKE_EUR * 100
PILOT_HARD_DAILY_LIMIT: int = 3
PILOT_TIMEZONE: str = "Europe/Bratislava"

# The one-shot micro mandate and the repeatable pilot never share a grant.
PILOT_POLICY_LEGACY: str = "legacy_micro/v1"
PILOT_POLICY_V2: str = "pilot_policy/v2"
PILOT_AUTHORIZATION_SCHEMA: str = "pilot_authorization/v2"
PILOT_COSTS_SCHEMA: str = "pilot_costs/v2"
PILOT_PLAN_SCHEMA: str = "pilot_plan/v2"
PILOT_AUTHORIZATION_TTL_SEC: int = 120
PILOT_PAGE_BALANCE_MAX_AGE_SEC: int = 60


@dataclass(frozen=True, slots=True)
class PilotLimits:
    """Integer cents; a stored policy can only narrow these ceilings."""
    total_cents: int = 2500
    leg_cents: int = 2400
    daily_tickets: int = 3
    attempt_loss_cents: int = 2500
    daily_loss_cents: int = 100_000
    min_roi_bp: int = 100


PILOT_V2_LIMITS = PilotLimits()


PILOT_ACTIVE_HOURS_START_HOUR: int = 8
PILOT_ACTIVE_HOURS_START_LOCAL: str = "08:00"
PILOT_ACTIVE_HOURS_CUTOFF_BASE_HOUR: int = 23
PILOT_ACTIVE_HOURS_CUTOFF_BASE_MINUTE: int = 30
PILOT_ACTIVE_HOURS_CUTOFF_SPAN_MIN: int = 120  # [23:30 .. 01:30], peak at 00:00 (offset 60)
PILOT_ACTIVE_HOURS_SKIP_REASON: str = "outside_active_hours"
PILOT_ACTIVE_HOURS_SKIP_LABEL_SK: str = "Mimo aktívnych hodín"
PILOT_PRE_KICKOFF_GUARD_SEC: float = 15.0
PILOT_KICKOFF_TOO_CLOSE_SKIP_REASON: str = "kickoff_too_close"

PILOT_DEFAULT_AUDIT_ROOT: Path = Path("/var/lib/surebet-phase-b/audit")
PILOT_VNC_BIND: str = "127.0.0.1:5999"
PILOT_VNC_PORT: int = 5999
PILOT_VNC_URL: str = "vnc://127.0.0.1:5999"
PILOT_VNC_SSH_TUNNEL_CMD: str = "ssh -N -L 127.0.0.1:5999:127.0.0.1:5999 proxmox2"
PILOT_VNC_IDLE_TIMEOUT_SEC: int = 300

PILOT_DEFAULT_KEEPALIVE_INTERVAL_SEC: int = 1200  # 20 min (well below NikeSK ~60-75m & FortunaSK ~3h idle logout)
PILOT_MIN_KEEPALIVE_INTERVAL_SEC: int = 300
PILOT_MAX_KEEPALIVE_INTERVAL_SEC: int = 3600
PILOT_KEEPALIVE_STAGGER_SEC: int = 25  # >= 20s stagger between FortunaSK and NikeSK
PILOT_RELOGIN_COOLDOWN_SEC: int = 1200  # >= 20 min durable anti-lockout cooldown per bookmaker
MAX_AUTO_LOGINS_PER_DAY = 12
_EXPLICIT_LOGOUT_DETAILS = ("logout_rg", "tipos_logout_rg")
READ_ONLY_HOLDS = frozenset({"auto_relogin_outcome_unknown", "auto_relogin_daily_limit",
                            "login_failed", "autofill_empty", "vnc_unverified", "vnc_guest"})
STARTUP_RECONCILE_REASONS = frozenset({
    "active_browser_lock", "unexpected_html", "probe_failed", "main_document_load_failed",
    "http_5xx", "transport_error", "cdp_transport_broken", "probe_timeout",
})
PILOT_KEEPALIVE_STATUSES: frozenset[str] = frozenset(
    {
        "idle",
        "ok",
        "deferred_cpu_psi",
        "deferred_busy",
        "logged_out",
        "relogin_ok",
        "relogin_failed",
        "needs_attention",
        "error",
    }
)
PILOT_RELOGIN_STATUSES: frozenset[str] = frozenset(
    {
        "idle",
        "ok",
        "failed",
        "manual_vnc_required",
        "cooldown",
    }
)

PILOT_STATUS_SCHEMA: str = "surebet.pilot.status.v1"
PILOT_AUDITS_LIST_SCHEMA: str = "surebet.pilot.audits.list.v1"
PILOT_AUDIT_DETAIL_SCHEMA: str = "surebet.pilot.audit.detail.v1"

_EMPTY_META: Mapping[str, Any] = MappingProxyType({})
_ENV_TRUTHY: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_ENV_FALSEY: frozenset[str] = frozenset({"", "0", "false", "no", "off"})


# Automatic login is allowed only after these recorded reasons. Any other one holds it until a proven login.
_LOGIN_SAFE_REASONS: frozenset[str] = frozenset(
    {
        "session_logged_out",
        "active_browser_lock",
        # The check could not decide.
        "probe_inconclusive",
        "logged_in_indicator_missing",
        "ambiguous_header",
        "conflicting_session",
        "session_page_changed",
        "unexpected_frame_chain",
        "tipsport_error_page",
        "site_error_page",
        # The page or the browser was not available.
        "main_document_load_failed",
        "http_5xx",
        "transport_error",
        "cdp_transport_broken",
        "probe_timeout",
        "fork_limit_busy",
        "broker_thread_exhausted",
    }
)
# The login helper proved it submitted nothing, for a known harmless cause.
_LOGIN_SAFE_NOT_SUBMITTED: frozenset[str] = frozenset(
    {
        "login_form_not_found",
        "unverified_login_target",
        "blocked_login_target",
        "login_target_changed",
        "cdp_timeout",
        "chrome_exited",
    }
)


_SESSION_SUCCESS_CODES = frozenset({
    "ok", "logged_in", "authenticated", "probe_authenticated", "already_logged_in",
    "auto_relogin_succeeded", "keepalive_ok", "vnc_verified", "prepare_leg_verified",
    "synottip_shell_ok", "synottip_shell_account", "stake_shell_ok", "tipsport_shell_ok",
})

_SESSION_REASON_CODES = (
    _SESSION_SUCCESS_CODES | _LOGIN_SAFE_REASONS | _LOGIN_SAFE_NOT_SUBMITTED | READ_ONLY_HOLDS
    | STARTUP_RECONCILE_REASONS
    | frozenset({
        "2fa", "challenge_2fa_captcha", "access_denied_waf", "waf_blocked", "access_stop",
        "needs_attention", "session_unconfirmed", "login_in_progress", "logged_out", "guest_relogin_deferred",
        "relogin_error", "relogin_timeout", "vnc_helper_timeout", "dispatch_uncertain",
        "profile_missing", "profile_permissions_invalid", "profile_locked", "session_conflict",
        "host_headroom_pause", "mem_low", "mem_guard", "cpu_psi_high", "cpu_psi_guard",
        "lock_busy", "single_flight_busy", "bookmaker_operation_busy", "warm_slot_warming",
        "busy", "deferred_busy", "deferred_cpu_psi",
        "execution_in_progress", "vnc_login_active",
        "session_expired_or_logged_out", "logout", "tipos_logout_rg",
        "network_disable_failed", "password_rejected", "navigation_error",
    })
)


def session_reason_code(reason: object) -> str:
    """Bound stored and delivered reasons, including retries of pre-existing rows.

    Unknown reasons must still hold automatic login. This is not a login allowlist.
    """
    if type(reason) is not str:
        return "session_unconfirmed"
    # Base adapter diagnostics include the matched selector or text. Keep only the STOP.
    if reason.startswith("captcha_selector:"):
        return "captcha"
    if reason.startswith("waf_selector:"):
        return "cloudflare_waf"
    if reason.startswith(("2fa_selector:", "2fa_text:")):
        return "challenge_2fa"
    code = reason
    if code.startswith(("relogin_not_submitted:", "relogin_failed:")):
        code = code.partition(":")[2]
    code = code.removeprefix("access_gate_blocked:")
    if code in _SESSION_REASON_CODES or is_session_gate_code(code):
        return reason
    return "session_unconfirmed"


PERMANENT_SESSION_GATES: frozenset[str] = frozenset(
    {
        "unexpected_html",
        "unexpected_origin",
        "captcha",
        "2fa",
        "challenge_2fa",
        "challenge_2fa_captcha",
        "cloudflare_waf",
        "waf_blocked",
        "access_denied_waf",
        "http_redirect_302",
        "http_401_unauthorized",
        "http_403_forbidden",
        "http_407_proxy_auth",
        "http_429_rate_limit",
        "maintenance",
        "geo_block",
        "session_logged_out",
        "logout_rg",
        "login_required",
    }
)
_SESSION_STOPS = (PERMANENT_SESSION_GATES - {"session_logged_out", "unexpected_html"}) | {"access_stop"}


def session_blocking_reason(raw: Mapping[str, Any]) -> str | None:
    """A challenge or an explicit logout outranks a conflicting success or busy signal."""
    gate = raw.get("gate")
    if isinstance(gate, Mapping) and isinstance(signals := gate.get("signals"), Mapping):
        for flag, kind in (("has_challenge", "cloudflare_waf"), ("has_captcha", "captcha"),
                           ("has_maintenance", "maintenance"), ("has_geo_block", "geo_block"),
                           ("login_wall_blocking_content", "login_required")):
            if signals.get(flag) is True:
                return kind
    for source in (raw, gate, raw.get("metadata"), raw.get("session")):
        if not isinstance(source, Mapping):
            continue
        for key in ("kind", "gate", "gate_kind", "attention_reason", "reason", "auto_relogin_reason",
                    "gate_reason", "detail", "error", "anomaly_code", "status", "defer_reason"):
            value = source.get(key)
            if not isinstance(value, str):
                continue
            text = value.strip().lower()
            if key in ("detail", "error") and (match := re.search(r"\bhttp[ _:-]+(4[0-9]{2})\b", text)):
                return f"http_{match[1]}"
            # Adapter details may append a selector or text. Keep only the known category.
            prefix, sep, _ = text.partition(":")
            if sep and prefix in _SESSION_STOPS:
                return prefix
            if text == "tipos_logout_rg":
                return "logout_rg"
            code = session_reason_code(text)
            kind = (code.removeprefix("relogin_not_submitted:").removeprefix("relogin_failed:")
                    .removeprefix("access_gate_blocked:"))
            if kind in _SESSION_STOPS or re.fullmatch(r"http_4[0-9]{2}", kind):
                return code
        for key in ("http_status", "upstream_http_status"):
            status = source.get(key)
            if valid_http_status(status) and 400 <= status < 500:
                return f"http_{status}"
    return None


def login_safe_reason(reason: Any) -> bool:
    text = str(reason or "").strip().lower()
    if text.startswith("relogin_not_submitted:"):
        token = text.removeprefix("relogin_not_submitted:")
        return (token in _LOGIN_SAFE_NOT_SUBMITTED or token in {
            "main_document_load_failed", "http_5xx", "transport_error", "cdp_transport_broken",
            "probe_timeout", "fork_limit_busy", "broker_thread_exhausted",
        } or re.fullmatch(r"http_5\d\d", token) is not None)
    token = text.removeprefix("access_gate_blocked:").strip()
    return token in _LOGIN_SAFE_REASONS or re.fullmatch(r"http_5\d\d", token) is not None


def effective_keepalive_interval_sec(configured_sec: int, max_age_sec: float) -> float:
    """Reserve a third of session freshness for staggering, startup and pressure deferrals."""
    return min(configured_sec, max_age_sec * 2 / 3)


# ---------------------------------------------------------------------------
# Canonical Enums
# ---------------------------------------------------------------------------

class PilotMode(str, Enum):
    """Canonical lowercase micro-pilot operating mode (R21 contract lock #1)."""

    OFF = "off"
    DRY_RUN = "dry_run"
    LIVE = "live"
    HALTED = "halted"

    def __str__(self) -> str:
        return self.value


PILOT_MODE_LABELS_SK: dict[PilotMode, str] = {
    PilotMode.OFF: "VYPNUTÝ",
    PilotMode.DRY_RUN: "DRY-RUN",
    PilotMode.LIVE: "AKTÍVNY",
    PilotMode.HALTED: "ZASTAVENÝ CHYBOU",
}


class PilotSessionStatus(str, Enum):
    """Per-bookmaker browser session status exposed to UI / status endpoint."""

    LOGGED_IN = "logged_in"
    LOGGED_OUT = "logged_out"
    NEEDS_ATTENTION = "needs_attention"
    LOGIN_IN_PROGRESS = "login_in_progress"

    def __str__(self) -> str:
        return self.value


PILOT_SESSION_LABELS_SK: dict[PilotSessionStatus, str] = {
    PilotSessionStatus.LOGGED_IN: "Prihlásený",
    PilotSessionStatus.LOGGED_OUT: "Odhlásený",
    PilotSessionStatus.NEEDS_ATTENTION: "Vyžaduje kontrolu",
    PilotSessionStatus.LOGIN_IN_PROGRESS: "Prebieha prihlásenie (VNC)",
}


class PilotAnomalyCode(str, Enum):
    """Structured anomaly classification for circuit-breaker STOP latch & audit trail."""

    NONE = "none"
    UNCERTAIN = "uncertain"
    LOGGED_OUT = "logged_out"
    CHALLENGE_2FA_CAPTCHA = "challenge_2fa_captcha"
    ACCESS_DENIED_WAF = "access_denied_waf"
    PROXY_ERROR = "proxy_error"
    INSUFFICIENT_BALANCE = "insufficient_balance"
    DOM_SELECTOR_MISSING = "dom_selector_missing"
    STORNO_WINDOW_EXPIRED = "storno_window_expired"
    STORNO_FAILED = "storno_failed"
    STORNO_UNVERIFIED = "storno_unverified"
    LEG2_UNHEDGED_PARTIAL = "leg2_unhedged_partial"
    CRASH_RECOVERY_UNCERTAIN = "crash_recovery_uncertain"
    UNHANDLED_EXCEPTION = "unhandled_exception"
    OPERATOR_EMERGENCY_STOP = "operator_emergency_stop"
    # R35: repeat DRY-RUN pre-submit driver-connection loss (durable 3-strike HALT).
    # Written ONLY from the engine's DRY-RUN pre-submit branch, never from LIVE; the
    # halted-pool allowlist in compute_desired_warm keys on this exact value.
    DRIVER_CONNECTION_LOST_REPEATED = "driver_connection_lost_repeated"

    def __str__(self) -> str:
        return self.value


CRITICAL_HALT_ANOMALIES: frozenset[PilotAnomalyCode] = frozenset(
    {
        PilotAnomalyCode.UNCERTAIN,
        PilotAnomalyCode.LOGGED_OUT,
        PilotAnomalyCode.CHALLENGE_2FA_CAPTCHA,
        PilotAnomalyCode.ACCESS_DENIED_WAF,
        PilotAnomalyCode.PROXY_ERROR,
        PilotAnomalyCode.STORNO_WINDOW_EXPIRED,
        PilotAnomalyCode.STORNO_FAILED,
        PilotAnomalyCode.STORNO_UNVERIFIED,
        PilotAnomalyCode.LEG2_UNHEDGED_PARTIAL,
        PilotAnomalyCode.CRASH_RECOVERY_UNCERTAIN,
        PilotAnomalyCode.UNHANDLED_EXCEPTION,
        PilotAnomalyCode.OPERATOR_EMERGENCY_STOP,
    }
)


class PilotSubmitStatus(str, Enum):
    """Outcome of a single micro-pilot leg submit call (never blindly retried)."""

    ACCEPTED = "ACCEPTED"
    CAPPED = "CAPPED"
    REJECTED = "REJECTED"
    UNCERTAIN = "UNCERTAIN"
    DRY_RUN_STOPPED = "DRY_RUN_STOPPED"

    def __str__(self) -> str:
        return self.value


class PilotCancelStatus(str, Enum):
    """Outcome of a single micro-pilot online storno cancellation call."""

    CANCELLED = "CANCELLED"
    REJECTED_WINDOW_EXPIRED = "REJECTED_WINDOW_EXPIRED"
    REJECTED_UNAVAILABLE = "REJECTED_UNAVAILABLE"
    REJECTED = "REJECTED"
    STORNO_UNVERIFIED = "STORNO_UNVERIFIED"
    UNCERTAIN = "UNCERTAIN"
    DRY_RUN_STOPPED = "DRY_RUN_STOPPED"

    def __str__(self) -> str:
        return self.value


class PilotAttemptStatus(str, Enum):
    """High-level audit / attempt status aligned with GET /api/pilot/audits filter."""

    IN_PROGRESS = "IN_PROGRESS"
    DRY_RUN_COMPLETE = "DRY_RUN_COMPLETE"
    HEDGED = "HEDGED"
    STORNO_CONFIRMED = "STORNO_CONFIRMED"
    ABORTED = "ABORTED"
    MANUAL_INTERVENTION_REQUIRED = "MANUAL_INTERVENTION_REQUIRED"
    FAILED = "FAILED"

    def __str__(self) -> str:
        return self.value


# ---------------------------------------------------------------------------
# Typed Pilot Errors (Clean 1-to-1 HTTP mapping for pilot-api)
# ---------------------------------------------------------------------------

class PilotError(Exception):
    """Base error with structured HTTP status, code, sanitized detail, and reasons."""

    http_status: int = 500

    def __init__(
        self,
        code: str,
        detail: str = "",
        *,
        reasons: tuple[str, ...] | list[str] = (),
        extra: Mapping[str, Any] | None = None,
        http_status: int | None = None,
    ) -> None:
        self.code = str(code)
        self.detail = sanitize_pilot_text(str(detail)) if detail else ""
        self.reasons = tuple(str(r) for r in reasons)
        self.extra = dict(sanitize_pilot_payload(extra)) if extra else {}
        if http_status is not None:
            self.http_status = int(http_status)
        super().__init__(f"{self.code}: {self.detail}" if self.detail else self.code)

    def to_error_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"error": self.code}
        if self.detail:
            out["detail"] = self.detail
        if self.reasons:
            out["reasons"] = list(self.reasons)
        for k, v in self.extra.items():
            if k not in out:
                out[k] = v
        return out


class PilotValidationError(PilotError):
    """HTTP 400 — malformed/invalid/conflicting/immutable field or bad identifier."""

    http_status: int = 400


class PilotNotFoundError(PilotError):
    """HTTP 404 — missing audit attempt or screenshot."""

    http_status: int = 404


class PilotConflictError(PilotError):
    """HTTP 409 — state conflict (halted without ack, active execution, VNC collision)."""

    http_status: int = 409


class PilotPreconditionError(PilotError):
    """HTTP 422 — policy/precondition/cap failure (env locked, cap exceeded, session logged out)."""

    http_status: int = 422


class PilotUnavailableError(PilotError):
    """HTTP 503 — pilot store/audit/session backend unavailable."""

    http_status: int = 503


class PilotAdapterAnomalyError(PilotError):
    """Raised by a bookmaker adapter on critical runtime anomaly (logout/2FA/CAPTCHA/WAF/proxy)."""

    http_status: int = 503

    def __init__(
        self,
        anomaly_code: PilotAnomalyCode,
        detail: str = "",
        *,
        bookmaker: str | None = None,
    ) -> None:
        if not isinstance(anomaly_code, PilotAnomalyCode):
            raise TypeError("anomaly_code must be a PilotAnomalyCode")
        self.anomaly_code = anomaly_code
        self.bookmaker = bookmaker
        super().__init__(
            anomaly_code.value,
            detail or anomaly_code.value,
            extra={"bookmaker": bookmaker} if bookmaker else None,
        )


# ---------------------------------------------------------------------------
# Strict Validation & Exact-Math Helpers
# ---------------------------------------------------------------------------

def validate_pilot_bookmaker(bookmaker: Any) -> str:
    """Strictly validate exact canonical pilot bookmaker ('FortunaSK' or 'NikeSK' ONLY)."""
    if not isinstance(bookmaker, str) or bookmaker not in LIVE_CAPABILITIES:
        raise PilotValidationError(
            "invalid_bookmaker",
            f"Unsupported pilot bookmaker: {bookmaker!r}",
            extra={"allowed": list(LIVE_CAPABILITIES)},
        )
    return bookmaker


def validate_session_bookmaker(bookmaker: Any) -> str:
    """Strictly validate canonical session bookmaker (7 session books only)."""
    if not isinstance(bookmaker, str) or bookmaker not in SESSION_BOOKMAKERS_SET:
        raise PilotValidationError(
            "invalid_bookmaker",
            f"Unsupported session bookmaker: {bookmaker!r}",
            extra={"allowed": list(SESSION_BOOKMAKERS)},
        )
    return bookmaker


def validate_auto_relogin_bookmaker(bookmaker: Any) -> str:
    """Strictly validate bookmaker eligible for Chrome-autofill auto-relogin (6 SK books)."""
    if not isinstance(bookmaker, str) or bookmaker not in AUTO_RELOGIN_BOOKMAKERS_SET:
        raise PilotValidationError(
            "invalid_bookmaker",
            f"Unsupported auto-relogin bookmaker: {bookmaker!r}",
            extra={"allowed": list(AUTO_RELOGIN_BOOKMAKERS)},
        )
    return bookmaker


def require_strict_int(value: Any, name: str, *, min_val: int = 1, max_val: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be a strict int (no bool/float), got {type(value).__name__}")
    if value < min_val:
        raise ValueError(f"{name} must be >= {min_val}, got {value}")
    if max_val is not None and value > max_val:
        raise ValueError(f"{name} must be <= {max_val}, got {value}")
    return value


def require_finite_ts(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite numeric timestamp, got {value!r}")
    f = float(value)
    if not math.isfinite(f):
        raise ValueError(f"{name} must be a finite numeric timestamp, got {value!r}")
    return 0.0 if f == 0.0 else f


def format_eur_exact(cents: int | None) -> tuple[str | None, str | None]:
    """Format exact integer EUR cents to (balance_eur '124.50', balance_display '124.50 €').

    Zero floating-point arithmetic.
    """
    if cents is None:
        return (None, None)
    if isinstance(cents, bool) or not isinstance(cents, int):
        raise TypeError(f"cents must be strict int or None, got {type(cents).__name__}")
    sign = "-" if cents < 0 else ""
    a = abs(cents)
    eur_str = f"{sign}{a // 100}.{a % 100:02d}"
    return (eur_str, f"{eur_str} €")


def format_eur_cents_short(cents: int) -> str:
    """Exact EUR string without trailing zeros for whole euros or 2 decimals for cents."""
    if isinstance(cents, bool) or not isinstance(cents, int):
        raise TypeError("cents must be strict int")
    sign = "-" if cents < 0 else ""
    a = abs(cents)
    if a % 100 == 0:
        return f"{sign}{a // 100} €"
    return f"{sign}{a // 100}.{a % 100:02d} €"


def is_pilot_env_live_allowed(env: Mapping[str, str] | None = None) -> bool:
    """Fail-closed inspection of ``PHASE_B_LIVE_EXECUTION`` for R21 micro-pilot live arming.

    Returns ``True`` ONLY when ``PHASE_B_LIVE_EXECUTION`` is explicitly ``"1"|"true"|"yes"|"on"``.
    Returns ``False`` when unset, ``"0"|"false"|"off"|"no"``, or any invalid/non-string value.
    Never modifies ``surebet.execution.state_machine.assert_offline_only``.
    """
    source = os.environ if env is None else env
    raw = source.get(PHASE_B_LIVE_EXECUTION_ENV)
    if raw is None or not isinstance(raw, str):
        return False
    norm = raw.strip().lower()
    if norm in _ENV_TRUTHY:
        return True
    if norm in _ENV_FALSEY:
        return False
    # Fail closed on unrecognized garbage values (e.g. "maybe")
    return False


_PILOT_SECRET_KEY_EXACT: frozenset[str] = frozenset(
    {
        "token",
        "bot_token",
        "telegram_token",
        "telegram_bot_token",
        "chat_id",
        "telegram_chat_id",
        "password",
        "passwd",
        "pwd",
        "vnc_password",
        "vnc_passwd",
        "rfbauth",
        "secret",
        "bearer",
        "authorization",
        "proxy_authorization",
        "api_key",
        "apikey",
        "x_api_key",
        "x_auth_token",
        "cookie",
        "cookies",
        "set_cookie",
        "cf_clearance",
        "session_id",
        "sessionid",
        "phpsessid",
        "jsessionid",
        "jwt",
        "proxy_url",
        "proxy_pass",
        "proxy_password",
        "proxy_auth",
        "credential",
        "credentials",
        "private_key",
        "owner_key",
    }
)
_PILOT_SECRET_KEY_TOKENS: frozenset[str] = frozenset(
    {
        "cookie",
        "cookies",
        "authorization",
        "token",
        "password",
        "passwd",
        "pwd",
        "rfbauth",
        "secret",
        "apikey",
        "credential",
        "credentials",
        "sessionid",
        "phpsessid",
        "jsessionid",
        "jwt",
        "bearer",
    }
)

_TG_API_BOT_URL_RE = re.compile(r"https?://api\.telegram\.org/bot[^\s\"'<>]+", re.IGNORECASE)
_TG_BOT_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_-])(?:bot)?\d{6,15}:[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])")
_URL_USERINFO_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^\s/@]+@")
_AUTH_SCHEME_EXT_RE = re.compile(
    r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{4,}(?![A-Za-z0-9._~+/=-])"
)
_JWT_EXT_RE = re.compile(
    r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}(?![A-Za-z0-9_-])"
)
_HEX64_KEY_RE = re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{64}(?![0-9a-fA-F])")
_QUERY_SECRET_EXT_RE = re.compile(
    r"([?&](?:token|access_token|refresh_token|id_token|auth|auth_token|csrf|csrf_token|xsrf_token|password|passwd|pwd|secret|session|session_id|session_token|sid|phpsessid|jsessionid|cookie|api_key|apikey|jwt)=)[^&#\s\"'<>}\]]+",
    re.IGNORECASE,
)
_INLINE_COOKIE_HEADER_RE = re.compile(
    r"(?i)\b((?:set-)?cookie\s*[:=]\s*)[^;\r\n<>\"']+(?:\s*;\s*[^;\r\n<>\"']+)*"
)
_INLINE_AUTH_HEADER_RE = re.compile(
    r"(?i)\b((?:proxy-)?authorization|x-api-key|x-auth-token)\s*[:=]\s*[^\r\n,;<>\"']+"
)
_HTML_INPUT_SECRET_NAME_THEN_VAL_RE = re.compile(
    r"(?i)(<input\b[^>]*\b(?:(?:name|id|data-test|data-testid|data-atid|aria-label|autocomplete)\s*=\s*[\"'][^\"']*(?:csrf|xsrf|token|secret|pass(?:word|wd)?|auth|session|otp|pin|2fa)[^\"']*[\"']|type\s*=\s*[\"']password[\"'])[^>]*\bvalue\s*=\s*[\"'])([^\"']*)([\"'])"
)
_HTML_INPUT_VAL_THEN_SECRET_NAME_RE = re.compile(
    r"(?i)(<input\b[^>]*\bvalue\s*=\s*[\"'])([^\"']*)([\"'][^>]*\b(?:(?:name|id|data-test|data-testid|data-atid|aria-label|autocomplete)\s*=\s*[\"'][^\"']*(?:csrf|xsrf|token|secret|pass(?:word|wd)?|auth|session|otp|pin|2fa)[^\"']*[\"']|type\s*=\s*[\"']password[\"']))"
)
_JSON_SECRET_KV_RE = re.compile(
    r"(?i)([\"'][A-Za-z0-9_.-]*(?:csrf|xsrf|token|secret|pass(?:word|wd)?|cookie|authorization|api_?key|session_?id|phpsessid|jsessionid|rfbauth|cf_clearance)[A-Za-z0-9_.-]*[\"']\s*:\s*[\"'])([^\"'\\]*(?:\\.[^\"'\\]*)*)([\"'])"
)
_INLINE_KV_EXT_RE = re.compile(
    r"(?i)\b((?:vnc_?pass(?:word|wd)?|bot_?token|telegram_?(?:bot_?)?token|rfbauth|proxy_?pass(?:word)?|x_?api_?key|api_?key|apikey|password|passwd|pwd|csrf_?token|xsrf_?token|csrf|auth_?token|session_?token|access_token|refresh_token|id_token|token|secret|session_?id|phpsessid|jsessionid|cf_clearance)\s*[:=]\s*)([^\s,;\"'<>}\]]+)"
)


def _is_pilot_secret_key(key: str) -> bool:
    norm = re.sub(r"[^a-z0-9]+", "_", key.strip().lower()).strip("_")
    if norm in _PILOT_SECRET_KEY_EXACT:
        return True
    parts = [p for p in norm.split("_") if p]
    return any(p in _PILOT_SECRET_KEY_TOKENS for p in parts)


def safe_decimal_str(value: Decimal, *, max_abs_exp: int = 18) -> str:
    """Safely format a finite ``Decimal`` without huge-exponent CPU/RAM expansion."""
    if not isinstance(value, Decimal) or not value.is_finite():
        return "?"
    if abs(value.adjusted()) > max_abs_exp:
        return "?"
    return format(value, "f")


def strip_url_query(url: str) -> str:
    """Strip credentials, query string, and fragment from a URL for safe forensic logging."""
    if not isinstance(url, str) or not url:
        return ""
    redacted = sanitize_pilot_text(url.strip())
    try:
        parts = urlsplit(redacted)
        if parts.scheme and parts.netloc:
            netloc = parts.netloc.rsplit("@", 1)[-1]
            return urlunsplit((parts.scheme, netloc, parts.path, "", ""))
    except ValueError:
        pass
    return redacted.split("?", 1)[0].split("#", 1)[0]


def sanitize_pilot_text(value: str) -> str:
    """Hardened secret redactor covering proxy URLs, Telegram tokens, Basic/Bearer, Cookie, X-API-Key, DOM/JSON secrets, 64-hex keys."""
    if not isinstance(value, str) or not value:
        return value
    if re.search(r'(?i)insufficient_balance\s*:', value):
        return 'insufficient_balance:<REDACTED>'
    out = _TG_API_BOT_URL_RE.sub("https://api.telegram.org/bot<REDACTED>", value)
    out = _URL_USERINFO_RE.sub(r"\1<REDACTED>@", out)
    out = _JWT_EXT_RE.sub("<REDACTED_JWT>", out)
    out = _TG_BOT_TOKEN_RE.sub("<REDACTED_TG_TOKEN>", out)
    out = _HTML_INPUT_SECRET_NAME_THEN_VAL_RE.sub(r"\1<REDACTED>\3", out)
    out = _HTML_INPUT_VAL_THEN_SECRET_NAME_RE.sub(r"\1<REDACTED>\3", out)
    out = _JSON_SECRET_KV_RE.sub(r"\1<REDACTED>\3", out)
    out = _QUERY_SECRET_EXT_RE.sub(r"\1<REDACTED>", out)
    out = _INLINE_COOKIE_HEADER_RE.sub(r"\1<REDACTED>", out)
    out = _INLINE_AUTH_HEADER_RE.sub(lambda m: f"{m.group(1)}: <REDACTED>", out)
    out = _AUTH_SCHEME_EXT_RE.sub(lambda m: f"{m.group(1)} <REDACTED>", out)
    out = _INLINE_KV_EXT_RE.sub(r"\1<REDACTED>", out)
    out = _HEX64_KEY_RE.sub("<REDACTED_KEY>", out)
    return out


def sanitize_pilot_payload(value: Any, *, _depth: int = 0) -> Any:
    """Recursively sanitize any payload/dataclass into JSON-safe secret-free data (bounded depth & Decimal exp)."""
    if _depth > 24:
        return "<TRUNCATED>"
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Decimal):
        return safe_decimal_str(value)
    if isinstance(value, Fraction):
        return f"{value.numerator}/{value.denominator}"
    if isinstance(value, Enum):
        return sanitize_pilot_payload(value.value, _depth=_depth + 1)
    if isinstance(value, str):
        return sanitize_pilot_text(value)
    if isinstance(value, (bytes, bytearray)):
        return "<REDACTED_BYTES>"
    if is_dataclass(value) and not isinstance(value, type):
        return sanitize_pilot_payload(asdict(value), _depth=_depth + 1)
    if isinstance(value, Mapping):
        clean: dict[str, Any] = {}
        for k, v in value.items():
            ks = str(k)
            if _is_pilot_secret_key(ks):
                clean[ks] = "<REDACTED>"
            else:
                clean[ks] = sanitize_pilot_payload(v, _depth=_depth + 1)
        return clean
    if isinstance(value, (list, tuple, set, frozenset)):
        return [sanitize_pilot_payload(item, _depth=_depth + 1) for item in value]
    return sanitize_pilot_text(str(value))


def _freeze_meta(meta: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if not meta:
        return _EMPTY_META
    if not isinstance(meta, Mapping):
        raise TypeError(f"metadata must be a Mapping, got {type(meta).__name__}")
    return MappingProxyType({str(k): v for k, v in meta.items()})


def _parse_minor_cents(raw: Any) -> int | None:
    """Parse strict integer minor EUR cents ONLY (rejects bool, float, Decimal, decimal strings)."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise TypeError("minor cents must not be bool")
    if isinstance(raw, int):
        return raw if 0 <= raw <= 10**12 else None
    if isinstance(raw, str):
        s = raw.strip()
        if not s or len(s) > 13 or not s.isdigit():
            return None
        val = int(s)
        return val if 0 <= val <= 10**12 else None
    return None


def _parse_eur_to_cents(raw: Any) -> int | None:
    """Parse exact EUR units (int EUR, Decimal EUR, str EUR) into non-negative integer cents without float drift.

    ``int(5)`` EUR -> ``500`` cents; ``"5000"`` EUR -> ``500000`` cents; ``"12,50 €"`` -> ``1250`` cents.
    """
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise TypeError("EUR balance must not be bool")
    if isinstance(raw, int):
        if raw < 0 or raw > 10**10:
            return None
        return raw * 100
    if isinstance(raw, Decimal):
        if not raw.is_finite() or raw < 0 or raw.adjusted() > 10 or raw.adjusted() < -10:
            return None
        f = Fraction(raw)
        return (f.numerator * 100) // f.denominator
    if isinstance(raw, str):
        s = (
            raw.strip()
            .replace("€", "")
            .replace("EUR", "")
            .replace("eur", "")
            .replace(" ", "")
            .replace("\xa0", "")
            .replace(",", ".")
        )
        if not s or len(s) > 48:
            return None
        try:
            d = Decimal(s)
        except Exception:
            return None
        if not d.is_finite() or d < 0 or d.adjusted() > 10 or d.adjusted() < -10:
            return None
        f = Fraction(d)
        return (f.numerator * 100) // f.denominator
    if isinstance(raw, float):
        if not math.isfinite(raw) or raw < 0 or raw > 1e10:
            return None
        d = Decimal(str(raw))
        if not d.is_finite() or d.adjusted() > 10 or d.adjusted() < -10:
            return None
        f = Fraction(d)
        return (f.numerator * 100) // f.denominator
    return None


def anomaly_from_access_gate(gate: AccessGateKind) -> PilotAnomalyCode:
    """Map read-only ``AccessGateKind`` to canonical ``PilotAnomalyCode``."""
    if gate == AccessGateKind.NONE:
        return PilotAnomalyCode.NONE
    if gate in (AccessGateKind.LOGIN_REQUIRED, AccessGateKind.HTTP_401_UNAUTHORIZED):
        return PilotAnomalyCode.LOGGED_OUT
    if gate in (AccessGateKind.CAPTCHA, AccessGateKind.CLOUDFLARE_WAF):
        return PilotAnomalyCode.CHALLENGE_2FA_CAPTCHA
    if gate == AccessGateKind.HTTP_407_PROXY_AUTH:
        return PilotAnomalyCode.PROXY_ERROR
    return PilotAnomalyCode.ACCESS_DENIED_WAF


# ---------------------------------------------------------------------------
# Adapter & Session Immutable DTOs
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SessionHealthResult:
    """Typed session & display-only balance snapshot for a canonical session bookmaker."""

    bookmaker: str
    status: PilotSessionStatus
    logged_in: bool
    checked_at: float | None = None
    balance_minor: int | None = None
    currency: str = "EUR"
    needs_attention: bool = False
    attention_reason: str | None = None
    gate: AccessGateKind = AccessGateKind.NONE
    anomaly_code: PilotAnomalyCode = PilotAnomalyCode.NONE
    profile_exists: bool = True
    perms_ok: bool = True
    last_login_at: float | None = None
    login_active: bool = False
    vnc_started_at: float | None = None
    vnc_bind: str | None = None
    vnc_port: int | None = None
    vnc_url: str | None = None
    vnc_ssh_tunnel_cmd: str | None = None
    vnc_idle_timeout_sec: int | None = None
    detail: str = ""
    last_keepalive_at: float | None = None
    keepalive_status: str = "idle"
    keepalive_reason: str | None = None
    auto_relogin_status: str = "idle"
    auto_relogin_reason: str | None = None
    auto_relogin_attempted_at: float | None = None
    auto_relogin_cooldown_until: float | None = None
    manual_vnc_required: bool = False
    # Read from the store only. A snapshot can never set or clear it directly.
    auto_login_hold: str | None = None

    def __post_init__(self) -> None:
        validate_session_bookmaker(self.bookmaker)
        if not isinstance(self.status, PilotSessionStatus):
            raise TypeError("status must be a PilotSessionStatus")
        if type(self.logged_in) is not bool:
            raise TypeError("logged_in must be a bool")
        if type(self.needs_attention) is not bool:
            raise TypeError("needs_attention must be a bool")
        if type(self.login_active) is not bool:
            raise TypeError("login_active must be a bool")
        if type(self.manual_vnc_required) is not bool:
            raise TypeError("manual_vnc_required must be a bool")
        if self.checked_at is not None:
            object.__setattr__(self, "checked_at", require_finite_ts(self.checked_at, "checked_at"))
        if self.last_login_at is not None:
            object.__setattr__(self, "last_login_at", require_finite_ts(self.last_login_at, "last_login_at"))
        if self.vnc_started_at is not None:
            object.__setattr__(self, "vnc_started_at", require_finite_ts(self.vnc_started_at, "vnc_started_at"))
        if self.last_keepalive_at is not None:
            object.__setattr__(
                self, "last_keepalive_at", require_finite_ts(self.last_keepalive_at, "last_keepalive_at")
            )
        if self.auto_relogin_attempted_at is not None:
            object.__setattr__(
                self,
                "auto_relogin_attempted_at",
                require_finite_ts(self.auto_relogin_attempted_at, "auto_relogin_attempted_at"),
            )
        if self.auto_relogin_cooldown_until is not None:
            object.__setattr__(
                self,
                "auto_relogin_cooldown_until",
                require_finite_ts(self.auto_relogin_cooldown_until, "auto_relogin_cooldown_until"),
            )
        ka_st = str(self.keepalive_status or "idle").strip().lower()
        if ka_st not in PILOT_KEEPALIVE_STATUSES:
            ka_st = "idle"
        object.__setattr__(self, "keepalive_status", ka_st)
        ar_st = str(self.auto_relogin_status or "idle").strip().lower()
        if ar_st not in PILOT_RELOGIN_STATUSES:
            ar_st = "idle"
        object.__setattr__(self, "auto_relogin_status", ar_st)
        if self.vnc_port is not None:
            require_strict_int(self.vnc_port, "vnc_port", min_val=5900, max_val=5999)
        if self.vnc_idle_timeout_sec is not None:
            require_strict_int(self.vnc_idle_timeout_sec, "vnc_idle_timeout_sec", min_val=30, max_val=3600)
        if self.balance_minor is not None:
            require_strict_int(self.balance_minor, "balance_minor", min_val=0)
        if self.currency != "EUR":
            raise ValueError(f"Only EUR currency is supported, got {self.currency!r}")
        if not isinstance(self.gate, AccessGateKind):
            raise TypeError("gate must be an AccessGateKind")
        if not isinstance(self.anomaly_code, PilotAnomalyCode):
            raise TypeError("anomaly_code must be a PilotAnomalyCode")
        if self.status == PilotSessionStatus.LOGGED_IN and not self.logged_in:
            raise ValueError("status=LOGGED_IN requires logged_in=True")
        if self.status != PilotSessionStatus.LOGGED_IN and self.logged_in:
            raise ValueError(f"logged_in=True is inconsistent with status={self.status.value}")
        object.__setattr__(self, "detail", sanitize_pilot_text(self.detail))
        # Older exec brokers return a plain logout for logout-rg. Normalize before
        # the engine considers a preflight login using the previous session row.
        if self.status == PilotSessionStatus.LOGGED_OUT and self.detail in _EXPLICIT_LOGOUT_DETAILS:
            object.__setattr__(self, "status", PilotSessionStatus.NEEDS_ATTENTION)
            object.__setattr__(self, "needs_attention", True)
            object.__setattr__(self, "attention_reason", "logout_rg")
            object.__setattr__(self, "balance_minor", None)
            object.__setattr__(self, "anomaly_code", PilotAnomalyCode.UNCERTAIN)
        if self.attention_reason is not None:
            object.__setattr__(self, "attention_reason", session_reason_code(self.attention_reason))
        if self.keepalive_reason is not None:
            object.__setattr__(self, "keepalive_reason", session_reason_code(self.keepalive_reason))
        if self.auto_relogin_reason is not None:
            object.__setattr__(self, "auto_relogin_reason", session_reason_code(self.auto_relogin_reason))
        if self.auto_login_hold is not None:
            object.__setattr__(self, "auto_login_hold", session_reason_code(self.auto_login_hold))
        if self.vnc_bind is not None:
            object.__setattr__(self, "vnc_bind", sanitize_pilot_text(self.vnc_bind))
        if self.vnc_url is not None:
            object.__setattr__(self, "vnc_url", sanitize_pilot_text(self.vnc_url))
        if self.vnc_ssh_tunnel_cmd is not None:
            object.__setattr__(self, "vnc_ssh_tunnel_cmd", sanitize_pilot_text(self.vnc_ssh_tunnel_cmd))

    @property
    def balance_eur(self) -> str | None:
        return format_eur_exact(self.balance_minor)[0]

    @property
    def balance_display(self) -> str | None:
        return format_eur_exact(self.balance_minor)[1]

    def to_api_dict(self, *, now_ts: float | None = None) -> dict[str, Any]:
        bal_eur, bal_disp = format_eur_exact(self.balance_minor)
        eff_port = self.vnc_port if self.vnc_port is not None else PILOT_VNC_PORT
        eff_bind = self.vnc_bind or f"127.0.0.1:{eff_port}"
        eff_url = self.vnc_url or f"vnc://{eff_bind}"
        eff_ssh = self.vnc_ssh_tunnel_cmd or f"ssh -N -L 127.0.0.1:{eff_port}:127.0.0.1:{eff_port} proxmox2"
        eff_idle = self.vnc_idle_timeout_sec if self.vnc_idle_timeout_sec is not None else PILOT_VNC_IDLE_TIMEOUT_SEC
        ref_now = time.time() if now_ts is None else float(now_ts)
        cooldown_rem = (
            max(0, int(math.ceil(float(self.auto_relogin_cooldown_until) - ref_now)))
            if self.auto_relogin_cooldown_until is not None
            else 0
        )
        return {
            "bookmaker": self.bookmaker,
            "status": self.status.value,
            "status_label_sk": PILOT_SESSION_LABELS_SK[self.status],
            "logged_in": self.logged_in,
            "needs_attention": self.needs_attention,
            "attention_reason": self.attention_reason,
            "balance_minor": self.balance_minor,
            "balance_eur": bal_eur,
            "balance_display": bal_disp,
            "currency": self.currency,
            "last_checked_at": self.checked_at,
            "last_login_at": self.last_login_at,
            "login_active": self.login_active,
            "last_keepalive_at": self.last_keepalive_at,
            "keepalive_status": self.keepalive_status,
            "keepalive_reason": self.keepalive_reason,
            "auto_relogin_status": self.auto_relogin_status,
            "auto_relogin_reason": self.auto_relogin_reason,
            "auto_relogin_attempted_at": self.auto_relogin_attempted_at,
            "auto_relogin_cooldown_until": self.auto_relogin_cooldown_until,
            "auto_relogin_cooldown_remaining_sec": cooldown_rem,
            "manual_vnc_required": self.manual_vnc_required,
            "auto_login_hold": bool(self.auto_login_hold),
            "vnc": {
                "active": self.login_active,
                "bind": eff_bind,
                "port": eff_port,
                "vnc_url": eff_url if self.login_active else None,
                "ssh_tunnel_cmd": eff_ssh if self.login_active else None,
                "started_at": self.vnc_started_at if self.login_active else None,
                "idle_timeout_sec": eff_idle,
            },
        }


@dataclass(frozen=True)
class PilotPrepareRequest:
    """Typed immutable request for ``PilotBookmakerAdapter.prepare_leg``."""

    attempt_id: str
    execution_id: str
    command_id: str
    leg_role: LegRole
    bookmaker: str
    stake_cents: int
    expected_odds: Decimal
    requested_at: float
    min_acceptable_odds: Decimal | None = None
    match_url: str | None = None
    match_name: str = ""
    market: str = ""
    selection: str = ""
    outcome: str = ""
    fixture: str = ""
    market_id: str = ""
    selection_id: str = ""
    currency: str = "EUR"
    event_start_at: float | None = None
    metadata: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_META)

    def __post_init__(self) -> None:
        validate_session_bookmaker(self.bookmaker)
        if not isinstance(self.leg_role, LegRole):
            raise TypeError("leg_role must be a LegRole")
        require_strict_int(self.stake_cents, "stake_cents", min_val=1, max_val=4500)
        object.__setattr__(self, "expected_odds", coerce_exact_odds(self.expected_odds, "expected_odds"))
        if self.min_acceptable_odds is not None:
            object.__setattr__(
                self,
                "min_acceptable_odds",
                coerce_exact_odds(self.min_acceptable_odds, "min_acceptable_odds"),
            )
        object.__setattr__(self, "requested_at", require_finite_ts(self.requested_at, "requested_at"))
        if self.event_start_at is not None:
            object.__setattr__(self, "event_start_at", require_finite_ts(self.event_start_at, "event_start_at"))
        if self.currency != "EUR":
            raise ValueError(f"Only EUR currency supported, got {self.currency!r}")
        object.__setattr__(self, "metadata", _freeze_meta(self.metadata))

    @property
    def stake_eur(self) -> int:
        return self.stake_cents // 100


@dataclass(frozen=True, slots=True)
class PilotPageBalance:
    """One amount read from the bookmaker's page. Never logged, persisted or derived from BetTracker."""

    bookmaker: str
    balance_minor: int = field(repr=False)
    observed_at: float
    currency: str = "EUR"

    def __post_init__(self) -> None:
        if (self.bookmaker not in LIVE_CAPABILITIES or self.currency != "EUR"
                or type(self.balance_minor) is not int or self.balance_minor < 0
                or type(self.observed_at) not in (int, float) or not 0 < self.observed_at < math.inf):
            raise PilotConflictError("availability_unknown")

    @classmethod
    def from_wire(cls, raw: Any) -> PilotPageBalance | None:
        """Anything except one complete observation is unknown, never zero."""
        if not isinstance(raw, Mapping) or set(raw) != {"bookmaker", "balance_minor", "observed_at", "currency"}:
            return None
        try:
            return cls(**raw)
        except (PilotConflictError, TypeError):
            return None

    @classmethod
    def from_session(cls, health: SessionHealthResult) -> PilotPageBalance | None:
        if not health.logged_in or health.status != PilotSessionStatus.LOGGED_IN or health.needs_attention:
            return None
        return cls.from_wire(dict(bookmaker=health.bookmaker, balance_minor=health.balance_minor,
                                  observed_at=health.checked_at, currency=health.currency))

    def covers(self, bookmaker: str, cents: int, now: float) -> bool:
        return (self.bookmaker == bookmaker and self.balance_minor >= cents
                and 0 <= now - self.observed_at <= PILOT_PAGE_BALANCE_MAX_AGE_SEC)


@dataclass(frozen=True)
class PilotPrepareResult:
    """Typed immutable response from ``PilotBookmakerAdapter.prepare_leg``."""

    status: PrepareStatus
    bookmaker: str
    observed_at: float
    live_odds: Decimal | None = None
    max_stake_cents: int | None = None
    selection_open: bool = True
    storno_available: bool | None = None
    ticket_storno_deadline_at: float | None = None
    prepare_token: str | None = None
    anomaly_code: PilotAnomalyCode = PilotAnomalyCode.NONE
    reason: str = ""
    metadata: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_META)
    page_balance: PilotPageBalance | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.status, PrepareStatus):
            raise TypeError("status must be a PrepareStatus")
        if self.page_balance is not None and (
                type(self.page_balance) is not PilotPageBalance or self.page_balance.bookmaker != self.bookmaker):
            raise TypeError("page_balance must be this bookmaker's PilotPageBalance")
        validate_session_bookmaker(self.bookmaker)
        object.__setattr__(self, "observed_at", require_finite_ts(self.observed_at, "observed_at"))
        if self.live_odds is not None:
            object.__setattr__(self, "live_odds", coerce_exact_odds(self.live_odds, "live_odds"))
        if self.max_stake_cents is not None:
            require_strict_int(self.max_stake_cents, "max_stake_cents", min_val=0)
        if type(self.selection_open) is not bool:
            raise TypeError("selection_open must be bool")
        if self.storno_available is not None and type(self.storno_available) is not bool:
            raise TypeError("storno_available must be bool or None")
        if self.ticket_storno_deadline_at is not None:
            object.__setattr__(
                self,
                "ticket_storno_deadline_at",
                require_finite_ts(self.ticket_storno_deadline_at, "ticket_storno_deadline_at"),
            )
        if not isinstance(self.anomaly_code, PilotAnomalyCode):
            raise TypeError("anomaly_code must be a PilotAnomalyCode")
        if self.status in (PrepareStatus.READY, PrepareStatus.ODDS_SHIFTED, PrepareStatus.CAPPED):
            if self.live_odds is None:
                raise ValueError(f"PrepareStatus.{self.status.value} requires live_odds")
            if not self.selection_open:
                raise ValueError(f"PrepareStatus.{self.status.value} requires selection_open=True")
        if self.status == PrepareStatus.CAPPED and self.max_stake_cents is None:
            raise ValueError("PrepareStatus.CAPPED requires max_stake_cents")
        object.__setattr__(self, "reason", sanitize_pilot_text(self.reason))
        object.__setattr__(self, "metadata", _freeze_meta(self.metadata))


@dataclass(frozen=True)
class PilotSubmitRequest:
    """Typed immutable request for ``PilotBookmakerAdapter.submit_leg``."""

    attempt_id: str
    execution_id: str
    intent_id: str
    command_id: str
    leg_role: LegRole
    bookmaker: str
    stake_cents: int
    expected_odds: Decimal
    submitted_at: float
    min_acceptable_odds: Decimal | None = None
    prepare_token: str | None = None
    armed_token: str | None = None
    match_url: str | None = None
    match_name: str = ""
    market: str = ""
    selection: str = ""
    outcome: str = ""
    fixture: str = ""
    market_id: str = ""
    selection_id: str = ""
    currency: str = "EUR"
    metadata: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_META)

    def __post_init__(self) -> None:
        validate_pilot_bookmaker(self.bookmaker)
        if not isinstance(self.leg_role, LegRole):
            raise TypeError("leg_role must be a LegRole")
        require_strict_int(self.stake_cents, "stake_cents", min_val=1, max_val=4500)
        if self.stake_cents % 100 != 0:
            raise ValueError(f"Pilot submit stake_cents must be whole euros (multiple of 100), got {self.stake_cents}")
        object.__setattr__(self, "expected_odds", coerce_exact_odds(self.expected_odds, "expected_odds"))
        if self.min_acceptable_odds is not None:
            object.__setattr__(
                self,
                "min_acceptable_odds",
                coerce_exact_odds(self.min_acceptable_odds, "min_acceptable_odds"),
            )
        object.__setattr__(self, "submitted_at", require_finite_ts(self.submitted_at, "submitted_at"))
        if self.currency != "EUR":
            raise ValueError(f"Only EUR currency supported, got {self.currency!r}")
        object.__setattr__(self, "metadata", _freeze_meta(self.metadata))

    @property
    def stake_eur(self) -> int:
        return self.stake_cents // 100


@dataclass(frozen=True)
class PilotSubmitResult:
    """Observed response. Only receipt-side identifiers may bind a fill or refusal."""

    status: PilotSubmitStatus
    bookmaker: str
    observed_at: float
    ticket_id: str | None = None
    accepted_cents: int | None = None
    accepted_odds: Decimal | None = None
    accepted_at: float | None = None
    storno_activated: bool | None = None
    ticket_storno_deadline_at: float | None = None
    anomaly_code: PilotAnomalyCode = PilotAnomalyCode.NONE
    reason: str = ""
    metadata: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_META)
    fixture: str | None = None
    market_id: str | None = None
    selection_id: str | None = None
    outcome: str | None = None
    missing_receipt_bookmaker: bool = False
    intent_id: str | None = None
    provider_proof: ProviderOutcomeProof | None = field(default=None, repr=False)
    pressed_at: float | None = None
    pending_delivery: dict | None = field(default=None, repr=False)

    def bind(self, expected: PilotSubmitRequest | PilotLegInput, role: LegRole, *, raw: Any = None) -> PilotSubmitResult:
        """Preserve possible exposure, but never book or cancel an unbound ticket."""
        if self.status not in (PilotSubmitStatus.ACCEPTED, PilotSubmitStatus.CAPPED, PilotSubmitStatus.REJECTED):
            return self
        response = self
        if raw is not None and self.intent_id is None:
            response = replace(self, intent_id=_first_attr(raw, "intent_id"))
        evidence = (response,) if raw is None else (response, raw)
        same = not self.missing_receipt_bookmaker and all(submit_selection_matches(expected, r) for r in evidence)
        reason = "submit_identity_mismatch"
        if same and (not isinstance(expected, PilotSubmitRequest) or expected.leg_role == role):
            if self.status == PilotSubmitStatus.REJECTED:
                if isinstance(expected, PilotSubmitRequest) and all(
                        _first_attr(r, "observed_at") == response.observed_at
                        and submit_refusal_matches(r, expected.intent_id, expected.submitted_at) for r in evidence):
                    return response
                reason = "submit_refusal_unproven"
            elif all(submit_fill_intent_matches(expected, r) for r in evidence):
                return response
            else:
                reason = "submit_intent_mismatch"
        return replace(response, status=PilotSubmitStatus.UNCERTAIN, anomaly_code=PilotAnomalyCode.UNCERTAIN,
                       reason=f"{role.value.lower()}_{reason}",
                       missing_receipt_bookmaker=self.missing_receipt_bookmaker or (
                           raw is not None and not _first_attr(raw, "bookmaker")))

    def audit_identity(self, expected: PilotLegInput | PilotSubmitRequest) -> dict[str, Any]:
        """Correlate a possible exposure without copying arbitrary receipt text to the audit."""
        def fingerprint(value: Any) -> str | None:
            if type(value) is not str or not value.strip():
                return None
            return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()[:24]

        planned = {key: fingerprint(getattr(expected, key)) for key in _SUBMIT_ID_FIELDS}
        observed = {key: fingerprint(getattr(self, key)) for key in _SUBMIT_ID_FIELDS}
        if self.missing_receipt_bookmaker:
            observed["bookmaker"] = None
        return {"planned": planned, "observed": observed, "ticket": fingerprint(self.ticket_id),
                "mismatches": [key for key in planned if not observed[key] or observed[key] != planned[key]]}

    def __post_init__(self) -> None:
        if not isinstance(self.status, PilotSubmitStatus):
            raise TypeError("status must be a PilotSubmitStatus")
        validate_pilot_bookmaker(self.bookmaker)
        object.__setattr__(self, "observed_at", require_finite_ts(self.observed_at, "observed_at"))
        if self.ticket_id is not None:
            tid = self.ticket_id.strip()
            if not tid:
                raise ValueError("ticket_id must not be empty string")
            object.__setattr__(self, "ticket_id", tid)
        if self.accepted_cents is not None:
            require_strict_int(self.accepted_cents, "accepted_cents", min_val=1)
        if self.accepted_odds is not None:
            object.__setattr__(self, "accepted_odds", coerce_exact_odds(self.accepted_odds, "accepted_odds"))
        if self.accepted_at is not None:
            object.__setattr__(self, "accepted_at", require_finite_ts(self.accepted_at, "accepted_at"))
        if not isinstance(self.anomaly_code, PilotAnomalyCode):
            raise TypeError("anomaly_code must be a PilotAnomalyCode")
        if self.status in (PilotSubmitStatus.ACCEPTED, PilotSubmitStatus.CAPPED):
            if not self.ticket_id or self.accepted_cents is None or self.accepted_odds is None or self.accepted_at is None:
                raise ValueError(
                    f"PilotSubmitStatus.{self.status.value} requires ticket_id, accepted_cents, accepted_odds, accepted_at"
                )
        if self.storno_activated is not None and type(self.storno_activated) is not bool:
            raise ValueError("invalid storno activation")
        if self.ticket_storno_deadline_at is not None:
            require_finite_ts(self.ticket_storno_deadline_at, "ticket_storno_deadline_at")
        if self.status in (PilotSubmitStatus.REJECTED, PilotSubmitStatus.DRY_RUN_STOPPED) and any(
            x is not None for x in (self.accepted_cents, self.ticket_id, self.accepted_at, self.accepted_odds)
        ):
            raise ValueError("Conflicting submit evidence")
        object.__setattr__(self, "reason", sanitize_pilot_text(self.reason))
        object.__setattr__(self, "metadata", _freeze_meta(self.metadata))


@dataclass(frozen=True)
class PilotCancelResult:
    """Typed immutable response from ``PilotBookmakerAdapter.cancel_leg_online``."""

    status: PilotCancelStatus
    bookmaker: str
    ticket_id: str
    observed_at: float
    evidence: DualProofCancellationEvidence = field(default_factory=DualProofCancellationEvidence)
    anomaly_code: PilotAnomalyCode = PilotAnomalyCode.NONE
    reason: str = ""
    metadata: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_META)

    def __post_init__(self) -> None:
        if not isinstance(self.status, PilotCancelStatus):
            raise TypeError("status must be a PilotCancelStatus")
        validate_pilot_bookmaker(self.bookmaker)
        if not isinstance(self.ticket_id, str) or not self.ticket_id.strip():
            raise ValueError("ticket_id must be non-empty")
        if self.ticket_id != self.ticket_id.strip():
            raise ValueError("refund_unbound")
        object.__setattr__(self, "observed_at", require_finite_ts(self.observed_at, "observed_at"))
        if not isinstance(self.evidence, DualProofCancellationEvidence):
            raise TypeError("evidence must be a DualProofCancellationEvidence")
        if not isinstance(self.anomaly_code, PilotAnomalyCode):
            raise TypeError("anomaly_code must be a PilotAnomalyCode")
        object.__setattr__(self, "reason", sanitize_pilot_text(self.reason))
        object.__setattr__(self, "metadata", _freeze_meta(self.metadata))


@dataclass(frozen=True)
class PilotTicketStatusResult:
    """Typed immutable response from ``PilotBookmakerAdapter.query_ticket_status``."""

    status: TicketStatus
    bookmaker: str
    observed_at: float
    ticket_id: str | None = None
    accepted_cents: int | None = None
    accepted_odds: Decimal | None = None
    accepted_at: float | None = None
    provider_proof: ProviderOutcomeProof | None = None
    dual_proof: DualProofCancellationEvidence | None = None
    anomaly_code: PilotAnomalyCode = PilotAnomalyCode.NONE
    reason: str = ""
    metadata: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_META)

    def __post_init__(self) -> None:
        if not isinstance(self.status, TicketStatus):
            raise TypeError("status must be a TicketStatus")
        validate_pilot_bookmaker(self.bookmaker)
        object.__setattr__(self, "observed_at", require_finite_ts(self.observed_at, "observed_at"))
        if self.accepted_cents is not None:
            require_strict_int(self.accepted_cents, "accepted_cents", min_val=1)
        if self.accepted_odds is not None:
            object.__setattr__(self, "accepted_odds", coerce_exact_odds(self.accepted_odds, "accepted_odds"))
        if self.accepted_at is not None:
            object.__setattr__(self, "accepted_at", require_finite_ts(self.accepted_at, "accepted_at"))
        if not isinstance(self.anomaly_code, PilotAnomalyCode):
            raise TypeError("anomaly_code must be a PilotAnomalyCode")
        object.__setattr__(self, "reason", sanitize_pilot_text(self.reason))
        object.__setattr__(self, "metadata", _freeze_meta(self.metadata))


# ---------------------------------------------------------------------------
# Opportunity Input & Gate Decision DTOs
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PilotLegInput:
    """Single leg of a candidate 2-leg micro-pilot opportunity."""

    bookmaker: str
    price: Decimal | Fraction | str | int
    outcome: str
    fixture: str
    market_id: str
    selection_id: str
    confirmed_at: float | None = None
    status: str = "open"
    currency: str = "EUR"
    semantics: Mapping[str, Any] | None = None
    event_start_at: float | None = None
    is_live: bool = False
    storno_verified: bool = True
    storno_activated: bool = True
    ticket_storno_deadline_at: float | None = None
    match_url: str | None = None
    event_name: str = ""
    home: str = ""
    away: str = ""
    sport: str = ""
    league: str = ""
    market_name: str = ""
    selection_name: str = ""
    type_id: str = ""
    observed_at: float | None = None
    extra: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_META)
    rules_version: str | None = None
    native_role: str | None = None
    native_orientation: str = "same"


@dataclass(frozen=True)
class PilotOpportunity:
    """Candidate opportunity evaluated and executed by ``PilotEngine``.

    Preserves Scanner/Inspector's raw identity and settlement statuses verbatim
    without ever mutating or weakening upstream classifications.
    """

    opportunity_id: str
    sport: str
    market: str
    legs: tuple[PilotLegInput, ...]
    home: str = ""
    away: str = ""
    match_name: str = ""
    competition: str = ""
    event: EventIdentity | Mapping[str, Any] | None = None
    detected_at: float | None = None
    pilot_dispatched_at: float | None = None
    event_start_at: float | None = None
    is_live: bool = False
    # Raw Scanner/Inspector classifications (NEVER mutated by pilot!)
    settlement: str | None = None              # "verified" | "unverified" | "incompatible" | None
    settlement_status: str | None = None       # "compatible" | "verified" | "incompatible" | "unknown" | None
    settlement_completed: str | None = None    # Tier-1 completed
    settlement_tiers: Mapping[str, Any] | None = None  # {"completed": ..., "postponement": ...}
    identity_verified: bool = False
    identity_status: str = "unverified"        # "verified" | "unverified" | "provisional" | "expired" | "conflict" | "mismatch" | "revoked"
    identity_conflict: bool = False
    identity_valid_until: float | None = None
    extra: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_META)
    settlement_proof: Mapping[str, Any] | None = None
    settlement_risk_codes: list[str] | None = None
    settlement_conflict: bool = False

    def resolved_match_name(self) -> str:
        if self.match_name.strip():
            return self.match_name.strip()
        if self.home.strip() and self.away.strip():
            return f"{self.home.strip()} - {self.away.strip()}"
        for lg in self.legs:
            if lg.event_name.strip():
                return lg.event_name.strip()
        return self.opportunity_id


@dataclass(frozen=True)
class PilotGateDecision:
    """Deterministic result of R21 micro-pilot pre-execution gate."""

    allowed: bool
    blocks: tuple[str, ...]
    warnings: tuple[str, ...]
    unverified_pilot_override: bool
    unverified_override_reasons: tuple[str, ...]
    diagnostic_identity_override: bool = False
    leg1: PilotLegInput | None = None
    leg2: PilotLegInput | None = None
    leg1_stake_cents: int = 0
    leg2_stake_cents: int = 0
    worst_net_cents: int | None = None
    actual_roi_pct: Decimal | None = None
    live_would_skip_reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class PilotAttemptResult:
    """Structured final result of ``PilotEngine.execute_opportunity``."""

    attempt_id: str
    execution_id: str
    mode: str                                 # "DRY_RUN" | "LIVE"
    status: PilotAttemptStatus
    execution_state: ExecutionState | None
    allowed: bool
    blocks: tuple[str, ...] = ()
    unverified_pilot_override: bool = False
    unverified_override_reasons: tuple[str, ...] = ()
    diagnostic_identity_override: bool = False
    leg1_ticket_id: str | None = None
    leg2_ticket_id: str | None = None
    leg1_accepted_cents: int | None = None
    leg2_accepted_cents: int | None = None
    leg1_accepted_odds: Decimal | None = None
    leg2_accepted_odds: Decimal | None = None
    guaranteed_net_cents: int | None = None
    storno_triggered: bool = False
    storno_confirmed: bool = False
    anomaly_code: PilotAnomalyCode = PilotAnomalyCode.NONE
    halt_triggered: bool = False
    reason: str = ""
    audit_dir: str | None = None
    latency_waterfall: Mapping[str, Any] | None = None
    live_would_skip_reasons: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# Protocols (Audit Sink, Adapters, Ledger Bridge, Telegram Notifier)
# ---------------------------------------------------------------------------

@runtime_checkable
class AuditStepRecorder(Protocol):
    """Per-attempt forensic audit recorder passed to adapters & used by PilotEngine."""

    @property
    def attempt_id(self) -> str: ...

    @property
    def attempt_dir(self) -> Path: ...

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
        before_screenshot: str | None = None,
        after_screenshot: str | None = None,
        marked_screenshot: str | None = None,
        dom_snapshot: str | None = None,
        mark_click: bool | None = None,
        marker_source: str | None = None,
        meta: Mapping[str, Any] | None = None,
        ts: float | str | None = None,
    ) -> dict[str, Any]: ...

    def save_screenshot(
        self,
        *,
        step_seq: int,
        action: str,
        phase: str,
        png_bytes: bytes,
    ) -> str: ...

    def save_dom_snapshot(
        self,
        *,
        step_seq: int,
        action: str,
        dom_html: str | bytes | None = None,
    ) -> str: ...


@runtime_checkable
class PilotBookmakerAdapter(Protocol):
    """Strict micro-pilot adapter contract implemented by FortunaSKAdapter & NikeSKAdapter."""

    @property
    def bookmaker(self) -> str:
        """Exact canonical bookmaker: 'FortunaSK' or 'NikeSK'."""
        ...

    @property
    def adapter_name(self) -> str:
        """Stable identifier of the adapter implementation."""
        ...

    @property
    def is_offline_mock(self) -> bool:
        """True strictly for offline test/mock adapters."""
        ...

    def check_session_health(self, *, timeout_sec: float = 15.0) -> SessionHealthResult:
        """Read-only check of login state, access gates, and display-only balance."""
        ...

    def prepare_leg(
        self,
        request: PilotPrepareRequest,
        *,
        audit: AuditStepRecorder | None = None,
    ) -> PilotPrepareResult:
        """Live odds/cap/storno re-verification & betslip preparation (0 submit clicks)."""
        ...

    def submit_leg(
        self,
        request: PilotSubmitRequest,
        *,
        dry_run: bool = True,
        audit: AuditStepRecorder | None = None,
    ) -> PilotSubmitResult:
        """Single-attempt leg submission. Default dry_run=True halts before Submit with 0 clicks."""
        ...

    def cancel_leg_online(
        self,
        request: CancelTicketRequest,
        *,
        dry_run: bool = True,
        audit: AuditStepRecorder | None = None,
    ) -> PilotCancelResult:
        """Online storno cancellation returning DualProofCancellationEvidence (never balance delta alone)."""
        ...

    def query_ticket_status(
        self,
        request: TicketStatusRequest,
        *,
        audit: AuditStepRecorder | None = None,
    ) -> PilotTicketStatusResult:
        """Read-only ticket status / delayed dual-proof verification query."""
        ...


# ---------------------------------------------------------------------------
# Compatibility Adapter Wrapper for AG-ADAPTERS-FN kwarg-style methods
# ---------------------------------------------------------------------------

def _enum_val(val: Any) -> Any:
    """Unwrap Python 3.11+ ``(str, Enum)`` members safely (``str(MyStrEnum.X)`` -> ``'MyStrEnum.X'``!)."""
    return val.value if isinstance(val, Enum) else val


def _enum_str(val: Any, default: str = "") -> str:
    unwrapped = _enum_val(val)
    if unwrapped is None:
        return default
    return str(unwrapped)


def _coerce_prepare_status(val: Any) -> PrepareStatus:
    if isinstance(val, PrepareStatus):
        return val
    s = _enum_str(val, "UNCERTAIN").strip().upper() or "UNCERTAIN"
    mapping = {
        "READY": PrepareStatus.READY,
        "OK": PrepareStatus.READY,
        "ODDS_SHIFTED": PrepareStatus.ODDS_SHIFTED,
        "ODDS_DROPPED": PrepareStatus.ODDS_SHIFTED,
        "CAPPED": PrepareStatus.CAPPED,
        "STAKE_CAPPED": PrepareStatus.CAPPED,
        "REJECTED": PrepareStatus.REJECTED,
        "INVALID_STAKE": PrepareStatus.REJECTED,
        "BETSLIP_NOT_EMPTY": PrepareStatus.REJECTED,
        "SELECTION_NOT_FOUND": PrepareStatus.REJECTED,
        "SELECTION_SUSPENDED": PrepareStatus.REJECTED,
        "PAYOUT_MISMATCH": PrepareStatus.REJECTED,
        "SUBMIT_UNAVAILABLE": PrepareStatus.REJECTED,
        "SELECTION_AMBIGUOUS": PrepareStatus.UNCERTAIN,
        "SESSION_UNHEALTHY": PrepareStatus.UNCERTAIN,
        "NAVIGATION_ERROR": PrepareStatus.UNCERTAIN,
        "ERROR": PrepareStatus.UNCERTAIN,
        "UNCERTAIN": PrepareStatus.UNCERTAIN,
    }
    return mapping.get(s, PrepareStatus.UNCERTAIN)


def _coerce_submit_status(val: Any) -> PilotSubmitStatus:
    if isinstance(val, PilotSubmitStatus):
        return val
    s = _enum_str(val, "UNCERTAIN").strip().upper() or "UNCERTAIN"
    mapping = {
        "ACCEPTED": PilotSubmitStatus.ACCEPTED,
        "CONFIRMED": PilotSubmitStatus.ACCEPTED,
        "CAPPED": PilotSubmitStatus.CAPPED,
        "PARTIAL_ACCEPT": PilotSubmitStatus.CAPPED,
        "REJECTED": PilotSubmitStatus.REJECTED,
        "UNCERTAIN": PilotSubmitStatus.UNCERTAIN,
        "DRY_RUN_STOPPED": PilotSubmitStatus.DRY_RUN_STOPPED,
        "DRY_RUN_HALT": PilotSubmitStatus.DRY_RUN_STOPPED,
        "DRY_RUN": PilotSubmitStatus.DRY_RUN_STOPPED,
        "STOPPED_BEFORE_SUBMIT": PilotSubmitStatus.DRY_RUN_STOPPED,
    }
    return mapping.get(s, PilotSubmitStatus.UNCERTAIN)


def _coerce_cancel_status(val: Any) -> PilotCancelStatus:
    if isinstance(val, PilotCancelStatus):
        return val
    s = _enum_str(val, "UNCERTAIN").strip().upper() or "UNCERTAIN"
    mapping = {
        "CANCELLED": PilotCancelStatus.CANCELLED,
        "CONFIRMED": PilotCancelStatus.CANCELLED,
        "STORNO_CONFIRMED": PilotCancelStatus.CANCELLED,
        "REJECTED_WINDOW_EXPIRED": PilotCancelStatus.REJECTED_WINDOW_EXPIRED,
        "WINDOW_EXPIRED": PilotCancelStatus.REJECTED_WINDOW_EXPIRED,
        "REJECTED_UNAVAILABLE": PilotCancelStatus.REJECTED_UNAVAILABLE,
        "REJECTED": PilotCancelStatus.REJECTED,
        "STORNO_FAILED": PilotCancelStatus.REJECTED,
        "STORNO_UNVERIFIED": PilotCancelStatus.STORNO_UNVERIFIED,
        "UNCERTAIN": PilotCancelStatus.UNCERTAIN,
        "DRY_RUN_STOPPED": PilotCancelStatus.DRY_RUN_STOPPED,
        "DRY_RUN_HALT": PilotCancelStatus.DRY_RUN_STOPPED,
    }
    return mapping.get(s, PilotCancelStatus.UNCERTAIN)


def _coerce_ticket_status(val: Any) -> TicketStatus:
    if isinstance(val, TicketStatus):
        return val
    s = _enum_str(val, "UNKNOWN").strip().upper() or "UNKNOWN"
    mapping = {
        "ACCEPTED": TicketStatus.CONFIRMED,
        "CONFIRMED": TicketStatus.CONFIRMED,
        "OPEN": TicketStatus.CONFIRMED,
        "CAPPED": TicketStatus.CAPPED,
        "REJECTED": TicketStatus.REJECTED,
        "CANCELLED": TicketStatus.CANCELLED,
        "STORNO_CONFIRMED": TicketStatus.CANCELLED,
        "VOID": TicketStatus.CANCELLED,
        "NOT_FOUND": TicketStatus.UNKNOWN,
        "PENDING": TicketStatus.PENDING,
        "UNKNOWN": TicketStatus.UNKNOWN,
    }
    if s in mapping:
        return mapping[s]
    for member in TicketStatus:
        if member.value.upper() == s or member.name.upper() == s:
            return member
    return TicketStatus.UNKNOWN


def _coerce_anomaly_code(val: Any) -> PilotAnomalyCode:
    if isinstance(val, PilotAnomalyCode):
        return val
    if val is None or val == "":
        return PilotAnomalyCode.NONE
    norm = _enum_str(val, "").strip().lower()
    if not norm:
        return PilotAnomalyCode.NONE
    explicit = {
        "none": PilotAnomalyCode.NONE,
        "healthy": PilotAnomalyCode.NONE,
        "ok": PilotAnomalyCode.NONE,
        "logged_out": PilotAnomalyCode.LOGGED_OUT,
        "session_unhealthy": PilotAnomalyCode.LOGGED_OUT,
        "challenge_2fa": PilotAnomalyCode.CHALLENGE_2FA_CAPTCHA,
        "captcha": PilotAnomalyCode.CHALLENGE_2FA_CAPTCHA,
        "challenge_2fa_captcha": PilotAnomalyCode.CHALLENGE_2FA_CAPTCHA,
        "waf_blocked": PilotAnomalyCode.ACCESS_DENIED_WAF,
        "http_blocked": PilotAnomalyCode.ACCESS_DENIED_WAF,
        "maintenance": PilotAnomalyCode.ACCESS_DENIED_WAF,
        "geo_block": PilotAnomalyCode.ACCESS_DENIED_WAF,
        "access_denied_waf": PilotAnomalyCode.ACCESS_DENIED_WAF,
        "proxy_error": PilotAnomalyCode.PROXY_ERROR,
        "unknown": PilotAnomalyCode.UNCERTAIN,
        "uncertain": PilotAnomalyCode.UNCERTAIN,
        "navigation_error": PilotAnomalyCode.UNCERTAIN,
        "selection_ambiguous": PilotAnomalyCode.DOM_SELECTOR_MISSING,
        "submit_unavailable": PilotAnomalyCode.DOM_SELECTOR_MISSING,
        "storno_failed": PilotAnomalyCode.STORNO_FAILED,
        "storno_unverified": PilotAnomalyCode.STORNO_UNVERIFIED,
    }
    if norm in explicit:
        return explicit[norm]
    for member in PilotAnomalyCode:
        if member.value == norm or member.name.lower() == norm:
            return member
    return PilotAnomalyCode.UNCERTAIN


def _coerce_access_gate_kind(val: Any) -> AccessGateKind:
    if isinstance(val, AccessGateKind):
        return val
    if val is None or val == "":
        return AccessGateKind.NONE
    norm = _enum_str(val, "").strip().lower()
    if not norm:
        return AccessGateKind.NONE
    for member in AccessGateKind:
        if member.value == norm or member.name.lower() == norm:
            return member
    return AccessGateKind.NONE


def _consistent_session_success(raw: Any, gate: Mapping[str, Any]) -> bool:
    """Every supplied explanation must independently agree with the positive status."""
    nested = (_attr(raw, "metadata"), _attr(raw, "session"), gate, gate.get("signals"))
    if any(obj is not None and not isinstance(obj, Mapping) for obj in nested):
        return False
    for source in (raw, *nested):
        if source is None:
            continue
        if (_attr(source, "attention_reason") not in (None, "")
                or any(_attr(source, key) not in (None, "") for key in ("error", "error_text", "defer_reason"))
                or any(_attr(source, key, True) is not True for key in ("logged_in", "account_authenticated", "healthy"))
                or any(_attr(source, key, False) is not False for key in (
                    "needs_attention", "guest_detected", "session_expired", "deferred", "transient", "loading_failed",
                    "has_captcha", "has_challenge", "has_maintenance", "has_geo_block", "login_wall_blocking_content"))
                or any(_enum_str(_attr(source, key)).lower() not in ("", "logged_in", "healthy", "ok")
                       for key in ("status", "session_state"))):
            return False
        if source is not raw and (
                source.get("ok", True) is not True or source.get("anomaly_code") not in (None, "", "none")
                or source.get("gate_kind") not in (None, "", "none") or source.get("gate_blocked", False) is not False
                or any(key in source and http_problem(source[key]) for key in ("http_status", "upstream_http_status"))):
            return False
        for key in ("reason", "detail", "gate_reason"):
            value = _attr(source, key)
            if value is None or value == "":
                continue
            if type(value) is not str:
                return False
            if value in _SESSION_SUCCESS_CODES or (value == "none" and (source is gate or key == "gate_reason")):
                continue
            # Exact legacy check-session CLI detail, tied to the same probe and bookmaker.
            book = _attr(raw, "bookmaker")
            if not (key == "detail" and source is raw and _attr(raw, "reason") == "probe_authenticated"
                    and book in SESSION_BOOKMAKERS
                    and value == f"Probe verified authenticated session evidence for {book}."):
                return False
    return gate.get("reason") in (None, "", "ok", "none")


def _session_verdict(raw: Any) -> tuple[PilotSessionStatus, PilotAnomalyCode, str | None]:
    """Only an observed guest may trigger relogin. A gate overrides guest hints."""
    status = _enum_str(_first_attr(raw, "status", "session_state")).strip().lower()
    nested = _first_attr(raw, "gate")
    gate_data = nested if isinstance(nested, Mapping) else {}
    gates = (_first_attr(raw, "gate_kind"), gate_data.get("kind") if isinstance(nested, Mapping) else nested)
    gate = next((name for value in gates if (name := _enum_str(value).strip().lower())
                 not in ("", "none", "ok")), "")
    reason = _enum_str(_attr(raw, "attention_reason") or _attr(raw, "reason"))
    anom = _coerce_anomaly_code(_first_attr(raw, "anomaly_code"))
    attention = PilotSessionStatus.NEEDS_ATTENTION
    if _first_attr(raw, "detail") in _EXPLICIT_LOGOUT_DETAILS:
        return attention, PilotAnomalyCode.UNCERTAIN, "logout_rg"
    stop = session_blocking_reason(raw) if isinstance(raw, Mapping) else None
    if gate and (not stop or gate in _SESSION_STOPS):
        blocked = anomaly_from_access_gate(_coerce_access_gate_kind(gate))
        if blocked in (PilotAnomalyCode.NONE, PilotAnomalyCode.LOGGED_OUT):
            blocked = PilotAnomalyCode.UNCERTAIN
        return attention, blocked, session_reason_code(reason if reason == f"access_gate_blocked:{gate}" else gate)
    # A provider STOP may accompany an unrelated, even malformed diagnostic.
    # Never discard it just because another field was read first.
    meta = _attr(raw, "metadata")
    for candidate in (stop, _attr(raw, "attention_reason"), _attr(raw, "reason"), _attr(raw, "gate_reason"),
                      _attr(raw, "detail"), gate_data.get("reason"),
                      meta.get("gate_reason") if isinstance(meta, Mapping) else None):
        if type(candidate) is not str:
            continue
        candidate = session_reason_code(candidate)
        code = candidate.removeprefix("access_gate_blocked:")
        if code in ("captcha", "challenge_2fa", "challenge_2fa_captcha", "2fa"):
            return attention, PilotAnomalyCode.CHALLENGE_2FA_CAPTCHA, candidate
        if code in ("cloudflare_waf", "waf_blocked", "access_denied_waf", "unexpected_origin",
                    "maintenance", "geo_block", "http_redirect_302", "http_401_unauthorized",
                    "http_403_forbidden", "http_429_rate_limit") or (
                code.startswith("http_4") and is_session_gate_code(code)):
            return attention, PilotAnomalyCode.ACCESS_DENIED_WAF, candidate
        if code == "logout_rg" or candidate == stop:
            return attention, PilotAnomalyCode.UNCERTAIN, candidate
    for key in ("http_status", "upstream_http_status"):
        code = _first_attr(raw, key)
        if code is not None and (failure := http_problem(code)):
            return attention, PilotAnomalyCode.UNCERTAIN, failure
    if _attr(raw, "dry_run", False) is not False:
        return attention, PilotAnomalyCode.UNCERTAIN, "session_unconfirmed"
    if (gate_data.get("blocked", False) is not False or _first_attr(raw, "gate_blocked")
            or _first_attr(raw, "ok", default=True) is not True or _first_attr(raw, "deferred")):
        return attention, PilotAnomalyCode.UNCERTAIN, reason or "needs_attention"
    logged = _first_attr(raw, "logged_in")
    if (logged is not None and type(logged) is not bool
            or (logged is True and (status in ("logged_out", "guest", "anonymous", "login_required", "expired")
                                    or _first_attr(raw, "guest_detected") or _first_attr(raw, "session_expired")))
            or (status == "logged_in" and logged is not True)):
        return attention, PilotAnomalyCode.UNCERTAIN, "conflicting_session"
    if _first_attr(raw, "attention_reason") or reason.startswith("access_gate_blocked:"):
        return attention, anom if anom != PilotAnomalyCode.NONE else PilotAnomalyCode.UNCERTAIN, reason
    if status in ("challenge", "challenge_2fa", "captcha", "challenge_2fa_captcha"):
        anom = PilotAnomalyCode.CHALLENGE_2FA_CAPTCHA
    elif status in ("waf", "waf_blocked", "cloudflare_waf", "http_blocked", "http_403_forbidden",
                    "403", "access_denied_waf", "maintenance", "geo_block"):
        anom = PilotAnomalyCode.ACCESS_DENIED_WAF
    if anom not in (PilotAnomalyCode.NONE, PilotAnomalyCode.LOGGED_OUT):
        return attention, anom, reason or anom.value
    if status == "login_in_progress":
        return PilotSessionStatus.LOGIN_IN_PROGRESS, anom, None
    # The profile CLI reports perms_ok=False even when no directory exists.
    missing_profile = _first_attr(raw, "profile_exists") is False
    if not missing_profile and _first_attr(raw, "perms_ok", "permissions_ok") is False:
        return attention, PilotAnomalyCode.ACCESS_DENIED_WAF, reason or "profile_permissions_invalid"
    if _first_attr(raw, "active_browser_lock"):
        return attention, PilotAnomalyCode.UNCERTAIN, "active_browser_lock"
    if status == "needs_attention" or _first_attr(raw, "needs_attention"):
        return attention, PilotAnomalyCode.UNCERTAIN, reason or "needs_attention"
    if logged is True and not _consistent_session_success(raw, gate_data):
        return attention, PilotAnomalyCode.UNCERTAIN, "session_unconfirmed"
    if (
        _first_attr(raw, "guest_detected") is True or _first_attr(raw, "session_expired") is True
        or status in ("guest", "expired", "session_expired", "anonymous", "login_required")
    ):
        return PilotSessionStatus.LOGGED_OUT, PilotAnomalyCode.LOGGED_OUT, None
    if missing_profile:
        return attention, PilotAnomalyCode.UNCERTAIN, "profile_missing"
    if status == "logged_out":
        return PilotSessionStatus.LOGGED_OUT, PilotAnomalyCode.LOGGED_OUT, None
    if (status in ("", "healthy", "logged_in", "ok") and _first_attr(raw, "logged_in") is True
            and _first_attr(raw, "healthy") is not False and anom == PilotAnomalyCode.NONE):
        return PilotSessionStatus.LOGGED_IN, anom, None
    return attention, PilotAnomalyCode.UNCERTAIN, reason or "session_unconfirmed"


def _filter_kwargs(fn: Callable[..., Any], kwargs: dict[str, Any]) -> dict[str, Any]:
    """Pass only kwargs accepted by ``fn`` (unless ``fn`` accepts ``**kwargs``)."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return kwargs
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return kwargs
    return {k: v for k, v in kwargs.items() if k in params}


def _attr(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _first_attr(obj: Any, *names: str, default: Any = None) -> Any:
    """Return the first non-None attribute/key across ``names``, or ``default``."""
    for name in names:
        val = obj.get(name) if isinstance(obj, Mapping) else getattr(obj, name, None)
        if val is not None:
            return val
    return default


_SUBMIT_ID_FIELDS = ("bookmaker", "fixture", "market_id", "selection_id", "outcome")


def submit_selection_key(obj: Any) -> tuple[str, ...] | None:
    """Only complete native identifiers form a key. Never infer one from labels or metadata."""
    identity = tuple(_first_attr(obj, k) for k in _SUBMIT_ID_FIELDS)
    return identity if all(type(part) is str and part.strip() for part in identity) else None


def submit_selection_matches(expected: Any, receipt: Any) -> bool:
    """Same native tuple for the broker RPC, adapter results and final pilot barrier."""
    planned = submit_selection_key(expected)
    return planned is not None and planned == submit_selection_key(receipt)


def submit_fill_intent_matches(expected: Any, receipt: Any) -> bool:
    """A fill needs its own explicit intent, even for an identical selection."""
    observed = _first_attr(receipt, "intent_id")
    return (type(observed) is str and bool(observed.strip())
            and observed == _first_attr(expected, "intent_id"))


def submit_refusal_matches(receipt: Any, intent: Any, submitted: Any, *, received: float | None = None) -> bool:
    """Require one timely, explicit negative answer. No ticket, fill or cancellation terms.

    Check the original wire values too: parsing must not replace a missing observation
    with the submission time or turn a malformed fill into an empty one.
    """
    observed = _first_attr(receipt, "observed_at")
    response_intent = _first_attr(receipt, "intent_id")
    status = _first_attr(receipt, "status")
    if isinstance(status, Enum):
        status = status.value
    return (type(status) is str and status == "REJECTED"
            and type(intent) is str and bool(intent.strip())
            and type(response_intent) is str and response_intent == intent
            and _attr(receipt, "dry_run", default=False) is False
            and type(submitted) in (float, int) and type(observed) in (float, int)
            and 0 < submitted <= observed < submitted + 15
            and (received is None or observed <= received < submitted + 15)
            and _first_attr(receipt, "ticket_id", "accepted_at", "accepted_odds", "accepted_cents",
                            "accepted_stake_cents", "accepted_stake_eur", "storno_activated",
                            "ticket_storno_deadline_at", "storno_deadline_at") is None)


def _submit_amount(raw: Any, status: PilotSubmitStatus, request: PilotSubmitRequest) -> int | None:
    """Never turn an invalid or contradictory fill into a clean rejection."""
    # bind() checks the provider intent against both raw and typed evidence.
    # Keep a foreign ticket and its amount available for manual reconciliation.
    for field in ("bookmaker", "intent_id", "command_id", "attempt_id"):
        if field == "intent_id" and status != PilotSubmitStatus.DRY_RUN_STOPPED:
            continue
        actual = _first_attr(raw, field)
        if actual is not None and actual != getattr(request, field):
            raise ValueError("Submit identity mismatch")
    if status in (PilotSubmitStatus.REJECTED, PilotSubmitStatus.DRY_RUN_STOPPED) and _first_attr(
        raw, "ticket_id", "accepted_at", "accepted_odds", "accepted_cents", "accepted_stake_cents", "accepted_stake_eur"
    ) is not None:
        raise ValueError("Conflicting submit evidence")
    amount = None
    for field in ("accepted_cents", "accepted_stake_cents", "accepted_stake_eur"):
        value = _first_attr(raw, field)
        if value is not None:
            cents = _parse_eur_to_cents(value) if field == "accepted_stake_eur" else _parse_minor_cents(value)
            if cents is None or (amount is not None and cents != amount):
                raise ValueError("Invalid submit amount")
            amount = cents
    return amount


def parse_timestamp_float(val: Any) -> float | None:
    """Parse finite Unix epoch int/float OR ISO-8601 UTC string into epoch float seconds."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        try:
            f = float(val)
        except OverflowError:
            return None
        return (0.0 if f == 0.0 else f) if math.isfinite(f) else None
    if isinstance(val, str):
        s = val.strip()
        if not s or len(s) > 64:
            return None
        try:
            f = float(s)
            return (0.0 if f == 0.0 else f) if math.isfinite(f) else None
        except ValueError:
            pass
        iso = s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s
        try:
            dt = datetime.fromisoformat(iso)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ts = dt.timestamp()
        return (0.0 if ts == 0.0 else ts) if math.isfinite(ts) else None
    return None


def session_observation_time(raw: Mapping[str, Any], now: float, max_age: float) -> float | None:
    """A synchronous read may omit its clock, but cannot refresh an invalid or stale timestamp."""
    checked = None
    # The synchronous deadline includes the time spent in the helper. An imported
    # report predates the call; allow only the probe's millisecond rounding.
    historical = raw.get("mode") == "report"
    latest = now + (0.001 if historical else 60)
    for key in ("observed_at", "checked_at", "last_checked_at"):
        if key not in raw:
            continue
        value = parse_timestamp_float(raw[key])
        if value is None or value <= 0 or not now - max_age <= value <= latest:
            return None
        if checked is not None and value != checked:
            # The CLI also emits a seconds-only UTC display of the precise epoch.
            if key != "last_checked_at" or not isinstance(raw[key], str) or value != int(checked):
                return None
        else:
            checked = value
    if checked is None and not historical:
        return now
    return checked


def _safe_ts(val: Any, fallback: float) -> float:
    parsed = parse_timestamp_float(val)
    return parsed if parsed is not None else float(fallback)


def _plain_proof_fields(value: Any, names: tuple[str, ...]) -> dict[str, Any]:
    from dataclasses import MISSING, fields

    # Compatibility with explicit dataclass DTOs only. Defaults and aliases are
    # indistinguishable from missing provider data once an object is constructed.
    schema = fields(value)
    required = {f.name for f in schema if f.default is MISSING and f.default_factory is MISSING}
    if required != set(names) or len(schema) != len(names):
        raise ValueError("Missing explicit proof fields")
    return {key: getattr(value, key) for key in names}


def provider_refund_evidence(
    raw: Any, *, bookmaker: str, ticket_id: str, observed_at: Any, completed_at: float,
    allow_plain: bool = False, expected_refund_cents: int | None = None, accepted_at: float | None = None,
) -> DualProofCancellationEvidence | None:
    """Validate all supplied representations atomically, before serialization or reconciliation."""
    candidates = [_first_attr(raw, key) for key in ("dual_proof", "evidence")]
    if allow_plain and callable(getattr(raw, "to_core_result", None)):
        core = raw.to_core_result()
        if core is not None:
            for name, value in (("bookmaker", bookmaker), ("ticket_id", ticket_id), ("observed_at", observed_at)):
                if getattr(core, name, value) != value:
                    raise ValueError("refund_unbound")
            candidates.extend(_first_attr(core, key) for key in ("dual_proof", "evidence"))
    ev = None
    for candidate in candidates:
        if candidate is not None:
            if type(candidate) is not DualProofCancellationEvidence or (ev is not None and candidate != ev):
                raise ValueError("Invalid or conflicting proof representation")
            validate_refund_finality(
                candidate.cancellation_proof, candidate.ledger_refund, bookmaker=bookmaker, ticket_id=ticket_id,
                observed_at=observed_at, received_at=completed_at, expected_refund_cents=expected_refund_cents,
                accepted_at=accepted_at,
            )
            ev = candidate

    def single_field(first: str, second: str) -> Any:
        a, b = _first_attr(raw, first), _first_attr(raw, second)
        if a is not None and b is not None:
            raise ValueError("Ambiguous provider proof")
        return a if a is not None else b

    cp = single_field("cancellation_proof", "ticket_id_cancelled_proof")
    lr = single_field("ledger_refund", "ledger_credit_proof")
    if cp is not None or lr is not None:
        if type(cp) is TicketIdCancelledProof:
            cp = cp.to_cancellation_proof()
        elif allow_plain and cp is not None and type(cp) is not CancellationProof:
            cp = CancellationProof(**_plain_proof_fields(cp, (
                "ticket_id", "bookmaker", "cancellation_ref", "cancelled_at", "evidence_type",
            )))
        if type(lr) is LedgerCreditProof:
            lr = lr.to_ledger_refund_confirmation()
        elif allow_plain and lr is not None and type(lr) is not LedgerRefundConfirmation:
            lr = LedgerRefundConfirmation(**_plain_proof_fields(lr, (
                "ticket_id", "bookmaker", "ledger_entry_id", "refunded_cents", "confirmed_at",
                "currency", "source", "direction", "entry_type", "schema", "credit_finality", "provider_status", "observed_at",
            )))
        direct = DualProofCancellationEvidence(cancellation_proof=cp, ledger_refund=lr)
        validate_refund_finality(
            cp, lr, bookmaker=bookmaker, ticket_id=ticket_id, observed_at=observed_at, received_at=completed_at,
            expected_refund_cents=expected_refund_cents, accepted_at=accepted_at,
        )
        if ev is not None and (ev.cancellation_proof != cp or ev.ledger_refund != lr):
            raise ValueError("Conflicting direct proof")
        ev = ev or direct
    if ev is not None:
        if not (ev.has_cancellation_proof or ev.has_ledger_refund):
            return None
        def flag(name, default):
            return raw.get(name, default) if isinstance(raw, Mapping) else getattr(raw, name, default)

        complete = ev.has_ledger_refund and ev.has_cancellation_proof
        if (flag("balance_delta_only", False) is not False or flag("dry_run", False) is not False
                or flag("dual_proof_confirmed", complete) is not complete
                or flag("verified", complete) is not complete or not complete and ev.balance_delta is not None
                or _first_attr(raw, "metadata") or _first_attr(raw, "provider_proof") is not None):
            raise ValueError("Conflicting refund evidence")
        for key, value in (("bookmaker", bookmaker), ("ticket_id", ticket_id)):
            actual = _first_attr(raw, key)
            if type(actual) is not str or actual != value:
                raise ValueError("refund_unbound")
        status = _enum_str(_first_attr(raw, "status"))
        if status != "CANCELLED" and not (status == "STORNO_CONFIRMED" and complete):
            raise ValueError("refund_conflict")
        anomaly = flag("anomaly_code", "NONE")
        if anomaly is not PilotAnomalyCode.NONE and _enum_str(anomaly) != "NONE":
            raise ValueError("refund_conflict")
        for name in ("accepted_cents", "accepted_stake_cents", "refunded_cents"):
            amount = _first_attr(raw, name)
            if amount is not None and (type(amount) is not int or
                                       (expected_refund_cents is not None and amount != expected_refund_cents)):
                raise ValueError("refund_conflict")
        raw_accepted = _first_attr(raw, "accepted_at")
        if raw_accepted is not None and (type(raw_accepted) not in (int, float) or raw_accepted != accepted_at):
            raise ValueError("refund_time_invalid")
    return ev


def _wrapper_observation(raw: Any) -> float | None:
    value = _first_attr(raw, "observed_at")
    if type(value) is str and not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?Z", value):
        return None
    return parse_timestamp_float(value)


class KwargPilotAdapterWrapper:
    """Thin compatibility bridge adapting AG-ADAPTERS-FN kwarg-style adapters to ``PilotBookmakerAdapter``.

    Handles BOTH dataclass-based and AG-ADAPTERS-FN ``BaseBrowserExecutionAdapter`` /
    ``FortunaSKAdapter`` / ``NikeSKAdapter`` signatures & finalized status enums (including
    ``PilotArmGuard`` factory, ``HEALTHY|CHALLENGE_2FA|CAPTCHA|WAF_BLOCKED``,
    ``ODDS_DROPPED|STAKE_CAPPED|SESSION_UNHEALTHY``, ``DRY_RUN_HALT``, ``accepted_stake_cents``,
    ``STORNO_CONFIRMED|STORNO_UNVERIFIED|balance_delta_only``).
    """

    def __init__(
        self,
        inner: Any,
        *,
        bookmaker: str,
        clock: Callable[[], float] | None = None,
        pilot_guard_factory: Callable[[str], Any] | None = None,
    ) -> None:
        self._inner = inner
        self._bookmaker = validate_pilot_bookmaker(bookmaker)
        self._clock = clock or (lambda: 0.0)
        self._pilot_guard_factory = pilot_guard_factory
        self._prepared_cache: dict[str, Any] = {}
        self._prepared_stakes_cents: dict[str, int] = {}

    @property
    def bookmaker(self) -> str:
        return self._bookmaker

    @property
    def adapter_name(self) -> str:
        return str(getattr(self._inner, "adapter_name", type(self._inner).__name__))

    @property
    def is_offline_mock(self) -> bool:
        return bool(getattr(self._inner, "is_offline_mock", False))

    @property
    def receipt_binding_verified(self) -> bool:
        return getattr(self._inner, "receipt_binding_verified", False) is True

    def _build_pilot_guard(self, armed_token: str | None) -> Any:
        if not armed_token:
            return None
        if self._pilot_guard_factory is not None:
            return self._pilot_guard_factory(armed_token)
        return None

    def check_session_health(self, *, timeout_sec: float = 15.0) -> SessionHealthResult:
        raw = self._inner.check_session_health(
            **_filter_kwargs(self._inner.check_session_health, {"timeout_sec": timeout_sec, "audit": None, "leg": None})
        )
        if isinstance(raw, SessionHealthResult):
            return raw

        status, anom, att_reason_val = _session_verdict(raw)
        logged_in = status == PilotSessionStatus.LOGGED_IN
        profile_exists = _first_attr(raw, "profile_exists", default=True) is not False
        perms_ok = _first_attr(raw, "perms_ok", "permissions_ok", default=True) is not False
        vnc_login_active = _first_attr(raw, "vnc_login_active", "login_active", default=False) is True
        gate = _coerce_access_gate_kind(_first_attr(raw, "gate_kind", "gate"))

        bal_minor = _parse_minor_cents(_first_attr(raw, "balance_minor", "balance_cents", default=None))
        if bal_minor is None:
            bal_minor = _parse_eur_to_cents(_first_attr(raw, "balance_eur", "balance_display", default=None))
        if not logged_in:
            bal_minor = None
        times = raw if isinstance(raw, Mapping) else {
            key: getattr(raw, key) for key in ("checked_at", "last_checked_at", "observed_at") if hasattr(raw, key)
        }
        checked_at = session_observation_time(times, self._clock(), 900)
        if checked_at is None and status in (PilotSessionStatus.LOGGED_IN, PilotSessionStatus.LOGGED_OUT):
            status, anom, att_reason_val = PilotSessionStatus.NEEDS_ATTENTION, PilotAnomalyCode.UNCERTAIN, "session_unconfirmed"
            logged_in, bal_minor = False, None
        return SessionHealthResult(
            bookmaker=self._bookmaker,
            status=status,
            logged_in=logged_in,
            checked_at=checked_at,
            balance_minor=bal_minor,
            needs_attention=(status == PilotSessionStatus.NEEDS_ATTENTION),
            attention_reason=att_reason_val if status == PilotSessionStatus.NEEDS_ATTENTION else None,
            gate=gate,
            anomaly_code=anom,
            profile_exists=profile_exists,
            perms_ok=perms_ok,
            login_active=vnc_login_active and status == PilotSessionStatus.LOGIN_IN_PROGRESS,
            detail=_enum_str(_first_attr(raw, "detail", "reason", default=""), ""),
        )

    def prepare_leg(
        self,
        request: PilotPrepareRequest,
        *,
        audit: AuditStepRecorder | None = None,
    ) -> PilotPrepareResult:
        kwargs = _filter_kwargs(
            self._inner.prepare_leg,
            {
                "match_url": request.match_url,
                "market": request.market,
                "selection": request.selection or request.outcome,
                "stake_eur": request.stake_eur,
                "min_acceptable_odds": request.min_acceptable_odds or request.expected_odds,
                "expected_odds": request.expected_odds,
                "selection_id": request.selection_id or None,
                "market_id": request.market_id or None,
                "event_name": request.match_name or None,
                "fixture": request.fixture or None,
                "outcome": request.outcome or None,
                "audit": audit,
                "leg": request.leg_role.value,
            },
        )
        raw = self._inner.prepare_leg(**kwargs)
        if isinstance(raw, PilotPrepareResult):
            return raw
        token = _first_attr(raw, "prepare_token", default=None) or f"prep:{request.command_id}"
        self._prepared_cache[str(token)] = raw
        raw_prep_stake_cents = _parse_minor_cents(_first_attr(raw, "stake_cents", default=None))
        if raw_prep_stake_cents is None:
            raw_prep_stake_eur = _first_attr(raw, "stake_eur", default=None)
            if raw_prep_stake_eur is not None:
                raw_prep_stake_cents = _parse_eur_to_cents(raw_prep_stake_eur)
        eff_prep_stake_cents = raw_prep_stake_cents if raw_prep_stake_cents is not None else request.stake_cents
        self._prepared_stakes_cents[str(token)] = eff_prep_stake_cents
        raw_status_str = _enum_str(_first_attr(raw, "status", default="UNCERTAIN"), "UNCERTAIN").strip().upper() or "UNCERTAIN"
        status = _coerce_prepare_status(raw_status_str)
        max_cents = _parse_minor_cents(_first_attr(raw, "max_stake_cents", default=None))
        if max_cents is None:
            max_eur = _first_attr(raw, "max_stake_eur", default=None)
            if max_eur is not None:
                max_cents = _parse_eur_to_cents(max_eur)
        live_odds_raw = _first_attr(raw, "live_odds", "observed_odds", default=None)
        live_odds = coerce_exact_odds(live_odds_raw, "live_odds") if live_odds_raw is not None else None
        anom = _coerce_anomaly_code(_first_attr(raw, "anomaly_code", default=None))
        if anom == PilotAnomalyCode.NONE and raw_status_str in (
            "SESSION_UNHEALTHY",
            "NAVIGATION_ERROR",
            "SELECTION_AMBIGUOUS",
            "ERROR",
        ):
            anom = _coerce_anomaly_code(raw_status_str)
        sel_open = bool(
            _first_attr(
                raw,
                "selection_open",
                "ready",
                default=(status in (PrepareStatus.READY, PrepareStatus.ODDS_SHIFTED, PrepareStatus.CAPPED)),
            )
        )
        if status in (PrepareStatus.READY, PrepareStatus.ODDS_SHIFTED, PrepareStatus.CAPPED) and (live_odds is None or not sel_open):
            status = PrepareStatus.UNCERTAIN
            sel_open = False
        if status == PrepareStatus.CAPPED and max_cents is None:
            max_cents = _parse_minor_cents(_first_attr(raw, "stake_cents", default=None))
            if max_cents is None:
                status = PrepareStatus.UNCERTAIN
                sel_open = False
        raw_dl = _first_attr(raw, "ticket_storno_deadline_at", "storno_deadline_at", default=None)
        raw_meta = _first_attr(raw, "metadata", default=None)
        out_meta: dict[str, Any] = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
        out_meta.setdefault("prepared_stake_cents", eff_prep_stake_cents)
        page_balance = PilotPageBalance.from_wire(_first_attr(raw, "page_balance", default=None))
        if page_balance is not None and page_balance.bookmaker != self._bookmaker:
            page_balance = None
        return PilotPrepareResult(
            status=status,
            bookmaker=self._bookmaker,
            observed_at=_safe_ts(_first_attr(raw, "observed_at", default=None), request.requested_at),
            live_odds=live_odds,
            max_stake_cents=max_cents,
            selection_open=sel_open,
            storno_available=_first_attr(raw, "storno_available", default=None),
            ticket_storno_deadline_at=raw_dl,
            prepare_token=str(token),
            anomaly_code=anom,
            reason=_enum_str(_first_attr(raw, "reason", default=raw_status_str.lower()), ""),
            metadata=out_meta,
            page_balance=page_balance,
        )

    def submit_leg(
        self,
        request: PilotSubmitRequest,
        *,
        dry_run: bool = True,
        audit: AuditStepRecorder | None = None,
    ) -> PilotSubmitResult:
        tok_key = request.prepare_token or ""
        prepared = self._prepared_cache.get(tok_key)
        prep_stake_cents: int | None = None
        if prepared is not None:
            prep_stake_cents = _parse_minor_cents(_first_attr(prepared, "stake_cents", default=None))
            if prep_stake_cents is None:
                prep_stake_eur = _first_attr(prepared, "stake_eur", default=None)
                if prep_stake_eur is not None:
                    prep_stake_cents = _parse_eur_to_cents(prep_stake_eur)
        if prep_stake_cents is None and tok_key in self._prepared_stakes_cents:
            prep_stake_cents = self._prepared_stakes_cents[tok_key]
        if not dry_run and (request.bookmaker != self._bookmaker or submit_selection_key(request) is None):
            raise PilotPreconditionError("invalid_submit_identity", "Chýba presná identita výberu.")
        if prep_stake_cents is not None and prep_stake_cents != request.stake_cents:
            raise PilotPreconditionError(
                "prepared_stake_mismatch",
                f"Prepared betslip stake {prep_stake_cents}c != submit request stake {request.stake_cents}c; re-prepare required",
                reasons=["prepared_stake_mismatch"],
            )
        pilot_guard = None if dry_run else self._build_pilot_guard(request.armed_token)
        if not dry_run and not self.receipt_binding_verified:
            raise PilotPreconditionError("receipt_binding_unverified", "Neoverená identita výberu na potvrdení.")
        kwargs = _filter_kwargs(
            self._inner.submit_leg,
            {
                "prepared_leg": prepared,
                "stake_eur": request.stake_eur,
                "expected_odds": request.expected_odds,
                "min_acceptable_odds": request.min_acceptable_odds,
                "armed_token": request.armed_token,
                "pilot_guard": pilot_guard,
                "dry_run": dry_run,
                "audit": audit,
                "leg": request.leg_role.value,
            },
        )
        raw = self._inner.submit_leg(**kwargs)
        if isinstance(raw, PilotSubmitResult):
            return raw.bind(request, request.leg_role)
        acc_odds_raw = _first_attr(raw, "accepted_odds", default=None)
        acc_odds = coerce_exact_odds(acc_odds_raw, "accepted_odds") if acc_odds_raw is not None else None
        obs = _safe_ts(_first_attr(raw, "observed_at", default=None), request.submitted_at)
        status = _coerce_submit_status(_first_attr(raw, "status", default=PilotSubmitStatus.UNCERTAIN))
        acc_cents = _submit_amount(raw, status, request)
        acc_at_raw = _first_attr(raw, "accepted_at", default=None)
        acc_at = require_finite_ts(acc_at_raw, "accepted_at") if acc_at_raw is not None else None
        anom = _coerce_anomaly_code(_first_attr(raw, "anomaly_code", default=None))
        if status == PilotSubmitStatus.UNCERTAIN and anom == PilotAnomalyCode.NONE:
            anom = PilotAnomalyCode.UNCERTAIN
        deadline_at = _first_attr(raw, "ticket_storno_deadline_at", "storno_deadline_at", default=None)
        return PilotSubmitResult(
            status=status,
            bookmaker=self._bookmaker,
            observed_at=obs,
            ticket_id=_first_attr(raw, "ticket_id", default=None),
            fixture=_first_attr(raw, "fixture"),
            market_id=_first_attr(raw, "market_id"),
            selection_id=_first_attr(raw, "selection_id"),
            outcome=_first_attr(raw, "outcome"),
            accepted_cents=acc_cents,
            accepted_odds=acc_odds,
            accepted_at=acc_at,
            storno_activated=_first_attr(raw, "storno_activated", default=None),
            ticket_storno_deadline_at=deadline_at,
            provider_proof=_first_attr(raw, "provider_proof"),
            anomaly_code=anom,
            reason=_enum_str(_first_attr(raw, "reason", default=""), ""),
            metadata=_first_attr(raw, "metadata", default=None) or {},
        ).bind(request, request.leg_role, raw=raw)

    def cancel_leg_online(
        self,
        request: CancelTicketRequest,
        *,
        dry_run: bool = True,
        audit: AuditStepRecorder | None = None,
    ) -> PilotCancelResult:
        # P0-2: ALWAYS enforce positive integer refund cents (never allow partial-refund tautology!)
        if request.bookmaker != self._bookmaker:
            raise PilotUnavailableError("invalid_bookmaker", "Neplatná identita storna.")
        exp_refund = request.expected_refund_cents
        if isinstance(exp_refund, bool) or not isinstance(exp_refund, int) or exp_refund <= 0:
            raise PilotValidationError(
                "invalid_refund_cents",
                f"expected_refund_cents must be a strict positive integer, got {exp_refund!r}",
            )
        cancel_fn = self._inner.cancel_leg_online
        try:
            c_params = list(inspect.signature(cancel_fn).parameters.values())
            c_names = {p.name for p in c_params}
        except (TypeError, ValueError):
            c_params = []
            c_names = set()
        takes_request = bool(c_params and c_params[0].name == "request")
        if (not dry_run and request.ticket_storno_deadline_at is not None and not takes_request
                and "ticket_storno_deadline_at" not in c_names):
            raise PilotPreconditionError("storno_deadline_unsupported", "Adaptér nevie overiť termín storna.")
        storno_arm_token = f"armed:{request.execution_id}:STORNO:{secrets.token_hex(8)}"
        pilot_guard = None if dry_run else self._build_pilot_guard(storno_arm_token)
        kw_pool = {
            "expected_refund_cents": exp_refund,
            "expected_stake_cents": exp_refund,
            "accepted_at": request.accepted_at,
            "placed_at": request.accepted_at,
            "requested_at": request.requested_at,
            "event_start_at": request.event_start_at,
            "ticket_storno_deadline_at": request.ticket_storno_deadline_at,
            "dry_run": dry_run,
            "pilot_guard": pilot_guard,
            "audit": audit,
            "leg": "LEG1",
        }
        if c_params and c_params[0].name == "ticket_id_or_request":
            raw = cancel_fn(request.ticket_id, **_filter_kwargs(cancel_fn, kw_pool))
        elif takes_request:
            raw = cancel_fn(request, **_filter_kwargs(cancel_fn, kw_pool))
        elif "ticket_id" in c_names:
            kw_pool["ticket_id"] = request.ticket_id
            raw = cancel_fn(**_filter_kwargs(cancel_fn, kw_pool))
        else:
            raw = cancel_fn(request.ticket_id, **_filter_kwargs(cancel_fn, kw_pool))
        obs = _wrapper_observation(raw)
        try:
            ev = provider_refund_evidence(
                raw, bookmaker=self._bookmaker, ticket_id=request.ticket_id, observed_at=obs,
                completed_at=self._clock(), allow_plain=True,
                expected_refund_cents=exp_refund, accepted_at=request.accepted_at,
            )
        except (ExecutionError, AttributeError, ValueError, TypeError, OverflowError):
            ev = None
            obs = None
        raw_status = _first_attr(raw, "status", default=None)
        status = _coerce_cancel_status(raw_status if raw_status is not None else PilotCancelStatus.UNCERTAIN)
        anom = _coerce_anomaly_code(_first_attr(raw, "anomaly_code", default=None))
        # Fail-closed: balance_delta_only or verified=False NEVER confirms storno!
        if _first_attr(raw, "balance_delta_only", default=False) is True or (
            status == PilotCancelStatus.CANCELLED and (
                ev is None or not ev.has_cancellation_proof
                or _first_attr(raw, "dry_run", default=False) is not False
                or (type(raw) is not PilotCancelResult and _first_attr(raw, "verified") is not ev.has_ledger_refund)
            )
        ):
            status = PilotCancelStatus.STORNO_UNVERIFIED
            anom = PilotAnomalyCode.STORNO_UNVERIFIED
            ev = None
        if status == PilotCancelStatus.STORNO_UNVERIFIED and anom == PilotAnomalyCode.NONE:
            anom = PilotAnomalyCode.STORNO_UNVERIFIED
        elif status == PilotCancelStatus.UNCERTAIN and anom == PilotAnomalyCode.NONE:
            anom = PilotAnomalyCode.UNCERTAIN
        elif status in (PilotCancelStatus.REJECTED, PilotCancelStatus.REJECTED_UNAVAILABLE, PilotCancelStatus.REJECTED_WINDOW_EXPIRED) and anom == PilotAnomalyCode.NONE:
            anom = PilotAnomalyCode.STORNO_WINDOW_EXPIRED if status == PilotCancelStatus.REJECTED_WINDOW_EXPIRED else PilotAnomalyCode.STORNO_FAILED

        return PilotCancelResult(
            status=status,
            bookmaker=self._bookmaker,
            ticket_id=request.ticket_id,
            observed_at=obs if obs is not None else request.requested_at,
            evidence=ev or DualProofCancellationEvidence(),
            anomaly_code=anom,
            reason=_enum_str(_first_attr(raw, "reason", default=""), ""),
            metadata=_first_attr(raw, "metadata", default=None) or {},
        )

    def query_ticket_status(
        self,
        request: TicketStatusRequest,
        *,
        audit: AuditStepRecorder | None = None,
    ) -> PilotTicketStatusResult:
        if request.bookmaker != self._bookmaker or (request.for_cancellation and not request.ticket_id):
            raise PilotUnavailableError("invalid_request", "Neplatná identita dotazu na tiket.")
        fn = getattr(self._inner, "query_ticket_status", None)
        if not callable(fn):
            return PilotTicketStatusResult(
                status=TicketStatus.UNKNOWN,
                bookmaker=self._bookmaker,
                observed_at=request.queried_at,
                ticket_id=request.ticket_id,
                anomaly_code=PilotAnomalyCode.UNCERTAIN,
                reason="query_ticket_status_not_supported",
            )
        try:
            q_params = list(inspect.signature(fn).parameters.values())
            q_names = {p.name for p in q_params}
        except (TypeError, ValueError):
            q_params = []
            q_names = set()
        q_pool = {
            "execution_id": request.execution_id,
            "intent_id": request.intent_id,
            "expected_stake_cents": request.expected_stake_cents,
            "expected_refund_cents": request.expected_stake_cents,
            "accepted_at": request.accepted_at,
            "for_cancellation": request.for_cancellation,
            "audit": audit,
            "leg": "LEG1" if request.for_cancellation else None,
        }
        if q_params and q_params[0].name == "ticket_id_or_request":
            first_arg: Any = request.ticket_id if request.ticket_id else request
            raw = fn(first_arg, **_filter_kwargs(fn, q_pool))
        elif "ticket_id" in q_names and not (q_params and q_params[0].name == "request"):
            q_pool["ticket_id"] = request.ticket_id
            raw = fn(**_filter_kwargs(fn, q_pool))
        else:
            raw = fn(request, **_filter_kwargs(fn, {"audit": audit}))
        observed = _wrapper_observation(raw)
        obs = observed if observed is not None else request.queried_at
        tid = _first_attr(raw, "ticket_id", default=request.ticket_id)
        try:
            dp = provider_refund_evidence(
                raw, bookmaker=self._bookmaker, ticket_id=request.ticket_id, observed_at=observed,
                completed_at=self._clock(), allow_plain=True,
                expected_refund_cents=request.expected_stake_cents, accepted_at=request.accepted_at,
            )
            if dp is not None and request.expected_stake_cents is None:
                raise ValueError("refund_unbound")
            if request.for_cancellation and (
                _first_attr(raw, "bookmaker") != self._bookmaker or _first_attr(raw, "ticket_id") != request.ticket_id
                or observed is None or (_coerce_ticket_status(_first_attr(raw, "status")) == TicketStatus.CANCELLED
                                        and dp is None)
            ):
                raise ValueError("refund_unbound")
        except (ExecutionError, AttributeError, ValueError, TypeError, OverflowError):
            return PilotTicketStatusResult(
                status=TicketStatus.UNKNOWN, bookmaker=self._bookmaker, observed_at=request.queried_at,
                anomaly_code=PilotAnomalyCode.UNCERTAIN,
                reason=refund_error_code(_first_attr(raw, "reason"), fallback="invalid_ticket_status_evidence"),
            )
        acc_at_raw = _first_attr(raw, "accepted_at", default=None)
        return PilotTicketStatusResult(
            status=_coerce_ticket_status(_first_attr(raw, "status", default=TicketStatus.UNKNOWN)),
            bookmaker=self._bookmaker,
            observed_at=obs,
            ticket_id=tid,
            accepted_cents=_first_attr(raw, "accepted_cents", "accepted_stake_cents", default=None),
            accepted_odds=_first_attr(raw, "accepted_odds", "observed_odds", default=None),
            accepted_at=parse_timestamp_float(acc_at_raw) if acc_at_raw is not None else None,
            provider_proof=_first_attr(raw, "provider_proof", default=None),
            dual_proof=dp,
            anomaly_code=_coerce_anomaly_code(_first_attr(raw, "anomaly_code", default=None)),
            reason=_enum_str(_first_attr(raw, "reason", default=""), ""),
            metadata=_first_attr(raw, "metadata", default=None) or {},
        )


def _uses_request_dataclass_api(adapter: Any) -> bool:
    """Distinguish native ``PilotBookmakerAdapter`` (1 positional request DTO) from kwarg-style AG-ADAPTERS-FN adapters."""
    prep = getattr(adapter, "prepare_leg", None)
    sub = getattr(adapter, "submit_leg", None)
    if not callable(prep) or not callable(sub):
        return False
    try:
        p_params = list(inspect.signature(prep).parameters.values())
        s_params = list(inspect.signature(sub).parameters.values())
    except (TypeError, ValueError):
        return False
    p_names = {p.name for p in p_params}
    s_names = {p.name for p in s_params}
    if ({"match_url", "market", "selection", "stake_eur"} & p_names) or (
        {"prepared_leg", "pilot_guard"} & s_names
    ):
        return False
    pos_kinds = (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    p_pos = [p for p in p_params if p.kind in pos_kinds]
    s_pos = [p for p in s_params if p.kind in pos_kinds]
    return len(p_pos) == 1 and len(s_pos) == 1


def adapt_kwarg_adapter(
    adapter: Any,
    *,
    bookmaker: str,
    clock: Callable[[], float] | None = None,
    pilot_guard_factory: Callable[[str], Any] | None = None,
) -> PilotBookmakerAdapter:
    """Return ``adapter`` directly if it already satisfies ``PilotBookmakerAdapter``'s request API, else wrap it."""
    if isinstance(adapter, PilotBookmakerAdapter) and _uses_request_dataclass_api(adapter):
        validate_pilot_bookmaker(adapter.bookmaker)
        return adapter
    return KwargPilotAdapterWrapper(
        adapter,
        bookmaker=bookmaker,
        clock=clock,
        pilot_guard_factory=pilot_guard_factory,
    )


# ---------------------------------------------------------------------------
# Null No-Op Fallbacks for Ledger Bridge & Telegram Notifier
# ---------------------------------------------------------------------------

class NullPilotLedgerBridge:
    """Offline no-op BetTracker v2 bridge used when ledger integration is not wired."""

    def __init__(self) -> None:
        self.events: list[tuple[str, Any]] = []

    def record_leg1_placed(self, fill: Any) -> dict[str, Any]:
        self.events.append(("leg1_placed", fill))
        return {"op_id": f"noop-op-{len(self.events)}", "ticket_id": f"noop-tk-{len(self.events)}", "status": "noop"}

    def record_arb_complete(self, arb: Any) -> dict[str, Any]:
        self.events.append(("arb_complete", arb))
        return {"op_id": f"noop-op-{len(self.events)}", "ticket_id": f"noop-tk-{len(self.events)}", "status": "noop"}

    def record_leg2_unhedged(self, fill: Any) -> dict[str, Any]:
        self.events.append(("leg2_unhedged", fill))
        return {"op_id": f"noop-op-{len(self.events)}", "ticket_id": f"noop-tk-{len(self.events)}", "status": "noop"}

    def record_leg1_storno_confirmed(self, storno: Any) -> dict[str, Any]:
        self.events.append(("storno_confirmed", storno))
        return {"op_id": f"noop-op-{len(self.events)}", "status": "noop"}

    def record_submit_uncertain(self, rec: Any) -> dict[str, Any]:
        self.events.append(("submit_uncertain", rec))
        return {"op_id": f"noop-op-{len(self.events)}", "status": "noop"}

    def record_needs_manual(self, req: Any) -> dict[str, Any]:
        self.events.append(("needs_manual", req))
        return {"op_id": f"noop-op-{len(self.events)}", "status": "noop"}


class NullPilotTelegramNotifier:
    """Offline no-op Telegram notifier recording calls without network I/O."""

    def __init__(self) -> None:
        self.messages: list[tuple[str, dict[str, Any]]] = []

    def notify_leg1_placed(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.messages.append(("leg1_placed", {"args": args, "kwargs": kwargs}))
        return {"ok": True, "kind": "noop", "alert_type": "leg1_placed"}

    def notify_leg2_complete(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.messages.append(("leg2_complete", {"args": args, "kwargs": kwargs}))
        return {"ok": True, "kind": "noop", "alert_type": "leg2_complete"}

    def notify_storno_starting(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.messages.append(("storno_starting", {"args": args, "kwargs": kwargs}))
        return {"ok": True, "kind": "noop", "alert_type": "storno_starting"}

    def notify_storno_confirmed(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.messages.append(("storno_confirmed", {"args": args, "kwargs": kwargs}))
        return {"ok": True, "kind": "noop", "alert_type": "storno_confirmed"}

    def notify_storno_failed(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.messages.append(("storno_failed", {"args": args, "kwargs": kwargs}))
        return {"ok": True, "kind": "noop", "alert_type": "storno_failed"}

    def notify_anomaly_stop(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.messages.append(("anomaly_stop", {"args": args, "kwargs": kwargs}))
        return {"ok": True, "kind": "noop", "alert_type": "anomaly_stop"}

    def notify_session_vnc_required(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.messages.append(("session_vnc_required", {"args": args, "kwargs": kwargs}))
        return {"ok": True, "kind": "noop", "alert_type": "session_vnc_required"}


# ---------------------------------------------------------------------------
# Deterministic Offline MockPilotAdapter (For Unit & Adversarial Tests)
# ---------------------------------------------------------------------------

# Minimal valid 1x1 transparent PNG for offline forensic screenshot tests
TINY_VALID_PNG: bytes = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
    b"\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


class MockPilotAdapter:
    """100% offline deterministic mock implementing ``PilotBookmakerAdapter``."""

    receipt_binding_verified = True

    def __init__(
        self,
        bookmaker: str,
        *,
        logged_in: bool = True,
        balance_minor: int | None = 25000,
        session_anomaly: PilotAnomalyCode = PilotAnomalyCode.NONE,
        prepare_status: PrepareStatus = PrepareStatus.READY,
        prepare_odds: Decimal | str | None = None,
        prepare_max_stake_cents: int | None = None,
        prepare_anomaly: PilotAnomalyCode = PilotAnomalyCode.NONE,
        prepare_exception: Exception | None = None,
        submit_status: PilotSubmitStatus = PilotSubmitStatus.ACCEPTED,
        submit_accepted_cents: int | None = None,
        submit_accepted_odds: Decimal | str | None = None,
        submit_anomaly: PilotAnomalyCode = PilotAnomalyCode.NONE,
        submit_exception: Exception | None = None,
        storno_activated: bool = True,
        cancel_status: PilotCancelStatus = PilotCancelStatus.CANCELLED,
        cancel_mode: str = "valid_dual_proof",  # valid_dual_proof | balance_delta_only | cancel_only | ledger_only | recycled_ref | wrong_amount | split_then_dual_proof
        cancel_anomaly: PilotAnomalyCode = PilotAnomalyCode.NONE,
        cancel_exception: Exception | None = None,
        query_status: TicketStatus = TicketStatus.UNKNOWN,
        emit_screenshots: bool = True,
    ) -> None:
        self._bookmaker = validate_pilot_bookmaker(bookmaker)
        self.logged_in = logged_in
        self.balance_minor = balance_minor
        self.session_anomaly = session_anomaly
        self.prepare_status = prepare_status
        self.prepare_odds = coerce_exact_odds(prepare_odds, "prepare_odds") if prepare_odds is not None else None
        self.prepare_max_stake_cents = prepare_max_stake_cents
        self.prepare_anomaly = prepare_anomaly
        self.prepare_exception = prepare_exception
        self.submit_status = submit_status
        self.submit_accepted_cents = submit_accepted_cents
        self.submit_accepted_odds = (
            coerce_exact_odds(submit_accepted_odds, "submit_accepted_odds")
            if submit_accepted_odds is not None
            else None
        )
        self.submit_anomaly = submit_anomaly
        self.submit_exception = submit_exception
        self.storno_activated = storno_activated
        self.cancel_status = cancel_status
        self.cancel_mode = cancel_mode
        self.cancel_anomaly = cancel_anomaly
        self.cancel_exception = cancel_exception
        self.query_status = query_status
        self.emit_screenshots = emit_screenshots

        self.prepare_calls: list[PilotPrepareRequest] = []
        self.submit_calls: list[tuple[PilotSubmitRequest, bool]] = []
        self.cancel_calls: list[tuple[CancelTicketRequest, bool]] = []
        self.query_calls: list[TicketStatusRequest] = []
        self._ticket_seq = 0
        self._step_seq = 10

    @property
    def bookmaker(self) -> str:
        return self._bookmaker

    @property
    def adapter_name(self) -> str:
        return f"mock_pilot_{self._bookmaker.lower()}"

    @property
    def is_offline_mock(self) -> bool:
        return True

    def check_session_health(self, *, timeout_sec: float = 15.0) -> SessionHealthResult:
        # This synchronous mock has no clock. The engine stamps the read using the simulation clock.
        if self.session_anomaly != PilotAnomalyCode.NONE:
            is_att = self.session_anomaly in (
                PilotAnomalyCode.CHALLENGE_2FA_CAPTCHA,
                PilotAnomalyCode.ACCESS_DENIED_WAF,
                PilotAnomalyCode.PROXY_ERROR,
            )
            return SessionHealthResult(
                bookmaker=self._bookmaker,
                status=PilotSessionStatus.NEEDS_ATTENTION if is_att else PilotSessionStatus.LOGGED_OUT,
                logged_in=False,
                balance_minor=None,
                needs_attention=is_att,
                attention_reason=self.session_anomaly.value if is_att else None,
                anomaly_code=self.session_anomaly,
                detail=f"mock_session_{self.session_anomaly.value}",
            )
        if not self.logged_in:
            return SessionHealthResult(
                bookmaker=self._bookmaker,
                status=PilotSessionStatus.LOGGED_OUT,
                logged_in=False,
                balance_minor=None,
                anomaly_code=PilotAnomalyCode.LOGGED_OUT,
                detail="logged_out",
            )
        return SessionHealthResult(
            bookmaker=self._bookmaker,
            status=PilotSessionStatus.LOGGED_IN,
            logged_in=True,
            balance_minor=self.balance_minor,
            detail="ok",
        )

    def _next_step_seq(self) -> int:
        self._step_seq += 1
        return self._step_seq

    def prepare_leg(
        self,
        request: PilotPrepareRequest,
        *,
        audit: AuditStepRecorder | None = None,
    ) -> PilotPrepareResult:
        self.prepare_calls.append(request)
        if self.prepare_exception is not None:
            raise self.prepare_exception
        obs = request.requested_at
        live_odds = self.prepare_odds or request.expected_odds
        before_png = after_png = None
        if audit is not None and self.emit_screenshots:
            s = self._next_step_seq()
            before_png = audit.save_screenshot(step_seq=s, action=f"prepare_{request.leg_role.value.lower()}", phase="before", png_bytes=TINY_VALID_PNG)
            after_png = audit.save_screenshot(step_seq=s, action=f"prepare_{request.leg_role.value.lower()}", phase="after", png_bytes=TINY_VALID_PNG)
            audit.record_step(
                bookmaker=self._bookmaker,
                leg=request.leg_role.value,
                state="PLANNED" if request.leg_role == LegRole.LEG1 else "LEG2_RECALC",
                action="prepare_leg",
                selector="[data-testid='odd-btn']",
                click_xy=(412, 288),
                expected_odds=request.expected_odds,
                observed_odds=live_odds if self.prepare_status in (PrepareStatus.READY, PrepareStatus.ODDS_SHIFTED, PrepareStatus.CAPPED) else None,
                stake_cents=request.stake_cents,
                outcome=self.prepare_status.value.lower(),
                error_code=None if self.prepare_anomaly == PilotAnomalyCode.NONE else self.prepare_anomaly.value,
                before_screenshot=before_png,
                after_screenshot=after_png,
                ts=obs,
            )
        if self.prepare_anomaly != PilotAnomalyCode.NONE:
            return PilotPrepareResult(
                status=PrepareStatus.UNCERTAIN,
                bookmaker=self._bookmaker,
                observed_at=obs,
                selection_open=False,
                anomaly_code=self.prepare_anomaly,
                reason=self.prepare_anomaly.value,
            )
        if self.prepare_status in (PrepareStatus.REJECTED, PrepareStatus.UNCERTAIN):
            return PilotPrepareResult(
                status=self.prepare_status,
                bookmaker=self._bookmaker,
                observed_at=obs,
                selection_open=False,
                reason=f"mock_prepare_{self.prepare_status.value.lower()}",
            )
        return PilotPrepareResult(
            status=self.prepare_status,
            bookmaker=self._bookmaker,
            observed_at=obs,
            live_odds=live_odds,
            max_stake_cents=self.prepare_max_stake_cents,
            selection_open=True,
            storno_available=self.storno_activated,
            prepare_token=f"tok:{request.command_id}",
            reason="ok",
        )

    def submit_leg(
        self,
        request: PilotSubmitRequest,
        *,
        dry_run: bool = True,
        audit: AuditStepRecorder | None = None,
    ) -> PilotSubmitResult:
        self.submit_calls.append((request, dry_run))
        if self.submit_exception is not None:
            raise self.submit_exception
        obs = request.submitted_at
        if dry_run:
            if audit is not None and self.emit_screenshots:
                s = self._next_step_seq()
                b = audit.save_screenshot(step_seq=s, action=f"dry_run_{request.leg_role.value.lower()}", phase="before", png_bytes=TINY_VALID_PNG)
                m = audit.save_screenshot(step_seq=s, action=f"dry_run_{request.leg_role.value.lower()}", phase="marked", png_bytes=TINY_VALID_PNG)
                audit.record_step(
                    bookmaker=self._bookmaker,
                    leg=request.leg_role.value,
                    state="PLANNED",
                    action="dry_run_stop_before_submit",
                    selector="[data-testid='betslip-submit']",
                    click_xy=(1180, 640),
                    expected_odds=request.expected_odds,
                    observed_odds=request.expected_odds,
                    stake_cents=request.stake_cents,
                    outcome="dry_run_stopped_before_submit",
                    before_screenshot=b,
                    marked_screenshot=m,
                    ts=obs,
                )
            return PilotSubmitResult(
                status=PilotSubmitStatus.DRY_RUN_STOPPED,
                bookmaker=self._bookmaker,
                observed_at=obs,
                reason="dry_run_stop_before_submit",
                metadata={"dry_run": True, "submit_clicks": 0},
            )
        if not request.armed_token:
            raise PilotPreconditionError("missing_armed_token", "Refusing live submit without armed_token")
        if self.submit_anomaly != PilotAnomalyCode.NONE:
            return PilotSubmitResult(
                status=PilotSubmitStatus.UNCERTAIN,
                bookmaker=self._bookmaker,
                observed_at=obs,
                anomaly_code=self.submit_anomaly,
                reason=self.submit_anomaly.value,
            )
        if self.submit_status in (PilotSubmitStatus.ACCEPTED, PilotSubmitStatus.CAPPED):
            self._ticket_seq += 1
            prefix = "FT" if self._bookmaker == PILOT_LEG1_BOOKMAKER else "NK"
            tid = f"{prefix}-{self._ticket_seq:06d}"
            acc_cents = self.submit_accepted_cents if self.submit_accepted_cents is not None else request.stake_cents
            acc_odds = self.submit_accepted_odds or request.expected_odds
            if audit is not None and self.emit_screenshots:
                s = self._next_step_seq()
                b = audit.save_screenshot(step_seq=s, action=f"submit_{request.leg_role.value.lower()}", phase="before", png_bytes=TINY_VALID_PNG)
                a = audit.save_screenshot(step_seq=s, action=f"submit_{request.leg_role.value.lower()}", phase="after", png_bytes=TINY_VALID_PNG)
                audit.record_step(
                    bookmaker=self._bookmaker,
                    leg=request.leg_role.value,
                    state="LEG1_SUBMITTING" if request.leg_role == LegRole.LEG1 else "LEG2_SUBMITTING",
                    action="submit_leg",
                    selector="[data-testid='betslip-submit']",
                    click_xy=(1180, 640),
                    expected_odds=request.expected_odds,
                    observed_odds=acc_odds,
                    stake_cents=acc_cents,
                    ticket_id=tid,
                    outcome=self.submit_status.value.lower(),
                    before_screenshot=b,
                    after_screenshot=a,
                    ts=obs,
                )
            return PilotSubmitResult(
                status=self.submit_status,
                bookmaker=self._bookmaker,
                observed_at=obs,
                ticket_id=tid,
                intent_id=request.intent_id,
                fixture=request.fixture,
                market_id=request.market_id,
                selection_id=request.selection_id,
                outcome=request.outcome,
                accepted_cents=acc_cents,
                accepted_odds=acc_odds,
                accepted_at=obs,
                storno_activated=self.storno_activated,
                reason="ok",
            )
        if self.submit_status == PilotSubmitStatus.REJECTED:
            # Scripted offline provider response for the standard two test fixtures.
            # Never complete the receipt with the submit request's native fields.
            first = self._bookmaker == PILOT_LEG1_BOOKMAKER
            phase = "LEG1" if first else "LEG2"
            return PilotSubmitResult(
                status=PilotSubmitStatus.REJECTED,
                bookmaker=self._bookmaker,
                observed_at=obs,
                fixture="fx-f-101" if first else "fx-n-202",
                market_id="mkt-f-1" if first else "mkt-n-1",
                selection_id="sel-f-1" if first else "sel-n-2",
                outcome="over" if first else "under",
                intent_id=f"pilot-{audit.attempt_id}:{phase}" if audit is not None else None,
                reason="mock_provider_rejected",
            )
        return PilotSubmitResult(
            status=PilotSubmitStatus.UNCERTAIN,
            bookmaker=self._bookmaker,
            observed_at=obs,
            anomaly_code=PilotAnomalyCode.UNCERTAIN,
            reason="mock_submit_timeout",
        )

    def cancel_leg_online(
        self,
        request: CancelTicketRequest,
        *,
        dry_run: bool = True,
        audit: AuditStepRecorder | None = None,
    ) -> PilotCancelResult:
        self.cancel_calls.append((request, dry_run))
        if self.cancel_exception is not None:
            raise self.cancel_exception
        obs = request.requested_at
        if dry_run:
            return PilotCancelResult(
                status=PilotCancelStatus.DRY_RUN_STOPPED,
                bookmaker=self._bookmaker,
                ticket_id=request.ticket_id,
                observed_at=obs,
                reason="dry_run_stop_before_cancel",
            )
        if self.cancel_anomaly != PilotAnomalyCode.NONE:
            return PilotCancelResult(
                status=PilotCancelStatus.UNCERTAIN,
                bookmaker=self._bookmaker,
                ticket_id=request.ticket_id,
                observed_at=obs,
                anomaly_code=self.cancel_anomaly,
                reason=self.cancel_anomaly.value,
            )
        if self.cancel_status != PilotCancelStatus.CANCELLED:
            return PilotCancelResult(
                status=self.cancel_status,
                bookmaker=self._bookmaker,
                ticket_id=request.ticket_id,
                observed_at=obs,
                anomaly_code=PilotAnomalyCode.STORNO_FAILED,
                reason=f"mock_cancel_{self.cancel_status.value.lower()}",
            )

        cp = CancellationProof(
            ticket_id=request.ticket_id,
            bookmaker=self._bookmaker,
            cancellation_ref=f"CREF-{request.ticket_id}",
            cancelled_at=obs,
            evidence_type="provider_storno_receipt",
        )
        lr = LedgerRefundConfirmation(
            ticket_id=request.ticket_id,
            bookmaker=self._bookmaker,
            ledger_entry_id=f"LREF-{request.ticket_id}",
            refunded_cents=request.expected_refund_cents,
            confirmed_at=obs,
            currency="EUR",
            source="ledger_refund",
            schema=REFUND_SCHEMA, provider_status=_SimulatorStatus.REFUNDED,
            direction="credit", entry_type="storno_refund", observed_at=obs, credit_finality=CreditFinality.FINAL,
        )
        bd = BalanceDeltaObservation(
            bookmaker=self._bookmaker,
            delta_cents=request.expected_refund_cents,
            observed_at=obs,
            ticket_id=request.ticket_id,
        )

        if self.cancel_mode == "valid_dual_proof":
            ev = DualProofCancellationEvidence(cancellation_proof=cp, ledger_refund=lr, balance_delta=bd)
        elif self.cancel_mode == "balance_delta_only":
            ev = DualProofCancellationEvidence(balance_delta=bd)
        elif self.cancel_mode == "cancel_only":
            ev = DualProofCancellationEvidence(cancellation_proof=cp, balance_delta=bd)
        elif self.cancel_mode == "ledger_only":
            ev = DualProofCancellationEvidence(ledger_refund=lr, balance_delta=bd)
        elif self.cancel_mode == "recycled_ref":
            bad_lr = replace(lr, ledger_entry_id=cp.cancellation_ref)
            ev = DualProofCancellationEvidence(cancellation_proof=cp, ledger_refund=bad_lr)
        elif self.cancel_mode == "wrong_amount":
            bad_lr = replace(lr, refunded_cents=max(1, request.expected_refund_cents - 100))
            ev = DualProofCancellationEvidence(cancellation_proof=cp, ledger_refund=bad_lr)
        elif self.cancel_mode == "split_then_dual_proof":
            ev = DualProofCancellationEvidence(cancellation_proof=cp)
        else:
            ev = DualProofCancellationEvidence()

        if audit is not None and self.emit_screenshots:
            s = self._next_step_seq()
            p = audit.save_screenshot(step_seq=s, action="storno_leg1", phase="proof", png_bytes=TINY_VALID_PNG)
            audit.record_step(
                bookmaker=self._bookmaker,
                leg="LEG1",
                state="STORNO_SUBMITTING",
                action="cancel_leg_online",
                ticket_id=request.ticket_id,
                stake_cents=request.expected_refund_cents,
                outcome=self.cancel_mode,
                after_screenshot=p,
                ts=obs,
            )

        return PilotCancelResult(
            status=PilotCancelStatus.CANCELLED,
            bookmaker=self._bookmaker,
            ticket_id=request.ticket_id,
            observed_at=obs,
            evidence=ev,
            reason="ok",
        )

    def query_ticket_status(
        self,
        request: TicketStatusRequest,
        *,
        audit: AuditStepRecorder | None = None,
    ) -> PilotTicketStatusResult:
        self.query_calls.append(request)
        obs = request.queried_at
        if (request.for_cancellation and self.cancel_mode == "split_then_dual_proof" and request.ticket_id
                and request.expected_stake_cents is not None):
            lr = LedgerRefundConfirmation(
                ticket_id=request.ticket_id,
                bookmaker=self._bookmaker,
                ledger_entry_id=f"LREF-DELAYED-{request.ticket_id}",
                refunded_cents=request.expected_stake_cents,
                confirmed_at=obs,
                currency="EUR",
                source="ledger_credit",
                schema=REFUND_SCHEMA, provider_status=_SimulatorStatus.REFUNDED,
                direction="credit", entry_type="storno_refund", observed_at=obs, credit_finality=CreditFinality.FINAL,
            )
            return PilotTicketStatusResult(
                status=TicketStatus.CANCELLED,
                bookmaker=self._bookmaker,
                observed_at=obs,
                ticket_id=request.ticket_id,
                dual_proof=DualProofCancellationEvidence(ledger_refund=lr),
                reason="delayed_ledger_credit_confirmed",
            )
        return PilotTicketStatusResult(
            status=self.query_status,
            bookmaker=self._bookmaker,
            observed_at=obs,
            ticket_id=request.ticket_id,
            reason=f"mock_query_{self.query_status.value.lower()}",
        )


def pilot_service_day(ts: float) -> date:
    """Return the Europe/Bratislava service day (08:00 D .. 07:59:59.999 D+1) for ``ts``."""
    t = require_finite_ts(ts, "ts")
    dt = datetime.fromtimestamp(t, tz=BRATISLAVA_TZ)
    if dt.hour < PILOT_ACTIVE_HOURS_START_HOUR:
        return dt.date() - timedelta(days=1)
    return dt.date()


def compute_active_hours_offset(seed: str, service_day: str | date) -> int:
    """Deterministically derive a centered triangular minute offset in [0, 120] (peak 60 == 00:00)."""
    sd = service_day.isoformat() if isinstance(service_day, date) else str(service_day).strip()
    if not sd:
        raise ValueError("service_day must be non-empty")
    digest = hashlib.sha256(f"{seed}:{sd}".encode("utf-8")).digest()
    u1 = int.from_bytes(digest[0:8], "big") % 61
    u2 = int.from_bytes(digest[8:16], "big") % 61
    return u1 + u2


def active_hours_window_for_service_day(
    service_day: str | date,
    cutoff_offset_min: int,
) -> dict[str, Any]:
    """Compute DST-unambiguous Europe/Bratislava start, cutoff, and next-open timestamps for a service day.

    ``cutoff_offset_min`` in [0, 120] is minutes past 23:30 on ``service_day``:
    - 0..29   -> 23:30..23:59 on ``service_day``
    - 30..120 -> 00:00..01:30 on ``service_day + 1``
    Both 08:00 and [23:30..01:30] avoid the 02:00..03:00 DST jump/fold completely.
    """
    if isinstance(cutoff_offset_min, bool) or not isinstance(cutoff_offset_min, int):
        raise ValueError("cutoff_offset_min must be a strict int")
    if not (0 <= cutoff_offset_min <= PILOT_ACTIVE_HOURS_CUTOFF_SPAN_MIN):
        raise ValueError(
            f"cutoff_offset_min must be in 0..{PILOT_ACTIVE_HOURS_CUTOFF_SPAN_MIN}, got {cutoff_offset_min}"
        )
    d = service_day if isinstance(service_day, date) else date.fromisoformat(str(service_day).strip())
    next_d = d + timedelta(days=1)
    start_dt = datetime(d.year, d.month, d.day, PILOT_ACTIVE_HOURS_START_HOUR, 0, tzinfo=BRATISLAVA_TZ)
    if cutoff_offset_min < 30:
        cutoff_hour = PILOT_ACTIVE_HOURS_CUTOFF_BASE_HOUR
        cutoff_min = PILOT_ACTIVE_HOURS_CUTOFF_BASE_MINUTE + cutoff_offset_min
        cutoff_dt = datetime(d.year, d.month, d.day, cutoff_hour, cutoff_min, tzinfo=BRATISLAVA_TZ)
    else:
        after_midnight = cutoff_offset_min - 30
        cutoff_hour = after_midnight // 60
        cutoff_min = after_midnight % 60
        cutoff_dt = datetime(next_d.year, next_d.month, next_d.day, cutoff_hour, cutoff_min, tzinfo=BRATISLAVA_TZ)
    next_open_dt = datetime(
        next_d.year, next_d.month, next_d.day, PILOT_ACTIVE_HOURS_START_HOUR, 0, tzinfo=BRATISLAVA_TZ
    )
    start_local = PILOT_ACTIVE_HOURS_START_LOCAL
    cutoff_local = f"{cutoff_hour:02d}:{cutoff_min:02d}"
    return {
        "service_day": d.isoformat(),
        "start_local": start_local,
        "start_ts": float(start_dt.timestamp()),
        "cutoff_local": cutoff_local,
        "cutoff_offset_min": cutoff_offset_min,
        "cutoff_ts": float(cutoff_dt.timestamp()),
        "next_open_ts": float(next_open_dt.timestamp()),
        "window_label": f"{start_local} – {cutoff_local}",
    }


PILOT_LATENCY_WATERFALL_SCHEMA: str = "surebet.pilot.latency_waterfall.v1"
WARM_POOL_STATES: frozenset[str] = frozenset({"off", "warming", "ready", "degraded", "tearing_down"})
WARM_BROWSER_STATES: frozenset[str] = frozenset({"off", "warming", "ready", "busy", "error"})


def _opt_nonneg_ms(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        fv = float(val)
        if math.isfinite(fv):
            return int(round(max(0.0, fv)))
    return None


def _opt_ts(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        fv = float(val)
        if math.isfinite(fv) and fv > 0.0:
            return round(fv, 6)
    return None


def _opt_num(val: Any, *, digits: int = 2) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        fv = float(val)
        if math.isfinite(fv):
            return round(fv, digits)
    return None


HALTED_WARM_POOL_ALLOWED_CODES: frozenset[str] = frozenset(
    (PilotAnomalyCode.DRIVER_CONNECTION_LOST_REPEATED.value,)
)


def compute_desired_warm(status_or_cfg: Mapping[str, Any]) -> tuple[bool, str]:
    """Compute canonical ``(desired_warm, reason)`` from PilotStore status or config snapshot.

    Warm pool is desired ONLY when:
    ``(dry_run or live_enabled) and not halted and not (session_action_active or vnc_active)``
    and, for LIVE, inside the active hours. DRY-RUN prepares 24/7, so its browsers stay warm 24/7.
    Exception: only the stored DRIVER_CONNECTION_LOST_REPEATED halt code, with
    live_enabled off and the LIVE environment off, keeps the pool wanted for
    read-only session checks (reason ``halted_session_checks``). Every other halt closes it.
    """
    if not isinstance(status_or_cfg, Mapping):
        return False, "mode_off"
    cfg = status_or_cfg.get("config") if isinstance(status_or_cfg.get("config"), Mapping) else status_or_cfg
    halted = bool(status_or_cfg.get("halted", cfg.get("halted", False)))
    live_enabled = bool(cfg.get("live_enabled", False))
    if halted:
        env_live = bool(status_or_cfg.get("master_env_live_allowed", cfg.get("master_env_live_allowed", False)))
        halted_code = str(status_or_cfg.get("halted_code", cfg.get("halted_code")) or "").strip()
        if halted_code not in HALTED_WARM_POOL_ALLOWED_CODES or live_enabled or env_live:
            return False, "pilot_halted"
    dry_run = bool(cfg.get("dry_run", False))
    if not (live_enabled or dry_run or halted):
        return False, "mode_off"
    ah = status_or_cfg.get("active_hours")
    if live_enabled and isinstance(ah, Mapping) and ah.get("enabled") is True and ah.get("in_window") is False:
        return False, "outside_active_hours"
    if status_or_cfg.get("session_action_active") or cfg.get("session_action_active"):
        return False, "session_action_active"
    if status_or_cfg.get("vnc_active_bookmaker") in SESSION_BOOKMAKERS:
        return False, "vnc_login_active"
    sessions = status_or_cfg.get("sessions")
    if isinstance(sessions, Mapping):
        for bk in SESSION_BOOKMAKERS:
            s = sessions.get(bk)
            if isinstance(s, Mapping):
                vnc = s.get("vnc")
                if (s.get("login_active") or str(s.get("status") or "").strip().lower() == "login_in_progress"
                        or (isinstance(vnc, Mapping) and vnc.get("active"))):
                    return False, "vnc_login_active"
    if halted:
        return True, "halted_session_checks"
    return True, ("mode_live" if live_enabled else "mode_dry_run")


def normalize_warm_pool(
    raw: Mapping[str, Any] | None,
    *,
    desired_warm: bool | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    """Normalize ``warm_pool`` to the locked R24 contract (strict enum & secret-free fields)."""
    src = raw if isinstance(raw, Mapping) else {}
    raw_browsers = src.get("browsers") if isinstance(src.get("browsers"), Mapping) else {}
    browsers: dict[str, dict[str, Any]] = {}
    rss_sum = 0.0
    rss_seen = False
    ordered_bks = list(PILOT_BOOKMAKERS) + [
        bk
        for bk in SESSION_BOOKMAKERS
        if bk not in PILOT_BOOKMAKERS_SET and isinstance(raw_browsers.get(bk), Mapping)
    ]
    for bk in ordered_bks:
        b = raw_browsers.get(bk) if isinstance(raw_browsers.get(bk), Mapping) else {}
        st = str(b.get("state") or "off").strip().lower()
        if st not in WARM_BROWSER_STATES:
            st = "off"
        bmode = str(b.get("browser_mode") or ("warm" if st in ("ready", "busy") else "off")).strip().lower()
        if bmode not in ("warm", "off"):
            bmode = "off"
        parked_raw = b.get("parked_url")
        parked_url = sanitize_pilot_text(str(parked_raw))[:120] if isinstance(parked_raw, str) and parked_raw.strip() else None
        rss_mib = _opt_num(b.get("rss_mib"), digits=1)
        if rss_mib is not None and rss_mib >= 0.0:
            rss_sum += rss_mib
            rss_seen = True
        else:
            rss_mib = None
        tc_raw = b.get("tab_count", 0)
        tab_count = int(tc_raw) if isinstance(tc_raw, int) and not isinstance(tc_raw, bool) and tc_raw >= 0 else 0
        err_raw = b.get("last_error")
        last_error = sanitize_pilot_text(str(err_raw))[:200] if isinstance(err_raw, str) and err_raw.strip() else None
        browsers[bk] = {
            "state": st,
            "browser_mode": bmode,
            "parked_url": parked_url,
            "rss_mib": rss_mib,
            "tab_count": tab_count,
            "warmed_at": _opt_ts(b.get("warmed_at")),
            "last_used_at": _opt_ts(b.get("last_used_at")),
            "last_error": last_error,
        }

    eff_desired = bool(src.get("desired_warm", False)) if desired_warm is None else bool(desired_warm)
    eff_reason = sanitize_pilot_text(
        str(reason if reason is not None else (src.get("reason") or ("mode_dry_run" if eff_desired else "mode_off")))
    )[:120]
    raw_state = str(src.get("state") or "").strip().lower()
    if raw_state in WARM_POOL_STATES:
        pool_state = raw_state
    else:
        b_states = [b["state"] for b in browsers.values()]
        if not eff_desired:
            pool_state = "off" if all(s in ("off", "error") for s in b_states) else "tearing_down"
        elif any(s == "warming" for s in b_states):
            pool_state = "warming"
        elif all(s in ("ready", "busy") for s in b_states):
            pool_state = "ready"
        else:
            pool_state = "degraded"

    total_rss = _opt_num(src.get("total_rss_mib"), digits=1)
    if total_rss is None and rss_seen:
        total_rss = round(rss_sum, 1)

    return {
        "desired_warm": eff_desired,
        "reason": eff_reason,
        "state": pool_state,
        "browsers": browsers,
        "total_rss_mib": total_rss,
        "updated_at": _opt_ts(src.get("updated_at")),
    }


def _normalize_waterfall_leg(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    src = raw if isinstance(raw, Mapping) else {}
    bmode = str(src.get("browser_mode") or "cold_fallback").strip().lower()
    if bmode not in ("warm", "cold_fallback"):
        bmode = "cold_fallback"
    outcome = sanitize_pilot_text(str(src.get("outcome") or "not_run"))[:120]
    return {
        "browser_mode": bmode,
        "browser_ready_ms": _opt_nonneg_ms(src.get("browser_ready_ms")),
        "open_match_started_at": _opt_ts(src.get("open_match_started_at")),
        "open_match_done_ms": _opt_nonneg_ms(src.get("open_match_done_ms")),
        "check_login_ms": _opt_nonneg_ms(src.get("check_login_ms")),
        "select_and_odds_ms": _opt_nonneg_ms(src.get("select_and_odds_ms")),
        "fill_stake_ms": _opt_nonneg_ms(src.get("fill_stake_ms")),
        "ready_for_submit_at": _opt_ts(src.get("ready_for_submit_at")),
        "total_prep_ms": _opt_nonneg_ms(src.get("total_prep_ms")),
        "outcome": outcome,
        **({"reason": sanitize_pilot_text(str(src["reason"]))[:160]} if src.get("reason") else {}),
    }


def _normalize_live_submit_waterfall(raw: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        return None
    l1_start = _opt_ts(raw.get("leg1_submit_started_at"))
    l1_conf = _opt_ts(raw.get("leg1_confirmed_at"))
    l2_start = _opt_ts(raw.get("leg2_submit_started_at"))
    l2_conf = _opt_ts(raw.get("leg2_confirmed_at"))
    l1_ms = _opt_nonneg_ms(raw.get("leg1_submit_ms"))
    if l1_ms is None and l1_start is not None and l1_conf is not None:
        l1_ms = int(round(max(0.0, (l1_conf - l1_start) * 1000.0)))
    l2_ms = _opt_nonneg_ms(raw.get("leg2_submit_ms"))
    if l2_ms is None and l2_start is not None and l2_conf is not None:
        l2_ms = int(round(max(0.0, (l2_conf - l2_start) * 1000.0)))
    gap_ms = _opt_nonneg_ms(raw.get("leg1_to_leg2_gap_ms"))
    if gap_ms is None and l1_conf is not None and l2_start is not None:
        gap_ms = int(round(max(0.0, (l2_start - l1_conf) * 1000.0)))
    return {
        "leg1_submit_started_at": l1_start,
        "leg1_confirmed_at": l1_conf,
        "leg1_submit_ms": l1_ms,
        "leg2_submit_started_at": l2_start,
        "leg2_confirmed_at": l2_conf,
        "leg2_submit_ms": l2_ms,
        "leg1_to_leg2_gap_ms": gap_ms,
    }


def build_latency_waterfall(
    *,
    mode: str,
    leg1_odds_observed_at: float | None = None,
    leg2_odds_observed_at: float | None = None,
    arb_detected_at: float | None = None,
    pilot_dispatched_at: float | None = None,
    exec_broker_received_at: float | None = None,
    parallel_prep_started_at: float | None = None,
    barrier_passed_at: float | None = None,
    finished_at: float | None = None,
    legs: Mapping[str, Mapping[str, Any]] | None = None,
    live_submit: Mapping[str, Any] | None = None,
    parallel_prep_wall_ms: float | None = None,
    peak_cpu_psi_avg10: float | None = None,
    peak_mem_mib: float | None = None,
) -> dict[str, Any]:
    """Build a strictly schema-locked, secret-free ``surebet.pilot.latency_waterfall.v1`` dict."""
    norm_mode = "live" if str(mode or "").strip().lower() == "live" else "dry_run"
    obs1 = _opt_ts(leg1_odds_observed_at)
    obs2 = _opt_ts(leg2_odds_observed_at)
    obs_vals = [t for t in (obs1, obs2) if t is not None]
    oldest_odds = min(obs_vals) if obs_vals else None
    det = _opt_ts(arb_detected_at)
    disp = _opt_ts(pilot_dispatched_at)
    brk = _opt_ts(exec_broker_received_at)
    prep_st = _opt_ts(parallel_prep_started_at)
    bar_at = _opt_ts(barrier_passed_at)
    fin_at = _opt_ts(finished_at)

    age1_ms = int(round(max(0.0, (det - obs1) * 1000.0))) if (det is not None and obs1 is not None) else None
    age2_ms = int(round(max(0.0, (det - obs2) * 1000.0))) if (det is not None and obs2 is not None) else None

    src_legs = legs if isinstance(legs, Mapping) else {}
    pair = pilot_pair(src_legs, dry_run=norm_mode == "dry_run") or PILOT_BOOKMAKERS
    norm_legs = {bk: _normalize_waterfall_leg(src_legs.get(bk)) for bk in pair}
    bmodes = {leg["browser_mode"] for leg in norm_legs.values()}
    if bmodes == {"warm"}:
        top_bmode = "warm"
    elif bmodes == {"cold_fallback"}:
        top_bmode = "cold_fallback"
    else:
        top_bmode = "mixed"

    ready_candidates = [leg["ready_for_submit_at"] for leg in norm_legs.values()
                        if leg["ready_for_submit_at"] is not None]
    ref_ready_at = bar_at or (max(ready_candidates) if ready_candidates else fin_at)
    det_to_ready = (
        int(round(max(0.0, (ref_ready_at - det) * 1000.0)))
        if (ref_ready_at is not None and det is not None)
        else None
    )
    oldest_to_ready = (
        int(round(max(0.0, (ref_ready_at - oldest_odds) * 1000.0)))
        if (ref_ready_at is not None and oldest_odds is not None)
        else None
    )
    disp_to_brk = (
        int(round(max(0.0, (brk - disp) * 1000.0)))
        if (brk is not None and disp is not None)
        else None
    )
    wall_ms = _opt_nonneg_ms(parallel_prep_wall_ms)
    if wall_ms is None and prep_st is not None and ref_ready_at is not None:
        wall_ms = int(round(max(0.0, (ref_ready_at - prep_st) * 1000.0)))

    return {
        "schema_version": PILOT_LATENCY_WATERFALL_SCHEMA,
        "mode": norm_mode,
        "browser_mode": top_bmode,
        "leg1_bookmaker": pair[0],
        "leg2_bookmaker": pair[1],
        "leg1_odds_observed_at": obs1,
        "leg2_odds_observed_at": obs2,
        "oldest_odds_at": oldest_odds,
        "arb_detected_at": det,
        "leg1_age_at_detection_ms": age1_ms,
        "leg2_age_at_detection_ms": age2_ms,
        "pilot_dispatched_at": disp,
        "exec_broker_received_at": brk,
        "parallel_prep_started_at": prep_st,
        "barrier_passed_at": bar_at,
        "finished_at": fin_at,
        "legs": norm_legs,
        "live_submit": _normalize_live_submit_waterfall(live_submit),
        "detected_to_ready_ms": det_to_ready,
        "oldest_odds_to_ready_ms": oldest_to_ready,
        "dispatch_to_broker_ms": disp_to_brk,
        "parallel_prep_wall_ms": wall_ms,
        "peak_cpu_psi_avg10": _opt_num(peak_cpu_psi_avg10, digits=2),
        "peak_mem_mib": _opt_num(peak_mem_mib, digits=1),
    }


def sanitize_latency_waterfall(raw: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Validate and sanitize an already-built ``latency_waterfall`` mapping (drops any extra/secret keys)."""
    if not isinstance(raw, Mapping):
        return None
    wf = build_latency_waterfall(
        mode=str(raw.get("mode") or "dry_run"),
        leg1_odds_observed_at=raw.get("leg1_odds_observed_at"),
        leg2_odds_observed_at=raw.get("leg2_odds_observed_at"),
        arb_detected_at=raw.get("arb_detected_at"),
        pilot_dispatched_at=raw.get("pilot_dispatched_at"),
        exec_broker_received_at=raw.get("exec_broker_received_at"),
        parallel_prep_started_at=raw.get("parallel_prep_started_at"),
        barrier_passed_at=raw.get("barrier_passed_at"),
        finished_at=raw.get("finished_at"),
        legs=raw.get("legs") if isinstance(raw.get("legs"), Mapping) else None,
        live_submit=raw.get("live_submit") if isinstance(raw.get("live_submit"), Mapping) else None,
        parallel_prep_wall_ms=raw.get("parallel_prep_wall_ms"),
        peak_cpu_psi_avg10=raw.get("peak_cpu_psi_avg10"),
        peak_mem_mib=raw.get("peak_mem_mib"),
    )
    # Preserve explicit browser_mode override & pre-computed ms fallbacks if timestamps were partial
    raw_bm = str(raw.get("browser_mode") or "").strip().lower()
    if raw_bm in ("warm", "cold_fallback", "mixed"):
        wf["browser_mode"] = raw_bm
    for k in (
        "leg1_age_at_detection_ms",
        "leg2_age_at_detection_ms",
        "detected_to_ready_ms",
        "oldest_odds_to_ready_ms",
        "dispatch_to_broker_ms",
        "parallel_prep_wall_ms",
    ):
        if wf.get(k) is None:
            fb = _opt_nonneg_ms(raw.get(k))
            if fb is not None:
                wf[k] = fb
    return wf


__all__ = [
    "AuditStepRecorder",
    "CRITICAL_HALT_ANOMALIES",
    "KwargPilotAdapterWrapper",
    "MockPilotAdapter",
    "NullPilotLedgerBridge",
    "NullPilotTelegramNotifier",
    "PILOT_ACTIVE_HOURS_CUTOFF_BASE_HOUR",
    "PILOT_ACTIVE_HOURS_CUTOFF_BASE_MINUTE",
    "PILOT_ACTIVE_HOURS_CUTOFF_SPAN_MIN",
    "PILOT_ACTIVE_HOURS_SKIP_LABEL_SK",
    "PILOT_ACTIVE_HOURS_SKIP_REASON",
    "PILOT_ACTIVE_HOURS_START_HOUR",
    "PILOT_ACTIVE_HOURS_START_LOCAL",
    "PILOT_AUDITS_LIST_SCHEMA",
    "PILOT_AUDIT_DETAIL_SCHEMA",
    "NON_LIVE_BOOKMAKERS",
    "PILOT_BOOKMAKERS",
    "PILOT_BOOKMAKERS_SET",
    "PILOT_DRY_PAIRS",
    "SESSION_BOOKMAKERS",
    "SESSION_BOOKMAKERS_SET",
    "PILOT_DEFAULT_AUDIT_ROOT",
    "PILOT_DEFAULT_KEEPALIVE_INTERVAL_SEC",
    "effective_keepalive_interval_sec",
    "login_safe_reason",
    "LIVE_CAPABILITIES",
    "LiveCapability",
    "PILOT_HARD_DAILY_LIMIT",
    "PILOT_HARD_MAX_STAKE_CENTS",
    "PILOT_HARD_MAX_STAKE_EUR",
    "PILOT_KEEPALIVE_STAGGER_SEC",
    "PILOT_KEEPALIVE_STATUSES",
    "PILOT_KICKOFF_TOO_CLOSE_SKIP_REASON",
    "PILOT_LATENCY_WATERFALL_SCHEMA",
    "PILOT_LEG1_BOOKMAKER",
    "PILOT_LEG2_BOOKMAKER",
    "PILOT_MAX_KEEPALIVE_INTERVAL_SEC",
    "PILOT_MIN_KEEPALIVE_INTERVAL_SEC",
    "PILOT_MIN_STAKE_EUR",
    "PILOT_MODE_LABELS_SK",
    "PILOT_PRE_KICKOFF_GUARD_SEC",
    "PILOT_RELOGIN_COOLDOWN_SEC",
    "PILOT_RELOGIN_STATUSES",
    "PILOT_SESSION_LABELS_SK",
    "PILOT_STATUS_SCHEMA",
    "PILOT_TIMEZONE",
    "PILOT_VNC_BIND",
    "PILOT_VNC_IDLE_TIMEOUT_SEC",
    "PILOT_VNC_PORT",
    "PILOT_VNC_SSH_TUNNEL_CMD",
    "PILOT_VNC_URL",
    "PilotAdapterAnomalyError",
    "PilotAnomalyCode",
    "PilotAttemptResult",
    "PilotAttemptStatus",
    "PilotBookmakerAdapter",
    "PilotCancelResult",
    "PilotCancelStatus",
    "PilotConflictError",
    "PilotError",
    "PilotGateDecision",
    "PilotLegInput",
    "PilotMode",
    "PilotNotFoundError",
    "PilotOpportunity",
    "PilotPreconditionError",
    "PilotPrepareRequest",
    "PilotPrepareResult",
    "PilotSessionStatus",
    "PilotSubmitRequest",
    "PilotSubmitResult",
    "PilotSubmitStatus",
    "PilotTicketStatusResult",
    "PilotUnavailableError",
    "PilotValidationError",
    "SessionHealthResult",
    "TINY_VALID_PNG",
    "WARM_BROWSER_STATES",
    "WARM_POOL_STATES",
    "HALTED_WARM_POOL_ALLOWED_CODES",
    "active_hours_window_for_service_day",
    "adapt_kwarg_adapter",
    "anomaly_from_access_gate",
    "build_latency_waterfall",
    "compute_active_hours_offset",
    "compute_desired_warm",
    "format_eur_cents_short",
    "format_eur_exact",
    "is_dry_only_pair",
    "is_pilot_env_live_allowed",
    "normalize_warm_pool",
    "parse_timestamp_float",
    "pilot_pair",
    "pilot_service_day",
    "require_finite_ts",
    "require_strict_int",
    "safe_decimal_str",
    "sanitize_latency_waterfall",
    "sanitize_pilot_payload",
    "sanitize_pilot_text",
    "strip_url_query",
    "validate_pilot_bookmaker",
    "validate_session_bookmaker",
]
