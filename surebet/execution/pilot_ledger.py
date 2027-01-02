"""Real-time BetTracker v2 ledger bridge for the R21 micro-pilot engine.

Records micro-pilot executions directly into the authoritative BetTracker v2
SQLite STRICT ledger (`surebet.inspector.redesign.bettracker_store.Ledger` /
`surebet.inspector.bettracker.Coordinator`) WITHOUT duplicating storage and
WITHOUT weakening any BetTracker v2 conservation or schema invariants:

- Leg 1 (`FortunaSK`) placed/open: stock `Ledger.apply('owner', record_external)`
  (`submission='accepted'`, `result='open'`, exact integer cents & canonical odds)
  + non-financial `pilot_meta` audit event carrying `unverified_pilot_override`
  and `audit_attempt_id`.
- Complete 2-leg arb (`NikeSK` Leg 2 placed): stock `record_external` linked to
  Leg 1 via `parent=leg1_op_id` + non-financial `pilot_arb_complete` audit event
  carrying both Ticket IDs, total stake, and exact guaranteed net profit cents.
- Storno CONFIRMED (dual-proof verified): strict defense-in-depth dual-proof
  validation (provider `cancellation_ref` + distinct independent
  `ledger_refund_ref`, exact full stake match, NEVER balance-delta-only), then
  stock `decision(result='cancelled')` + `credit(gross=stake, fee=0)` ->
  `tickets.result='cancelled'`, `operations.state='fully_refunded'`, `pnl=0`.
- Submit UNCERTAIN (Leg 1 or Leg 2): stock `record_external(submission='unknown')`
  with no proven upper bound -> `tickets.submission='unknown'`,
  `holds(kind='unknown_upper')`, unresolved `reviews(reason='unknown')`,
  `operations.state='submission_unknown'`.
- Storno FAILED/UNCERTAIN or post-accept NEEDS_MANUAL: keeps Leg 1 accepted open
  exposure untouched (`open_cost=stake_cents`), writes an idempotent
  `pilot_needs_manual` audit event + `reviews(reason='recovery_required', due_us=...)`
  under `Ledger.locked(write=True)` (mirroring `bettracker_statements.py`) and
  runs `bettracker_journal.derive()` + `bettracker_journal.verify(db)` ->
  `operations.state='recovery_required'` (surfaces immediately as `critical` in
  Action Center with `auto_retry_allowed=False` and blocks premature P/L).

Pure Python stdlib + existing BetTracker v2 modules. 100% offline.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
import uuid
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any

from ..bookmaker_registry import BOOK_KEYS, SK_BOOKS, account_access_stopped
from ..inspector.redesign import bettracker_commands as _bt_cmd
from ..inspector.redesign import bettracker_journal as _bt_journal
from ..inspector.redesign import bettracker_receipts as _bt_receipts
from ..inspector.redesign.bettracker_receipts import effective_decisions, has_pending_reopen
from ..inspector.redesign.bettracker_views import submission_conflict, submission_rows
from ..inspector.redesign.bettracker_store import BetError, _BOOK_ALIASES, _json
from .journal import BalanceDeltaInsufficientError, ExecutionJournal, ExecutionState, StornoConfirmationError
from .pilot_contracts import (LIVE_CAPABILITIES, PILOT_POLICY_V2, PILOT_V2_LIMITS, PilotAnomalyCode, PilotConflictError,
                              PilotPageBalance, permits_leg, sanitize_pilot_payload)
from .pilot_store import OneShotReservation, OverfillIncident, PilotStore, SyncProof
from .policy import bratislava_day_bounds
from .storno import STORNO_MATRIX, canonical_bookmaker, get_storno_rule

__all__ = [
    "LedgerWriteResult",
    "PilotArbComplete",
    "PilotLedgerBridge",
    "PilotLedgerError",
    "PilotLeg2Unhedged",
    "PilotLegFill",
    "PilotManualRequired",
    "PilotStornoConfirmed",
    "PilotUncertainRecord",
    "canonical_bt_odds",
    "deterministic_pilot_uuid4",
]

_CANON_TO_BT_BOOK = {book: BOOK_KEYS[book] for book in SK_BOOKS}
_BT_BOOK_TO_CANON = {v: k for k, v in _CANON_TO_BT_BOOK.items()}
# Fallback reconciliation max age when the account policy sets no max_balance_age_s (24 h).
_DEFAULT_LIVE_ACCOUNT_MAX_AGE_US = 86_400 * 1_000_000
# Both reservation versions, with the exact cents approved for each leg.
_RESERVATIONS = """(SELECT reservation_id,binding,reserved_at,100 AS leg1_cents,100 AS leg2_cents,
        'one_shot_consumed' AS event_type,0 AS cost_cents,NULL AS authorization FROM pilot_finance_v1_reservations
    UNION ALL SELECT reservation_id,binding,reserved_at,leg1_cents,leg2_cents,
        'pilot_v2_reserved',cost_cents,authorization FROM pilot_finance_v2_reservations)"""
_ODDS_RE = re.compile(r"^[1-9][0-9]*(?:\.[0-9]*[1-9])?$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_STRONG_EVIDENCE_TYPES = frozenset({"operator_receipt", "account_history", "account_statement", "support", "legacy"})
_ALL_EVIDENCE_TYPES = _STRONG_EVIDENCE_TYPES | frozenset({"operator_attestation", "helper_observation"})
_BALANCE_DELTA_LABELS = frozenset({
    "balance_delta",
    "balance_change",
    "balance_diff",
    "wallet_delta",
    "account_balance_delta",
    "account_delta",
})
_HTML_INPUT_TAG_RE = re.compile(r"(?i)<input\b[^>]*>")
_HTML_INPUT_SECRET_ATTR_RE = re.compile(
    r"(?i)\b(?:type\s*=\s*[\"']?password\b|(?:name|id|data-test|data-testid|data-atid|autocomplete)\s*=\s*[\"']?[^\"'\s>]*"
    r"(?:password|passwd|pwd|secret|token|csrf|xsrf|auth|otp|pin|iban|session|cookie|api[-_]?key|login[-_]?token))"
)
_HTML_INPUT_VALUE_RE = re.compile(r"(?i)\b(value\s*=\s*)(?:\"[^\"]*\"|'[^']*'|[^\s>]+)")


def _redact_html_secret_inputs(text: str, replacement: str = "[redacted]") -> str:
    """Redact `value=...` on HTML `<input>` elements with password/secret/token/data-test/data-atid markers."""
    def _sub_tag(match: re.Match[str]) -> str:
        tag = match.group(0)
        if not _HTML_INPUT_SECRET_ATTR_RE.search(tag):
            return tag
        return _HTML_INPUT_VALUE_RE.sub(rf'\1"{replacement}"', tag)

    return _HTML_INPUT_TAG_RE.sub(_sub_tag, text)


_SECRET_PATTERNS = (
    re.compile(r"(?i)(?:https?|socks5h?|socks4a?|socks5|socks4|ftp|wss?|vnc)://[^\s/@]+@[^\s\"'<>]+"),
    re.compile(r"(?i)(?:https?|socks5h?|socks4a?|socks5|socks4|ftp|wss?|vnc)://\S+"),
    re.compile(r"(?i)\bwww\.\S+"),
    # Raw JWT tokens (3 base64url segments starting with eyJ)
    re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}(?![A-Za-z0-9_-])"),
    re.compile(r"(?<![A-Za-z0-9_-])(?:bot)?\d{6,14}:[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])"),
    re.compile(r"(?i)\b(?:set-)?cookie\s*[:=]\s*[^;\r\n]+(?:\s*;\s*[^;\r\n]+)*"),
    re.compile(r"(?i)\b(?:proxy-)?authorization\s*[:=]\s*(?:(?:basic|bearer|digest|negotiate|ntlm)\s+)?[^\s,;]+"),
    re.compile(r"(?i)\bbearer\s+[^\s,;]+"),
    re.compile(r"(?i)\bbasic\s+[A-Za-z0-9+/=_-]{8,}"),
    re.compile(
        r"(?i)\b(?:x-api-key|x-auth-token|x-access-token|api[-_]?key|auth[-_]?key|private[-_]?key|"
        r"access[-_]?token|refresh[-_]?token|bot[-_]?token|csrf[-_]?token|session[-_]?id|"
        r"token|password|passwd|pwd|secret)\s*[:=]\s*[^\s,;\"'<>}\]]+"
    ),
    re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{64}(?![0-9a-fA-F])"),
)
_CTRL_RE = re.compile(r"[<>\x00-\x1f\x7f]")


class PilotLedgerError(Exception):
    """Error raised when PilotLedgerBridge cannot validate or record a pilot ledger step."""

    def __init__(self, code: str, message: str, *, status: int = 422, cause: Exception | None = None):
        super().__init__(message)
        self.code = code
        self.status = status
        self.message = message
        self.cause = cause


def deterministic_pilot_uuid4(attempt_id: str, step_key: str) -> str:
    """Derive a deterministic RFC 4122 UUIDv4 string accepted by `bettracker_commands.check_id`."""
    if not isinstance(attempt_id, str) or not attempt_id.strip():
        raise PilotLedgerError("invalid_attempt_id", "audit_attempt_id must be a non-empty string")
    if not isinstance(step_key, str) or not step_key.strip():
        raise PilotLedgerError("invalid_step_key", "step_key must be a non-empty string")
    raw = bytearray(hashlib.sha256(f"pilot-ledger:v1:{attempt_id.strip()}:{step_key.strip()}".encode("utf-8")).digest()[:16])
    raw[6] = (raw[6] & 0x0F) | 0x40  # UUID version 4
    raw[8] = (raw[8] & 0x3F) | 0x80  # RFC 4122 variant
    return str(uuid.UUID(bytes=bytes(raw)))


def canonical_bt_odds(value: Decimal | str | int) -> str:
    """Convert exact Decimal/str/int odds (> 1) to BetTracker v2 canonical decimal string (no trailing zeros, no float)."""
    if isinstance(value, bool):
        raise TypeError("odds must not be a bool")
    if isinstance(value, float):
        raise TypeError("odds must not be a raw float (pass Decimal, str, or int)")
    if not isinstance(value, (Decimal, str, int)):
        raise TypeError(f"odds must be Decimal, str, or int, got {type(value).__name__}")
    raw = str(value).strip()
    if not raw or "e" in raw.lower():
        raise PilotLedgerError("invalid_odds", f"Invalid odds format: {value!r}")
    try:
        dec = Decimal(raw)
    except InvalidOperation as exc:
        raise PilotLedgerError("invalid_odds", f"Unparseable odds: {value!r}") from exc
    if not dec.is_finite() or dec <= 1:
        raise PilotLedgerError("invalid_odds", f"Odds must be finite and > 1, got {value!r}")
    # Strip trailing fractional zeros without scientific notation (e.g. 2.20 -> "2.2", 2.00 -> "2")
    fixed = format(dec, "f")
    if "." in fixed:
        fixed = fixed.rstrip("0").rstrip(".")
    if len(fixed) > 25 or not _ODDS_RE.fullmatch(fixed):
        raise PilotLedgerError("invalid_odds", f"Odds cannot be formatted for BetTracker v2: {fixed!r}")
    return fixed


def _require_pos_cents(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be a strict int (no bool/float), got {type(value).__name__}")
    if value <= 0 or value > _bt_cmd.MAX_INT:
        raise PilotLedgerError("invalid_amount", f"{name} must be a positive integer <= MAX_INT, got {value}")
    return value


def _require_int_cents(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be a strict int (no bool/float), got {type(value).__name__}")
    if abs(value) > _bt_cmd.MAX_INT:
        raise PilotLedgerError("invalid_amount", f"{name} exceeds MAX_INT")
    return value


def _require_us(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int timestamp in microseconds, got {type(value).__name__}")
    if value < 1 or value > _bt_cmd.MAX_INT:
        raise PilotLedgerError("invalid_timestamp", f"{name} must be positive epoch microseconds, got {value}")
    return value


def _is_balance_delta_label(label: str) -> bool:
    norm = re.sub(r"[^a-z0-9]+", "_", label.strip().lower()).strip("_")
    if norm in _BALANCE_DELTA_LABELS:
        return True
    return "balance" in norm and any(tok in norm for tok in ("delta", "diff", "change"))


def _unwrap_enum(value: Any) -> Any:
    """Extract `.value` from `Enum` (prevents Python 3.11+ `str(StrEnum)` -> `'Cls.VAL'`)."""
    return value.value if isinstance(value, Enum) else value


def _normalize_bt_book(bookmaker: str) -> tuple[str, str]:
    """Return `(canonical_name, bt_book_key)` for the SK ledger, not execution permission."""
    bookmaker = _unwrap_enum(bookmaker)
    if not isinstance(bookmaker, str) or not bookmaker.strip():
        raise PilotLedgerError("invalid_bookmaker", "bookmaker must be a non-empty string")
    canon = canonical_bookmaker(bookmaker)
    bt_key = _CANON_TO_BT_BOOK.get(canon)
    if bt_key is None:
        norm = unicodedata.normalize("NFKD", bookmaker)
        alpha = "".join(c for c in norm.lower() if "a" <= c <= "z")
        alias = _BOOK_ALIASES.get(alpha)
        if alias in _BT_BOOK_TO_CANON:
            bt_key = alias
            canon = _BT_BOOK_TO_CANON[alias]
    if bt_key is None:
        raise PilotLedgerError("unsupported_bookmaker", "Unsupported SK ledger bookmaker")
    return canon, bt_key


def _safe_bt_text(value: Any, *, fallback: str, max_len: int = 512) -> str:
    """Sanitize a descriptive string to satisfy `bettracker_commands._text` without leaking secrets."""
    value = _unwrap_enum(value)
    text = _redact_html_secret_inputs(str(value or "").strip(), replacement="[redacted]")
    for pat in _SECRET_PATTERNS:
        text = pat.sub("[redacted]", text)
    text = _CTRL_RE.sub(" ", text)
    text = " ".join(text.split())
    if not text:
        text = fallback
    text = text[:max_len].strip()
    if not text or _bt_cmd._SENSITIVE.search(text):
        text = fallback
    return text


def _require_strict_bt_id(value: Any, name: str) -> str:
    """Require an exact non-secret identifier (ticket_id, attempt_id, proof ref) without silent alteration."""
    value = _unwrap_enum(value)
    if not isinstance(value, str) or not value.strip():
        raise PilotLedgerError(f"invalid_{name}", f"{name} must be a non-empty string")
    cleaned = value.strip()
    if len(cleaned) > 512 or _bt_cmd._SENSITIVE.search(cleaned):
        raise PilotLedgerError(f"invalid_{name}", f"{name} contains disallowed/sensitive characters or exceeds length")
    return cleaned


def _normalize_evidence_type(value: str, *, require_strong: bool) -> str:
    ev_type = str(_unwrap_enum(value) or "").strip()
    allowed = _STRONG_EVIDENCE_TYPES if require_strong else _ALL_EVIDENCE_TYPES
    if ev_type not in allowed:
        raise PilotLedgerError(
            "invalid_evidence_type",
            f"evidence type {ev_type!r} is not allowed (strong_required={require_strong})",
        )
    return ev_type


def _build_snapshot(
    *,
    sport: str,
    home: str,
    away: str,
    canonical_market: str,
    start: float | int | None = None,
    competition: str | None = None,
    event_id: str | None = None,
) -> dict[str, Any]:
    snap: dict[str, Any] = {
        "sport": _safe_bt_text(sport, fallback="other", max_len=64),
        "home": _safe_bt_text(home, fallback="Home", max_len=160),
        "away": _safe_bt_text(away, fallback="Away", max_len=160),
        "canonical_market": _safe_bt_text(canonical_market, fallback="unknown", max_len=128),
    }
    if start is not None and not isinstance(start, bool) and isinstance(start, (int, float)):
        if math.isfinite(float(start)) and 0 < float(start) <= _bt_cmd.MAX_INT:
            snap["start"] = start
    if competition:
        snap["competition"] = _safe_bt_text(competition, fallback="league", max_len=160)
    if event_id:
        snap["event_id"] = _safe_bt_text(event_id, fallback="event", max_len=160)
    return snap


def _build_native(
    *,
    bookmaker_canon: str,
    outcome: str,
    description: str,
    audit_attempt_id: str,
    unverified_pilot_override: bool,
    source: str = "prematch",
    fixture: str | None = None,
    market_id: str | None = None,
    selection_id: str | None = None,
    market_name: str | None = None,
    selection_name: str | None = None,
    event_name: str | None = None,
    extra_tag: str | None = None,
) -> dict[str, Any]:
    src = _safe_bt_text(source, fallback="prematch", max_len=64)
    cond_parts = [
        "pilot",
        f"attempt={audit_attempt_id}",
        f"unverified_pilot_override={'1' if unverified_pilot_override else '0'}",
    ]
    if extra_tag:
        cond_parts.append(_safe_bt_text(extra_tag, fallback="tag", max_len=80))
    native: dict[str, Any] = {
        "bookmaker": bookmaker_canon,
        "outcome": _safe_bt_text(outcome, fallback="selection", max_len=128),
        "description": _safe_bt_text(description, fallback=f"{bookmaker_canon} {outcome}", max_len=256),
        "source": src,
        "conditions": _safe_bt_text("|".join(cond_parts), fallback="pilot", max_len=512),
    }
    if fixture:
        native["fixture"] = _safe_bt_text(fixture, fallback="fx", max_len=160)
    if market_id:
        native["market_id"] = _safe_bt_text(market_id, fallback="mkt", max_len=160)
    if selection_id:
        native["selection_id"] = _safe_bt_text(selection_id, fallback="sel", max_len=160)
    if fixture and market_id and selection_id:
        native["trace"] = _safe_bt_text(f"{src}|{market_id}|{selection_id}", fallback="trace", max_len=320)
    if market_name:
        native["market_name"] = _safe_bt_text(market_name, fallback="market", max_len=160)
    if selection_name:
        native["selection_name"] = _safe_bt_text(selection_name, fallback="selection", max_len=160)
    if event_name:
        native["event_name"] = _safe_bt_text(event_name, fallback="event", max_len=200)
    return native


# ---------------------------------------------------------------------------
# Immutable DTOs
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PilotLegFill:
    """Confirmed placement of one micro-pilot leg (FortunaSK Leg 1 or NikeSK Leg 2)."""

    audit_attempt_id: str
    bookmaker: str
    ticket_id: str
    stake_cents: int
    odds: Decimal | str | int
    accepted_us: int
    submitted_us: int | None = None
    sport: str = "soccer"
    home: str = ""
    away: str = ""
    canonical_market: str = "unknown"
    outcome: str = "home"
    description: str = ""
    unverified_pilot_override: bool = False
    unverified_override_reasons: tuple[str, ...] = ()
    source: str = "prematch"
    fixture: str | None = None
    market_id: str | None = None
    selection_id: str | None = None
    market_name: str | None = None
    selection_name: str | None = None
    event_name: str | None = None
    event_id: str | None = None
    competition: str | None = None
    start: float | int | None = None
    capped: bool = False
    evidence_type: str = "operator_receipt"
    evidence_reference: str | None = None
    evidence_sha256: str | None = None


@dataclass(frozen=True)
class PilotArbComplete:
    """Completed 2-leg micro-pilot arbitrage (Leg 1 FortunaSK + Leg 2 NikeSK)."""

    audit_attempt_id: str
    leg1_op_id: str
    leg1_bt_ticket_id: str
    leg1_ticket_id: str
    leg1_stake_cents: int
    leg1_odds: Decimal | str | int
    leg2_fill: PilotLegFill
    guaranteed_net_profit_cents: int
    worst_payout_cents: int | None = None
    roi_pct_str: str | None = None
    unverified_pilot_override: bool = False
    daily_count: int | None = None
    daily_limit: int = 3
    net_terms: dict | None = None
    min_roi_bp: int | None = None


@dataclass(frozen=True)
class PilotStornoConfirmed:
    """Dual-proof confirmed online cancellation + ledger refund of Leg 1 (FortunaSK)."""

    audit_attempt_id: str
    leg1_op_id: str
    leg1_bt_ticket_id: str
    leg1_ticket_id: str
    bookmaker: str
    refunded_cents: int
    cancelled_us: int
    refunded_us: int
    cancellation_ref: str
    ledger_refund_ref: str
    cancellation_evidence_type: str = "operator_receipt"
    ledger_evidence_type: str = "account_statement"
    reason: str = "leg2_rejected_storno_confirmed"


@dataclass(frozen=True)
class PilotUncertainRecord:
    """Unknown exposure: reserve the greatest evidence and block until reconciliation."""

    audit_attempt_id: str
    bookmaker: str
    phase: str  # "LEG1" | "LEG2"
    stake_cents: int
    effective_us: int
    reason: str
    sport: str = "soccer"
    home: str = ""
    away: str = ""
    canonical_market: str = "unknown"
    outcome: str = "home"
    description: str = ""
    leg1_op_id: str | None = None
    unverified_pilot_override: bool = False
    source: str = "prematch"
    fixture: str | None = None
    market_id: str | None = None
    selection_id: str | None = None
    market_name: str | None = None
    selection_name: str | None = None
    event_name: str | None = None
    event_id: str | None = None
    competition: str | None = None
    start: float | int | None = None
    submitted_us: int | None = None
    observed_ticket_id: str | None = None
    observed_odds: Decimal | str | int | None = None
    observed_cents: int | None = None
    exposure_upper_cents: int | None = None


@dataclass(frozen=True)
class PilotManualRequired:
    """Manual intervention required after accepted Leg 1 (e.g., storno FAILED/UNCERTAIN)."""

    audit_attempt_id: str
    leg1_op_id: str
    leg1_bt_ticket_id: str
    leg1_ticket_id: str
    bookmaker: str
    status: str  # e.g. "STORNO_FAILED" | "STORNO_UNCERTAIN" | "STORNO_UNVERIFIED" | "NEEDS_MANUAL"
    reason: str
    effective_us: int
    remaining_storno_sec: int | None = None
    storno_deadline_us: int | None = None
    leg2_op_id: str | None = None
    leg2_bt_ticket_id: str | None = None
    unverified_pilot_override: bool = False


@dataclass(frozen=True)
class PilotLeg2Unhedged:
    """Accepted or capped Leg 2 (`NikeSK`) that left the 2-leg arb unhedged (`MANUAL_INTERVENTION_REQUIRED`)."""

    audit_attempt_id: str
    leg1_op_id: str
    ticket_id: str
    stake_cents: int
    odds: Decimal | str | int
    accepted_us: int
    bookmaker: str = "NikeSK"
    submitted_us: int | None = None
    reason: str = "leg2_unhedged_manual_required"
    sport: str = "soccer"
    home: str = ""
    away: str = ""
    canonical_market: str = "unknown"
    outcome: str = "away"
    description: str = ""
    unverified_pilot_override: bool = False
    source: str = "prematch"
    fixture: str | None = None
    market_id: str | None = None
    selection_id: str | None = None
    market_name: str | None = None
    selection_name: str | None = None
    event_name: str | None = None
    event_id: str | None = None
    competition: str | None = None
    start: float | int | None = None
    capped: bool = False
    storno_deadline_us: int | None = None
    evidence_type: str = "operator_receipt"
    evidence_reference: str | None = None
    evidence_sha256: str | None = None


@dataclass(frozen=True)
class LedgerWriteResult:
    """Structured result returned to `PilotEngine` after a BetTracker v2 ledger write."""

    op_id: str
    ticket_id: str
    account_id: str
    seq: int | None
    state: str | None
    duplicate: bool
    status: str
    external_ticket_id: str | None = None
    review_id: str | None = None
    leg1_op_id: str | None = None
    leg1_bt_ticket_id: str | None = None
    decision_seq: int | None = None
    credit_seq: int | None = None
    meta_seq: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "op_id": self.op_id,
            "ticket_id": self.ticket_id,
            "account_id": self.account_id,
            "seq": self.seq,
            "state": self.state,
            "duplicate": self.duplicate,
            "status": self.status,
            "external_ticket_id": self.external_ticket_id,
            "review_id": self.review_id,
            "leg1_op_id": self.leg1_op_id,
            "leg1_bt_ticket_id": self.leg1_bt_ticket_id,
            "decision_seq": self.decision_seq,
            "credit_seq": self.credit_seq,
            "meta_seq": self.meta_seq,
        }

    def __getitem__(self, key: str) -> Any:
        d = self.to_dict()
        if key not in d:
            raise KeyError(key)
        return d[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.to_dict().get(key, default)


def _sec_to_us(value: Any, name: str) -> int:
    """Convert positive epoch seconds (`int`/`float`) OR timezone-aware ISO-8601 string to floor microseconds."""
    value = _unwrap_enum(value)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise PilotLedgerError("invalid_timestamp", f"{name} must be a non-empty ISO-8601 timestamp")
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00").replace("z", "+00:00"))
        except ValueError as exc:
            raise PilotLedgerError("invalid_timestamp", f"{name} is not a valid ISO-8601 timestamp") from exc
        if dt.tzinfo is None:
            raise PilotLedgerError("invalid_timestamp", f"{name} ISO-8601 timestamp must be timezone-aware")
        fval = float(dt.timestamp())
    elif isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite numeric timestamp or ISO-8601 string")
    else:
        fval = float(value)
    if not math.isfinite(fval) or fval <= 0:
        raise PilotLedgerError("invalid_timestamp", f"{name} must be finite positive epoch seconds")
    return int(math.floor(fval * 1_000_000))


def _pick_us(m: Mapping[str, Any], us_key: str, sec_key: str, *, required: bool, default_us: int | None = None) -> int | None:
    if m.get(us_key) is not None:
        return m[us_key]
    if m.get(sec_key) is not None:
        return _sec_to_us(m[sec_key], sec_key)
    if default_us is not None:
        return default_us
    if required:
        raise PilotLedgerError("missing_timestamp", f"Missing required {us_key} (or {sec_key})")
    return None


def _coerce_leg_fill(raw: PilotLegFill | Mapping[str, Any], *, now_us: int) -> PilotLegFill:
    if isinstance(raw, PilotLegFill):
        return raw
    if not isinstance(raw, Mapping):
        raise TypeError(f"Expected PilotLegFill or Mapping, got {type(raw).__name__}")
    accepted_us = _pick_us(raw, "accepted_us", "accepted_at", required=True, default_us=now_us)
    submitted_us = _pick_us(raw, "submitted_us", "submitted_at", required=False)
    reasons = raw.get("unverified_override_reasons") or ()
    return PilotLegFill(
        audit_attempt_id=raw.get("audit_attempt_id") or raw.get("attempt_id") or "",
        bookmaker=raw.get("bookmaker", ""),
        ticket_id=raw.get("ticket_id") or raw.get("external_id") or "",
        stake_cents=raw["stake_cents"] if "stake_cents" in raw else raw["accepted_cents"],
        odds=raw["odds"] if "odds" in raw else raw["accepted_odds"],
        accepted_us=int(accepted_us),
        submitted_us=int(submitted_us) if submitted_us is not None else None,
        sport=raw.get("sport", "soccer"),
        home=raw.get("home", ""),
        away=raw.get("away", ""),
        canonical_market=raw.get("canonical_market") or raw.get("market") or "unknown",
        outcome=raw.get("outcome") or raw.get("selection") or "home",
        description=raw.get("description") or raw.get("selection_name") or "",
        unverified_pilot_override=bool(raw.get("unverified_pilot_override", False)),
        unverified_override_reasons=tuple(str(r) for r in reasons),
        source=raw.get("source", "prematch"),
        fixture=raw.get("fixture"),
        market_id=raw.get("market_id"),
        selection_id=raw.get("selection_id"),
        market_name=raw.get("market_name"),
        selection_name=raw.get("selection_name"),
        event_name=raw.get("event_name") or raw.get("match"),
        event_id=raw.get("event_id"),
        competition=raw.get("competition") or raw.get("league"),
        start=raw.get("start") if raw.get("start") is not None else raw.get("event_start_at"),
        capped=bool(raw.get("capped", False)),
        evidence_type=raw.get("evidence_type", "operator_receipt"),
        evidence_reference=raw.get("evidence_reference"),
        evidence_sha256=raw.get("evidence_sha256"),
    )


def _coerce_arb_complete(raw: PilotArbComplete | Mapping[str, Any], *, now_us: int) -> PilotArbComplete:
    if isinstance(raw, PilotArbComplete):
        return raw
    if not isinstance(raw, Mapping):
        raise TypeError(f"Expected PilotArbComplete or Mapping, got {type(raw).__name__}")
    return PilotArbComplete(
        audit_attempt_id=raw.get("audit_attempt_id") or raw.get("attempt_id") or "",
        leg1_op_id=raw["leg1_op_id"],
        leg1_bt_ticket_id=raw["leg1_bt_ticket_id"],
        leg1_ticket_id=raw["leg1_ticket_id"],
        leg1_stake_cents=raw["leg1_stake_cents"],
        leg1_odds=raw["leg1_odds"],
        leg2_fill=_coerce_leg_fill(raw["leg2_fill"], now_us=now_us),
        guaranteed_net_profit_cents=raw["guaranteed_net_profit_cents"],
        worst_payout_cents=raw.get("worst_payout_cents"),
        roi_pct_str=raw.get("roi_pct_str"),
        unverified_pilot_override=bool(raw.get("unverified_pilot_override", False)),
        daily_count=raw.get("daily_count"),
        daily_limit=int(raw.get("daily_limit", 3)),
        net_terms=raw.get("net_terms"),
        min_roi_bp=raw.get("min_roi_bp"),
    )


def _coerce_storno_confirmed(raw: PilotStornoConfirmed | Mapping[str, Any], *, now_us: int) -> PilotStornoConfirmed:
    if isinstance(raw, PilotStornoConfirmed):
        return raw
    if not isinstance(raw, Mapping):
        raise TypeError(f"Expected PilotStornoConfirmed or Mapping, got {type(raw).__name__}")
    cancelled_us = _pick_us(raw, "cancelled_us", "cancelled_at", required=True, default_us=now_us)
    refunded_us = _pick_us(raw, "refunded_us", "refunded_at", required=True, default_us=int(cancelled_us))
    return PilotStornoConfirmed(
        audit_attempt_id=raw.get("audit_attempt_id") or raw.get("attempt_id") or "",
        leg1_op_id=raw["leg1_op_id"],
        leg1_bt_ticket_id=raw["leg1_bt_ticket_id"],
        leg1_ticket_id=raw["leg1_ticket_id"],
        bookmaker=raw.get("bookmaker", "FortunaSK"),
        refunded_cents=raw["refunded_cents"],
        cancelled_us=int(cancelled_us),
        refunded_us=int(refunded_us),
        cancellation_ref=raw["cancellation_ref"],
        ledger_refund_ref=raw["ledger_refund_ref"],
        cancellation_evidence_type=raw.get("cancellation_evidence_type", "operator_receipt"),
        ledger_evidence_type=raw.get("ledger_evidence_type", "account_statement"),
        reason=raw.get("reason", "leg2_rejected_storno_confirmed"),
    )


def _coerce_uncertain_record(raw: PilotUncertainRecord | Mapping[str, Any], *, now_us: int) -> PilotUncertainRecord:
    if isinstance(raw, PilotUncertainRecord):
        return raw
    if not isinstance(raw, Mapping):
        raise TypeError(f"Expected PilotUncertainRecord or Mapping, got {type(raw).__name__}")
    effective_us = _pick_us(raw, "effective_us", "effective_at", required=True, default_us=now_us)
    submitted_us = _pick_us(raw, "submitted_us", "submitted_at", required=False)
    return PilotUncertainRecord(
        audit_attempt_id=raw.get("audit_attempt_id") or raw.get("attempt_id") or "",
        bookmaker=raw.get("bookmaker", ""),
        phase=raw.get("phase", ""),
        stake_cents=raw["stake_cents"],
        effective_us=int(effective_us),
        reason=raw.get("reason", "submit_uncertain"),
        sport=raw.get("sport", "soccer"),
        home=raw.get("home", ""),
        away=raw.get("away", ""),
        canonical_market=raw.get("canonical_market") or raw.get("market") or "unknown",
        outcome=raw.get("outcome") or raw.get("selection") or "home",
        description=raw.get("description") or raw.get("selection_name") or "",
        leg1_op_id=raw.get("leg1_op_id"),
        unverified_pilot_override=bool(raw.get("unverified_pilot_override", False)),
        source=raw.get("source", "prematch"),
        fixture=raw.get("fixture"),
        market_id=raw.get("market_id"),
        selection_id=raw.get("selection_id"),
        market_name=raw.get("market_name"),
        selection_name=raw.get("selection_name"),
        event_name=raw.get("event_name") or raw.get("match"),
        event_id=raw.get("event_id"),
        competition=raw.get("competition") or raw.get("league"),
        start=raw.get("start") if raw.get("start") is not None else raw.get("event_start_at"),
        submitted_us=int(submitted_us) if submitted_us is not None else None,
        observed_ticket_id=raw.get("observed_ticket_id"),
        observed_cents=raw.get("observed_cents"),
        exposure_upper_cents=raw.get("exposure_upper_cents"),
        observed_odds=raw.get("observed_odds"),
    )


def _coerce_manual_required(raw: PilotManualRequired | Mapping[str, Any], *, now_us: int) -> PilotManualRequired:
    if isinstance(raw, PilotManualRequired):
        return raw
    if not isinstance(raw, Mapping):
        raise TypeError(f"Expected PilotManualRequired or Mapping, got {type(raw).__name__}")
    effective_us = _pick_us(raw, "effective_us", "effective_at", required=True, default_us=now_us)
    deadline_us = _pick_us(raw, "storno_deadline_us", "storno_deadline_at", required=False)
    return PilotManualRequired(
        audit_attempt_id=raw.get("audit_attempt_id") or raw.get("attempt_id") or "",
        leg1_op_id=raw["leg1_op_id"],
        leg1_bt_ticket_id=raw["leg1_bt_ticket_id"],
        leg1_ticket_id=raw["leg1_ticket_id"],
        bookmaker=raw.get("bookmaker", "FortunaSK"),
        status=raw.get("status", "NEEDS_MANUAL"),
        reason=raw.get("reason", "needs_manual"),
        effective_us=int(effective_us),
        remaining_storno_sec=raw.get("remaining_storno_sec"),
        storno_deadline_us=int(deadline_us) if deadline_us is not None else None,
        leg2_op_id=raw.get("leg2_op_id"),
        leg2_bt_ticket_id=raw.get("leg2_bt_ticket_id"),
        unverified_pilot_override=bool(raw.get("unverified_pilot_override", False)),
    )


def _coerce_leg2_unhedged(
    raw: PilotLeg2Unhedged | PilotLegFill | Mapping[str, Any],
    *,
    now_us: int,
    leg1_op_id: str | None = None,
    reason: str | None = None,
) -> PilotLeg2Unhedged:
    if isinstance(raw, PilotLeg2Unhedged):
        return raw
    if isinstance(raw, PilotLegFill):
        resolved_parent = leg1_op_id
        if not resolved_parent:
            raise PilotLedgerError("missing_leg1_op_id", "leg1_op_id is required when passing PilotLegFill to record_leg2_unhedged")
        return PilotLeg2Unhedged(
            audit_attempt_id=raw.audit_attempt_id,
            leg1_op_id=resolved_parent,
            bookmaker=raw.bookmaker,
            ticket_id=raw.ticket_id,
            stake_cents=raw.stake_cents,
            odds=raw.odds,
            accepted_us=raw.accepted_us,
            submitted_us=raw.submitted_us,
            reason=reason or "leg2_unhedged_manual_required",
            sport=raw.sport,
            home=raw.home,
            away=raw.away,
            canonical_market=raw.canonical_market,
            outcome=raw.outcome,
            description=raw.description,
            unverified_pilot_override=raw.unverified_pilot_override,
            source=raw.source,
            fixture=raw.fixture,
            market_id=raw.market_id,
            selection_id=raw.selection_id,
            market_name=raw.market_name,
            selection_name=raw.selection_name,
            event_name=raw.event_name,
            event_id=raw.event_id,
            competition=raw.competition,
            start=raw.start,
            capped=raw.capped,
            evidence_type=raw.evidence_type,
            evidence_reference=raw.evidence_reference,
            evidence_sha256=raw.evidence_sha256,
        )
    if not isinstance(raw, Mapping):
        raise TypeError(f"Expected PilotLeg2Unhedged, PilotLegFill, or Mapping, got {type(raw).__name__}")
    nested = raw.get("leg2_fill")
    if isinstance(nested, (PilotLegFill, Mapping)):
        fill = _coerce_leg_fill(nested, now_us=now_us)
        parent = leg1_op_id or raw.get("leg1_op_id")
        if not parent:
            raise PilotLedgerError("missing_leg1_op_id", "leg1_op_id is required for record_leg2_unhedged")
        deadline_us = _pick_us(raw, "storno_deadline_us", "storno_deadline_at", required=False)
        return PilotLeg2Unhedged(
            audit_attempt_id=raw.get("audit_attempt_id") or raw.get("attempt_id") or fill.audit_attempt_id,
            leg1_op_id=str(parent),
            bookmaker=fill.bookmaker,
            ticket_id=fill.ticket_id,
            stake_cents=fill.stake_cents,
            odds=fill.odds,
            accepted_us=fill.accepted_us,
            submitted_us=fill.submitted_us,
            reason=reason or raw.get("reason") or "leg2_unhedged_manual_required",
            sport=fill.sport,
            home=fill.home,
            away=fill.away,
            canonical_market=fill.canonical_market,
            outcome=fill.outcome,
            description=fill.description,
            unverified_pilot_override=bool(raw.get("unverified_pilot_override", fill.unverified_pilot_override)),
            source=fill.source,
            fixture=fill.fixture,
            market_id=fill.market_id,
            selection_id=fill.selection_id,
            market_name=fill.market_name,
            selection_name=fill.selection_name,
            event_name=fill.event_name,
            event_id=fill.event_id,
            competition=fill.competition,
            start=fill.start,
            capped=bool(raw.get("capped", fill.capped)),
            storno_deadline_us=int(deadline_us) if deadline_us is not None else None,
            evidence_type=fill.evidence_type,
            evidence_reference=fill.evidence_reference,
            evidence_sha256=fill.evidence_sha256,
        )
    parent = leg1_op_id or raw.get("leg1_op_id")
    if not parent:
        raise PilotLedgerError("missing_leg1_op_id", "leg1_op_id is required for record_leg2_unhedged")
    accepted_us = _pick_us(raw, "accepted_us", "accepted_at", required=True, default_us=now_us)
    submitted_us = _pick_us(raw, "submitted_us", "submitted_at", required=False)
    deadline_us = _pick_us(raw, "storno_deadline_us", "storno_deadline_at", required=False)
    return PilotLeg2Unhedged(
        audit_attempt_id=raw.get("audit_attempt_id") or raw.get("attempt_id") or "",
        leg1_op_id=str(parent),
        bookmaker=raw.get("bookmaker", "NikeSK"),
        ticket_id=raw.get("ticket_id") or raw.get("external_id") or "",
        stake_cents=raw["stake_cents"] if "stake_cents" in raw else raw["accepted_cents"],
        odds=raw["odds"] if "odds" in raw else raw["accepted_odds"],
        accepted_us=int(accepted_us),
        submitted_us=int(submitted_us) if submitted_us is not None else None,
        reason=reason or raw.get("reason") or "leg2_unhedged_manual_required",
        sport=raw.get("sport", "soccer"),
        home=raw.get("home", ""),
        away=raw.get("away", ""),
        canonical_market=raw.get("canonical_market") or raw.get("market") or "unknown",
        outcome=raw.get("outcome") or raw.get("selection") or "away",
        description=raw.get("description") or raw.get("selection_name") or "",
        unverified_pilot_override=bool(raw.get("unverified_pilot_override", False)),
        source=raw.get("source", "prematch"),
        fixture=raw.get("fixture"),
        market_id=raw.get("market_id"),
        selection_id=raw.get("selection_id"),
        market_name=raw.get("market_name"),
        selection_name=raw.get("selection_name"),
        event_name=raw.get("event_name") or raw.get("match"),
        event_id=raw.get("event_id"),
        competition=raw.get("competition") or raw.get("league"),
        start=raw.get("start") if raw.get("start") is not None else raw.get("event_start_at"),
        capped=bool(raw.get("capped", False)),
        storno_deadline_us=int(deadline_us) if deadline_us is not None else None,
        evidence_type=raw.get("evidence_type", "operator_receipt"),
        evidence_reference=raw.get("evidence_reference"),
        evidence_sha256=raw.get("evidence_sha256"),
    )


# ---------------------------------------------------------------------------
# PilotLedgerBridge
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _ReconciledRisk:
    loss: int
    booked: int
    unbooked: int
    # Only untouched legs of open crashed reservations go here. A legacy
    # crash has no proven bound until its independent resolution commits.
    crash_holds: dict[str, int | None]
    # Reserved and still open principal of the requested attempt alone.
    own: int = 0

    def amounts(self) -> tuple[int, int]:
        total = self.booked + self.unbooked
        for hold in self.crash_holds.values():
            if hold is None:
                raise PilotLedgerError("exposure_unknown", "Unresolved attempt")
            total += hold
        return self.loss, total


class PilotLedgerBridge:
    """Real-time bridge from micro-pilot execution outcomes to BetTracker v2 `Ledger`."""

    def __init__(
        self,
        ledger_or_coordinator: Any,
        *,
        account_ids: Mapping[str, str] | None = None,
        now_us: Callable[[], int] | None = None,
    ) -> None:
        if ledger_or_coordinator is None:
            raise ValueError("ledger_or_coordinator is required")
        self._ledger = getattr(ledger_or_coordinator, "store", ledger_or_coordinator)
        if not callable(getattr(self._ledger, "apply", None)) or not callable(getattr(self._ledger, "locked", None)):
            raise TypeError("ledger_or_coordinator must be a BetTracker v2 Ledger or Coordinator")
        self._now_us = now_us if callable(now_us) else self._ledger.now
        self._explicit_accounts: dict[str, str] = {}
        if account_ids:
            for raw_bk, aid in account_ids.items():
                _canon, bt_book = _normalize_bt_book(str(raw_bk))
                _bt_cmd.check_id(aid)
                self._explicit_accounts[bt_book] = aid

    @property
    def ledger(self) -> Any:
        return self._ledger

    # -- account & version resolution ----------------------------------------

    def resolve_account_id(self, bookmaker: str) -> str:
        """Resolve an open EUR/scale=2 account. Recording facts is not permission to submit."""
        canon, bt_book = _normalize_bt_book(bookmaker)
        if bt_book in self._explicit_accounts:
            aid = self._explicit_accounts[bt_book]
            with self._ledger.locked() as db:
                row = db.execute("SELECT id, book, currency, scale, status FROM accounts WHERE id=?", (aid,)).fetchone()
            if row is None or row["status"] == "closed":
                raise PilotLedgerError("account_not_found", f"Configured account {aid} for {canon} does not exist", status=404)
            if row["book"] != bt_book or row["currency"] != "EUR" or row["scale"] != 2:
                raise PilotLedgerError(
                    "account_mismatch",
                    f"Account {aid} is {row['book']}/{row['currency']}/{row['scale']}, expected {bt_book}/EUR/2",
                )
            return aid

        overview = self._ledger.read("overview")
        matches = [
            a for a in (overview.get("accounts") or ())
            if a.get("book") == bt_book and a.get("currency") == "EUR" and a.get("scale") == 2 and a.get("status") != "closed"
        ]
        active = [a for a in matches if a.get("status") == "active"]
        pool = active if active else matches
        if not pool:
            raise PilotLedgerError(
                "account_not_found",
                f"No EUR BetTracker v2 account found for {canon} (book={bt_book})",
                status=404,
            )
        if len(pool) > 1:
            raise PilotLedgerError(
                "ambiguous_account",
                f"Multiple EUR accounts exist for {canon}; pass explicit account_ids mapping",
                status=409,
            )
        return str(pool[0]["id"])

    def submission_snapshot(self):
        # Shared Ledger RLock + BEGIN IMMEDIATE exclude concurrent manual entries
        # from final admission through the bounded broker response.
        return self._ledger.locked(write=True)

    def reserve_one_shot(self, store: PilotStore, *, approval, revision, pair, market_id, selection_ids,
                         stakes_cents, fees_cents, balances_cents, attempt_id, execution_id,
                         grant=None, admission=None, journal=None) -> OneShotReservation:
        """Consume once. Only the broker projection permits armed admission.

        L8 must pass an independently verified L6 financial_approval/v1 projection
        (ordered tuples), the exact plan and fresh independent balances. No API
        accepts an approval from the wire here. Hold BT's writer before PilotStore's
        writer through COMMIT. No economic write to BT: a lost response burns the
        slot, and only the subsequent real ticket/hold counts in financial_risk.
        """
        def identifier(value):
            return (type(value) is str and 0 < len(value) <= 512 and value == value.strip()
                    and value.isprintable() and not _bt_cmd._SENSITIVE.search(value))

        def two(values, valid):
            return type(values) is tuple and len(values) == 2 and all(valid(v) for v in values)

        plan = dict(revision=revision, pair=pair, market_id=market_id, selection_ids=selection_ids,
                    stakes_cents=stakes_cents)
        expected = set(plan) | {"schema", "approval_id", "max_loss_cents", "daily_loss_cap_cents",
                                "issued_at", "expires_at", "revoked", "one_shot_token_digest"}
        if type(approval) is not dict or set(approval) != expected:
            raise PilotConflictError("schema_invalid")
        proof = approval.copy()
        if (type(proof["schema"]) is not str or proof["schema"] != "financial_approval/v1"
                or type(proof["revoked"]) is not bool
                or type(proof["revision"]) is not str or not identifier(proof["market_id"])
                or not two(proof["pair"], identifier) or not two(proof["selection_ids"], identifier)
                or not two(proof["stakes_cents"], lambda v: type(v) is int)
                or not all(identifier(v) for v in (attempt_id, execution_id, proof["approval_id"], market_id))
                or not two(pair, identifier) or not two(selection_ids, identifier)
                or not two(stakes_cents, lambda v: type(v) is int and v == 100)
                or type(revision) is not str or not re.fullmatch("[0-9a-f]{40}", revision)
                or type(proof["one_shot_token_digest"]) is not str
                or not _SHA256_RE.fullmatch(proof["one_shot_token_digest"])
                or any(type(proof[k]) not in (int, float) or not 0 < proof[k] < math.inf
                       for k in ("issued_at", "expires_at"))
                or any(type(proof[k]) is not int or not 0 < proof[k] <= 200
                       for k in ("max_loss_cents", "daily_loss_cap_cents"))):
            raise PilotConflictError("schema_invalid")
        if proof["revoked"]:
            raise PilotConflictError("approval_revoked")
        if (any(proof[k] != value for k, value in plan.items())
                or any(book not in LIVE_CAPABILITIES or not permits_leg(book, first=i == 0)
                       or account_access_stopped(book) for i, book in enumerate(pair))
                or pair[0] == pair[1]):
            raise PilotConflictError("approval_mismatch")
        if not two(fees_cents, lambda v: type(v) is int and v >= 0):
            raise PilotConflictError("fees_unknown")
        if not two(balances_cents, lambda v: type(v) is int and 0 <= v <= _bt_cmd.MAX_INT):
            raise PilotLedgerError("availability_unknown", "availability_unknown")
        binding = hashlib.sha256(_json([proof, fees_cents]).encode()).hexdigest()
        if grant is not None:
            if (journal is None or grant.approval != proof or grant.attempt_id != attempt_id
                    or execution_id != "pilot-" + attempt_id or sanitize_pilot_payload(attempt_id) != attempt_id
                    or fees_cents != grant.costs or admission["pair"] != pair or admission["mode"] != "LIVE"
                    or admission["attempt_id"] != attempt_id or admission["execution_id"] != execution_id
                    or admission["unverified_pilot_override"] or not admission["require_mode_armed"]):
                raise PilotConflictError("approval_mismatch")
            binding = grant.binding
        with self.submission_snapshot() as db, ExitStack() as locks:
            evidence = {}
            if grant is not None:
                # Acquire writers in BT → journal → pilot order. The journal
                # commits first, after admission checks and before pilot COMMIT.
                conn = journal.connection
                if conn.in_transaction:
                    raise PilotConflictError("approval_mismatch")
                conn.execute("BEGIN IMMEDIATE")
                locks.callback(conn.rollback)
                head = db.execute("SELECT seq,event_id FROM events ORDER BY seq DESC LIMIT 1").fetchone()
                if not head or conn.execute(
                        "SELECT 1 FROM executions WHERE execution_id=?", (execution_id,)).fetchone():
                    raise PilotConflictError("approval_mismatch")
            locks.enter_context(store._sync_transaction())
            now_us = self._now_us()
            now = now_us / 1_000_000
            if not proof["issued_at"] <= now < proof["expires_at"]:
                raise PilotConflictError("approval_expired")
            store._require_one_shot_tx(pair, now, armed=grant is not None)
            loss, outstanding = self._one_shot_risk_tx(db, store, now_us).amounts()
            worst = sum(stakes_cents) + sum(fees_cents)
            if (worst > proof["max_loss_cents"]
                    or loss + outstanding + worst > proof["daily_loss_cap_cents"]):
                raise PilotConflictError("daily_loss_limit")
            if outstanding or db.execute("SELECT 1 FROM operations WHERE closed_us IS NULL LIMIT 1").fetchone():
                raise PilotConflictError("account_unverified")
            self._require_capacity_tx(db, now_us, pair, stakes_cents, balances_cents)
            block = store.exposure_block(dict.fromkeys(LIVE_CAPABILITIES, 0), dict(zip(pair, stakes_cents, strict=True)))
            if block:
                raise PilotConflictError(block)
            if grant is None:
                store._reserve_attempt_tx(attempt_id=attempt_id, execution_id=execution_id, mode="LIVE",
                                          started_at=now, match_name="", sport="", market=market_id,
                                          unverified_pilot_override=False, pair=pair)
            else:
                self._check_sessions_tx(store, pair, now, balances_cents)
                store._reserve_attempt_tx(**dict(admission, started_at=now))
            reserved_at = store._now()
            if (not now <= reserved_at < proof["expires_at"]
                    or bratislava_day_bounds(now) != bratislava_day_bounds(reserved_at)):
                raise PilotConflictError("approval_expired")
            receipt = OneShotReservation(attempt_id, proof["approval_id"], proof["one_shot_token_digest"], reserved_at)
            store._conn.execute("INSERT INTO pilot_finance_v1_reservations VALUES(?,?,?,?,?)",
                                (attempt_id, receipt.approval_id, receipt.one_shot_token_digest, reserved_at, binding))
            if grant is not None:
                witness = str(uuid.uuid4())
                seq = conn.execute("INSERT INTO admission_witnesses VALUES(NULL,?,?,?,?,?,?,?)",
                                   (execution_id, witness, binding, *pair, *head)).lastrowid
                evidence = {"witness_id": witness, "witness_seq": seq}
            store._append_event_tx("one_shot_consumed", reserved_at, evidence)
            if grant is not None:
                conn.commit()
            return receipt

    @staticmethod
    def _check_sessions_tx(store, pair, now, balances):
        if store._session_action_active_tx():
            raise PilotConflictError("execution_in_progress")
        for book, amount in zip(pair, balances, strict=True):
            s = store._read_session_tx(book)
            if (not s.logged_in or s.status.value != "logged_in" or s.needs_attention or s.login_active
                    or s.auto_login_hold or s.currency != "EUR" or s.checked_at is None
                    or not 0 <= now - s.checked_at <= store.max_session_age_sec
                    or type(amount) is not int or s.balance_minor != amount):
                raise PilotConflictError("availability_unknown")

    def check_enable_tx(self, db, store, grant):
        """Check the same financial cut as admission, without burning a reservation."""
        p = grant.approval
        pair = p["pair"]
        now_us = self._now_us()
        now = now_us / 1_000_000
        store._require_one_shot_tx(pair, now, armed=True)
        if not p["issued_at"] <= now < p["expires_at"] or p["revoked"] is not False:
            raise PilotConflictError("approval_invalid")
        if any(account_access_stopped(b) or not store.live_policy()["books"][b]["enabled"] for b in pair):
            raise PilotConflictError("approval_mismatch")
        balances = tuple(store._read_session_tx(b).balance_minor for b in pair)
        self._check_sessions_tx(store, pair, now, balances)
        self._require_capacity_tx(db, now_us, pair, p["stakes_cents"], balances)
        loss, exposure = self._one_shot_risk_tx(db, store, now_us).amounts()
        if exposure or db.execute("SELECT 1 FROM operations WHERE closed_us IS NULL").fetchone():
            raise PilotConflictError("account_unverified")
        if (loss + 200 + sum(grant.costs) > p["daily_loss_cap_cents"]
                or 200 + sum(grant.costs) > p["max_loss_cents"]):
            raise PilotConflictError("daily_loss_limit")

    def check_micro_tx(self, db, store, grant, balances, policy, phase, *, claimed=False):
        """Under the BT lease and pilot writer, at intent and again at PROOF."""
        p, aid = grant.approval, grant.attempt_id
        now_us = self._now_us()
        pair = p["pair"]
        if blockers := store._finance_blockers_tx(grant):
            raise PilotConflictError(blockers[0])
        self._check_sessions_tx(store, pair, now_us / 1_000_000, balances)
        if (phase not in ("LEG1", "LEG2") or store.live_policy() != policy
                or any(account_access_stopped(b) for b in pair)):
            raise PilotConflictError("approval_mismatch")
        second = phase == "LEG2"
        rows = store._conn.execute("SELECT * FROM pilot_submit_intents WHERE attempt_id=? ORDER BY phase",
                                   (aid,)).fetchall()
        if len(rows) != int(second) + int(claimed):
            raise PilotConflictError("approval_mismatch")
        pending = None
        for i, row in enumerate(rows):
            prior = second and i == 0
            if (row["bookmaker"] != pair[i] or row["cents"] != 100
                    or row["intent_id"] != f"pilot-{aid}:LEG{i+1}" or row["phase"] != f"LEG{i+1}"
                    or row["outcome"] != ("ACCEPTED" if prior else None)
                    or row["observed_cents"] != (100 if prior else None)):
                raise PilotConflictError("approval_mismatch")
            if not prior:
                pending = row["intent_id"]
        loss, exposure = self._one_shot_risk_tx(db, store, now_us, pending=pending).amounts()
        if (exposure != 200 or loss + exposure + sum(grant.costs) > p["daily_loss_cap_cents"]
                or exposure + sum(grant.costs) > p["max_loss_cents"]):
            raise PilotConflictError("daily_loss_limit")
        # A first debit replaces the reservation exactly once. Compare to the
        # preflight observation less that bound debit, never to a guessed balance.
        self._require_capacity_tx(db, now_us, pair, (0 if second else 100, 100),
                                  (balances[0] - (100 if second else 0), balances[1]))

    def _check_page_tx(self, db, store, pair, stakes, balances, now):
        """Fresh logins, an account that can record the ticket and the cash seen on the page itself."""
        if store._session_action_active_tx():
            raise PilotConflictError("execution_in_progress")
        if type(balances) is not tuple or len(balances) != 2:
            raise PilotConflictError("availability_unknown")
        for book, stake, seen in zip(pair, stakes, balances, strict=True):
            if account_access_stopped(book):
                raise PilotConflictError("access_stop")
            s = store._read_session_tx(book)
            if (not s.logged_in or s.status.value != "logged_in" or s.needs_attention or s.login_active
                    or s.auto_login_hold or s.checked_at is None
                    or not 0 <= now - s.checked_at <= store.max_session_age_sec
                    or (stake and (type(seen) is not PilotPageBalance or not seen.covers(book, stake, now)))):
                raise PilotConflictError("availability_unknown")
            if not db.execute("SELECT 1 FROM accounts WHERE id=? AND status='active'",
                              (self.resolve_account_id(book),)).fetchone():
                raise PilotConflictError("account_unverified")

    def reserve_pilot(self, store, grant, balances, admission, journal):
        """Admit one automatically authorized attempt of the repeatable pilot.

        BetTracker, then the journal, then the pilot store, exactly as the one-shot
        path. A crash between the last two commits leaves a witness, never a slot.
        """
        grant.verify()
        aid, eid, pair, stakes = grant.attempt_id, "pilot-" + grant.attempt_id, grant.pair, grant.stakes_cents
        if (admission["pair"] != pair or admission["mode"] != "LIVE" or admission["attempt_id"] != aid
                or admission["execution_id"] != eid or sanitize_pilot_payload(aid) != aid
                or admission["unverified_pilot_override"] or not admission["require_mode_armed"]
                or admission.get("position") is None or not admission.get("decision")
                or not grant.matches_opportunity(admission["decision"][0])
                or [(leg.get("bookmaker"), leg.get("planned_cents")) for leg in admission["decision"][2]]
                != list(zip(pair, stakes, strict=True))):
            raise PilotConflictError("approval_mismatch")
        conn = journal.connection
        with self.submission_snapshot() as db, ExitStack() as locks:
            if conn.in_transaction:
                raise PilotConflictError("approval_mismatch")
            conn.execute("BEGIN IMMEDIATE")
            locks.callback(conn.rollback)
            head = db.execute("SELECT seq,event_id FROM events ORDER BY seq DESC LIMIT 1").fetchone()
            if not head or conn.execute("SELECT 1 FROM executions WHERE execution_id=?", (eid,)).fetchone():
                raise PilotConflictError("approval_mismatch")
            locks.enter_context(store._sync_transaction())
            now_us = self._now_us()
            now = now_us / 1_000_000
            if not grant.issued_at <= now < grant.expires_at:
                raise PilotConflictError("approval_expired")
            store._require_pilot_tx(pair, now)
            policy = store.live_policy()
            if admission.get("expected_policy") != policy or not grant.within(policy):
                raise PilotConflictError("live_policy_changed_or_disabled")
            loss, outstanding = self._one_shot_risk_tx(db, store, now_us, page_balances=True).amounts()
            if loss + outstanding + sum(stakes) + sum(grant.costs) > PILOT_V2_LIMITS.daily_loss_cents:
                raise PilotConflictError("daily_loss_limit")
            self._check_page_tx(db, store, pair, stakes, balances, now)
            if block := store.exposure_block(self.exposure_cents(require_active=pair, require_opening=False),
                                             dict(zip(pair, stakes, strict=True))):
                raise PilotConflictError(block)
            witness = str(uuid.uuid4())
            seq = conn.execute("INSERT INTO admission_witnesses VALUES(NULL,?,?,?,?,?,?,?)",
                               (eid, witness, grant.binding, *pair, *head)).lastrowid
            receipt = store._reserve_pilot_tx(grant, admission, now, {
                "attempt_id": aid, "witness_id": witness, "witness_seq": seq})
            conn.commit()
            return receipt

    def check_pilot_enable_tx(self, db, store, *, candidates=None):
        """Arming needs no plan and grants nothing. At least one pair must be able to start now."""
        now_us = self._now_us()
        now = now_us / 1_000_000
        policy = store.live_policy()
        loss, outstanding = self._one_shot_risk_tx(db, store, now_us, page_balances=True).amounts()
        if loss + outstanding + 200 > PILOT_V2_LIMITS.daily_loss_cents:
            raise PilotConflictError("daily_loss_limit")
        reason = PilotConflictError("insufficient_live_books")
        books = [b for b, row in policy["books"].items() if row["enabled"]]
        for pair in ((a, b) for a in books for b in books):
            if candidates is not None and pair not in candidates:
                continue
            if pair[0] == pair[1] or not permits_leg(pair[0], first=True) or not permits_leg(pair[1], first=False):
                continue
            try:
                store._require_pilot_tx(pair, now)
                self._check_page_tx(db, store, pair, (0, 0), (None, None), now)
                # The press itself requires a newer page balance than a login check.
                if any((store._read_session_tx(b).balance_minor or 0) < 100 for b in pair):
                    raise PilotConflictError("availability_unknown")
                return pair
            except (PilotConflictError, PilotLedgerError) as exc:
                reason = PilotConflictError(exc.code)
        raise reason

    def check_pilot_tx(self, db, store, grant, balances, policy, phase, *, claimed=False):
        """Under the BT lease and pilot writer, at intent and again at PROOF."""
        grant.verify()
        aid, pair, stakes = grant.attempt_id, grant.pair, grant.stakes_cents
        now_us = self._now_us()
        now = now_us / 1_000_000
        if blockers := store._finance_blockers_tx(grant):
            raise PilotConflictError(blockers[0])
        if (phase not in ("LEG1", "LEG2") or store.live_policy() != policy or not grant.within(policy)
                or not grant.issued_at <= now < grant.expires_at):
            raise PilotConflictError("approval_mismatch")
        second = phase == "LEG2"
        rows = store._conn.execute("SELECT * FROM pilot_submit_intents WHERE attempt_id=? ORDER BY phase",
                                   (aid,)).fetchall()
        if len(rows) != int(second) + int(claimed):
            raise PilotConflictError("approval_mismatch")
        pending = None
        for i, row in enumerate(rows):
            prior = second and i == 0
            if (row["bookmaker"] != pair[i] or row["cents"] != stakes[i] or row["phase"] != f"LEG{i+1}"
                    or row["intent_id"] != f"pilot-{aid}:LEG{i+1}" or row["opportunity_hash"] != grant.opportunity_hash
                    or row["outcome"] != ("ACCEPTED" if prior else None)
                    or row["observed_cents"] != (stakes[i] if prior else None)):
                raise PilotConflictError("approval_mismatch")
            if not prior:
                pending = row["intent_id"]
        if block := store._daily_block(pair[1:] if second else pair, now, policy, exclude=aid):
            raise PilotConflictError(block)
        risk = self._one_shot_risk_tx(db, store, now_us, pending=pending, attempt_id=aid, page_balances=True)
        loss, exposure = risk.amounts()
        if risk.own != sum(stakes):
            raise PilotConflictError("exposure_unknown")
        # Unlike pre-reservation admission, this cut already includes our own costs.
        if loss + exposure > PILOT_V2_LIMITS.daily_loss_cents:
            raise PilotConflictError("daily_loss_limit")
        # The accepted first stake already left its account; only the second needs cash.
        self._check_page_tx(db, store, pair, (0 if second else stakes[0], stakes[1]), balances, now)

    @staticmethod
    def _verified_opening_tx(db, aid):
        # A login observation can create an active account via adjust. It
        # cannot establish the opening, nor approve an unexplained difference.
        from ..inspector.redesign import bettracker_accounts as accounts

        rows = db.execute(f"""SELECT e.effective_us FROM events e JOIN payments p ON p.event_seq=e.seq
            JOIN entries x ON x.seq=e.seq AND x.account=e.account
            WHERE e.account=? AND p.account=e.account AND e.kind='cash' AND {accounts._EFFECTIVE}
            AND json_extract(e.data,'$.kind')='opening'
            AND json_extract(e.evidence,'$.reference')=p.reference
            AND json_extract(e.data,'$.amount_minor')=x.cash""", (aid,)).fetchall()
        if (len(rows) != 1 or db.execute(f"SELECT 1 FROM events e WHERE e.account=? AND e.kind='adjust' "
                                         f"AND {accounts._EFFECTIVE}", (aid,)).fetchone()):
            raise PilotLedgerError("account_unverified", "account_unverified")
        return rows[0][0]

    def _require_capacity_tx(self, db, now_us, pair, stakes, balances):
        from ..inspector.redesign import bettracker_accounts as accounts

        rows = accounts.accounts(db, now_us)
        for book, stake, balance in zip(pair, stakes, balances, strict=True):
            key = _CANON_TO_BT_BOOK[book]
            candidates = [r for r in rows if r["book"] == key and r["currency"] == "EUR"
                          and r["status"] != "closed"]
            if len(candidates) != 1:
                raise PilotLedgerError("account_unverified", "account_unverified")
            row, = candidates
            aid = row["id"]
            opening = self._verified_opening_tx(db, aid)
            matched = db.execute(f"""SELECT e.data FROM events e WHERE e.account=? AND e.kind='reconcile'
                AND {accounts._EFFECTIVE} AND e.effective_us=? AND json_extract(e.data,'$.matched')=1
                ORDER BY e.seq DESC LIMIT 1""", (aid, row["reconciled_us"])).fetchone()
            if (not matched or opening > row["reconciled_us"] or not row["eligible"] or row["scale"] != 2
                    or self._explicit_accounts.get(key, aid) != aid
                    or json.loads(matched[0]).get("statement_minor") != accounts._book_at(db, aid, row["reconciled_us"])):
                raise PilotLedgerError("account_unverified", "account_unverified")
            if (type(row.get("available")) is not int or type(row.get("max_minor")) is not int
                    or row["cash"] != balance or min(row["available"], row["max_minor"], balance) < stake
                    or (stake and (stake < row["rules"]["stake_min"] or stake % row["rules"]["step"]))):
                raise PilotLedgerError("availability_unknown", "availability_unknown")

    def resolve_pre_dispatch_crash(self, store: PilotStore, journal: ExecutionJournal, generation: int):
        """Bound admission before PLAN, or PLAN → ABORT. Never ACK or arm."""
        return self._resolve_crash(store, journal, generation, dispatched=False)

    def resolve_dispatch_crash(self, store: PilotStore, journal: ExecutionJournal, generation: int):
        """Explicit reconciliation of a terminal micro execution. No new credit, ACK or retry."""
        return self._resolve_crash(store, journal, generation, dispatched=True)

    def _resolve_crash(self, store, journal, generation, *, dispatched):
        """Dedicated journal handle; hold BT → execution → pilot until the resolution commits."""
        with self.submission_snapshot() as db:
            if journal.connection.in_transaction:
                raise PilotConflictError("crash_barrier_open")
            try:
                journal.connection.execute("BEGIN IMMEDIATE")
                with store._sync_transaction():
                    barriers = {b.generation: b for b in store.crash_barriers()}
                    if type(generation) is not int or generation not in barriers:
                        raise PilotConflictError("crash_barrier_open")
                    barrier = barriers[generation]
                    try:
                        risk = self._one_shot_risk_tx(db, store, self._now_us())
                    except PilotLedgerError as exc:
                        if exc.code != "exposure_unknown":
                            raise
                        raise PilotConflictError("crash_barrier_open") from exc
                    versioned = store.pilot_reservation(barrier.reservation_id) is not None
                    # Earlier proven hedges of the repeatable pilot may stay open.
                    # Its own receipts and refund are verified individually below.
                    if not versioned and (risk.booked or db.execute(
                            "SELECT 1 FROM operations WHERE closed_us IS NULL").fetchone()):
                        raise PilotConflictError("crash_barrier_open")
                    if barrier.resolved_at is not None:
                        return barrier
                    now = store._now()
                    details = {"generation": generation}
                    if dispatched:
                        seq = self._verify_dispatch_tx(db, store, journal, barrier, now)
                    else:
                        row = store._pre_dispatch_attempt_tx(barrier, now)
                        if store.overfill_incidents() or self._submit_audit_tx(store, row["attempt_id"]):
                            raise PilotConflictError("crash_barrier_open")
                        if journal.connection.execute("SELECT 1 FROM executions WHERE execution_id=?",
                                                      (row["execution_id"],)).fetchone():
                            seq = self._verify_abort_tx(db, journal, row, now)
                            self._verify_admission_tx(db, store, journal, row, barrier, now, planned=True)
                        else:
                            seq = self._verify_admission_tx(db, store, journal, row, barrier, now, planned=False)
                            details["journal_source"] = "admission_witnesses"
                    if risk.crash_holds.keys() != {barrier.reservation_id} or risk.unbooked:
                        raise PilotConflictError("crash_barrier_open")
                    ledger_seq = db.execute("SELECT COALESCE(MAX(seq),0) FROM events").fetchone()[0]
                    store._conn.execute("INSERT INTO pilot_finance_v1_resolutions VALUES(?,?,?,?)",
                                        (generation, now, seq, ledger_seq))
                    store._append_event_tx("crash_reconciled", now, details)
                    return replace(barrier, resolved_at=now)
            finally:
                if journal.connection.in_transaction:
                    journal.connection.rollback()

    @staticmethod
    def _submit_audit_tx(store, aid):
        # A missing claim cannot erase a durable submit audit entry.
        return [tuple(r) for r in store._conn.execute("""
            SELECT event_type,json_extract(details_json,'$.phase'),json_extract(details_json,'$.outcome')
            FROM pilot_config_events WHERE event_type IN ('submit_claimed','submit_resolved')
            AND json_extract(details_json,'$.attempt_id')=? ORDER BY rowid""", (aid,))]

    @staticmethod
    def _verify_admission_tx(db, store, journal, row, barrier, now, *, planned):
        aid, eid = row["attempt_id"], row["execution_id"]
        if sanitize_pilot_payload(aid) != aid:
            raise PilotConflictError("crash_barrier_open")
        conn = journal.connection
        consumed = store._conn.execute(f"""SELECT r.binding,r.reserved_at,
                json_remove(e.details_json,'$.attempt_id') AS details_json
            FROM {_RESERVATIONS} r LEFT JOIN pilot_config_events e ON e.recorded_at=r.reserved_at
            AND e.event_type=r.event_type AND (r.event_type='one_shot_consumed'
                OR json_extract(e.details_json,'$.attempt_id')=r.reservation_id)
            WHERE r.reservation_id=?""", (aid,)).fetchall()
        if planned:
            plan = journal.list_entries(eid)[0]
            event = plan.payload.get("event") or {}
            # Older, non-micro PLAN → ABORT has no grant. A bound PLAN
            # must match its reservation, even if it predates witnesses.
            if not consumed or (len(consumed) == 1 and consumed[0]["details_json"] == "{}"):
                if conn.execute("SELECT 1 FROM admission_witnesses WHERE execution_id=?", (eid,)).fetchone():
                    raise PilotConflictError("crash_barrier_open")
                if "reservation_binding" not in event:
                    return None
                if not consumed:
                    raise PilotConflictError("crash_barrier_open")
        if (len(consumed) != 1 or eid != "pilot-" + aid or row["unverified_pilot_override"]
                or not consumed[0]["details_json"]
                or not row["started_at"] <= consumed[0]["reserved_at"] <= row["finished_at"] <= barrier.opened_at <= now
                or (not planned and db.execute("SELECT 1 FROM events WHERE json_extract(data,'$.audit_attempt_id')=?",
                                               (aid,)).fetchone())):
            raise PilotConflictError("crash_barrier_open")
        binding, _, raw = consumed[0]
        if planned:
            if (plan.command_kind != "PLAN" or plan.recorded_at < consumed[0]["reserved_at"]
                    or event.get("reservation_binding") != binding or event.get("receipt_schema") != "provider_receipt/v1"):
                raise PilotConflictError("crash_barrier_open")
            if raw == "{}":
                return None
        evidence = json.loads(raw)
        if (not isinstance(evidence, dict) or evidence.keys() != {"witness_seq", "witness_id"}
                or type(evidence["witness_seq"]) is not int or evidence["witness_seq"] <= 0
                or type(evidence["witness_id"]) is not str or not evidence["witness_id"]
                or (not planned and (conn.execute("PRAGMA quick_check").fetchone()[0] != "ok"
                    or conn.execute("PRAGMA foreign_key_check").fetchone()
                    or conn.execute("SELECT 1 FROM intents WHERE execution_id=? OR intent_id IN (?,?,?)",
                                    (eid, eid+":LEG1", eid+":LEG2", eid+":STORNO")).fetchone()
                    or conn.execute("""SELECT 1 FROM journal_entries WHERE execution_id=? OR
                        json_extract(payload_json,'$.event.reservation_binding')=?""", (eid, binding)).fetchone()))):
            raise PilotConflictError("crash_barrier_open")
        anchor = conn.execute("""SELECT ledger_seq,ledger_event FROM admission_witnesses
            WHERE seq=? AND witness_id=? AND execution_id=? AND binding=? AND first_book=? AND second_book=?""",
            (evidence["witness_seq"], evidence["witness_id"], eid, binding,
             row["leg1_bookmaker"], row["leg2_bookmaker"])).fetchone()
        if not anchor or not db.execute("SELECT 1 FROM events WHERE seq=? AND event_id=?", tuple(anchor)).fetchone():
            raise PilotConflictError("crash_barrier_open")
        return evidence["witness_seq"]

    @staticmethod
    def _verify_veto_storno_tx(row, rec, entries, cancel):
        # A missing LEG2 intent is insufficient. Verify the transition that
        # prohibited dispatch and the immediately following cancellation intent.
        eid = row["execution_id"]
        vetoes = [e for e in entries if e.to_state == ExecutionState.LEG2_REJECTED_STORNO_NEEDED]
        starts = [e for e in entries if e.command_kind == "STORNO_PRE_SUBMIT_INTENT"]
        if len(vetoes) != 1 or len(starts) != 1 or not cancel:
            raise PilotConflictError("crash_barrier_open")
        veto, start = vetoes[0], starts[0]
        edges = {
            "LEG2_PREPARE_FAIL": ("LEG2_PREPARE_FAILED_STORNO_NEEDED",
                                  (ExecutionState.LEG1_CONFIRMED, ExecutionState.LEG2_RECALC)),
            "LEG2_RECALC_REJECT": ("LEG2_RECALC_REJECTED_STORNO_NEEDED", (ExecutionState.LEG2_RECALC,)),
        }
        event, origins = edges.get(veto.command_kind, (None, ()))
        reasons = rec.runtime.get("leg2_reject_reasons")
        if (veto.event_type != event or veto.from_state not in origins
                or not isinstance(reasons, list) or not reasons or not all(type(r) is str and r.strip() for r in reasons)
                or veto.result.get("reasons", [veto.result.get("reason")]) != reasons
                or start.from_state != veto.to_state or start.to_state != ExecutionState.STORNO_SUBMITTING
                or entries.index(start) != entries.index(veto) + 1
                or any(e.to_state == ExecutionState.LEG2_SUBMITTING or e.command_kind == "LEG2_PRE_SUBMIT_INTENT"
                       for e in entries)
                or any(rec.runtime.get("leg2_" + k, "missing") is not None for k in
                       ("submitted_at", "accepted_at", "accepted_cents", "accepted_odds", "ticket_id"))
                or cancel.intent_id != eid + ":STORNO" or cancel.stake_cents != row["leg1_cents"]
                or cancel.bookmaker != row["leg1_bookmaker"] or cancel.created_seq != start.seq
                or cancel.command_id != start.command_id or cancel.payload_sha256 != start.payload_sha256
                or cancel.resolved_seq != entries[-1].seq
                or start.payload.get("leg1_ticket_id") != rec.runtime.get("leg1_ticket_id")
                or start.payload.get("leg1_bookmaker") != cancel.bookmaker):
            raise PilotConflictError("crash_barrier_open")

    @classmethod
    def _verify_dispatch_tx(cls, db, store, journal, barrier, now):
        # A journaled intent alone never proves that the bookmaker refused it.
        cfg = store._read_config_tx()
        store._require_idle_tx(cfg)
        aid = barrier.reservation_id
        eid = "pilot-" + aid
        row = store._conn.execute(f"""SELECT a.*,r.binding,r.leg1_cents,r.leg2_cents FROM pilot_attempts a
            JOIN {_RESERVATIONS} r ON r.reservation_id=a.attempt_id
            WHERE a.attempt_id=? AND a.execution_id=? AND a.mode='LIVE' AND a.halt_triggered=1
            AND a.status='MANUAL_INTERVENTION_REQUIRED' AND a.anomaly_code=?""",
            (aid, eid, PilotAnomalyCode.CRASH_RECOVERY_UNCERTAIN.value)).fetchone()
        if (not row or cfg.live_enabled or cfg.dry_run or store.overfill_incidents()
                or not row["started_at"] <= row["finished_at"] <= barrier.opened_at <= now
                or store._conn.execute("SELECT 1 FROM pilot_submit_intents WHERE outcome IS NULL "
                                       "OR outcome='AMBIGUOUS_SUBMIT'").fetchone()):
            raise PilotConflictError("crash_barrier_open")
        journal.verify_execution_integrity(eid)
        cls._verify_admission_tx(db, store, journal, row, barrier, now, planned=True)
        rec = journal.get_execution(eid)
        entries = journal.list_entries(eid)
        event = rec.snapshot["event"]
        phases = {i.phase: i for i in journal.list_intents(eid)}
        claims = {r["phase"]: r for r in store._conn.execute(
            "SELECT * FROM pilot_submit_intents WHERE attempt_id=?", (aid,))}
        expected = {
            ExecutionState.ABORTED: {"LEG1": "REJECTED"},
            ExecutionState.HEDGED: {"LEG1": "CONFIRMED", "LEG2": "CONFIRMED"},
            ExecutionState.STORNO_CONFIRMED: {"LEG1": "CONFIRMED", "LEG2": "REJECTED", "STORNO": "CONFIRMED"},
        }.get(rec.state)
        if rec.state == ExecutionState.STORNO_CONFIRMED and "LEG2" not in phases:
            cls._verify_veto_storno_tx(row, rec, entries, phases.get("STORNO"))
            expected = {"LEG1": "CONFIRMED", "STORNO": "CONFIRMED"}
        if (not expected or {k: i.status for k, i in phases.items()} != expected
                or claims.keys() != expected.keys() - {"STORNO"}
                or event.get("receipt_schema") != "provider_receipt/v1"
                or event.get("reservation_binding") != row["binding"]
                or rec.snapshot.get("execution_id") != eid
                or any(not row["started_at"] <= e.recorded_at <= now for e in entries)
                or any(row[f"leg{i}_bookmaker"] != rec.runtime[f"leg{i}_bookmaker"] for i in (1, 2))):
            raise PilotConflictError("crash_barrier_open")
        audit = []
        parent = None
        for phase in ("LEG1", "LEG2"):
            claim = claims.get(phase)
            if not claim:
                continue
            intent = phases[phase]
            accepted = intent.status == "CONFIRMED"
            audit.extend([("submit_claimed", phase, None),
                          ("submit_resolved", phase, "ACCEPTED" if accepted else "REJECTED")])
            kind = phase + ("_CONFIRM" if accepted else "_REJECT")
            proof = [e for e in entries if e.command_kind == kind]
            if (len(proof) != 1 or proof[0].seq != intent.resolved_seq
                    or not claim["intent_id"] == intent.intent_id == f"{eid}:{phase}"
                    or not claim["bookmaker"] == intent.bookmaker == row[phase.lower()+"_bookmaker"]
                    or not claim["cents"] == intent.stake_cents == row[phase.lower()+"_cents"]
                    or claim["outcome"] != ("ACCEPTED" if accepted else "REJECTED")
                    or claim["observed_cents"] != (claim["cents"] if accepted else None)):
                raise PilotConflictError("crash_barrier_open")
            debit = cls._submit_debit_tx(db, row, phase, claim, reserved=True, parent=parent)
            if accepted:
                if (not debit or debit["external_id"] != proof[0].payload["ticket_id"]
                        or debit["accepted_minor"] != proof[0].payload["accepted_cents"]):
                    raise PilotConflictError("crash_barrier_open")
                parent = debit["op"]
            elif debit:
                raise PilotConflictError("crash_barrier_open")
        if cls._submit_audit_tx(store, aid) != audit:
            raise PilotConflictError("crash_barrier_open")
        if "STORNO" in phases:
            cls._verify_refund_tx(db, aid, parent, rec, entries[-1], row["leg1_cents"])
        return entries[-1].seq

    @staticmethod
    def _verify_refund_tx(db, aid, op, rec, entry, cents):
        refund = rec.runtime["ledger_refund_confirmation"]
        cancellation = rec.runtime["cancellation_proof"]
        if (entry.command_kind != "STORNO_CONFIRM" or entry.payload["ledger_refund"] != refund
                or entry.payload["cancellation_proof"] != cancellation):
            raise PilotConflictError("crash_barrier_open")
        meta = db.execute("""SELECT data,ticket FROM events WHERE kind='pilot_storno_confirmed'
            AND op=? AND request_id=?""", (op, deterministic_pilot_uuid4(aid, "leg1_storno_meta"))).fetchone()
        data = json.loads(meta["data"]) if meta else {}
        if (data.get("external_id") != refund["ticket_id"] or data.get("refunded_cents") != cents
                or data.get("cancellation_ref") != cancellation["cancellation_ref"]
                or data.get("ledger_refund_ref") != refund["ledger_entry_id"]):
            raise PilotConflictError("crash_barrier_open")
        active = {e["seq"]: e for e in _bt_receipts._load_events(db, meta["ticket"]) if e["_active"]}
        for key, kind, ref in (("decision_seq", "decision", "cancellation_ref"),
                               ("credit_seq", "credit", "ledger_refund_ref")):
            e = active.get(data[key])
            if (not e or e["kind"] != kind or e["op"] != op
                    or (_bt_receipts._dep_evidence(e) or {}).get("reference") != data[ref]):
                raise PilotConflictError("crash_barrier_open")

    @staticmethod
    def _verify_abort_tx(db, journal, row, now):
        eid = row["execution_id"]
        journal.verify_execution_integrity(eid)
        record = journal.get_execution(eid)
        entries = journal.list_entries(eid)
        if (record.state != ExecutionState.ABORTED or journal.list_intents(eid)
                or [e.command_kind for e in entries] != ["PLAN", "ABORT"]
                or not row["started_at"] <= entries[0].recorded_at <= entries[1].recorded_at <= now
                or record.snapshot.get("execution_id") != eid
                or any(record.runtime.get(f"{leg}_bookmaker") != row[f"{leg}_bookmaker"]
                       for leg in ("leg1", "leg2"))
                or any(record.runtime.get(f"{leg}_{key}", "missing") is not None
                       for leg in ("leg1", "leg2") for key in ("submitted_at", "accepted_cents", "ticket_id"))
                or db.execute("SELECT 1 FROM events WHERE json_extract(data,'$.audit_attempt_id')=?",
                              (row["attempt_id"],)).fetchone()):
            raise PilotConflictError("crash_barrier_open")
        return entries[-1].seq

    @staticmethod
    def _submit_debit_tx(db, attempt, phase, claim, *, reserved, parent):
        """Bind one submit to its original external record and current receipt.

        BT can commit before pilot metadata or ticket IDs. Match by the original
        request, then require agreement with every identity already persisted.
        No amount is added here: the ledger accounts for the debit and settlement.
        """
        leg = phase.lower()
        requests = tuple(deterministic_pilot_uuid4(attempt["attempt_id"], leg + suffix)
                         for suffix in ("_placed", "_unhedged", "_submit_uncertain"))
        facts = db.execute("""SELECT e.seq,e.request_id,e.data,t.id,t.op,t.account,o.parent,a.book,
                t.submission,t.accepted_minor,t.external_id,b.provider_state,b.decided_us,b.attempted_minor
            FROM events e LEFT JOIN tickets t ON e.ticket=t.id LEFT JOIN accounts a ON t.account=a.id
            LEFT JOIN operations o ON t.op=o.id LEFT JOIN attempts b ON b.ticket=t.id
            WHERE e.request_id IN (?,?,?) AND e.kind='record_external'""", requests).fetchall()
        external = attempt[leg + "_ticket_id"]
        stake = attempt[leg + "_stake_cents"]
        op = attempt["leg1_bt_op_id"] if phase == "LEG1" else None
        ticket = attempt["leg1_bt_ticket_id"] if phase == "LEG1" else None
        if not facts:
            if (any(v is not None for v in (external, stake, op, ticket))
                    or (claim and (claim["outcome"] != "REJECTED" or claim["observed_cents"] is not None))):
                raise PilotLedgerError("exposure_unknown", "Missing ticket")
            return None
        if len(facts) != 1 or not claim:
            raise PilotLedgerError("exposure_unknown", "Unbound ticket")
        fact, = facts
        if (fact["book"] != _CANON_TO_BT_BOOK.get(claim["bookmaker"])
                or op not in (None, fact["op"]) or ticket not in (None, fact["id"])
                or external not in (None, fact["external_id"]) or stake not in (None, fact["accepted_minor"])
                or fact["parent"] != parent or fact["submission"] != fact["provider_state"]):
            raise PilotLedgerError("exposure_unknown", "Conflicting ticket")
        events = _bt_receipts._load_events(db, fact["id"])
        verdicts = [e for e in events if e["_active"] and _bt_receipts._replay_kind(e)
                    in ("accept", "reject", "not_submitted")]
        if len(verdicts) != 1:
            raise PilotLedgerError("exposure_unknown", "Missing or conflicting verdict")
        verdict, = verdicts
        proof = _bt_receipts._dep_evidence(verdict) or {}
        original = json.loads(fact["data"])
        observed = original.get("observed") or {}
        uncertain = fact["request_id"] == requests[-1]
        if (verdict["op"] != fact["op"] or verdict["account"] != fact["account"]
                or verdict["effective_us"] != fact["decided_us"]
                or proof.get("type") not in _STRONG_EVIDENCE_TYPES or not proof.get("reference")
                or original.get("op") != fact["op"] or original.get("ticket") != fact["id"]
                or original.get("submission") != ("unknown" if uncertain else "accepted")
                or verdict["_data"].get("attempted_minor", claim["cents"]) != claim["cents"]
                or fact["attempted_minor"] not in (None, claim["cents"])
                or (uncertain and (original.get("attempted_minor") != claim["cents"]
                                   or fact["attempted_minor"] != claim["cents"]))):
            raise PilotLedgerError("exposure_unknown", "Conflicting receipt")
        if fact["submission"] == "rejected":
            # Only a final receipt for an originally unobserved legacy timeout.
            # The engine includes submission time even when no fill was seen.
            unknown = [e["seq"] for e in events if e["_active"] and _bt_receipts._replay_kind(e) == "unknown"]
            if (reserved or not uncertain or claim["outcome"] != "AMBIGUOUS_SUBMIT"
                    or claim["observed_cents"] is not None or set(observed) - {"submitted_us"}
                    or attempt["status"] != "MANUAL_INTERVENTION_REQUIRED" or not attempt["halt_triggered"]
                    or attempt["finished_at"] is None
                    or fact["external_id"] is not None or fact["accepted_minor"] is not None
                    or unknown != [fact["seq"]] or verdict["kind"] != "reject" or verdict["seq"] <= fact["seq"]
                    or verdict["effective_us"] < original["effective_us"]):
                raise PilotLedgerError("exposure_unknown", "Unverified rejection")
            return None
        amount = fact["accepted_minor"]
        if (fact["submission"] != "accepted" or claim["outcome"] == "REJECTED"
                or _bt_receipts._replay_kind(verdict) != "accept"
                or verdict["_data"].get("accepted_minor") != amount
                or verdict["_data"].get("external_id") != fact["external_id"]
                or observed.get("external_id", fact["external_id"]) != fact["external_id"]
                or type(amount) is not int or amount <= 0
                or amount < max(claim["observed_cents"] or 0, observed.get("accepted_minor") or 0)
                or (not reserved and amount > claim["cents"])):
            raise PilotLedgerError("exposure_unknown", "Conflicting debit")
        # A manual verdict releases BT's hold. It cannot erase an intervening
        # observation or change which intent was charged. Read the effective
        # history, not the last upper_minor cached on the mutable attempt.
        upper = amount
        for event in events:
            if not event["_active"] or _bt_receipts._replay_kind(event) != "unknown":
                continue
            data = event["_data"]
            hint = data.get("observed", {})
            attempted = data.get("attempted_minor", claim["cents"])
            bound = data.get("upper_minor", amount)
            if (event["account"] != fact["account"] or event["op"] != fact["op"]
                    or event["seq"] >= verdict["seq"]
                    or type(attempted) is not int or attempted != claim["cents"]
                    or type(bound) is not int or bound <= 0 or type(hint) is not dict
                    or hint.get("external_id", fact["external_id"]) != fact["external_id"]
                    or type(hint.get("accepted_minor", amount)) is not int
                    or hint.get("accepted_minor", amount) != amount):
                raise PilotLedgerError("exposure_unknown", "Conflicting submit observation")
            upper = max(upper, bound)
        return dict(fact, observed_upper=upper)

    def one_shot_risk(self, store: PilotStore) -> tuple[int, int]:
        """Current gross loss and worst remaining cost across both durable files.

        V1 admits exactly one whole euro per leg and no additional cost. Replace
        each reservation with its own immutable BT debit (even during the commit
        gap). Settled portions then count only through the effective decisions.
        A larger incident bound retains just the excess over that leg's original
        debit, independently of any later settlement of the booked principal.
        No result authorizes a press; missing upper bounds are not numeric.
        """
        with self.submission_snapshot() as db, store._sync_transaction(guard=True):
            return self._one_shot_risk_tx(db, store, self._now_us()).amounts()

    @staticmethod
    def _reserved_costs(attempt):
        """Recover each leg's ceiling without reapplying today's access policy to history."""
        from .pilot_micro import PilotGrant
        try:
            grant = PilotGrant(attempt["authorization"])
            stakes = (attempt["leg1_cents"], attempt["leg2_cents"])
            pair = (attempt["leg1_bookmaker"], attempt["leg2_bookmaker"])
            if (grant.binding == attempt["binding"] and grant.attempt_id == attempt["attempt_id"]
                    and grant.pair == pair and grant.stakes_cents == stakes
                    and grant.tariff.wire["pair"] == list(pair)):
                costs = grant.tariff._check().leg_costs(stakes)
                if sum(costs) == attempt["cost_cents"]:
                    return costs
        except (PilotConflictError, ValueError, TypeError, KeyError, IndexError, ArithmeticError):
            pass
        raise PilotLedgerError("exposure_unknown", "Unbound reservation costs")

    def _one_shot_risk_tx(self, db, store, now_us, *, pending=None, attempt_id=None,
                          page_balances=False) -> _ReconciledRisk:
        """Reconcile every attempt under BT → (execution) → pilot writer locks, before any write."""
        unbound: dict[tuple[str, int], list[OverfillIncident]] = {}
        for incident in store.overfill_incidents():
            unbound.setdefault((incident.reservation_id, incident.leg), []).append(incident)
        barriers = store.crash_barriers()
        crash_holds: dict[str, int | None] = {b.reservation_id: None for b in barriers if b.resolved_at is None}
        resolved = {b.reservation_id for b in barriers if b.resolved_at is not None}
        if store._conn.execute("PRAGMA foreign_key_check").fetchone():
            raise PilotLedgerError("exposure_unknown", "Orphan financial evidence")
        unbooked = own = 0
        open_costs = {}
        for attempt in store._conn.execute(
                "SELECT a.*,r.reservation_id,r.event_type,r.leg1_cents,r.leg2_cents,"
                "r.cost_cents,r.authorization,r.binding FROM pilot_attempts a "
                f"LEFT JOIN {_RESERVATIONS} r ON a.attempt_id=r.reservation_id "
                "WHERE a.mode='LIVE' OR r.reservation_id IS NOT NULL OR EXISTS "
                "(SELECT 1 FROM pilot_submit_intents i WHERE i.attempt_id=a.attempt_id)"):
            aid = attempt["attempt_id"]
            reserved = attempt["reservation_id"] is not None
            versioned = attempt["event_type"] == "pilot_v2_reserved"
            # A legacy writer can record a crash after the reader imported barriers.
            crash = attempt["anomaly_code"] == PilotAnomalyCode.CRASH_RECOVERY_UNCERTAIN.value
            if (attempt["mode"] != "LIVE" or (crash and aid not in crash_holds and aid not in resolved)
                    or (not reserved and (attempt["status"] == "IN_PROGRESS" or attempt["finished_at"] is None))):
                raise PilotLedgerError("exposure_unknown", "Unresolved attempt")
            claims = {r["phase"]: r for r in store._conn.execute(
                "SELECT * FROM pilot_submit_intents WHERE attempt_id=?", (aid,))}
            if not reserved and not claims and not crash and attempt["status"] == "MANUAL_INTERVENTION_REQUIRED":
                raise PilotLedgerError("exposure_unknown", "Unverified manual intervention")
            parent = None
            costs = self._reserved_costs(attempt) if versioned else (0, 0)
            hold = hold_cost = 0
            for leg, phase in enumerate(("LEG1", "LEG2"), 1):
                book = attempt[phase.lower() + "_bookmaker"]
                claim = claims.get(phase)
                # Only the unobserved, exact in-process intent under the PROOF
                # lease is still a reservation. Recovery never passes pending.
                if pending is not None and claim and claim["intent_id"] == pending:
                    claim = None
                if claim and (claim["bookmaker"] != book or (reserved and claim["cents"] != attempt[f"leg{leg}_cents"])
                              or (not reserved and claim["outcome"] is None)):
                    raise PilotLedgerError("exposure_unknown", "Conflicting claim")
                upper = None
                for incident in unbound.pop((aid, leg), ()):
                    if (not reserved or not claim or incident.intent_id != claim["intent_id"]
                            or incident.approved_cents != claim["cents"]
                            or incident.exposure_upper_cents is None):
                        raise PilotLedgerError("exposure_unknown", "Unbound or unbounded incident")
                    upper = max(upper or 0, incident.exposure_upper_cents)
                debit = self._submit_debit_tx(db, attempt, phase, claim, reserved=reserved, parent=parent)
                if debit:
                    parent = debit["op"]
                    unbooked += max(upper or 0, debit["observed_upper"]) - debit["accepted_minor"]
                    if versioned:
                        principal = db.execute("SELECT SUM(open_cost) FROM entries WHERE ticket=?",
                                               (debit["id"],)).fetchone()[0]
                        if attempt["status"] == "STORNO_CONFIRMED" and principal:
                            raise PilotLedgerError("exposure_unknown", "Refund not credited")
                        if principal and costs[leg - 1]:
                            if debit["id"] in open_costs:
                                raise PilotLedgerError("exposure_unknown", "Duplicate ticket cost")
                            open_costs[debit["id"]] = costs[leg - 1]
                        own += principal if aid == attempt_id else 0
                elif upper is not None:
                    raise PilotLedgerError("exposure_unknown", "Missing incident debit")
                elif reserved and not claim and attempt["status"] in ("IN_PROGRESS", "MANUAL_INTERVENTION_REQUIRED"):
                    hold += attempt[f"leg{leg}_cents"]
                    hold_cost += costs[leg - 1]
            if reserved and aid in crash_holds:
                crash_holds[aid] = hold + hold_cost
            elif aid not in resolved or (not claims and not versioned):
                unbooked += hold + hold_cost
                own += hold if aid == attempt_id else 0
        if unbound:
            raise PilotLedgerError("exposure_unknown", "Incident without a matching reservation")
        loss, outstanding = self._financial_risk_tx(db, now_us, page_balances=page_balances,
                                                     open_costs=open_costs)
        return _ReconciledRisk(loss, outstanding, unbooked, crash_holds, own)

    def financial_risk(self) -> tuple[int, int]:
        """Internal EUR cents: today's losses including fees, then outstanding principal.

        Share the caller's submission_snapshot when present. Always rederive the
        current effective decisions; never rewrite history or trust a result label.
        No offset from wins. A pending credit stays entirely in open_cost.
        """
        with self._ledger.locked() as db, ExitStack() as snapshot:
            if not db.in_transaction:
                snapshot.enter_context(db)
                db.execute("BEGIN")
            return self._financial_risk_tx(db, self._now_us())

    @staticmethod
    def _opening_parts_tx(db, ticket, events):
        """Only payments from a proven settled import were already in opening cash."""
        accepts = [e for e in events if e["_active"] and _bt_receipts._replay_kind(e)
                   in ("accept", "legacy_confirm") and not e["_data"].get("incomplete")]
        if len(accepts) != 1:
            raise PilotLedgerError("invalid_ticket_split", "Ambiguous acceptance split")
        accept, = accepts
        amount = ticket["accepted_minor"]
        settled = accept["_data"].get("basis") == "settled"
        debit = 0 if settled else amount
        entries = db.execute("""SELECT cash,open_cost,turnover FROM entries
            WHERE seq=? AND ticket=? AND account=? AND kind='accept'""",
                             (accept["seq"], ticket["id"], ticket["account"])).fetchall()
        if (len(entries) != 1 or tuple(entries[0]) != (-debit, debit, amount)
                or accept["_data"].get("accepted_minor") != amount or accept["account"] != ticket["account"]):
            raise PilotLedgerError("invalid_ticket_split", "Inconsistent acceptance split")
        if not settled:
            return set()
        imports = [e for e in events if e["_active"] and e["kind"] == "legacy_import"]
        if (accept["kind"] != "legacy_confirm" or len(imports) != 1
                or imports[0]["_data"].get("legacy_status") != "settled"
                or imports[0]["account"] != ticket["account"] or imports[0]["seq"] >= accept["seq"]
                or not db.execute("""SELECT 1 FROM legacy_map WHERE ticket=? AND status='confirmed'
                    AND bet_id=? AND ordinal=?""", (ticket["id"], imports[0]["_data"].get("bet_id"),
                                                  imports[0]["_data"].get("ordinal"))).fetchone()):
            raise PilotLedgerError("invalid_ticket_split", "Unverified opening split")
        # Follow corrections through inactive ancestors. A full reopen removes
        # the old payment link, but the original credit still proves coverage.
        opening = {seq for seq, e in _bt_receipts._opening_parts(events).items() if e["_active"]}
        covered = sum(x["settled_cost"] for x in db.execute(
            "SELECT seq,settled_cost FROM entries WHERE ticket=? AND kind='credit' AND open_cost=0 AND cash=0",
            (ticket["id"],)) if x["seq"] in opening)
        if covered != amount:
            raise PilotLedgerError("invalid_ticket_split", "Incomplete opening split")
        return opening

    @staticmethod
    def _financial_risk_tx(db, now_us, *, page_balances=False, open_costs=None):
        _bt_journal.verify(db)
        # With independently observed page balances an account-level statement
        # review is not evidence. Any ticket or operation review still is.
        scope = " AND (op IS NOT NULL OR ticket IS NOT NULL)" if page_balances else ""
        if (db.execute("SELECT stopped OR restore_pending FROM control WHERE id=1").fetchone()[0]
                or db.execute("SELECT 1 FROM reviews WHERE resolved_seq IS NULL" + scope).fetchone()
                or db.execute("SELECT 1 FROM events WHERE effective_us>?", (now_us,)).fetchone()
                or any(submission_conflict(t) for t in submission_rows(db))):
            raise PilotLedgerError("account_unverified", "Ledger requires review")
        start, end = (int(t) * 1_000_000 for t in bratislava_day_bounds(now_us // 1_000_000))
        loss = outstanding = remaining_fees = 0
        rows = db.execute("""
            SELECT t.id,t.account,t.submission,t.accepted_minor,a.currency,a.scale,
                   SUM(x.open_cost) AS principal,SUM(x.settled_cost) AS settled,
                   SUM(x.turnover) AS turnover,SUM(x.held) AS held
            FROM tickets t JOIN accounts a ON a.id=t.account
            LEFT JOIN entries x ON x.ticket=t.id GROUP BY t.id""")
        for row in rows:
            if (row["submission"] not in ("accepted", "not_submitted", "rejected")
                    or row["held"] or has_pending_reopen(db, row["id"])):
                raise PilotLedgerError("exposure_unknown", "Unresolved ticket")
            if row["submission"] != "accepted":
                if row["principal"] or row["settled"]:
                    raise PilotLedgerError("invalid_ticket_split", "Invalid ticket split")
                continue
            if row["currency"] != "EUR" or row["scale"] != 2:
                raise PilotLedgerError("account_unverified", "Unsupported financial scope")
            pending = settled = paid_fees = 0
            events = _bt_receipts._load_events(db, row["id"])
            opening = PilotLedgerBridge._opening_parts_tx(db, row, events)
            for decision in _bt_receipts._decisions(db, events, row["id"]):
                cost = decision["cost_minor"]
                if type(cost) is not int or cost <= 0:
                    raise PilotLedgerError("invalid_ticket_split", "Invalid decision split")
                if not decision["credited"]:
                    pending += cost
                    continue
                settled += cost
                payment = db.execute("""
                    SELECT e.effective_us,e.kind,e.data,e.evidence,x.cash,x.open_cost,x.pnl,x.settled_cost,p.reference
                    FROM events e JOIN entries x USING(seq)
                    JOIN payments p ON p.event_seq=e.seq AND p.account=x.account
                    WHERE e.seq=? AND p.decision_seq=? AND e.ticket=? AND x.ticket=e.ticket
                    AND x.kind='credit' AND e.account=x.account""",
                                     (decision["credit_seq"], decision["seq"], row["id"])).fetchall()
                if len(payment) != 1:
                    raise PilotLedgerError("account_unverified", "Missing payment")
                at, kind, data, evidence, cash, principal, pnl, paid_cost, ref = payment[0]
                if decision["result"] == "lost" and kind == "decision":
                    gross = fee = 0
                else:
                    data = json.loads(data)
                    gross, fee = data.get("gross_minor"), data.get("fee_minor")
                    if (kind != "credit" or data.get("decision_seq") != decision["seq"]
                            or data.get("cost_minor") != cost or data.get("credited_us") != at
                            or type(gross) is not int or type(fee) is not int or not 0 <= fee <= gross
                            or not ref or json.loads(evidence or "{}").get("reference") != ref):
                        raise PilotLedgerError("account_unverified", "Conflicting credit")
                in_opening = decision["seq"] in opening
                if (in_opening != (decision["credit_seq"] in opening)
                        or cash != (0 if in_opening else gross - fee)
                        or principal != (0 if in_opening else -cost)
                        or paid_cost != cost or pnl != gross - fee - cost):
                    raise PilotLedgerError("invalid_ticket_split", "Inconsistent payment split")
                if start <= at < end:
                    loss += max(0, cost - gross) + fee
                paid_fees += fee
            if (row["principal"] is None or row["principal"] < pending or row["settled"] != settled
                    or row["turnover"] != row["accepted_minor"]
                    or row["principal"] + settled != row["accepted_minor"]):
                raise PilotLedgerError("invalid_ticket_split", "Inconsistent ticket split")
            outstanding += row["principal"]
            if open_costs and row["principal"]:
                # The bound covers the whole ticket. Effective credits consume
                # it once, even across midnight; a pending credit consumes none.
                remaining_fees += max(0, open_costs.get(row["id"], 0) - paid_fees)
        if outstanding != db.execute("SELECT COALESCE(SUM(open_cost+held),0) FROM entries").fetchone()[0]:
            raise PilotLedgerError("exposure_unknown", "Unattributed exposure")
        return loss, outstanding + remaining_fees

    def exposure_cents(self, *, require_active=(), require_opening=True) -> dict[str, int]:
        """Open cost + holds, including unknown submissions and all accounts, even paused ones.

        Only pilot_policy/v2 may waive the opening statement: it reads cash from the page.
        """
        ids = [self.resolve_account_id(b) for b in require_active]
        amounts = dict.fromkeys(LIVE_CAPABILITIES, 0)
        with self._ledger.locked() as db:
            # Acknowledging a HALT is not proof of what happened at the bookmaker.
            if ids and any(row[0] in _BT_BOOK_TO_CANON for row in db.execute(
                "SELECT a.book FROM tickets t JOIN accounts a ON a.id=t.account "
                "LEFT JOIN holds h ON h.ticket=t.id "
                "WHERE t.submission IN ('intent_recorded','attempted','unknown','legacy_unverified') "
                "OR h.kind IN ('intent','unknown','unknown_upper','legacy_unknown')"
            )):
                raise PilotLedgerError("unresolved_submit", "SK submission requires reconciliation")
            if ids and (db.execute("SELECT stopped OR restore_pending FROM control WHERE id=1").fetchone()[0] or any(
                not db.execute("SELECT 1 FROM accounts WHERE id=? AND status='active'", (aid,)).fetchone()
                for aid in ids
            )):
                raise PilotLedgerError("ledger_unavailable", "Inactive ledger or bookmaker account")
            for aid in ids if require_opening else ():
                self._verified_opening_tx(db, aid)
            for key, amount in db.execute(
                "SELECT a.book, SUM(e.held+e.open_cost) FROM entries e JOIN accounts a ON a.id=e.account "
                "WHERE a.currency='EUR' AND a.scale=2 GROUP BY a.book"
            ):
                # Empty manual-only accounts must not add scopes to LIVE. Keep any
                # nonzero exposure visible so the existing exposure guard fails closed.
                if key in _BT_BOOK_TO_CANON and (amount or _BT_BOOK_TO_CANON[key] in amounts):
                    amounts[_BT_BOOK_TO_CANON[key]] = amount
        return amounts

    def sync_live_account(self, session, *, max_age_sec=600, proof: SyncProof | None = None):
        """One observation, one atomic journal command. Never book over unresolved risk."""
        from ..inspector.redesign import bettracker_accounts as accounts
        from .pilot_contracts import PilotSessionStatus

        value, checked = session.balance_minor, session.checked_at
        if (type(proof) is not SyncProof or type(proof.store) is not PilotStore
                or session.bookmaker not in LIVE_CAPABILITIES or not session.logged_in
                or session.status != PilotSessionStatus.LOGGED_IN or session.needs_attention
                or session.manual_vnc_required or session.login_active or session.currency != 'EUR'
                or type(value) is not int or not 0 <= value <= _bt_cmd.MAX_INT
                or type(checked) not in (float, int) or not math.isfinite(checked)
                or account_access_stopped(session.bookmaker)):
            raise ValueError('invalid_session')
        observed = round(checked * 1_000_000)
        book = _CANON_TO_BT_BOOK[session.bookmaker]
        source = 'live_session_sync'
        rid = deterministic_pilot_uuid4(book, f'{source}:{observed}')
        digest = _bt_cmd.digest([source, book, observed, value])
        # Acquire journal first (as for submission_snapshot); keep the pilot writer
        # until the journal's COMMIT/ROLLBACK has completed, including an early replay.
        with ExitStack() as release, self._ledger.locked(write=True) as db:
            release.enter_context(proof.store.sync_guard(proof, session))
            now = self._now_us()
            if not 0 <= now - observed <= min(600, max_age_sec) * 1_000_000:
                raise ValueError('stale_session')
            rows = db.execute("SELECT * FROM accounts WHERE book=? AND currency='EUR' AND status!='closed'", (book,)).fetchall()
            if len(rows) > 1 or (rows and (rows[0]['scale'] != 2 or rows[0]['status'] == 'restricted')):
                raise ValueError('account_conflict')
            cmd = dict(request_id=rid, expected={}, action=source, data={})
            tx = _bt_journal.Transaction(db, 'owner', cmd, now)
            if rows:
                row = rows[0]
                tx.account = row['id']
                if (row['reconciled_us'] or 0) > observed:
                    raise ValueError('superseded')
                if db.execute('SELECT 1 FROM entries x JOIN events e ON e.seq=x.seq WHERE x.account=? AND e.effective_us>?',
                              (tx.account, observed)).fetchone():
                    raise ValueError('newer_entry')
                sums = accounts._sums(db, tx.account)
                if sums['held'] or sums['open_cost'] or db.execute(
                        "SELECT 1 FROM tickets WHERE account=? AND submission IN ('unknown','intent_recorded','attempted')",
                        (tx.account,)).fetchone():
                    raise ValueError('exposure')
                if db.execute('SELECT 1 FROM commands WHERE request_id=?', (rid,)).fetchone():
                    if row['status'] == 'active' and row['reconciled_us'] == observed and sums['cash'] == value:
                        return
                    raise ValueError('observation_conflict')
            else:
                accounts.apply(tx, 'account', dict(book=book, alias='EUR', currency='EUR', scale=2))
            data = dict(account=tx.account, reason=source, statement_minor=value, observed_us=observed,
                        evidence=dict(source=source, reference=rid, type='session_observation'))
            result = accounts.apply(tx, 'reconcile', data)
            if not result['matched']:
                accounts._adjust(tx, dict(data, review=result['review'], difference_minor=result['difference_minor']),
                                 effective_us=observed)
                if not accounts.apply(tx, 'reconcile', data)['matched']:
                    raise ValueError('reconcile_failed')
            if not rows or rows[0]['status'] != 'active':
                accounts.apply(tx, 'account_status', dict(data, status='active'))
            tx.finish()
            db.execute('INSERT INTO commands VALUES(?,?,?,?,?)', (rid, 'owner', digest, now, _json({'source': source})))
            _bt_journal.verify(db)

    def live_blockers(self, books, *, now_us: int | None = None, max_age_us: int | None = None,
                      require_reconciled: bool = True) -> list[str]:
        """Fail-closed LIVE gate codes for the requested books' EUR ledger accounts.

        Safe codes only (no balances, no account IDs, no PII), one per blocking condition:
        `ledger_account_<Book>_missing` (no uniquely resolvable open EUR/scale=2 account;
        ambiguous or mismatched explicit accounts count as missing),
        `ledger_account_<Book>_not_active` (status is not 'active'),
        `ledger_account_<Book>_not_reconciled` (reconciled_us is NULL) and
        `ledger_account_<Book>_stale` (reconciliation older than the max age or future-dated).
        Max age: explicit `max_age_us`, else the account policy's `max_balance_age_s`,
        else a 24 h default. Unsupported books raise like `resolve_account_id`.
        pilot_policy/v2 passes `require_reconciled=False`: its cash comes from the page,
        while an active account is still required to record the tickets.
        """
        now = self._now_us() if now_us is None else _require_us(now_us, "now_us")
        if max_age_us is not None and (type(max_age_us) is not int or max_age_us <= 0):
            raise PilotLedgerError("invalid_max_age_us", "max_age_us must be a positive integer of microseconds")
        requested: list[tuple[str, str]] = []
        seen: set[str] = set()
        for raw in books:
            canon, bt_book = _normalize_bt_book(raw)
            if canon not in seen:
                seen.add(canon)
                requested.append((canon, bt_book))
        blockers: list[str] = []
        with self._ledger.locked() as db:
            for canon, bt_book in requested:
                prefix = f"ledger_account_{canon}_"
                if bt_book in self._explicit_accounts:
                    row = db.execute(
                        "SELECT id, status, reconciled_us FROM accounts "
                        "WHERE id=? AND book=? AND currency='EUR' AND scale=2",
                        (self._explicit_accounts[bt_book], bt_book),
                    ).fetchone()
                else:
                    rows = db.execute(
                        "SELECT id, status, reconciled_us FROM accounts "
                        "WHERE book=? AND currency='EUR' AND scale=2 AND status!='closed'",
                        (bt_book,),
                    ).fetchall()
                    row = rows[0] if len(rows) == 1 else None
                if row is None or row["status"] == "closed":
                    blockers.append(prefix + "missing")
                    continue
                if row["status"] != "active":
                    blockers.append(prefix + "not_active")
                if not require_reconciled:
                    continue
                rec_us = row["reconciled_us"]
                if rec_us is None:
                    blockers.append(prefix + "not_reconciled")
                    continue
                limit_us = max_age_us if max_age_us is not None else self._policy_max_age_us(db, row["id"])
                age_us = now - int(rec_us)
                if age_us < 0 or age_us > limit_us:
                    blockers.append(prefix + "stale")
        return blockers

    def _policy_max_age_us(self, db, account_id: str) -> int:
        """Account policy `max_balance_age_s` in microseconds, else the module default."""
        row = db.execute(
            "SELECT rules FROM policies WHERE account=? ORDER BY rev DESC LIMIT 1", (account_id,)
        ).fetchone()
        if row is not None:
            raw = json.loads(row["rules"]).get("max_balance_age_s")
            if type(raw) is int and raw > 0:
                return raw * 1_000_000
        return _DEFAULT_LIVE_ACCOUNT_MAX_AGE_US

    def open_positions(self, books) -> list[dict[str, Any]]:
        """Real open or uncertain positions from BetTracker v2 for the requested books.

        For accepted tickets open_minor is undecided cost. open_cost_cents also
        includes decisions awaiting credit and remains the financial exposure.
        """
        canon_of: dict[str, str] = {}
        for raw in books:
            canon, bt_book = _normalize_bt_book(raw)
            canon_of.setdefault(bt_book, canon)
        if not canon_of:
            return []
        marks = ",".join("?" * len(canon_of))
        with self._ledger.locked() as db, ExitStack() as snapshot:
            # Keep effective decisions and entries on one snapshot. Never commit
            # or roll back the caller's BEGIN IMMEDIATE (submission_snapshot).
            if not db.in_transaction:
                snapshot.enter_context(db)
                db.execute("BEGIN")
            # entries has no ticket index. Aggregate once, not once per past ticket.
            rows = db.execute(
                f"WITH requested AS (SELECT id, book FROM accounts WHERE book IN ({marks}) "
                "AND currency='EUR' AND scale=2), "
                "costs AS (SELECT ticket, SUM(open_cost) AS outstanding, SUM(settled_cost) AS settled "
                "FROM entries WHERE account IN (SELECT id FROM requested) AND ticket IS NOT NULL GROUP BY ticket) "
                "SELECT t.id, t.op, t.external_id, a.book, t.submission, t.result, "
                "(SELECT json_extract(e.data,'$.audit_attempt_id') FROM events e WHERE e.ticket=t.id "
                "AND e.kind IN ('pilot_meta','pilot_arb_complete','pilot_submit_uncertain','pilot_leg2_unhedged') LIMIT 1) attempt_id, "
                "t.accepted_minor, t.accepted_odds, t.accepted_us, h.kind AS hold_kind, "
                "h.amount AS hold_amount, COALESCE(c.outstanding, 0) AS open_cost, c.settled "
                "FROM tickets t JOIN requested a ON a.id=t.account LEFT JOIN holds h ON h.ticket=t.id "
                "LEFT JOIN costs c ON c.ticket=t.id "
                "WHERE t.result='open' OR t.submission IN "
                "('intent_recorded','attempted','unknown','legacy_unverified') OR h.ticket IS NOT NULL "
                "OR (t.submission='accepted' AND (c.outstanding IS NOT 0 OR c.settled IS NOT t.accepted_minor)) "
                "ORDER BY t.id",
                tuple(canon_of),
            )
            positions = []
            for row in rows:
                open_minor = row["open_cost"] if row["submission"] == "accepted" else None
                # result summarizes effective verdicts even for a partial decision.
                # Only filter the added candidates; holds and old guards always stay.
                if open_minor is not None and row["result"] != "open" and row["hold_kind"] is None:
                    pending = sum(d["cost_minor"] for d in effective_decisions(db, row["id"]) if not d["credited"])
                    if (row["settled"] is None or row["settled"] < 0 or not 0 <= pending <= open_minor
                            or open_minor + row["settled"] != row["accepted_minor"]):
                        raise PilotLedgerError("invalid_ticket_split", "Inconsistent BetTracker ticket split")
                    open_minor -= pending
                    if not open_minor:
                        continue
                positions.append((row, open_minor))
        return [
            {
                "ticket_id": row["id"],
                "attempt_id": row["attempt_id"],
                "op_id": row["op"],
                "external_id": row["external_id"],
                "book": canon_of[row["book"]],
                "submission": row["submission"],
                "result": row["result"],
                "accepted_minor": row["accepted_minor"],
                "accepted_odds": row["accepted_odds"],
                "accepted_us": row["accepted_us"],
                "hold_kind": row["hold_kind"],
                "hold_cents": row["hold_amount"],
                "open_cost_cents": row["open_cost"],
                "open_minor": open_minor,
            }
            for row, open_minor in positions
        ]

    def _recover_overfill(self, journal, claim):
        """Only replay an already committed, fully bound receipt as a debit. Never replay a press."""
        aid, phase = claim["attempt_id"], claim["phase"]
        eid = "pilot-" + aid
        journal.verify_execution_integrity(eid)
        entry = journal.list_entries(eid)[-1]
        if entry.command_kind != "RECONCILE_" + phase or entry.payload.get("outcome") != "external_overfill":
            return None
        rec = journal.get_execution(eid)
        event = rec.snapshot["event"]
        proof = entry.payload["proof"]
        amount = proof["accepted_cents"]
        if (rec.state != ExecutionState.MANUAL_INTERVENTION_REQUIRED
                or event.get("receipt_schema") != "provider_receipt/v1"
                or event.get("reservation_binding") != claim["binding"]
                or not proof["intent_id"] == claim["intent_id"] == f"{eid}:{phase}"
                or proof["bookmaker"] != claim["bookmaker"]
                or claim["cents"] != (claim.get("approved_cents") or 100)
                or claim["observed_cents"] not in (None, amount) or amount <= claim["cents"]
                or entry.recorded_at > self._now_us() / 1_000_000):
            raise PilotLedgerError("exposure_unknown", "Conflicting overfill recovery")
        # As in the original press proof and Lean receiptBinds, a receipt
        # predating the intent cannot be repaired by changing either clock.
        submitted_at = rec.runtime[phase.lower()+"_submitted_at"]
        if not submitted_at <= proof["accepted_at"] <= entry.recorded_at:
            raise PilotLedgerError("exposure_unknown", "Unbound overfill time")
        fill = PilotLegFill(aid, proof["bookmaker"], proof["ticket_id"], amount, proof["accepted_odds"],
            int(proof["accepted_at"] * 1_000_000), int(submitted_at * 1_000_000),
            sport=event["pilot_plan"]["sport"], home=event.get("home") or "Home", away=event.get("away") or "Away",
            canonical_market=event["pilot_plan"]["market_id"],
            outcome=event["pilot_plan"]["legs"][0 if phase == "LEG1" else 1]["outcome"], fixture=proof["fixture"],
            market_id=proof["market_id"], selection_id=proof["selection_id"])
        if phase == "LEG1":
            self.record_leg1_overfill(fill)
        else:
            self.record_leg2_unhedged(fill, leg1_op_id=claim["leg1_bt_op_id"], reason="external_overfill")
        return OverfillIncident(aid, claim["intent_id"], 1 if phase == "LEG1" else 2,
                                claim["cents"], amount, amount, entry.recorded_at)

    def recover_submit(self, claim, *, journal=None):
        """Close the crash gap between the dispatch claim and the independently committed BT fact."""
        aid = claim["attempt_id"]
        phase = claim["phase"]
        prefix = phase.lower()
        # A debit and its review are independent commits on either leg. Do
        # not resolve the claim in between or overwrite an existing review.
        if journal is not None and claim.get("binding"):
            step = "leg1_placed" if phase == "LEG1" else "leg2_unhedged"
            with self._ledger.locked() as db:
                missing_review = db.execute(
                    "SELECT 1 FROM events e JOIN tickets t ON e.ticket=t.id "
                    "WHERE e.request_id=? AND e.kind='record_external' AND t.accepted_minor>? "
                    "AND NOT EXISTS (SELECT 1 FROM reviews r WHERE r.ticket=t.id AND r.reason='recovery_required')",
                    (deterministic_pilot_uuid4(aid, step), claim["cents"]),
                ).fetchone()
            if missing_review:
                incident = self._recover_overfill(journal, claim)
                if incident is None:
                    raise PilotLedgerError("exposure_unknown", "Missing overfill evidence")
                return incident
        with self._ledger.locked() as db:
            for step in (prefix + "_placed", prefix + "_unhedged", prefix + "_submit_uncertain"):
                row = db.execute(
                    "SELECT t.accepted_minor, a.book FROM events e JOIN tickets t ON e.ticket=t.id "
                    "JOIN accounts a ON t.account=a.id WHERE e.request_id=? AND e.kind='record_external'",
                    (deterministic_pilot_uuid4(aid, step),),
                ).fetchone()
                if row:
                    if row["book"] != _CANON_TO_BT_BOOK[claim["bookmaker"]]:
                        raise PilotLedgerError("submit_mismatch", "Conflicting recovered submit")
                    # A manual receipt can confirm an overfill on the original
                    # uncertainty ticket during the gap between the two commits.
                    if row["accepted_minor"] is not None and row["accepted_minor"] > claim["cents"]:
                        accepted = row["accepted_minor"]
                        return OverfillIncident(aid, claim["intent_id"], 1 if phase == "LEG1" else 2,
                                                claim["cents"], accepted,
                                                max(accepted, claim.get("observed_cents") or 0),
                                                self._now_us() / 1_000_000)
                    if step.endswith("_submit_uncertain"):
                        return "AMBIGUOUS_SUBMIT"
                    return "PARTIAL_ACCEPT" if row["accepted_minor"] < claim["cents"] else "ACCEPTED"
        if journal is not None and claim.get("binding"):
            incident = self._recover_overfill(journal, claim)
            if incident is not None:
                return incident
        self._record_submit_uncertain(PilotUncertainRecord(
            audit_attempt_id=aid, phase=phase, bookmaker=claim["bookmaker"], stake_cents=claim["cents"],
            observed_cents=claim.get("observed_cents"),
            effective_us=min(int(claim["submitted_at"] * 1_000_000), self._now_us()),
            reason="crash_recovery_uncertain", sport="other", home="Home", away="Away",
            outcome="unknown", leg1_op_id=claim["leg1_bt_op_id"] if phase == "LEG2" else None,
        ), recovering=True)
        return "AMBIGUOUS_SUBMIT"

    def _recorded(self, attempt_id, step, *, ticket_id=None):
        """A restricted role may replay a fact, subject to the normal semantic idempotency check."""
        with self._ledger.locked() as db:
            row = db.execute(
                "SELECT ticket FROM events WHERE request_id=? AND kind='record_external'",
                (deterministic_pilot_uuid4(attempt_id, step),),
            ).fetchone()
        return row is not None and (ticket_id is None or row["ticket"] == ticket_id)

    def _validate_parent(self, op_id, child, attempt_id, *, step, recovering=False):
        with self._ledger.locked() as db:
            rows = db.execute(
                "SELECT a.book, e.data FROM tickets t JOIN accounts a ON t.account=a.id "
                "JOIN events e ON e.ticket=t.id AND e.kind='pilot_meta' "
                "WHERE t.op=? AND t.submission='accepted' AND e.request_id=?",
                (op_id, deterministic_pilot_uuid4(attempt_id, "leg1_meta")),
            ).fetchall()
        if len(rows) != 1:
            raise PilotLedgerError("not_found", "Missing accepted first leg", status=404)
        if step == "leg2_placed" and json.loads(rows[0]["data"]).get("capped"):
            raise PilotLedgerError("partial_accept", "A partial first leg cannot complete a hedge")
        parent = _BT_BOOK_TO_CANON.get(rows[0][0])
        if parent == child:
            raise PilotLedgerError("invalid_leg2_bookmaker", "The hedge requires a distinct bookmaker")
        if not parent:
            raise PilotLedgerError("leg1_mismatch", "Invalid parent bookmaker")
        # An existing claim can still need an uncertainty hold after a policy change.
        if not recovering and not (permits_leg(parent, first=True) and permits_leg(child, first=False)):
            if not self._recorded(attempt_id, step):
                raise PilotLedgerError("leg1_mismatch", "New hedge outside permitted leg order")

    def reconcile_ticket(self, outcome: str, *, ticket_id: str, at_us: int, evidence_ref: str,
                         gross_cents: int = 0, credit_ref: str | None = None,
                         credited_us: int | None = None, fee_cents: int = 0) -> dict[str, Any]:
        """Full-ticket settlement. Never release exposure on postponement or an uncredited win."""
        _bt_cmd.check_id(ticket_id)
        at_us = _require_us(at_us, "at_us")
        ref = _require_strict_bt_id(evidence_ref, "evidence_ref")
        with self._ledger.locked() as db:
            row = db.execute("SELECT t.*, a.book FROM tickets t JOIN accounts a ON t.account=a.id "
                             "WHERE t.id=?", (ticket_id,)).fetchone()
        if not row or row["book"] not in _BT_BOOK_TO_CANON or row["submission"] != "accepted":
            raise PilotLedgerError("invalid_transition", "Expected an accepted SK ticket")
        cost = row["accepted_minor"]
        if at_us < row["accepted_us"] or at_us > self._now_us() or _is_balance_delta_label(ref):
            raise PilotLedgerError("invalid_evidence", "Invalid receipt")
        if type(gross_cents) is not int or gross_cents < 0:
            raise PilotLedgerError("invalid_gross", "Expected non-negative integer cents")
        if type(fee_cents) is not int or not 0 <= fee_cents <= gross_cents:
            raise PilotLedgerError("invalid_fee", "Invalid credit fee")
        states = {"WIN": "won", "LOSS": "lost", "VOID": "void", "PUSH": "refunded", "REFUND": "refunded"}
        evidence = {"type": "operator_receipt", "reference": ref, "at_us": at_us}
        ids = dict(op_id=row["op"], ticket_id=ticket_id, account_id=row["account"])
        if outcome == "POSTPONED":
            if row["result"] != "open" or gross_cents or credit_ref is not None or credited_us is not None:
                raise PilotLedgerError("invalid_transition", "Postponement is not settlement")
            return self._append_pilot_event(
                request_id=deterministic_pilot_uuid4(ticket_id, "postponed:" + ref),
                event_kind="pilot_postponed", event_data={"outcome": outcome},
                effective_us=at_us, evidence=evidence, **ids)
        if (outcome not in states or (outcome == "LOSS" and (gross_cents or credit_ref or credited_us))
                or (outcome == "WIN" and gross_cents <= cost)
                or (outcome in ("PUSH", "VOID", "REFUND") and gross_cents != cost)):
            raise PilotLedgerError("invalid_settlement", "Invalid gross for ticket result")
        if gross_cents:
            credit_ref = _require_strict_bt_id(credit_ref, "credit_ref")
            credited_us = at_us if credited_us is None else _require_us(credited_us, "credited_us")
            if (ref.casefold() == credit_ref.casefold() or _is_balance_delta_label(credit_ref)
                    or not at_us <= credited_us <= self._now_us()):
                raise PilotLedgerError("invalid_credit", "Independent credit evidence required")

        def apply(action, proof, **fields):
            data = dict(op=row["op"], ticket=ticket_id, cost_minor=cost, **fields)
            return self._replay_or_apply(
                request_id=deterministic_pilot_uuid4(ticket_id, "settle:" + action),
                action=action, data=dict(data, evidence=proof),
                semantic_key=dict(action=action, evidence_ref=proof["reference"], **data), **ids)

        decision = apply("decision", evidence, result=states[outcome], decided_us=at_us)
        if gross_cents:
            apply("credit", {"type": "account_history", "reference": credit_ref, "at_us": credited_us},
                  decision_seq=decision["detail"]["seq"], gross_minor=gross_cents, fee_minor=fee_cents,
                  credited_us=credited_us)
        return self._append_pilot_event(
            request_id=deterministic_pilot_uuid4(ticket_id, "settle:summary"),
            event_kind="pilot_settlement", event_data={"outcome": outcome, "gross_cents": gross_cents,
                                                        **({"fee_cents": fee_cents} if fee_cents else {})},
            effective_us=at_us, evidence=evidence, **ids)

    def _current_expected(
        self,
        *,
        account_id: str | None = None,
        op_id: str | None = None,
        ticket_id: str | None = None,
    ) -> dict[str, Any]:
        with self._ledger.locked() as db:
            ctl = db.execute("SELECT version FROM control WHERE id=1").fetchone()
            if ctl is None:
                raise PilotLedgerError("unavailable", "BetTracker control row missing", status=503)
            expected: dict[str, Any] = {"control": int(ctl["version"])}
            if account_id is not None:
                arow = db.execute("SELECT version FROM accounts WHERE id=?", (account_id,)).fetchone()
                if arow is None:
                    raise PilotLedgerError("account_not_found", f"Account {account_id} not found", status=404)
                expected["accounts"] = {account_id: int(arow["version"])}
            if op_id is not None:
                orow = db.execute("SELECT version FROM operations WHERE id=?", (op_id,)).fetchone()
                if orow is None:
                    raise PilotLedgerError("not_found", f"Operation {op_id} not found", status=404)
                expected["op"] = int(orow["version"])
            if ticket_id is not None:
                trow = db.execute("SELECT version FROM tickets WHERE id=?", (ticket_id,)).fetchone()
                if trow is None:
                    raise PilotLedgerError("not_found", f"Ticket {ticket_id} not found", status=404)
                expected["ticket"] = int(trow["version"])
            return expected

    def _replay_or_apply(
        self,
        *,
        request_id: str,
        action: str,
        data: dict[str, Any],
        semantic_key: dict[str, Any],
        account_id: str | None = None,
        op_id: str | None = None,
        ticket_id: str | None = None,
    ) -> dict[str, Any]:
        """Apply a stock BetTracker v2 FACT command with version-independent semantic idempotency.

        `Ledger.lookup` hashes `expected` versions into `commands.digest`, so retrying the same
        `request_id` after subsequent writes bumped `control`/`account`/`op` versions would fail
        with `idempotency_conflict` if we blindly sent fresh versions. Here we first inspect
        whether `request_id` was already committed; if so, we verify semantic payload equality
        against the committed event(s) and return `duplicate=True` with 0 DB diff (or raise 409
        `idempotency_conflict` on any semantic mismatch).

        Also performs bounded optimistic-concurrency retry (up to 3 attempts) if a concurrent
        writer bumps `control`/`account`/`op`/`ticket` version between reading `expected` and
        committing `Ledger.apply` (`stale_version` / `version_conflict`).
        """
        max_attempts = 3
        for attempt in range(max_attempts):
            existing = self._check_existing_command_semantic(request_id, action, semantic_key)
            if existing is not None:
                return existing
            expected = self._current_expected(account_id=account_id, op_id=op_id, ticket_id=ticket_id)
            command = {
                "request_id": request_id,
                "action": action,
                "confirmed": True,
                "expected": expected,
                "data": data,
            }
            try:
                return self._ledger.apply("owner", command)
            except BetError as exc:
                if exc.code in ("stale_version", "version_conflict") and attempt + 1 < max_attempts:
                    continue
                raise
        raise PilotLedgerError("version_conflict", "Exceeded version conflict retry limit", status=409)

    def _check_existing_command_semantic(
        self,
        request_id: str,
        action: str,
        semantic_key: dict[str, Any],
    ) -> dict[str, Any] | None:
        with self._ledger.locked() as db:
            row = db.execute("SELECT reply FROM commands WHERE request_id=?", (request_id,)).fetchone()
            if row is None:
                return None
            reply = json.loads(row["reply"])
            if "error" in reply:
                raise BetError(reply["error"], reply["status"], "Nepovolený krok.", **reply.get("extra", {}))
            ev_row = db.execute(
                "SELECT kind, op, ticket, account, effective_us, data, evidence FROM events"
                " WHERE request_id=? AND kind=? ORDER BY n ASC LIMIT 1",
                (request_id, action),
            ).fetchone()
            if ev_row is None:
                raise BetError("idempotency_conflict", 409, "Toto ID už patrí inému príkazu.")
            ev_data = json.loads(ev_row["data"])
            ev_evidence = json.loads(ev_row["evidence"])
            actual_semantic = self._extract_event_semantic(action, ev_row, ev_data, ev_evidence)
            if actual_semantic != semantic_key:
                raise BetError("idempotency_conflict", 409, "Toto ID už patrí inému príkazu.")
            out = dict(reply)
            out["duplicate"] = True
            return out

    @staticmethod
    def _extract_event_semantic(
        action: str,
        ev_row: Any,
        ev_data: dict[str, Any],
        ev_evidence: dict[str, Any],
    ) -> dict[str, Any]:
        if action == "record_external":
            sub = ev_data.get("submission")
            base: dict[str, Any] = {
                "action": "record_external",
                "account": ev_row["account"],
                "submission": sub,
                "evidence_ref": ev_evidence.get("reference"),
            }
            if sub == "accepted":
                base.update({
                    "external_id": ev_data.get("external_id"),
                    "accepted_minor": ev_data.get("accepted_minor"),
                    "accepted_odds": ev_data.get("accepted_odds"),
                    "accepted_us": ev_data.get("accepted_us"),
                })
            elif sub == "unknown":
                base.update({
                    "reason": ev_data.get("reason"),
                    "effective_us": ev_data.get("effective_us"),
                    "upper_minor": ev_data.get("upper_minor"),
                    "observed_cents": (ev_data.get("observed") or {}).get("accepted_minor"),
                    "attempted_minor": ev_data.get("attempted_minor"),
                })
            return base
        if action == "decision":
            return {
                "action": "decision",
                "op": ev_row["op"],
                "ticket": ev_row["ticket"],
                "result": ev_data.get("result"),
                "cost_minor": ev_data.get("cost_minor"),
                "decided_us": ev_data.get("decided_us"),
                "evidence_ref": ev_evidence.get("reference"),
            }
        if action == "credit":
            return {
                "action": "credit",
                "op": ev_row["op"],
                "ticket": ev_row["ticket"],
                "decision_seq": ev_data.get("decision_seq"),
                "cost_minor": ev_data.get("cost_minor"),
                "gross_minor": ev_data.get("gross_minor"),
                "fee_minor": ev_data.get("fee_minor"),
                "credited_us": ev_data.get("credited_us"),
                "evidence_ref": ev_evidence.get("reference"),
            }
        return {"action": action, "data": ev_data}

    def _append_pilot_event(
        self,
        *,
        request_id: str,
        event_kind: str,
        event_data: dict[str, Any],
        op_id: str | None = None,
        ticket_id: str | None = None,
        account_id: str | None = None,
        effective_us: int | None = None,
        evidence: dict[str, Any] | None = None,
        review_reason: str | None = None,
        review_due_us: int | None = None,
    ) -> dict[str, Any]:
        """Append a non-financial pilot audit event (and optional review) inside `Ledger.locked(write=True)`.

        Mirrors `bettracker_statements.py:3703-4103`:
        - ZERO mutation to `entries`, `holds`, `tickets.submission`, `tickets.result`, `payments`.
        - Strict idempotency in `commands` (matching digest -> `duplicate=True` with 0 DB diff;
          differing digest -> `409 idempotency_conflict`).
        - Re-derives open operation state (`bettracker_journal.derive`), bumps `version` + writes
          `versions` event, and verifies full DB integrity & balances (`bettracker_journal.verify`).
        """
        _bt_cmd.check_id(request_id)
        digest_val = _bt_cmd.digest([
            "pilot_ledger_event/v1",
            event_kind,
            op_id,
            ticket_id,
            account_id,
            effective_us,
            event_data,
            evidence or {},
            review_reason,
            review_due_us,
        ])
        with self._ledger.locked(write=True) as db:
            prev = db.execute("SELECT digest, reply FROM commands WHERE request_id=?", (request_id,)).fetchone()
            if prev is not None:
                if prev["digest"] != digest_val:
                    raise BetError("idempotency_conflict", 409, "Toto ID už patrí inému príkazu.")
                cached = json.loads(prev["reply"])
                return {**cached, "duplicate": True}

            ts_now = int(self._now_us())
            eff_us = ts_now if effective_us is None else int(effective_us)
            if event_kind == "pilot_postponed" and not db.execute(
                "SELECT 1 FROM tickets WHERE id=? AND submission='accepted' AND result='open' "
                "AND NOT EXISTS (SELECT 1 FROM events WHERE ticket=? AND kind='decision')",
                (ticket_id, ticket_id)
            ).fetchone():
                raise PilotLedgerError("invalid_transition", "Only open tickets can be postponed")
            n_counter = 0
            touched: dict[str, set[str]] = {"accounts": set(), "tickets": set(), "operations": set()}

            def _ins_event(
                kind: str,
                payload: dict[str, Any],
                *,
                op: str | None = None,
                ticket: str | None = None,
                account: str | None = None,
                ev_us: int | None = None,
                evd: dict[str, Any] | None = None,
            ) -> int:
                nonlocal n_counter
                n_counter += 1
                if op:
                    touched["operations"].add(op)
                if ticket:
                    touched["tickets"].add(ticket)
                if account:
                    touched["accounts"].add(account)
                cur = db.execute(
                    """INSERT INTO events(event_id, request_id, n, kind, actor, op, ticket, account,
                       effective_us, recorded_us, evidence, data, reverses)
                       VALUES(?, ?, ?, ?, 'owner', ?, ?, ?, ?, ?, ?, ?, NULL)""",
                    (
                        str(uuid.uuid4()),
                        request_id,
                        n_counter,
                        kind,
                        op,
                        ticket,
                        account,
                        ts_now if ev_us is None else ev_us,
                        ts_now,
                        _json(evd or {}),
                        _json(payload),
                    ),
                )
                return int(cur.lastrowid)

            seq = _ins_event(
                event_kind,
                event_data,
                op=op_id,
                ticket=ticket_id,
                account=account_id,
                ev_us=eff_us,
                evd=evidence,
            )

            review_id: str | None = None
            if review_reason is not None:
                if not (op_id or ticket_id or account_id):
                    raise PilotLedgerError("invalid_review", "Review requires op_id, ticket_id, or account_id")
                review_id = str(uuid.uuid4())
                db.execute(
                    "INSERT INTO reviews(id, op, ticket, account, reason, opened_seq, resolved_seq, due_us)"
                    " VALUES(?, ?, ?, ?, ?, ?, NULL, ?)",
                    (review_id, op_id, ticket_id, account_id, review_reason, seq, review_due_us),
                )
                if op_id:
                    touched["operations"].add(op_id)
                if ticket_id:
                    touched["tickets"].add(ticket_id)
                if account_id:
                    touched["accounts"].add(account_id)

            new_op_state: str | None = None
            for oid in sorted(touched["operations"]):
                op_row = db.execute("SELECT * FROM operations WHERE id=?", (oid,)).fetchone()
                if op_row is None:
                    raise PilotLedgerError("not_found", f"Operation {oid} not found", status=404)
                op_dict = dict(op_row)
                derived = _bt_journal.derive(db, op_dict)
                if derived != op_dict["state"]:
                    _ins_event("state", {"before": op_dict["state"], "after": derived}, op=oid)
                    db.execute(
                        "UPDATE operations SET state=?, closed_us=? WHERE id=?",
                        (derived, ts_now if derived == "abandoned" else None, oid),
                    )
                if oid == op_id:
                    new_op_state = derived

            versions_changes: dict[str, dict[str, list[int]]] = {}
            for table in ("accounts", "tickets", "operations"):
                ids = sorted(touched[table])
                if not ids:
                    continue
                versions_changes[table] = {}
                for ident in ids:
                    before = int(db.execute(f"SELECT version FROM {table} WHERE id=?", (ident,)).fetchone()[0])
                    db.execute(f"UPDATE {table} SET version=version+1 WHERE id=?", (ident,))
                    versions_changes[table][ident] = [before, before + 1]
            ctl_ver = int(db.execute("SELECT version FROM control WHERE id=1").fetchone()[0])
            _ins_event("versions", {"changes": versions_changes, "control": ctl_ver})

            # Verify balance invariants before writing command receipt, then full verify(db)
            # (including PRAGMA foreign_key_check) immediately after commands row exists.
            _bt_journal.balances(db)

            reply_payload: dict[str, Any] = {
                "request_id": request_id,
                "duplicate": False,
                "seq": seq,
                "op": op_id,
                "ticket": ticket_id,
                "account": account_id,
                "state": new_op_state,
                "review_id": review_id,
                "detail": {
                    "seq": seq,
                    "op": op_id,
                    "ticket": ticket_id,
                    "account": account_id,
                    "review_id": review_id,
                },
            }
            db.execute(
                "INSERT INTO commands(request_id, actor, digest, committed_us, reply) VALUES(?, 'owner', ?, ?, ?)",
                (request_id, digest_val, ts_now, _json(reply_payload)),
            )
            _bt_journal.verify(db)
            return reply_payload

    # -- public recording API ------------------------------------------------

    def record_leg1_overfill(self, fill: PilotLegFill | Mapping[str, Any]) -> LedgerWriteResult:
        """One idempotent debit and review, including a restart between writes."""
        fill = _coerce_leg_fill(fill, now_us=self._now_us())
        debit = self.record_leg1_placed(fill)
        self.record_needs_manual(PilotManualRequired(
            fill.audit_attempt_id, debit.op_id, debit.ticket_id, fill.ticket_id,
            fill.bookmaker, "NEEDS_MANUAL", "external_overfill", fill.accepted_us))
        return debit

    def record_leg1_placed(self, fill: PilotLegFill | Mapping[str, Any]) -> LedgerWriteResult:
        """Record Leg 1 (`FortunaSK`) immediately after submit as `accepted` / `open`."""
        fill = _coerce_leg_fill(fill, now_us=int(self._now_us()))
        attempt_id = _require_strict_bt_id(fill.audit_attempt_id, "audit_attempt_id")
        canon_book, _bt_book = _normalize_bt_book(fill.bookmaker)
        if not permits_leg(canon_book, first=True) and not self._recorded(attempt_id, "leg1_placed"):
            raise PilotLedgerError("invalid_leg1_bookmaker", "First leg not permitted")
        ticket_ext_id = _require_strict_bt_id(fill.ticket_id, "ticket_id")
        stake_cents = _require_pos_cents(fill.stake_cents, "stake_cents")
        odds_str = canonical_bt_odds(fill.odds)
        accepted_us = _require_us(fill.accepted_us, "accepted_us")
        submitted_us = _require_us(fill.submitted_us, "submitted_us") if fill.submitted_us is not None else accepted_us
        if submitted_us > accepted_us:
            raise PilotLedgerError("invalid_timestamp", "submitted_us must be <= accepted_us")
        ev_type = _normalize_evidence_type(fill.evidence_type, require_strong=True)
        ev_ref = _require_strict_bt_id(
            fill.evidence_reference or f"pilot:{attempt_id}:leg1:{ticket_ext_id}",
            "evidence_reference",
        )
        account_id = self.resolve_account_id(canon_book)

        evidence: dict[str, Any] = {"type": ev_type, "reference": ev_ref, "at_us": accepted_us}
        if fill.evidence_sha256 is not None:
            if not isinstance(fill.evidence_sha256, str) or not _SHA256_RE.fullmatch(fill.evidence_sha256):
                raise PilotLedgerError("invalid_sha256", "evidence_sha256 must be 64 lowercase hex chars")
            evidence["sha256"] = fill.evidence_sha256

        snapshot = _build_snapshot(
            sport=fill.sport,
            home=fill.home,
            away=fill.away,
            canonical_market=fill.canonical_market,
            start=fill.start,
            competition=fill.competition,
            event_id=fill.event_id,
        )
        native = _build_native(
            bookmaker_canon=canon_book,
            outcome=fill.outcome,
            description=fill.description or f"{fill.home} - {fill.away}: {fill.outcome}",
            audit_attempt_id=attempt_id,
            unverified_pilot_override=bool(fill.unverified_pilot_override),
            source=fill.source,
            fixture=fill.fixture,
            market_id=fill.market_id,
            selection_id=fill.selection_id,
            market_name=fill.market_name,
            selection_name=fill.selection_name,
            event_name=fill.event_name or (f"{fill.home} - {fill.away}" if fill.home and fill.away else None),
            extra_tag="leg1|capped" if fill.capped else "leg1",
        )
        details: dict[str, Any] = {
            "external_id": ticket_ext_id,
            "accepted_minor": stake_cents,
            "accepted_odds": odds_str,
            "accepted_us": accepted_us,
            "submitted_us": submitted_us,
            "evidence": evidence,
        }
        cmd_data: dict[str, Any] = {
            "account": account_id,
            "snapshot": snapshot,
            "native": native,
            "submission": "accepted",
            "details": details,
        }
        semantic = {
            "action": "record_external",
            "account": account_id,
            "submission": "accepted",
            "evidence_ref": ev_ref,
            "external_id": ticket_ext_id,
            "accepted_minor": stake_cents,
            "accepted_odds": odds_str,
            "accepted_us": accepted_us,
        }
        req_id = deterministic_pilot_uuid4(attempt_id, "leg1_placed")
        reply = self._replay_or_apply(
            request_id=req_id,
            action="record_external",
            data=cmd_data,
            semantic_key=semantic,
            account_id=account_id,
        )
        detail = reply["detail"]
        op_id = str(detail["op"])
        bt_ticket_id = str(detail["ticket"])

        meta_reply = self._append_pilot_event(
            request_id=deterministic_pilot_uuid4(attempt_id, "leg1_meta"),
            event_kind="pilot_meta",
            event_data={
                "phase": "LEG1",
                "audit_attempt_id": attempt_id,
                "bookmaker": canon_book,
                "external_id": ticket_ext_id,
                "stake_cents": stake_cents,
                "odds": odds_str,
                "capped": bool(fill.capped),
                "transition": "PARTIAL_ACCEPT" if fill.capped else "ACCEPTED",
                "unverified_pilot_override": bool(fill.unverified_pilot_override),
                "unverified_override_reasons": list(fill.unverified_override_reasons),
            },
            op_id=op_id,
            ticket_id=bt_ticket_id,
            account_id=account_id,
            effective_us=accepted_us,
            evidence=evidence,
        )
        return LedgerWriteResult(
            op_id=op_id,
            ticket_id=bt_ticket_id,
            account_id=account_id,
            seq=detail.get("seq"),
            state=meta_reply.get("state") or reply.get("state"),
            duplicate=bool(reply.get("duplicate")) and bool(meta_reply.get("duplicate")),
            status="leg1_placed",
            external_ticket_id=ticket_ext_id,
            leg1_op_id=op_id,
            leg1_bt_ticket_id=bt_ticket_id,
            meta_seq=meta_reply.get("seq"),
        )

    def record_arb_complete(self, arb: PilotArbComplete | Mapping[str, Any]) -> LedgerWriteResult:
        """Record Leg 2 (`NikeSK`) linked via `parent=leg1_op_id` + complete 2-leg arb audit event."""
        arb = _coerce_arb_complete(arb, now_us=int(self._now_us()))
        attempt_id = _require_strict_bt_id(arb.audit_attempt_id, "audit_attempt_id")
        _bt_cmd.check_id(arb.leg1_op_id)
        _bt_cmd.check_id(arb.leg1_bt_ticket_id)
        leg1_ext_id = _require_strict_bt_id(arb.leg1_ticket_id, "leg1_ticket_id")
        leg1_stake = _require_pos_cents(arb.leg1_stake_cents, "leg1_stake_cents")
        leg1_odds_str = canonical_bt_odds(arb.leg1_odds)
        net_profit_cents = _require_int_cents(arb.guaranteed_net_profit_cents, "guaranteed_net_profit_cents")
        worst_payout = (
            _require_pos_cents(arb.worst_payout_cents, "worst_payout_cents")
            if arb.worst_payout_cents is not None
            else None
        )

        fill = arb.leg2_fill
        if fill.audit_attempt_id.strip() != attempt_id:
            raise PilotLedgerError("attempt_mismatch", "leg2_fill.audit_attempt_id must match arb.audit_attempt_id")
        canon_book, _bt_book = _normalize_bt_book(fill.bookmaker)
        if fill.capped:
            raise PilotLedgerError("partial_accept", "A partial fill is not a complete hedge")
        leg2_ext_id = _require_strict_bt_id(fill.ticket_id, "leg2_ticket_id")
        leg2_stake = _require_pos_cents(fill.stake_cents, "leg2_stake_cents")
        leg2_odds_str = canonical_bt_odds(fill.odds)
        if arb.min_roi_bp is not None or arb.net_terms is not None:
            from .live_policy import check_net, NetVeto
            try:
                net = check_net(leg1_stake, leg1_odds_str, leg2_stake, leg2_odds_str,
                                arb.min_roi_bp, **arb.net_terms)
            except (TypeError, NetVeto):
                raise PilotLedgerError("net_unverified", "Invalid completion terms") from None
            if net.net_cents != net_profit_cents or net.credited_cents + net.refund_cents != worst_payout:
                raise PilotLedgerError("net_mismatch", "Conflicting completion terms")
        accepted_us = _require_us(fill.accepted_us, "accepted_us")
        submitted_us = _require_us(fill.submitted_us, "submitted_us") if fill.submitted_us is not None else accepted_us
        if submitted_us > accepted_us:
            raise PilotLedgerError("invalid_timestamp", "submitted_us must be <= accepted_us")
        ev_type = _normalize_evidence_type(fill.evidence_type, require_strong=True)
        ev_ref = _require_strict_bt_id(
            fill.evidence_reference or f"pilot:{attempt_id}:leg2:{leg2_ext_id}",
            "evidence_reference",
        )

        self._validate_parent(arb.leg1_op_id, canon_book, attempt_id, step="leg2_placed")
        with self._ledger.locked() as db:
            t1 = db.execute(
                """SELECT t.id, t.op, t.submission, t.external_id, t.accepted_minor, t.accepted_odds, a.book
                   FROM tickets t JOIN accounts a ON a.id = t.account WHERE t.id=?""",
                (arb.leg1_bt_ticket_id,),
            ).fetchone()
            if t1 is None or t1["op"] != arb.leg1_op_id:
                raise PilotLedgerError("not_found", "Leg 1 ticket/operation not found in BetTracker v2", status=404)
            if t1["accepted_odds"] != leg1_odds_str:
                raise PilotLedgerError("leg1_mismatch", "First leg odds mismatch", status=409)
            if t1["submission"] != "accepted" or t1["external_id"] != leg1_ext_id:
                raise PilotLedgerError(
                    "leg1_mismatch",
                    f"Leg 1 ticket {arb.leg1_bt_ticket_id} is not accepted with external_id={leg1_ext_id!r}",
                    status=409,
                )
            if t1["accepted_minor"] != leg1_stake:
                raise PilotLedgerError(
                    "leg1_mismatch",
                    f"Leg 1 stake mismatch: ledger has {t1['accepted_minor']}, arb has {leg1_stake}",
                    status=409,
                )

        account_id = self.resolve_account_id(canon_book)
        evidence: dict[str, Any] = {"type": ev_type, "reference": ev_ref, "at_us": accepted_us}
        if fill.evidence_sha256 is not None:
            if not isinstance(fill.evidence_sha256, str) or not _SHA256_RE.fullmatch(fill.evidence_sha256):
                raise PilotLedgerError("invalid_sha256", "evidence_sha256 must be 64 lowercase hex chars")
            evidence["sha256"] = fill.evidence_sha256

        unverified = bool(arb.unverified_pilot_override or fill.unverified_pilot_override)
        snapshot = _build_snapshot(
            sport=fill.sport,
            home=fill.home,
            away=fill.away,
            canonical_market=fill.canonical_market,
            start=fill.start,
            competition=fill.competition,
            event_id=fill.event_id,
        )
        native = _build_native(
            bookmaker_canon=canon_book,
            outcome=fill.outcome,
            description=fill.description or f"{fill.home} - {fill.away}: {fill.outcome}",
            audit_attempt_id=attempt_id,
            unverified_pilot_override=unverified,
            source=fill.source,
            fixture=fill.fixture,
            market_id=fill.market_id,
            selection_id=fill.selection_id,
            market_name=fill.market_name,
            selection_name=fill.selection_name,
            event_name=fill.event_name or (f"{fill.home} - {fill.away}" if fill.home and fill.away else None),
            extra_tag="leg2",
        )
        cmd_data: dict[str, Any] = {
            "account": account_id,
            "parent": arb.leg1_op_id,
            "snapshot": snapshot,
            "native": native,
            "submission": "accepted",
            "details": {
                "external_id": leg2_ext_id,
                "accepted_minor": leg2_stake,
                "accepted_odds": leg2_odds_str,
                "accepted_us": accepted_us,
                "submitted_us": submitted_us,
                "evidence": evidence,
            },
        }
        semantic = {
            "action": "record_external",
            "account": account_id,
            "submission": "accepted",
            "evidence_ref": ev_ref,
            "external_id": leg2_ext_id,
            "accepted_minor": leg2_stake,
            "accepted_odds": leg2_odds_str,
            "accepted_us": accepted_us,
        }
        reply = self._replay_or_apply(
            request_id=deterministic_pilot_uuid4(attempt_id, "leg2_placed"),
            action="record_external",
            data=cmd_data,
            semantic_key=semantic,
            account_id=account_id,
        )
        detail = reply["detail"]
        leg2_op_id = str(detail["op"])
        leg2_bt_ticket_id = str(detail["ticket"])

        summary_data: dict[str, Any] = {
            "audit_attempt_id": attempt_id,
            "leg1_op_id": arb.leg1_op_id,
            "leg1_bt_ticket_id": arb.leg1_bt_ticket_id,
            "leg1_external_id": leg1_ext_id,
            "leg1_bookmaker": _BT_BOOK_TO_CANON[t1["book"]],
            "leg2_bookmaker": canon_book,
            "leg1_stake_cents": leg1_stake,
            "leg1_odds": leg1_odds_str,
            "leg2_op_id": leg2_op_id,
            "leg2_bt_ticket_id": leg2_bt_ticket_id,
            "leg2_external_id": leg2_ext_id,
            "leg2_stake_cents": leg2_stake,
            "leg2_odds": leg2_odds_str,
            "total_stake_cents": leg1_stake + leg2_stake,
            "guaranteed_net_profit_cents": net_profit_cents,
            "worst_payout_cents": worst_payout,
            "roi_pct_str": arb.roi_pct_str,
            "unverified_pilot_override": unverified,
            "daily_count": arb.daily_count,
            "daily_limit": arb.daily_limit,
        }
        meta_reply = self._append_pilot_event(
            request_id=deterministic_pilot_uuid4(attempt_id, "arb_complete_meta"),
            event_kind="pilot_arb_complete",
            event_data=summary_data,
            op_id=leg2_op_id,
            ticket_id=leg2_bt_ticket_id,
            account_id=account_id,
            effective_us=accepted_us,
            evidence=evidence,
        )
        return LedgerWriteResult(
            op_id=leg2_op_id,
            ticket_id=leg2_bt_ticket_id,
            account_id=account_id,
            seq=detail.get("seq"),
            state=meta_reply.get("state") or reply.get("state"),
            duplicate=bool(reply.get("duplicate")) and bool(meta_reply.get("duplicate")),
            status="arb_complete",
            external_ticket_id=leg2_ext_id,
            leg1_op_id=arb.leg1_op_id,
            leg1_bt_ticket_id=arb.leg1_bt_ticket_id,
            meta_seq=meta_reply.get("seq"),
        )

    def record_leg1_storno_confirmed(self, storno: PilotStornoConfirmed | Mapping[str, Any]) -> LedgerWriteResult:
        """Record dual-proof confirmed Leg 1 storno (`decision='cancelled'` + `credit` full stake)."""
        storno = _coerce_storno_confirmed(storno, now_us=int(self._now_us()))
        attempt_id = _require_strict_bt_id(storno.audit_attempt_id, "audit_attempt_id")
        _bt_cmd.check_id(storno.leg1_op_id)
        _bt_cmd.check_id(storno.leg1_bt_ticket_id)
        leg1_ext_id = _require_strict_bt_id(storno.leg1_ticket_id, "leg1_ticket_id")
        canon_book, bt_book = _normalize_bt_book(storno.bookmaker)
        if not permits_leg(canon_book, first=True) and not self._recorded(
                attempt_id, "leg1_placed", ticket_id=storno.leg1_bt_ticket_id):
            raise StornoConfirmationError("Missing prior first leg")
        refunded_cents = _require_pos_cents(storno.refunded_cents, "refunded_cents")
        cancelled_us = _require_us(storno.cancelled_us, "cancelled_us")
        refunded_us = _require_us(storno.refunded_us, "refunded_us")

        # Defense-in-depth dual-proof validation (NEVER accept balance delta alone or single/duplicate proof)
        if not isinstance(storno.cancellation_ref, str) or not storno.cancellation_ref.strip():
            raise StornoConfirmationError("cancellation_ref is required for dual-proof storno recording")
        if not isinstance(storno.ledger_refund_ref, str) or not storno.ledger_refund_ref.strip():
            raise StornoConfirmationError("ledger_refund_ref is required for dual-proof storno recording")
        for label in (
            storno.cancellation_ref,
            storno.ledger_refund_ref,
            str(_unwrap_enum(storno.cancellation_evidence_type) or ""),
            str(_unwrap_enum(storno.ledger_evidence_type) or ""),
        ):
            if _is_balance_delta_label(label):
                raise BalanceDeltaInsufficientError(
                    "Balance delta alone cannot confirm Leg 1 storno; both cancellation receipt and ledger refund entry are required"
                )
        cancel_ref = _require_strict_bt_id(storno.cancellation_ref, "cancellation_ref")
        refund_ref = _require_strict_bt_id(storno.ledger_refund_ref, "ledger_refund_ref")
        if cancel_ref.casefold() == refund_ref.casefold():
            raise StornoConfirmationError(
                "Dual-proof storno requires distinct cancellation_ref and ledger_refund_ref"
            )

        cancel_ev_type = _normalize_evidence_type(storno.cancellation_evidence_type, require_strong=True)
        ledger_ev_type = _normalize_evidence_type(storno.ledger_evidence_type, require_strong=True)

        # Verify Leg 1 ticket exists, matches bookmaker account, is accepted, and matches exact stake & external_id
        with self._ledger.locked() as db:
            trow = db.execute(
                "SELECT t.*, a.book AS account_book FROM tickets t JOIN accounts a ON a.id = t.account WHERE t.id=?",
                (storno.leg1_bt_ticket_id,),
            ).fetchone()
            if trow is None or trow["op"] != storno.leg1_op_id:
                raise PilotLedgerError("not_found", "Leg 1 ticket/operation not found", status=404)
            t1 = dict(trow)
        if t1["account_book"] != bt_book:
            raise StornoConfirmationError(
                f"Leg 1 bookmaker mismatch: ledger account book is {t1['account_book']!r}, storno has {bt_book!r}"
            )
        if t1["submission"] != "accepted":
            raise StornoConfirmationError(f"Leg 1 ticket is in state {t1['submission']!r}, expected 'accepted'")
        if t1["external_id"] != leg1_ext_id:
            raise StornoConfirmationError(
                f"Leg 1 external_id mismatch: ledger has {t1['external_id']!r}, storno has {leg1_ext_id!r}"
            )
        if t1["accepted_minor"] != refunded_cents:
            raise StornoConfirmationError(
                f"Storno refunded_cents ({refunded_cents}) must exactly equal accepted_minor ({t1['accepted_minor']})"
            )
        if cancelled_us < int(t1["accepted_us"]):
            raise StornoConfirmationError("cancelled_us cannot precede Leg 1 accepted_us")
        if refunded_us < int(t1["accepted_us"]):
            raise StornoConfirmationError("refunded_us cannot precede Leg 1 accepted_us")
        # Clamp wallet clock skew (confirmed_at < cancelled_at) so confirmed storno never leaves Leg 1 OPEN
        refunded_us = max(refunded_us, cancelled_us)
        account_id = str(t1["account"])

        # Step 1: decision(result='cancelled') backed by provider cancellation receipt
        dec_evidence = {"type": cancel_ev_type, "reference": cancel_ref, "at_us": cancelled_us}
        dec_data = {
            "op": storno.leg1_op_id,
            "ticket": storno.leg1_bt_ticket_id,
            "result": "cancelled",
            "decided_us": cancelled_us,
            "cost_minor": refunded_cents,
            "evidence": dec_evidence,
        }
        dec_semantic = {
            "action": "decision",
            "op": storno.leg1_op_id,
            "ticket": storno.leg1_bt_ticket_id,
            "result": "cancelled",
            "cost_minor": refunded_cents,
            "decided_us": cancelled_us,
            "evidence_ref": cancel_ref,
        }
        dec_reply = self._replay_or_apply(
            request_id=deterministic_pilot_uuid4(attempt_id, "leg1_storno_decision"),
            action="decision",
            data=dec_data,
            semantic_key=dec_semantic,
            account_id=account_id,
            op_id=storno.leg1_op_id,
            ticket_id=storno.leg1_bt_ticket_id,
        )
        decision_seq = int(dec_reply["detail"]["seq"])

        # Step 2: credit(gross=stake, fee=0) backed by independent ledger refund entry -> pnl=0, state='fully_refunded'
        cred_evidence = {"type": ledger_ev_type, "reference": refund_ref, "at_us": refunded_us}
        cred_data = {
            "op": storno.leg1_op_id,
            "ticket": storno.leg1_bt_ticket_id,
            "decision_seq": decision_seq,
            "cost_minor": refunded_cents,
            "gross_minor": refunded_cents,
            "fee_minor": 0,
            "credited_us": refunded_us,
            "evidence": cred_evidence,
        }
        cred_semantic = {
            "action": "credit",
            "op": storno.leg1_op_id,
            "ticket": storno.leg1_bt_ticket_id,
            "decision_seq": decision_seq,
            "cost_minor": refunded_cents,
            "gross_minor": refunded_cents,
            "fee_minor": 0,
            "credited_us": refunded_us,
            "evidence_ref": refund_ref,
        }
        cred_reply = self._replay_or_apply(
            request_id=deterministic_pilot_uuid4(attempt_id, "leg1_storno_credit"),
            action="credit",
            data=cred_data,
            semantic_key=cred_semantic,
            account_id=account_id,
            op_id=storno.leg1_op_id,
            ticket_id=storno.leg1_bt_ticket_id,
        )
        credit_seq = int(cred_reply["detail"]["seq"])

        meta_reply = self._append_pilot_event(
            request_id=deterministic_pilot_uuid4(attempt_id, "leg1_storno_meta"),
            event_kind="pilot_storno_confirmed",
            event_data={
                "audit_attempt_id": attempt_id,
                "bookmaker": canon_book,
                "external_id": leg1_ext_id,
                "refunded_cents": refunded_cents,
                "cancellation_ref": cancel_ref,
                "ledger_refund_ref": refund_ref,
                "decision_seq": decision_seq,
                "credit_seq": credit_seq,
                "reason": _safe_bt_text(storno.reason, fallback="storno_confirmed", max_len=256),
            },
            op_id=storno.leg1_op_id,
            ticket_id=storno.leg1_bt_ticket_id,
            account_id=account_id,
            effective_us=refunded_us,
            evidence=cred_evidence,
        )
        return LedgerWriteResult(
            op_id=storno.leg1_op_id,
            ticket_id=storno.leg1_bt_ticket_id,
            account_id=account_id,
            seq=credit_seq,
            state=meta_reply.get("state") or cred_reply.get("state"),
            duplicate=bool(dec_reply.get("duplicate")) and bool(cred_reply.get("duplicate")),
            status="storno_confirmed",
            external_ticket_id=leg1_ext_id,
            leg1_op_id=storno.leg1_op_id,
            leg1_bt_ticket_id=storno.leg1_bt_ticket_id,
            decision_seq=decision_seq,
            credit_seq=credit_seq,
            meta_seq=meta_reply.get("seq"),
        )

    def record_submit_uncertain(self, rec: PilotUncertainRecord | Mapping[str, Any]) -> LedgerWriteResult:
        """Record an UNCERTAIN Leg 1 or Leg 2 submit (`submission='unknown'`, hold + critical review)."""
        return self._record_submit_uncertain(rec, recovering=False)

    def _record_submit_uncertain(self, rec, *, recovering: bool) -> LedgerWriteResult:
        rec = _coerce_uncertain_record(rec, now_us=int(self._now_us()))
        attempt_id = _require_strict_bt_id(rec.audit_attempt_id, "audit_attempt_id")
        canon_book, _bt_book = _normalize_bt_book(rec.bookmaker)
        phase = str(_unwrap_enum(rec.phase) or "").strip().upper()
        if phase not in ("LEG1", "LEG2"):
            raise PilotLedgerError("invalid_phase", f"phase must be LEG1 or LEG2, got {rec.phase!r}")
        if phase == "LEG1" and rec.leg1_op_id:
            raise PilotLedgerError("invalid_phase_bookmaker", "Invalid first leg")
        step = f"{phase.lower()}_submit_uncertain"
        if not permits_leg(canon_book, first=phase == "LEG1") and not self._recorded(attempt_id, step):
            # Only recover_submit may account for a pending pre-crash dispatch claim.
            if (not recovering or canon_book not in STORNO_MATRIX
                    or (phase == "LEG1" and not get_storno_rule(canon_book).is_verified_online_cancellable)):
                raise PilotLedgerError("invalid_phase_bookmaker", "Invalid submit role")
        if rec.leg1_op_id is not None:
            _bt_cmd.check_id(rec.leg1_op_id)
            self._validate_parent(rec.leg1_op_id, canon_book, attempt_id, step=step, recovering=recovering)
        stake_cents = _require_pos_cents(rec.stake_cents, "stake_cents")
        effective_us = _require_us(rec.effective_us, "effective_us")
        reason = _safe_bt_text(rec.reason, fallback=f"pilot_{phase.lower()}_submit_uncertain", max_len=256)
        account_id = self.resolve_account_id(canon_book)

        ev_ref = _require_strict_bt_id(f"pilot:{attempt_id}:{phase.lower()}:uncertain", "evidence_reference")
        evidence = {"type": "operator_attestation", "reference": ev_ref, "at_us": effective_us}

        details: dict[str, Any] = {
            "reason": reason,
            "effective_us": effective_us,
            "attempted_minor": stake_cents,
            "evidence": evidence,
        }
        observed: dict[str, Any] = {}
        if rec.exposure_upper_cents is not None:
            details["upper_minor"] = _require_pos_cents(rec.exposure_upper_cents, "exposure_upper_cents")
        if rec.observed_cents is not None:
            observed["accepted_minor"] = _require_pos_cents(rec.observed_cents, "observed_cents")
        if rec.observed_ticket_id:
            observed["external_id"] = _require_strict_bt_id(rec.observed_ticket_id, "observed_ticket_id")
        if rec.observed_odds is not None:
            observed["accepted_odds"] = canonical_bt_odds(rec.observed_odds)
        if rec.submitted_us is not None:
            observed["submitted_us"] = _require_us(rec.submitted_us, "submitted_us")
        if observed:
            details["observed"] = observed

        snapshot = _build_snapshot(
            sport=rec.sport,
            home=rec.home,
            away=rec.away,
            canonical_market=rec.canonical_market,
            start=rec.start,
            competition=rec.competition,
            event_id=rec.event_id,
        )
        native = _build_native(
            bookmaker_canon=canon_book,
            outcome=rec.outcome,
            description=rec.description or f"{rec.home} - {rec.away}: {rec.outcome}",
            audit_attempt_id=attempt_id,
            unverified_pilot_override=bool(rec.unverified_pilot_override),
            source=rec.source,
            fixture=rec.fixture,
            market_id=rec.market_id,
            selection_id=rec.selection_id,
            market_name=rec.market_name,
            selection_name=rec.selection_name,
            event_name=rec.event_name or (f"{rec.home} - {rec.away}" if rec.home and rec.away else None),
            extra_tag=f"{phase.lower()}|uncertain",
        )
        cmd_data: dict[str, Any] = {
            "account": account_id,
            "snapshot": snapshot,
            "native": native,
            "submission": "unknown",
            "details": details,
        }
        if rec.leg1_op_id is not None:
            cmd_data["parent"] = rec.leg1_op_id

        semantic = {
            "action": "record_external",
            "account": account_id,
            "submission": "unknown",
            "evidence_ref": ev_ref,
            "reason": reason,
            "effective_us": effective_us,
            "upper_minor": rec.exposure_upper_cents,
            "observed_cents": rec.observed_cents,
            "attempted_minor": stake_cents,
        }
        reply = self._replay_or_apply(
            request_id=deterministic_pilot_uuid4(attempt_id, step),
            action="record_external",
            data=cmd_data,
            semantic_key=semantic,
            account_id=account_id,
        )
        detail = reply["detail"]
        op_id = str(detail["op"])
        bt_ticket_id = str(detail["ticket"])

        with self._ledger.locked() as db:
            rrow = db.execute(
                "SELECT id FROM reviews WHERE ticket=? AND reason='unknown' AND resolved_seq IS NULL ORDER BY opened_seq DESC LIMIT 1",
                (bt_ticket_id,),
            ).fetchone()
            review_id = str(rrow["id"]) if rrow is not None else None

        meta_reply = self._append_pilot_event(
            request_id=deterministic_pilot_uuid4(attempt_id, f"{phase.lower()}_uncertain_meta"),
            event_kind="pilot_submit_uncertain",
            event_data={
                "transition": "AMBIGUOUS_SUBMIT",
                "audit_attempt_id": attempt_id,
                "phase": phase,
                "bookmaker": canon_book,
                "stake_cents": stake_cents,
                "reason": reason,
                "unverified_pilot_override": bool(rec.unverified_pilot_override),
            },
            op_id=op_id,
            ticket_id=bt_ticket_id,
            account_id=account_id,
            effective_us=effective_us,
            evidence=evidence,
        )
        return LedgerWriteResult(
            op_id=op_id,
            ticket_id=bt_ticket_id,
            account_id=account_id,
            seq=detail.get("seq"),
            state=meta_reply.get("state") or reply.get("state"),
            duplicate=bool(reply.get("duplicate")) and bool(meta_reply.get("duplicate")),
            status="submit_uncertain",
            external_ticket_id=observed.get("external_id"),
            review_id=review_id,
            leg1_op_id=rec.leg1_op_id or (op_id if phase == "LEG1" else None),
            meta_seq=meta_reply.get("seq"),
        )

    def record_needs_manual(self, req: PilotManualRequired | Mapping[str, Any]) -> LedgerWriteResult:
        """Flag an already-accepted Leg 1 as `recovery_required` (`NEEDS_MANUAL`) without altering open exposure."""
        req = _coerce_manual_required(req, now_us=int(self._now_us()))
        attempt_id = _require_strict_bt_id(req.audit_attempt_id, "audit_attempt_id")
        _bt_cmd.check_id(req.leg1_op_id)
        _bt_cmd.check_id(req.leg1_bt_ticket_id)
        leg1_ext_id = _require_strict_bt_id(req.leg1_ticket_id, "leg1_ticket_id")
        canon_book, bt_book = _normalize_bt_book(req.bookmaker)
        if not permits_leg(canon_book, first=True) and not self._recorded(
                attempt_id, "leg1_placed", ticket_id=req.leg1_bt_ticket_id):
            raise PilotLedgerError("invalid_leg1_bookmaker", "Invalid first leg")
        effective_us = _require_us(req.effective_us, "effective_us")
        due_us = _require_us(req.storno_deadline_us, "storno_deadline_us") if req.storno_deadline_us is not None else None
        status_tag = _safe_bt_text(req.status, fallback="NEEDS_MANUAL", max_len=64)
        reason = _safe_bt_text(req.reason, fallback="storno_failed_needs_manual", max_len=320)
        if req.leg2_op_id is not None:
            _bt_cmd.check_id(req.leg2_op_id)
        if req.leg2_bt_ticket_id is not None:
            _bt_cmd.check_id(req.leg2_bt_ticket_id)

        with self._ledger.locked() as db:
            trow = db.execute(
                """SELECT t.id, t.op, t.account, t.submission, t.external_id, t.accepted_minor,
                          o.closed_us, o.state AS op_state, a.book AS account_book
                   FROM tickets t
                   JOIN operations o ON o.id = t.op
                   JOIN accounts a ON a.id = t.account
                   WHERE t.id=?""",
                (req.leg1_bt_ticket_id,),
            ).fetchone()
            if trow is None or trow["op"] != req.leg1_op_id:
                raise PilotLedgerError("not_found", "Leg 1 ticket/operation not found", status=404)
            if trow["account_book"] != bt_book:
                raise PilotLedgerError(
                    "bookmaker_mismatch",
                    f"Leg 1 account book is {trow['account_book']!r}, request has {bt_book!r}",
                    status=409,
                )
            if trow["submission"] != "accepted":
                raise PilotLedgerError(
                    "invalid_ticket_state",
                    f"Leg 1 ticket submission is {trow['submission']!r}, expected 'accepted'",
                    status=409,
                )
            if trow["external_id"] != leg1_ext_id:
                raise PilotLedgerError(
                    "ticket_mismatch",
                    f"Leg 1 external_id mismatch: ledger has {trow['external_id']!r}, request has {leg1_ext_id!r}",
                    status=409,
                )
            if trow["closed_us"] is not None or trow["op_state"] in ("fully_refunded", "fully_settled", "closed"):
                raise PilotLedgerError(
                    "operation_already_resolved",
                    f"Leg 1 operation {req.leg1_op_id} is already {trow['op_state']!r}/closed",
                    status=409,
                )
            open_cost = int(
                db.execute(
                    "SELECT COALESCE(SUM(open_cost), 0) FROM entries WHERE ticket=?",
                    (req.leg1_bt_ticket_id,),
                ).fetchone()[0]
            )
            if open_cost <= 0:
                raise PilotLedgerError(
                    "operation_already_resolved",
                    f"Leg 1 ticket {req.leg1_bt_ticket_id} has zero open exposure",
                    status=409,
                )
            account_id = str(trow["account"])

        ev_ref = _require_strict_bt_id(f"pilot:{attempt_id}:needs_manual:{leg1_ext_id}", "evidence_reference")
        evidence = {"type": "operator_attestation", "reference": ev_ref, "at_us": effective_us}
        event_data: dict[str, Any] = {
            "audit_attempt_id": attempt_id,
            "bookmaker": canon_book,
            "external_id": leg1_ext_id,
            "pilot_status": status_tag,
            "reason": reason,
            "remaining_storno_sec": req.remaining_storno_sec,
            "storno_deadline_us": due_us,
            "leg2_op_id": req.leg2_op_id,
            "leg2_bt_ticket_id": req.leg2_bt_ticket_id,
            "unverified_pilot_override": bool(req.unverified_pilot_override),
        }
        reply = self._append_pilot_event(
            request_id=deterministic_pilot_uuid4(attempt_id, f"needs_manual:{status_tag}"),
            event_kind="pilot_needs_manual",
            event_data=event_data,
            op_id=req.leg1_op_id,
            ticket_id=req.leg1_bt_ticket_id,
            account_id=account_id,
            effective_us=effective_us,
            evidence=evidence,
            review_reason="recovery_required",
            review_due_us=due_us,
        )
        return LedgerWriteResult(
            op_id=req.leg1_op_id,
            ticket_id=req.leg1_bt_ticket_id,
            account_id=account_id,
            seq=reply.get("seq"),
            state=reply.get("state"),
            duplicate=bool(reply.get("duplicate")),
            status="needs_manual",
            external_ticket_id=leg1_ext_id,
            review_id=reply.get("review_id"),
            leg1_op_id=req.leg1_op_id,
            leg1_bt_ticket_id=req.leg1_bt_ticket_id,
            meta_seq=reply.get("seq"),
        )

    def record_leg2_unhedged(
        self,
        fill_or_mapping: PilotLeg2Unhedged | PilotLegFill | Mapping[str, Any],
        *,
        leg1_op_id: str | None = None,
        reason: str | None = None,
    ) -> LedgerWriteResult:
        """Record an accepted/capped NikeSK Leg 2 that left the arb unhedged (`recovery_required`).

        Ensures real NikeSK spend is recorded in BetTracker v2 via stock
        `record_external(submission='accepted', parent=leg1_op_id)` and immediately
        opens a `recovery_required` review (`pilot_leg2_unhedged` audit event) so
        Action Center surfaces both legs and attribution blocks premature P/L.
        """
        rec = _coerce_leg2_unhedged(
            fill_or_mapping,
            now_us=int(self._now_us()),
            leg1_op_id=leg1_op_id,
            reason=reason,
        )
        attempt_id = _require_strict_bt_id(rec.audit_attempt_id, "audit_attempt_id")
        _bt_cmd.check_id(rec.leg1_op_id)
        canon_book, _bt_book = _normalize_bt_book(rec.bookmaker)
        leg2_ext_id = _require_strict_bt_id(rec.ticket_id, "ticket_id")
        leg2_stake = _require_pos_cents(rec.stake_cents, "stake_cents")
        leg2_odds_str = canonical_bt_odds(rec.odds)
        accepted_us = _require_us(rec.accepted_us, "accepted_us")
        submitted_us = _require_us(rec.submitted_us, "submitted_us") if rec.submitted_us is not None else accepted_us
        if submitted_us > accepted_us:
            raise PilotLedgerError("invalid_timestamp", "submitted_us must be <= accepted_us")
        due_us = _require_us(rec.storno_deadline_us, "storno_deadline_us") if rec.storno_deadline_us is not None else None
        ev_type = _normalize_evidence_type(rec.evidence_type, require_strong=True)
        ev_ref = _require_strict_bt_id(
            rec.evidence_reference or f"pilot:{attempt_id}:leg2_unhedged:{leg2_ext_id}",
            "evidence_reference",
        )
        safe_reason = _safe_bt_text(rec.reason, fallback="leg2_unhedged_manual_required", max_len=320)

        self._validate_parent(rec.leg1_op_id, canon_book, attempt_id, step="leg2_unhedged")

        account_id = self.resolve_account_id(canon_book)
        evidence: dict[str, Any] = {"type": ev_type, "reference": ev_ref, "at_us": accepted_us}
        if rec.evidence_sha256 is not None:
            if not isinstance(rec.evidence_sha256, str) or not _SHA256_RE.fullmatch(rec.evidence_sha256):
                raise PilotLedgerError("invalid_sha256", "evidence_sha256 must be 64 lowercase hex chars")
            evidence["sha256"] = rec.evidence_sha256

        snapshot = _build_snapshot(
            sport=rec.sport,
            home=rec.home,
            away=rec.away,
            canonical_market=rec.canonical_market,
            start=rec.start,
            competition=rec.competition,
            event_id=rec.event_id,
        )
        native = _build_native(
            bookmaker_canon=canon_book,
            outcome=rec.outcome,
            description=rec.description or f"{rec.home} - {rec.away}: {rec.outcome}",
            audit_attempt_id=attempt_id,
            unverified_pilot_override=bool(rec.unverified_pilot_override),
            source=rec.source,
            fixture=rec.fixture,
            market_id=rec.market_id,
            selection_id=rec.selection_id,
            market_name=rec.market_name,
            selection_name=rec.selection_name,
            event_name=rec.event_name or (f"{rec.home} - {rec.away}" if rec.home and rec.away else None),
            extra_tag="leg2|unhedged|capped" if rec.capped else "leg2|unhedged",
        )
        cmd_data: dict[str, Any] = {
            "account": account_id,
            "parent": rec.leg1_op_id,
            "snapshot": snapshot,
            "native": native,
            "submission": "accepted",
            "details": {
                "external_id": leg2_ext_id,
                "accepted_minor": leg2_stake,
                "accepted_odds": leg2_odds_str,
                "accepted_us": accepted_us,
                "submitted_us": submitted_us,
                "evidence": evidence,
            },
        }
        semantic = {
            "action": "record_external",
            "account": account_id,
            "submission": "accepted",
            "evidence_ref": ev_ref,
            "external_id": leg2_ext_id,
            "accepted_minor": leg2_stake,
            "accepted_odds": leg2_odds_str,
            "accepted_us": accepted_us,
        }
        reply = self._replay_or_apply(
            request_id=deterministic_pilot_uuid4(attempt_id, "leg2_unhedged"),
            action="record_external",
            data=cmd_data,
            semantic_key=semantic,
            account_id=account_id,
        )
        detail = reply["detail"]
        leg2_op_id = str(detail["op"])
        leg2_bt_ticket_id = str(detail["ticket"])

        meta_reply = self._append_pilot_event(
            request_id=deterministic_pilot_uuid4(attempt_id, "leg2_unhedged_meta"),
            event_kind="pilot_leg2_unhedged",
            event_data={
                "phase": "LEG2",
                "audit_attempt_id": attempt_id,
                "leg1_op_id": rec.leg1_op_id,
                "bookmaker": canon_book,
                "external_id": leg2_ext_id,
                "stake_cents": leg2_stake,
                "odds": leg2_odds_str,
                "capped": bool(rec.capped),
                "transition": "PARTIAL_ACCEPT" if rec.capped else "UNHEDGED",
                "unverified_pilot_override": bool(rec.unverified_pilot_override),
                "reason": safe_reason,
                "storno_deadline_us": due_us,
            },
            op_id=leg2_op_id,
            ticket_id=leg2_bt_ticket_id,
            account_id=account_id,
            effective_us=accepted_us,
            evidence=evidence,
            review_reason="recovery_required",
            review_due_us=due_us,
        )
        return LedgerWriteResult(
            op_id=leg2_op_id,
            ticket_id=leg2_bt_ticket_id,
            account_id=account_id,
            seq=detail.get("seq"),
            state=meta_reply.get("state") or reply.get("state"),
            duplicate=bool(reply.get("duplicate")) and bool(meta_reply.get("duplicate")),
            status="leg2_unhedged",
            external_ticket_id=leg2_ext_id,
            review_id=meta_reply.get("review_id"),
            leg1_op_id=rec.leg1_op_id,
            meta_seq=meta_reply.get("seq"),
        )
