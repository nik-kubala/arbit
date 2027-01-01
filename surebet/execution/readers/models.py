"""Strictly read-only Phase B browser inspection models, parsers, dual-proof schema, and locks.

Pure Python stdlib + ``surebet.execution`` frozen core types only.
ZERO browser mutation, ZERO submission capability, ZERO float odds drift, ZERO secret leakage.
"""
from __future__ import annotations

import math
import os
import re
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import asdict, dataclass, field, is_dataclass
from decimal import Decimal
from enum import Enum
from fractions import Fraction
from html.parser import HTMLParser
from typing import Any, Optional

from ..adapter import (
    DualProofCancellationEvidence,
    ExecutionSafetyError,
    PrepareLegResult,
    PrepareStatus,
    TicketStatus,
    TicketStatusResult,
    coerce_exact_odds,
)
from ..journal import (
    BalanceDeltaInsufficientError,
    ExecutionError,
    LiveExecutionForbiddenError,
    StornoConfirmationError,
)
from ..state_machine import (
    CreditFinality,
    PENDING_CREDIT_STATUSES,
    REFUND_SCHEMA,
    REVERSED_CREDIT_STATUSES,
    credit_finality,
    validate_refund_finality,
    BalanceDeltaObservation,
    CancellationProof,
    LedgerRefundConfirmation,
    PHASE_B_LIVE_EXECUTION_ENV,
    ProviderOutcomeProof,
    _ImplicitProofLabel,
    assert_offline_only,
)
from ..storno import (
    StornoRule,
    canonical_bookmaker,
    get_storno_rule,
)

PHASE_B_READONLY_ONLY_ENV: str = "PHASE_B_READONLY_ONLY"

ALL_READONLY_BOOKMAKERS: tuple[str, ...] = (
    "FortunaSK",
    "NikeSK",
    "Tipos",
    "Synottip",
    "TipsportSK",
    "Stake",
    "MonacoBetSK",
)

SELECTOR_STATUS_VERIFIED_R18: str = "verified_r18"
SELECTOR_STATUS_PROVISIONAL_PILOT: str = "provisional_pilot"


class ReadOnlyLockViolationError(ExecutionSafetyError):
    """Raised when Phase B read-only pilot master locks are missing or violated."""


class ReadOnlyProxyConfigError(ExecutionSafetyError):
    """Raised when fail-closed proxy configuration or preflight verification fails."""


class TicketReadStatus(str, Enum):
    """Normalized read-only ticket lifecycle status observed in bookmaker DOM."""

    OPEN = "open"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    VOID = "void"
    SETTLED = "settled"
    UNKNOWN = "unknown"


class AccessGateKind(str, Enum):
    """Fail-closed access gate / WAF / frame-safety classification."""

    NONE = "none"
    CLOUDFLARE_WAF = "cloudflare_waf"
    CAPTCHA = "captcha"
    LOGIN_REQUIRED = "login_required"
    MAINTENANCE = "maintenance"
    GEO_BLOCK = "geo_block"
    HTTP_REDIRECT_302 = "http_redirect_302"
    HTTP_403_FORBIDDEN = "http_403_forbidden"
    HTTP_401_UNAUTHORIZED = "http_401_unauthorized"
    HTTP_407_PROXY_AUTH = "http_407_proxy_auth"
    HTTP_429_RATE_LIMIT = "http_429_rate_limit"
    FRAME_AMBIGUOUS = "frame_ambiguous"
    FRAME_MISSING = "frame_missing"
    UNEXPECTED_HTML = "unexpected_html"


@dataclass(frozen=True)
class AccessGateSignals:
    """Disaggregated read-only access-gate signals (R14 SYNOTtip pattern).

    Reports ``has_login_input`` separately from genuine blocking gates
    (``has_captcha``, ``has_challenge``, ``has_maintenance``, ``has_geo_block``,
    ``login_wall_blocking_content``) so public sportsbook pages with a site-header
    login form pass cleanly into read-only inspection while real blockers fail closed.
    """

    has_login_input: bool = False
    has_captcha: bool = False
    has_challenge: bool = False
    has_maintenance: bool = False
    has_geo_block: bool = False
    login_wall_blocking_content: bool = False

    def __post_init__(self) -> None:
        if type(self.has_login_input) is not bool:
            raise TypeError("AccessGateSignals.has_login_input must be a bool")
        if type(self.has_captcha) is not bool:
            raise TypeError("AccessGateSignals.has_captcha must be a bool")
        if type(self.has_challenge) is not bool:
            raise TypeError("AccessGateSignals.has_challenge must be a bool")
        if type(self.has_maintenance) is not bool:
            raise TypeError("AccessGateSignals.has_maintenance must be a bool")
        if type(self.has_geo_block) is not bool:
            raise TypeError("AccessGateSignals.has_geo_block must be a bool")
        if type(self.login_wall_blocking_content) is not bool:
            raise TypeError("AccessGateSignals.login_wall_blocking_content must be a bool")

    @property
    def has_blocking_signal(self) -> bool:
        return (
            self.has_captcha
            or self.has_challenge
            or self.has_maintenance
            or self.has_geo_block
            or self.login_wall_blocking_content
        )


@dataclass(frozen=True)
class AccessGateVerdict:
    """Fail-closed verdict indicating whether read-only inspection must stop immediately."""

    blocked: bool
    kind: AccessGateKind = AccessGateKind.NONE
    reason: str = ""
    http_status: Optional[int] = None
    url: Optional[str] = None
    header_hints: dict[str, str] = field(default_factory=dict)
    observed_at: float = 0.0
    signals: AccessGateSignals = field(default_factory=AccessGateSignals)

    def __post_init__(self) -> None:
        if type(self.blocked) is not bool:
            raise TypeError("AccessGateVerdict.blocked must be a bool")
        if not isinstance(self.kind, AccessGateKind):
            raise TypeError("AccessGateVerdict.kind must be an AccessGateKind")
        if self.http_status is not None and (
            isinstance(self.http_status, bool) or not isinstance(self.http_status, int)
        ):
            raise TypeError("AccessGateVerdict.http_status must be an int or None")
        if not _is_finite_number(self.observed_at):
            raise ValueError("AccessGateVerdict.observed_at must be a finite number")
        if not isinstance(self.signals, AccessGateSignals):
            raise TypeError("AccessGateVerdict.signals must be an AccessGateSignals")

    @classmethod
    def clear(
        cls,
        *,
        url: Optional[str] = None,
        http_status: Optional[int] = None,
        header_hints: Optional[dict[str, str]] = None,
        observed_at: float = 0.0,
        signals: Optional[AccessGateSignals] = None,
    ) -> AccessGateVerdict:
        return cls(
            blocked=False,
            kind=AccessGateKind.NONE,
            reason="ok",
            http_status=http_status,
            url=url,
            header_hints=dict(header_hints) if header_hints else {},
            observed_at=observed_at,
            signals=signals if signals is not None else AccessGateSignals(),
        )

    def raise_if_blocked(self) -> None:
        if self.blocked:
            raise AccessGateBlockedError(self)


class AccessGateBlockedError(ExecutionSafetyError):
    """Optional fail-closed helper error carrying the blocking ``AccessGateVerdict``."""

    def __init__(self, verdict: AccessGateVerdict, message: Optional[str] = None) -> None:
        if not isinstance(verdict, AccessGateVerdict):
            raise TypeError("verdict must be an AccessGateVerdict")
        self.verdict = verdict
        detail = message or f"Access gate blocked ({verdict.kind.value}): {verdict.reason}"
        super().__init__(detail)


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def _require_optional_strict_int(value: Any, name: str, *, allow_zero: bool = True) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int or None (no bool/float), got {type(value).__name__}")
    if allow_zero:
        if value < 0:
            raise ValueError(f"{name} must be >= 0, got {value}")
    else:
        if value <= 0:
            raise ValueError(f"{name} must be > 0, got {value}")
    return value


def assert_readonly_pilot_locks(env: Optional[Mapping[str, str]] = None) -> None:
    """Enforce Phase B read-only pilot master locks fail-closed.

    Requires BOTH:
    1. ``PHASE_B_LIVE_EXECUTION`` is unset or explicitly ``"0"`` (NEVER ``"1"``/truthy/invalid).
    2. ``PHASE_B_READONLY_ONLY`` is explicitly ``"1"``.
    """
    environ: Mapping[str, str] = os.environ if env is None else env
    raw_live = environ.get(PHASE_B_LIVE_EXECUTION_ENV)
    if raw_live is not None:
        if not isinstance(raw_live, str) or raw_live.strip() != "0":
            raise ReadOnlyLockViolationError(
                f"Read-only pilot lock violated: {PHASE_B_LIVE_EXECUTION_ENV} must be '0' or unset, "
                f"got {raw_live!r}"
            )
    try:
        assert_offline_only(env=environ)
    except LiveExecutionForbiddenError as exc:
        raise ReadOnlyLockViolationError(str(exc)) from exc

    raw_ro = environ.get(PHASE_B_READONLY_ONLY_ENV)
    if not isinstance(raw_ro, str) or raw_ro.strip() != "1":
        raise ReadOnlyLockViolationError(
            f"Read-only pilot lock violated: {PHASE_B_READONLY_ONLY_ENV} must be '1', "
            f"got {raw_ro!r}"
        )


def get_storno_capability(bookmaker: str) -> StornoRule:
    """Return the canonical R16 ``StornoRule`` capability from ``surebet.execution.storno``."""
    return get_storno_rule(bookmaker)


def build_storno_policy_summary(bookmaker: str) -> tuple[bool, str]:
    """Return ``(online_storno_supported, policy_note)`` cross-checked against R16 storno matrix."""
    canonical = canonical_bookmaker(bookmaker)
    rule = get_storno_rule(canonical)
    supported = rule.is_verified_online_cancellable
    if rule.phone_only:
        note = (
            f"phone_only: {canonical} online storno unavailable (rank {rule.rank}); "
            f"{rule.conditions}"
        )
    elif rule.jurisdiction_blocked:
        note = (
            f"jurisdiction_blocked: {canonical} online storno unavailable (rank {rule.rank}); "
            f"{rule.conditions}"
        )
    elif supported and rule.online_conditional:
        min_s = rule.min_window_seconds if rule.min_window_seconds is not None else 30
        note = (
            f"conditional_online_storno: {canonical} verified conditional online storno "
            f"(min_window={min_s}s, rank {rule.rank}); {rule.conditions}"
        )
    elif supported:
        win_s = rule.window_seconds if rule.window_seconds is not None else 0
        note = (
            f"verified_online_storno: {canonical} online storno supported "
            f"(window={win_s}s, rank {rule.rank}); {rule.conditions}"
        )
    else:
        note = f"unverified_storno: {canonical} online storno unverified (rank {rule.rank})"
    return supported, note


# ---------------------------------------------------------------------------
# Exact integer-cent, Decimal odds, stake-cap, countdown, and status parsers
# ---------------------------------------------------------------------------

_NBSP_RE = re.compile(r"[\u00a0\u202f\u2009]")
_AMOUNT_TOKEN_RE = re.compile(
    r"(?:€|EUR)\s*([0-9]{1,3}(?:[ .][0-9]{3})*(?:[.,][0-9]{1,2})?|[0-9]+(?:[.,][0-9]{1,2})?)"
    r"|([0-9]{1,3}(?:[ .][0-9]{3})*(?:[.,][0-9]{1,2})?|[0-9]+(?:[.,][0-9]{1,2})?)\s*(?:€|EUR)\b",
    re.IGNORECASE,
)
_PLAIN_AMOUNT_RE = re.compile(
    r"(?<![0-9.,])([0-9]{1,3}(?:[ .][0-9]{3})*(?:[.,][0-9]{1,2})?|[0-9]+(?:[.,][0-9]{1,2})?)(?![0-9.,])"
)
_ARROW_CAP_RE = re.compile(
    r"(?:(?:€|EUR)\s*)?([0-9]+(?:[ .][0-9]{3})*(?:[.,][0-9]{1,2})?)\s*(?:€|EUR)?\s*"
    r"(?:->|→|⇒|=>|➔|➜|➡)\s*"
    r"(?:(?:€|EUR)\s*)?([0-9]+(?:[ .][0-9]{3})*(?:[.,][0-9]{1,2})?)\s*(?:€|EUR)?",
    re.IGNORECASE,
)
_FROM_TO_CAP_RE = re.compile(
    r"(?:\bz\b|\bfrom\b)\s*(?:(?:€|EUR)\s*)?([0-9]+(?:[ .][0-9]{3})*(?:[.,][0-9]{1,2})?)\s*(?:€|EUR)?\s*"
    r"(?:\bna\b|\bto\b)\s*(?:(?:€|EUR)\s*)?([0-9]+(?:[ .][0-9]{3})*(?:[.,][0-9]{1,2})?)\s*(?:€|EUR)?",
    re.IGNORECASE,
)
_CAP_KEYWORDS_RE = re.compile(
    r"(?:"
    r"max(?:im[aá]ln[aáyeéy]?|\.)?\s*(?:vklad|st[aá]vk[aey]|stake|bet|limit|povolen[aáey])"
    r"|vklad\s*(?:znížen[ýy]|znizen[ýy]|obmedzen[ýy]|upraven[ýy]|limit)"
    r"|limit\s*(?:vkladu|st[aá]vky|stake)"
    r"|povolen[ýy]\s*vklad"
    r"|akceptovan[ýy]\s*vklad"
    r"|stake\s*(?:cap|limit|reduced|exceeded)"
    r"|offered\s*(?:max\s*)?stake"
    r"|maximum\s*(?:stake|bet|allowed)"
    r")",
    re.IGNORECASE,
)
_ODDS_EXTRACT_RE = re.compile(r"(?<![0-9.,])([0-9]+[.,][0-9]{1,4})(?![0-9.,])")
_HMS_RE = re.compile(r"\b([0-9]{1,2}):([0-5][0-9]):([0-5][0-9])\b")
_MS_RE = re.compile(r"\b([0-9]{1,3}):([0-5][0-9])\b")
_MIN_SEC_RE = re.compile(
    r"\b([0-9]{1,3})\s*(?:min(?:ut[ay]?|út[ay]?)?\.?|m)\s*([0-9]{1,2})\s*(?:sek(?:und[ay]?|únd)?\.?|sec(?:onds?)?\.?|s)\b",
    re.IGNORECASE,
)
_MIN_ONLY_RE = re.compile(
    r"\b([0-9]{1,3})\s*(?:min(?:ut[ay]?|út[ay]?)?\.?|m)\b",
    re.IGNORECASE,
)
_SEC_ONLY_RE = re.compile(
    r"\b([0-9]{1,4})\s*(?:sek(?:und[ay]?|únd)?\.?|sec(?:onds?)?\.?|s)\b",
    re.IGNORECASE,
)


def _normalize_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", _NBSP_RE.sub(" ", text)).strip()


def _raw_number_token_to_cents(token: str) -> Optional[int]:
    """Convert a cleaned numeric token (European or US separators) to exact integer cents."""
    s = _NBSP_RE.sub(" ", token).strip()
    if not s:
        return None
    s = s.replace(" ", "")
    if not s:
        return None

    # Handle thousands vs decimal separators unambiguously:
    # e.g. "1.250,50" -> thousands '.', decimal ','
    # e.g. "1,250.50" -> thousands ',', decimal '.'
    # e.g. "4,00" -> decimal ','
    # e.g. "4.00" -> decimal '.'
    # e.g. "1.250" -> thousands '.' (3 trailing digits)
    if "." in s and "," in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        parts = s.split(",")
        if len(parts) == 2 and len(parts[1]) in (1, 2):
            s = parts[0] + "." + parts[1]
        elif (
            parts[0]
            and parts[0] != "0"
            and not parts[0].startswith("0")
            and len(parts[0]) <= 3
            and all(len(p) == 3 for p in parts[1:])
        ):
            s = "".join(parts)
        else:
            return None
    elif "." in s:
        parts = s.split(".")
        if len(parts) == 2 and len(parts[1]) in (1, 2):
            pass
        elif (
            parts[0]
            and parts[0] != "0"
            and not parts[0].startswith("0")
            and len(parts[0]) <= 3
            and all(len(p) == 3 for p in parts[1:])
        ):
            s = "".join(parts)
        else:
            return None

    if not re.fullmatch(r"[0-9]+(?:\.[0-9]{1,2})?", s):
        return None
    if "." in s:
        whole_s, frac_s = s.split(".", 1)
        frac_s = (frac_s + "00")[:2]
        return int(whole_s) * 100 + int(frac_s)
    return int(s) * 100


def parse_eur_cents(text: Optional[str]) -> Optional[int]:
    """Parse a European or US EUR amount string into exact integer cents (no float)."""
    if text is None or not isinstance(text, str):
        return None
    cleaned = _normalize_whitespace(text)
    if not cleaned:
        return None
    # Reject explicit negative values for stakes/payouts.
    if re.search(r"(?:^|[\s:(])-[0-9]", cleaned):
        return None
    m = _AMOUNT_TOKEN_RE.search(cleaned)
    if m:
        token = m.group(1) or m.group(2)
        if token is not None:
            return _raw_number_token_to_cents(token)
    m2 = _PLAIN_AMOUNT_RE.search(cleaned)
    if m2:
        return _raw_number_token_to_cents(m2.group(1))
    return None


def parse_odds_decimal(value: Any) -> Optional[Decimal]:
    """Parse decimal odds > 1 as exact ``Decimal``. Raw ``float`` is strictly forbidden."""
    if value is None:
        return None
    if isinstance(value, float):
        raise TypeError("odds must not be a raw float (use Decimal, Fraction, int, or str)")
    if isinstance(value, bool):
        raise TypeError("odds must not be a bool")
    if isinstance(value, (Decimal, Fraction, int)):
        try:
            return coerce_exact_odds(value, "odds")
        except ValueError:
            return None
    if not isinstance(value, str):
        return None
    cleaned = _normalize_whitespace(value)
    if not cleaned:
        return None
    # Try direct exact parse first, then extract decimal token (e.g. '@ 2,15' or 'Kurz: 1.95').
    direct = cleaned.lstrip("@").strip()
    try:
        return coerce_exact_odds(direct, "odds")
    except (ValueError, TypeError):
        pass
    m = _ODDS_EXTRACT_RE.search(cleaned)
    if not m:
        return None
    try:
        return coerce_exact_odds(m.group(1), "odds")
    except (ValueError, TypeError):
        return None


def parse_countdown_seconds(text: Optional[str]) -> Optional[int]:
    """Parse storno countdown formats ('09:45', '00:52', '45 s', '5 min 12 s', '30s') to exact int seconds."""
    if text is None or not isinstance(text, str):
        return None
    cleaned = _normalize_whitespace(text)
    if not cleaned:
        return None
    if re.search(r"(?:^|[\s(])-[0-9]", cleaned):
        return None

    m_hms = _HMS_RE.search(cleaned)
    if m_hms:
        return int(m_hms.group(1)) * 3600 + int(m_hms.group(2)) * 60 + int(m_hms.group(3))

    m_ms = _MS_RE.search(cleaned)
    if m_ms:
        return int(m_ms.group(1)) * 60 + int(m_ms.group(2))

    m_min_sec = _MIN_SEC_RE.search(cleaned)
    if m_min_sec:
        return int(m_min_sec.group(1)) * 60 + int(m_min_sec.group(2))

    m_min = _MIN_ONLY_RE.search(cleaned)
    if m_min:
        return int(m_min.group(1)) * 60

    m_sec = _SEC_ONLY_RE.search(cleaned)
    if m_sec:
        return int(m_sec.group(1))

    return None


_STORNO_NON_CANCEL_RE = re.compile(
    r"(?:"
    r"mo[zž]n[eéaá]?\s+storno"
    r"|storno\s+(?:do|je|mo[zž]n|dostupn|aktiv|okno|window|vypnut|nepodpor)"
    r"|bez\s+storn[aey]"
    r"|dostupn[eéaá]?\s+storno"
    r"|online\s+storno"
    r")",
    re.IGNORECASE,
)
_CANCELLED_STRICT_RE = re.compile(
    r"(?:\b(?:cancelled|canceled)\b|\bstornovan\w*|\bzru[sš]en\w*)",
    re.IGNORECASE,
)
_SETTLED_WORD_RE = re.compile(
    r"(?:\b(?:settled|won|lost|paid|cashed\s+out)\b|\bvyhodnoten\w*|\bvyhran\w*|\bprehran\w*|\bvyplaten\w*)",
    re.IGNORECASE,
)
_OPEN_WORD_RE = re.compile(
    r"(?:\b(?:open|active|pending|v\s+hre)\b|\bnevyhodnot\w*|\botvoren\w*|\bakt[ií]vn\w*|\b[cč]ak[aá]\w*)",
    re.IGNORECASE,
)
_ACCEPTED_WORD_RE = re.compile(
    r"(?:\b(?:accepted|confirmed|placed)\b|\bprijat\w*|\bpotvrden\w*)",
    re.IGNORECASE,
)
_REJECTED_WORD_RE = re.compile(
    r"(?:\b(?:rejected|declined)\b|\bzamietnut\w*|\bodmietnut\w*|\bneprijat\w*)",
    re.IGNORECASE,
)
_VOID_WORD_RE = re.compile(
    r"(?:\bvoid\b|\bneplatn\w*|\banulovan\w*|\bvr[aá]ten\w*)",
    re.IGNORECASE,
)


def parse_ticket_status(text: Optional[str]) -> TicketReadStatus:
    """Normalize Slovak/English DOM ticket status labels into ``TicketReadStatus`` (fail-closed UNKNOWN)."""
    if not isinstance(text, str) or not text.strip():
        return TicketReadStatus.UNKNOWN
    low = _normalize_whitespace(text).lower()

    # 1. Explicit cancellation status (never confuse "možné storno" / "storno do 60s" / "bez storna").
    if _CANCELLED_STRICT_RE.search(low):
        return TicketReadStatus.CANCELLED
    if low == "storno":
        return TicketReadStatus.CANCELLED
    stripped_storno = _STORNO_NON_CANCEL_RE.sub(" ", low)
    if re.search(r"\bstorno\b", stripped_storno) and not (
        _OPEN_WORD_RE.search(stripped_storno) or _ACCEPTED_WORD_RE.search(stripped_storno)
    ):
        return TicketReadStatus.CANCELLED

    # 2. Explicit void / rejected.
    if _VOID_WORD_RE.search(low):
        return TicketReadStatus.VOID
    if _REJECTED_WORD_RE.search(low):
        return TicketReadStatus.REJECTED

    # 3. Check "nevyhodnot*" (OPEN) strictly BEFORE "vyhodnoten*" (SETTLED), and use word boundaries
    #    so "Unpaid" is never misclassified as SETTLED.
    if "nevyhodnot" in low:
        return TicketReadStatus.OPEN
    if _SETTLED_WORD_RE.search(low):
        return TicketReadStatus.SETTLED
    if _ACCEPTED_WORD_RE.search(low):
        return TicketReadStatus.ACCEPTED
    if _OPEN_WORD_RE.search(low):
        return TicketReadStatus.OPEN
    return TicketReadStatus.UNKNOWN


@dataclass(frozen=True)
class StakeCapBanner:
    """Structured observation of an offered max-stake cap banner (exact integer cents)."""

    detected: bool = False
    raw_text: Optional[str] = None
    requested_stake_cents: Optional[int] = None
    offered_max_stake_cents: Optional[int] = None
    currency: str = "EUR"
    selector_used: Optional[str] = None
    selector_status: str = SELECTOR_STATUS_PROVISIONAL_PILOT

    def __post_init__(self) -> None:
        if type(self.detected) is not bool:
            raise TypeError("StakeCapBanner.detected must be a bool")
        _require_optional_strict_int(self.requested_stake_cents, "requested_stake_cents", allow_zero=True)
        _require_optional_strict_int(self.offered_max_stake_cents, "offered_max_stake_cents", allow_zero=True)

    @classmethod
    def none(cls, *, selector_status: str = SELECTOR_STATUS_PROVISIONAL_PILOT) -> StakeCapBanner:
        return cls(detected=False, selector_status=selector_status)

    @classmethod
    def from_text(
        cls,
        raw_text: Optional[str],
        *,
        currency: str = "EUR",
        selector_used: Optional[str] = None,
        selector_status: str = SELECTOR_STATUS_PROVISIONAL_PILOT,
    ) -> StakeCapBanner:
        return parse_stake_cap_text(
            raw_text,
            currency=currency,
            selector_used=selector_used,
            selector_status=selector_status,
        )


def parse_stake_cap_text(
    raw_text: Optional[str],
    *,
    currency: str = "EUR",
    selector_used: Optional[str] = None,
    selector_status: str = SELECTOR_STATUS_PROVISIONAL_PILOT,
) -> StakeCapBanner:
    """Parse European/English stake-cap banner text into exact integer cents.

    Supports formats such as:
    - ``20 € -> 4 €``
    - ``20,00 € → 4,00 €``
    - ``Maximálny vklad znížený: 20,00 € → 4,00 €``
    - ``Max. vklad: 4,00 €``
    - ``Maximálna stávka 4 €``
    - ``Max stake: €4.00``
    """
    if not isinstance(raw_text, str):
        return StakeCapBanner.none(selector_status=selector_status)
    cleaned = _normalize_whitespace(raw_text)
    if not cleaned:
        return StakeCapBanner.none(selector_status=selector_status)

    # 1. Explicit reduction arrow ("20 € -> 4 €", "20,00 € → 4,00 €").
    m_arrow = _ARROW_CAP_RE.search(cleaned)
    if m_arrow:
        req = _raw_number_token_to_cents(m_arrow.group(1))
        offered = _raw_number_token_to_cents(m_arrow.group(2))
        if req is not None and offered is not None:
            return StakeCapBanner(
                detected=True,
                raw_text=cleaned,
                requested_stake_cents=req,
                offered_max_stake_cents=offered,
                currency=currency,
                selector_used=selector_used,
                selector_status=selector_status,
            )

    # 2. Explicit "from X to Y" / "z X na Y" reduction phrasing.
    m_from_to = _FROM_TO_CAP_RE.search(cleaned)
    if m_from_to:
        req = _raw_number_token_to_cents(m_from_to.group(1))
        offered = _raw_number_token_to_cents(m_from_to.group(2))
        if req is not None and offered is not None:
            return StakeCapBanner(
                detected=True,
                raw_text=cleaned,
                requested_stake_cents=req,
                offered_max_stake_cents=offered,
                currency=currency,
                selector_used=selector_used,
                selector_status=selector_status,
            )

    # 3. Single-value cap banner ("Max. vklad: 4,00 €", "Maximálna stávka 4 €", "Max stake: €4.00").
    if _CAP_KEYWORDS_RE.search(cleaned):
        offered = parse_eur_cents(cleaned)
        return StakeCapBanner(
            detected=True,
            raw_text=cleaned,
            requested_stake_cents=None,
            offered_max_stake_cents=offered,
            currency=currency,
            selector_used=selector_used,
            selector_status=selector_status,
        )

    return StakeCapBanner.none(selector_status=selector_status)


@dataclass(frozen=True)
class BetslipSelection:
    """Single selection observed read-only inside a bookmaker betslip."""

    match_text: str
    selection_text: str
    live_odds: Optional[Decimal]
    selection_id: Optional[str] = None
    suspended: bool = False
    raw_odds_text: Optional[str] = None

    def __post_init__(self) -> None:
        if self.live_odds is not None:
            object.__setattr__(self, "live_odds", coerce_exact_odds(self.live_odds, "live_odds"))
        if type(self.suspended) is not bool:
            raise TypeError("BetslipSelection.suspended must be a bool")


@dataclass(frozen=True)
class StornoButtonState:
    """Read-only observation of online storno button visibility, countdown, and R16 policy."""

    bookmaker: str
    ticket_id: Optional[str]
    observed_at: float
    visible: bool
    enabled: bool
    remaining_seconds: Optional[int]
    countdown_text: Optional[str]
    button_label: Optional[str]
    online_storno_supported: bool
    policy_note: str
    gate: AccessGateVerdict
    selector_status: str = SELECTOR_STATUS_PROVISIONAL_PILOT

    def __post_init__(self) -> None:
        object.__setattr__(self, "bookmaker", canonical_bookmaker(self.bookmaker))
        if not _is_finite_number(self.observed_at):
            raise ValueError("StornoButtonState.observed_at must be a finite number")
        if type(self.visible) is not bool:
            raise TypeError("StornoButtonState.visible must be a bool")
        if type(self.enabled) is not bool:
            raise TypeError("StornoButtonState.enabled must be a bool")
        if type(self.online_storno_supported) is not bool:
            raise TypeError("StornoButtonState.online_storno_supported must be a bool")
        _require_optional_strict_int(self.remaining_seconds, "remaining_seconds", allow_zero=True)
        if not isinstance(self.gate, AccessGateVerdict):
            raise TypeError("StornoButtonState.gate must be an AccessGateVerdict")


@dataclass(frozen=True)
class BetslipSnapshot:
    """Read-only snapshot of a bookmaker betslip DOM."""

    bookmaker: str
    observed_at: float
    selections: tuple[BetslipSelection, ...]
    is_empty: bool
    current_stake_cents: Optional[int]
    potential_payout_cents: Optional[int]
    stake_cap_banner: StakeCapBanner
    gate: AccessGateVerdict
    page_url: str
    frame_origin: Optional[str] = None
    selector_status: str = SELECTOR_STATUS_VERIFIED_R18
    warnings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "bookmaker", canonical_bookmaker(self.bookmaker))
        if not _is_finite_number(self.observed_at):
            raise ValueError("BetslipSnapshot.observed_at must be a finite number")
        object.__setattr__(self, "selections", tuple(self.selections))
        if type(self.is_empty) is not bool:
            raise TypeError("BetslipSnapshot.is_empty must be a bool")
        _require_optional_strict_int(self.current_stake_cents, "current_stake_cents", allow_zero=True)
        _require_optional_strict_int(self.potential_payout_cents, "potential_payout_cents", allow_zero=True)
        if not isinstance(self.stake_cap_banner, StakeCapBanner):
            raise TypeError("BetslipSnapshot.stake_cap_banner must be a StakeCapBanner")
        if not isinstance(self.gate, AccessGateVerdict):
            raise TypeError("BetslipSnapshot.gate must be an AccessGateVerdict")
        object.__setattr__(self, "warnings", tuple(self.warnings))

    def to_prepare_leg_result(
        self,
        *,
        requested_stake_cents: Optional[int] = None,
        expected_odds: Optional[Decimal] = None,
        storno_state: Optional[StornoButtonState] = None,
    ) -> PrepareLegResult:
        """Convert this read-only betslip snapshot into a ``PrepareLegResult`` DTO."""
        meta = {
            "page_url": sanitize_text(self.page_url),
            "frame_origin": self.frame_origin,
            "selector_status": self.selector_status,
            "gate_kind": self.gate.kind.value,
            "warnings": list(self.warnings),
        }
        rule = get_storno_rule(self.bookmaker)
        storno_avail: Optional[bool] = (
            storno_state.online_storno_supported if storno_state is not None else rule.is_verified_online_cancellable
        )
        deadline_at: Optional[float] = None
        if storno_state is not None and storno_state.remaining_seconds is not None:
            deadline_at = float(self.observed_at) + float(storno_state.remaining_seconds)

        if self.gate.blocked:
            return PrepareLegResult(
                status=PrepareStatus.UNCERTAIN,
                bookmaker=self.bookmaker,
                observed_at=self.observed_at,
                selection_open=False,
                storno_available=storno_avail,
                reason=f"access_gate_blocked:{self.gate.kind.value}:{self.gate.reason}",
                metadata=meta,
            )
        if self.is_empty or not self.selections:
            return PrepareLegResult(
                status=PrepareStatus.REJECTED,
                bookmaker=self.bookmaker,
                observed_at=self.observed_at,
                selection_open=False,
                storno_available=storno_avail,
                reason="betslip_empty",
                metadata=meta,
            )
        if len(self.selections) > 1:
            return PrepareLegResult(
                status=PrepareStatus.UNCERTAIN,
                bookmaker=self.bookmaker,
                observed_at=self.observed_at,
                selection_open=False,
                storno_available=storno_avail,
                reason=f"betslip_multiple_selections:{len(self.selections)}",
                metadata=meta,
            )

        sel = self.selections[0]
        if sel.suspended:
            return PrepareLegResult(
                status=PrepareStatus.REJECTED,
                bookmaker=self.bookmaker,
                observed_at=self.observed_at,
                live_odds=sel.live_odds,
                selection_open=False,
                storno_available=storno_avail,
                reason="selection_suspended",
                metadata=meta,
            )
        if sel.live_odds is None:
            return PrepareLegResult(
                status=PrepareStatus.UNCERTAIN,
                bookmaker=self.bookmaker,
                observed_at=self.observed_at,
                selection_open=False,
                storno_available=storno_avail,
                reason="live_odds_missing",
                metadata=meta,
            )

        cap_cents = (
            self.stake_cap_banner.offered_max_stake_cents
            if self.stake_cap_banner.detected
            else None
        )
        if (
            self.stake_cap_banner.detected
            and cap_cents is not None
            and (requested_stake_cents is None or cap_cents < requested_stake_cents)
        ):
            return PrepareLegResult(
                status=PrepareStatus.CAPPED,
                bookmaker=self.bookmaker,
                observed_at=self.observed_at,
                live_odds=sel.live_odds,
                max_stake_cents=cap_cents,
                selection_open=True,
                storno_available=storno_avail,
                ticket_storno_deadline_at=deadline_at,
                reason="stake_cap_banner_detected",
                metadata=meta,
            )

        if expected_odds is not None:
            expected_dec = coerce_exact_odds(expected_odds, "expected_odds")
            if sel.live_odds != expected_dec:
                return PrepareLegResult(
                    status=PrepareStatus.ODDS_SHIFTED,
                    bookmaker=self.bookmaker,
                    observed_at=self.observed_at,
                    live_odds=sel.live_odds,
                    max_stake_cents=cap_cents,
                    selection_open=True,
                    storno_available=storno_avail,
                    ticket_storno_deadline_at=deadline_at,
                    reason=f"odds_shifted:{expected_dec}->{sel.live_odds}",
                    metadata=meta,
                )

        return PrepareLegResult(
            status=PrepareStatus.READY,
            bookmaker=self.bookmaker,
            observed_at=self.observed_at,
            live_odds=sel.live_odds,
            max_stake_cents=cap_cents,
            selection_open=True,
            storno_available=storno_avail,
            ticket_storno_deadline_at=deadline_at,
            reason="ok",
            metadata=meta,
        )


@dataclass(frozen=True)
class OpenTicketRecord:
    """Single open/active ticket row observed read-only in account history."""

    ticket_id: str
    status: TicketReadStatus
    match_text: str
    selection_text: str
    odds: Optional[Decimal]
    stake_cents: Optional[int]
    potential_payout_cents: Optional[int]
    storno_state: Optional[StornoButtonState] = None
    placed_at_text: Optional[str] = None

    def __post_init__(self) -> None:
        if not isinstance(self.status, TicketReadStatus):
            raise TypeError("OpenTicketRecord.status must be a TicketReadStatus")
        if self.odds is not None:
            object.__setattr__(self, "odds", coerce_exact_odds(self.odds, "odds"))
        _require_optional_strict_int(self.stake_cents, "stake_cents", allow_zero=True)
        _require_optional_strict_int(self.potential_payout_cents, "potential_payout_cents", allow_zero=True)


@dataclass(frozen=True)
class OpenTicketsSnapshot:
    """Read-only snapshot of open tickets list."""

    bookmaker: str
    observed_at: float
    tickets: tuple[OpenTicketRecord, ...]
    gate: AccessGateVerdict
    page_url: str
    frame_origin: Optional[str] = None
    selector_status: str = SELECTOR_STATUS_PROVISIONAL_PILOT
    warnings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "bookmaker", canonical_bookmaker(self.bookmaker))
        if not _is_finite_number(self.observed_at):
            raise ValueError("OpenTicketsSnapshot.observed_at must be a finite number")
        object.__setattr__(self, "tickets", tuple(self.tickets))
        if not isinstance(self.gate, AccessGateVerdict):
            raise TypeError("OpenTicketsSnapshot.gate must be an AccessGateVerdict")
        object.__setattr__(self, "warnings", tuple(self.warnings))


# ---------------------------------------------------------------------------
# Dual-Proof Refund Schema (ticket_id_cancelled_proof + ledger_credit_proof)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TicketIdCancelledProof:
    """Independent proof #1: provider-level ticket-ID cancellation record."""

    ticket_id: str
    bookmaker: str
    cancellation_ref: str
    cancelled_at: float
    evidence_type: str = _ImplicitProofLabel("provider_ticket_cancelled")
    raw_status_text: str = ""
    source_url: str = ""

    def __post_init__(self) -> None:
        if self.bookmaker != canonical_bookmaker(self.bookmaker):
            raise ValueError("refund_unbound")
        if not _is_finite_number(self.cancelled_at):
            raise ValueError("TicketIdCancelledProof.cancelled_at must be a finite number")

    def to_cancellation_proof(self) -> CancellationProof:
        return CancellationProof(
            ticket_id=self.ticket_id,
            bookmaker=self.bookmaker,
            cancellation_ref=self.cancellation_ref,
            cancelled_at=self.cancelled_at,
            evidence_type=self.evidence_type,
            metadata={
                "raw_status_text": self.raw_status_text,
            },
        )


@dataclass(frozen=True)
class LedgerCreditProof:
    """Independent proof #2: accounting ledger credit row bound to ticket_id and exact cents."""

    ticket_id: str
    bookmaker: str
    ledger_entry_id: str
    refunded_cents: int
    confirmed_at: float
    currency: str = _ImplicitProofLabel("EUR")
    source: str = _ImplicitProofLabel("ledger_credit")
    raw_description: str = ""
    direction: str | None = None
    entry_type: str | None = None
    credit_finality: CreditFinality | None = None
    provider_status: str | None = None
    observed_at: float | None = None
    schema: str | None = None

    def __post_init__(self) -> None:
        if self.bookmaker != canonical_bookmaker(self.bookmaker):
            raise ValueError("refund_unbound")
        if isinstance(self.refunded_cents, bool) or not isinstance(self.refunded_cents, int):
            raise TypeError("LedgerCreditProof.refunded_cents must be an int")
        if not _is_finite_number(self.confirmed_at):
            raise ValueError("LedgerCreditProof.confirmed_at must be a finite number")

    def to_ledger_refund_confirmation(self) -> LedgerRefundConfirmation:
        return LedgerRefundConfirmation(
            ticket_id=self.ticket_id,
            bookmaker=self.bookmaker,
            ledger_entry_id=self.ledger_entry_id,
            refunded_cents=self.refunded_cents,
            confirmed_at=self.confirmed_at,
            currency=self.currency,
            source=self.source,
            metadata={"raw_description": self.raw_description},
            direction=self.direction,
            entry_type=self.entry_type,
            credit_finality=self.credit_finality,
            provider_status=self.provider_status,
            observed_at=self.observed_at,
            schema=self.schema,
        )


def uses_pilot_refund_contract(bookmaker: str) -> bool:
    # pilot_contracts imports the reader DTOs.
    from ..pilot_contracts import PILOT_BOOKMAKERS_SET
    return bookmaker in PILOT_BOOKMAKERS_SET


_REFUND_ERRORS = frozenset({
    "refund_alias_mismatch", "refund_nonfinal", "refund_reversed", "refund_conflict",
    "refund_unbound", "refund_time_invalid", "schema_invalid",
})

GENERIC_ALERT_SELECTORS = (
    '[role="alert"]', '[aria-live="assertive"]', '[data-test*="error"]', '[data-atid*="error"]',
    ".toast-error", ".alert-danger", ".alert-error", ".error-banner", ".error-message",
)


def refund_error_code(error: Any, *, fallback: str = "refund_conflict") -> str:
    """Only known validation codes may leave a failed observation."""
    if isinstance(error, StornoConfirmationError) and len(error.args) == 1:
        error = error.args[0]
    return error if type(error) is str and error in _REFUND_ERRORS else fallback


class _RowAttributes(HTMLParser):
    """Take only the root element's attributes from one serialized DOM read."""

    attributes: dict[str, str] | None = None

    def handle_starttag(self, tag, attrs):
        if self.attributes is None:
            self.attributes = {k: v if v is not None else "" for k, v in attrs}
            if len(self.attributes) != len(attrs):
                raise StornoConfirmationError("refund_conflict")


class RefundNodeDetached(StornoConfirmationError):
    """A pinned node disappeared before a read; no evidence was obtained."""


class RefundAlertDetached(RefundNodeDetached):
    """A selected alert was lost. Never refresh this into a clean observation."""


class RefundRowsEmpty(StornoConfirmationError):
    """A complete ticket query returned no candidates behind a confirmation."""


class _RefundBoxUnavailable(StornoConfirmationError):
    """Chromium could not compute a box. This alone proves no visibility state."""


_DETACHED_NODE_ERRORS = {
    "DOM.resolveNode": "No node with given id found",
    "DOM.getOuterHTML": "Could not find node with given id",
    "DOM.getAttributes": "Could not find node with given id",
    "DOM.querySelectorAll": "Could not find node with given id",
    "CSS.getComputedStyleForNode": "Could not find node with given id",
    "DOM.getBoxModel": "Could not find node with given id",
    "DOM.describeNode": "Could not find node with given id",
}


def _refund_read_failure(exc: Exception, method: str):
    # Never export driver diagnostics. A timeout, malformed reply or lost
    # session is not evidence that a specific pinned DOM node disappeared.
    missing = _DETACHED_NODE_ERRORS.get(method)
    if missing and exc.args == (f"CDP {method} error: {missing}",):
        raise RefundNodeDetached("refund_unbound") from None
    if method == "DOM.getBoxModel" and exc.args == ("CDP DOM.getBoxModel error: Could not compute box model.",):
        raise _RefundBoxUnavailable("refund_conflict") from None
    raise StornoConfirmationError("refund_conflict") from None


def _refund_dom_read(driver, method, **params):
    from ..adapters.driver import BrowserDriverError
    from .cdp import CdpProtocolError

    try:
        reply = driver._send(method, params)
    except (BrowserDriverError, CdpProtocolError) as exc:
        _refund_read_failure(exc, method)
    if not isinstance(reply, Mapping):
        raise StornoConfirmationError("refund_conflict")
    return reply


def _refund_cdp_node(row: Any):
    from ..adapters.driver import ActiveCdpElement
    from .cdp import _SessionNode

    if isinstance(row, ActiveCdpElement):
        return row._driver, row._node_id
    if isinstance(row, _SessionNode):
        return row._scope, row._resolve_single_node_id()
    return None


def _refund_html(node) -> str:
    driver, node_id = node
    html = _refund_dom_read(driver, "DOM.getOuterHTML", nodeId=node_id).get("outerHTML")
    if type(html) is not str or not html or len(html) > 65536:
        raise StornoConfirmationError("refund_conflict")
    return html


def refund_text(row: Any, *, inner: bool = False) -> str:
    """Read without the drivers' empty-string and alternate-text fallbacks."""
    from ..adapters.driver import ActiveCdpElement, BrowserDriverError, PlaywrightElement, _html_to_text
    from .cdp import _HtmlTextExtractor

    node = _refund_cdp_node(row)
    if node and isinstance(row, ActiveCdpElement):
        if inner:
            try:
                text = row.inner_text()
            except BrowserDriverError as exc:
                _refund_read_failure(exc, "DOM.resolveNode")
            # The active driver also returns "" for a non-string reply.
            if not text and _html_to_text(_refund_html(node), inner_mode=False).strip():
                raise StornoConfirmationError("refund_conflict")
        else:
            text = _html_to_text(_refund_html(node), inner_mode=False)
    elif node:
        parser = _HtmlTextExtractor(preserve_block_newlines=inner)
        parser.feed(_refund_html(node))
        parser.close()
        # Match _SessionNode: preserve controls that splitlines() would erase.
        text = "".join(parser._parts).strip(" \r\n") if inner else parser.get_text()
    elif isinstance(row, PlaywrightElement) and hasattr(row, "_locator"):
        loc = row._locator
        text = loc.inner_text(timeout=2000) if inner else loc.text_content(timeout=2000)
    else:
        text = row.inner_text() if inner else row.text_content()
    if type(text) is not str:
        raise StornoConfirmationError("refund_conflict")
    return text


_EMPTY_BANNER_STYLES = {
    "content": "normal", "background-image": "none", "border-image-source": "none",
    "box-shadow": "none", "transform": "none", "list-style-image": "none",
    "outline-style": "none", "filter": "none", "animation-name": "none",
}
_BANNER_SPACING = ("padding-left", "padding-right", "margin-left", "margin-right", "margin-top", "margin-bottom")


def _refund_styles(driver, node_id: int, *, banner: bool = False) -> dict[str, str]:
    styles = _refund_dom_read(driver, "CSS.getComputedStyleForNode", nodeId=node_id).get("computedStyle")
    if type(styles) is not list:
        raise StornoConfirmationError("refund_conflict")
    values = {}
    for item in styles:
        if not isinstance(item, Mapping) or type(item.get("name")) is not str or type(item.get("value")) is not str:
            raise StornoConfirmationError("refund_conflict")
        key = item["name"].lower()
        if key in ("display", "visibility", "opacity") or (banner and (
                key in _EMPTY_BANNER_STYLES or key in _BANNER_SPACING)):
            if key in values or not item["value"].strip():
                raise StornoConfirmationError("refund_conflict")
            values[key] = item["value"].strip().lower()
    if (not values.get("display") or values.get("visibility") not in ("visible", "hidden", "collapse")
            or not re.fullmatch(r"(?:0(?:\.\d+)?|1(?:\.0+)?)", values.get("opacity", ""))):
        raise StornoConfirmationError("refund_conflict")
    return values


def _refund_document(driver, root):
    """Walk only the main light DOM. getDocument would invalidate pinned IDs."""
    if type(root) is not int or root <= 0:
        raise StornoConfirmationError("refund_conflict")
    doc = _refund_dom_read(driver, "DOM.describeNode", nodeId=root, depth=32, pierce=False).get("node")
    if (not isinstance(doc, Mapping) or type(doc.get("nodeId")) is not int
            or doc["nodeId"] != root or doc.get("nodeType") != 9):
        raise StornoConfirmationError("refund_conflict")
    seen = {root}
    stack = [(doc, ())]
    remaining = 4096
    while stack:
        parent, path = stack.pop()
        children = parent.get("children")
        if (type(children) is not list or type(parent.get("childNodeCount")) is not int
                or len(children) != parent["childNodeCount"] or len(children) > remaining or len(path) >= 32):
            raise StornoConfirmationError("refund_conflict")
        remaining -= len(children)
        for child in children:
            if (not isinstance(child, Mapping) or type(child.get("nodeType")) is not int
                    or child["nodeType"] not in (1, 3, 8, 10)):
                raise StornoConfirmationError("refund_conflict")
            if child["nodeType"] != 1:
                continue
            # Blink leaves unrequested branches at nodeId 0. Only previously
            # pinned elements and their ancestors have positive frontend IDs.
            cid = child.get("nodeId")
            if (type(cid) is not int or cid < 0 or cid in seen
                    or type(child.get("localName")) is not str or not child["localName"]):
                raise StornoConfirmationError("refund_conflict")
            if cid:
                seen.add(cid)
            yield child, path
            stack.append((child, (*path, cid)))


def _refund_ancestors(row, driver, node_id):
    from .cdp import _SessionNode

    root = row._root if isinstance(row, _SessionNode) else driver._cached_root_id
    for desc, path in _refund_document(driver, root):
        if desc["nodeId"] == node_id and all(path):
            return path
    raise StornoConfirmationError("refund_conflict")


def _has_hidden_ancestor(row, driver, node_id: int) -> bool:
    """Prove display:none on the pinned node's current path in the same document."""
    for ancestor in reversed(_refund_ancestors(row, driver, node_id)):
        if _refund_styles(driver, ancestor)["display"] == "none":
            # A detached or reparented node cannot inherit an old ancestor's
            # visibility. Use the same bounded, complete query as other reads.
            descendants = _refund_dom_read(driver, "DOM.querySelectorAll", nodeId=ancestor, selector="*")
            # A framework can also reveal the same subtree in place.
            return (node_id in _refund_node_ids(descendants)
                    and _refund_styles(driver, ancestor)["display"] == "none"
                    and _refund_cdp_node(row) == (driver, node_id))
    return False


def _passive_banner_box(box: Mapping, styles: Mapping) -> bool:
    """Prove exact layout, including collapsed boxes and CSS spacing."""
    width, height = box.get("width"), box.get("height")
    if type(width) is not int or type(height) is not int or min(width, height) < 0:
        return False
    for key in ("border", "padding", "content", "margin"):
        quad = box.get(key)
        if type(quad) is not list or len(quad) != 8:
            return False
        try:
            if any(type(n) not in (int, float) or not math.isfinite(n) for n in quad):
                return False
        except OverflowError:
            return False
    spacing = [styles.get(k, "") for k in _BANNER_SPACING]
    if not all(re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?px", v) for v in spacing):
        return False
    pl, pr, ml, mr, mt, mb = (float(v[:-2]) for v in spacing)
    if min(pl, pr) < 0 or pl + pr > width:
        return False

    def rect(left, top, right, bottom):
        return [left, top, right, top, right, bottom, left, bottom]

    x, y, right, _, _, bottom, _, _ = box["border"]
    return (right - x == width and bottom - y == height
            and box["border"] == box["padding"] == rect(x, y, right, bottom)
            and box["content"] == rect(x + pl, y, right - pr, bottom)
            and box["margin"] == rect(x - ml, y - mt, right + mr, bottom + mb))


def _passive_banner_attributes(pairs: list[tuple[str, str]]) -> bool:
    """Allow presentation and live-region metadata, never labels, actions or status fields."""
    if not pairs or len(dict(pairs)) != len(pairs):
        return False
    for key, value in pairs:
        if key in ("class", "id", "data-test", "data-atid"):
            if key.startswith("data-") and "error" not in value:
                return False
            # A class or identifier can itself carry a state or control marker.
            words = re.split(r"[\W_]+", re.sub(r"(?<=[a-z])(?=[A-Z])", " ", value).casefold())
            if set(words).intersection(
                    REVERSED_CREDIT_STATUSES | PENDING_CREDIT_STATUSES |
                    {"refused", "rejected", "failed", "denied", "cancelled", "status", "button", "btn",
                     "confirm", "submit", "receipt", "ledger", "debit"}):
                return False
        elif key == "aria-relevant":
            tokens = value.split()
            if not tokens or (tokens != ["all"] and set(tokens) - {"additions", "removals", "text"}):
                return False
        elif key != "style" and (key, value) not in {
                ("role", "alert"), ("aria-live", "assertive"), ("aria-live", "polite"),
                ("aria-atomic", "true"), ("aria-atomic", "false")}:
            return False
    return True


def _same_banner_members(row, error_scan, driver, node_id) -> bool:
    """A replacement or a new sibling invalidates the original observation."""
    from .cdp import _SessionNode

    selector, candidates, *source = error_scan
    scope = source[0] if source else driver
    root = row._root if isinstance(row, _SessionNode) else driver._cached_root_id
    if type(root) is not int or root <= 0:
        return False
    pinned = [_refund_cdp_node(candidate) for candidate in candidates]
    return ((driver, node_id) in pinned and pinned == [_refund_cdp_node(r) for r in refund_nodes(scope, selector)]
            and _refund_cdp_node(row) == (driver, node_id))


def _empty_refund_banner(row, error_scan, attrs, styles, box, check_budget) -> bool:
    """Prove a passive error slot of any size, never a control or receipt."""
    driver, node_id = _refund_cdp_node(row)
    if (not _passive_banner_box(box, styles)
            or styles["display"] not in ("block", "inline", "inline-block", "flex", "inline-flex", "grid", "inline-grid")
            or any(styles.get(k) != v for k, v in _EMPTY_BANNER_STYLES.items())):
        return False
    pairs = list(zip(attrs[::2], attrs[1::2]))
    if not _passive_banner_attributes(pairs):
        return False

    def describe():
        # Blink reports pseudo-elements and even closed shadow roots on the
        # host. Reject extra fields as well as replaced elements and children.
        desc = _refund_dom_read(driver, "DOM.describeNode", nodeId=node_id, depth=1, pierce=False).get("node")
        if (isinstance(desc, Mapping) and type(desc.get("childNodeCount")) is int
                and desc["childNodeCount"] > 0):
            # Let the normal text read identify a visible refusal. Empty text
            # with children can never be treated as a passive slot.
            return None
        if (not isinstance(desc, Mapping) or set(desc) != {
                "nodeId", "backendNodeId", "nodeType", "nodeName", "localName", "nodeValue",
                "childNodeCount", "children", "attributes"}
                or type(desc["nodeId"]) is not int or desc["nodeId"] != node_id
                or type(desc["backendNodeId"]) is not int or desc["backendNodeId"] <= 0
                or type(desc["nodeType"]) is not int or desc["nodeType"] != 1
                or desc["localName"] not in ("div", "span") or desc["nodeName"] != desc["localName"].upper()
                or desc["attributes"] != attrs or desc["nodeValue"] != ""
                or type(desc["childNodeCount"]) is not int or desc["childNodeCount"] != 0 or desc["children"] != []):
            raise StornoConfirmationError("refund_conflict")
        return desc

    first = describe()
    if first is None:
        return False
    tag = first["localName"]
    attributes = "".join(f' {k}="{v}"' for k, v in pairs)
    # Blink omits whitespace from describeNode. Only a bounded storno
    # observation may corroborate literal HTML whitespace on the pinned node.
    html = _refund_html((driver, node_id))
    start, end = f"<{tag}{attributes}>", f"</{tag}>"
    if not html.startswith(start) or not html.endswith(end):
        return False
    content = html[len(start):-len(end)]
    if content and (check_budget is None or content.strip(" \t\r\n")):
        return False
    if check_budget is not None:
        check_budget()
    if _refund_styles(driver, node_id, banner=True) != styles:
        raise StornoConfirmationError("refund_conflict")
    current = _refund_dom_read(driver, "DOM.getBoxModel", nodeId=node_id).get("model")
    if current != box or not _passive_banner_box(current, styles):
        raise StornoConfirmationError("refund_conflict")
    if (_refund_html((driver, node_id)) != html or not _same_banner_members(row, error_scan, driver, node_id)
            or describe() != first):
        raise StornoConfirmationError("refund_conflict")
    if check_budget is not None:
        check_budget()
    return True


def _check_typography(driver, node_id, depth):
    """Blink can paint first-line/letter text without a DOM pseudo-element.

    The inherited list can also omit these rules. Inspect each ancestor
    directly, and reject any such match rather than emulating the cascade.
    Never retain the stylesheet or use its text in diagnostics.
    """
    reply = _refund_dom_read(driver, "CSS.getMatchedStylesForNode", nodeId=node_id)
    inherited = reply.get("inheritedPseudoElements")
    if (type(inherited) is not list or len(inherited) != depth or depth > 32
            or type(reply.get("inherited")) is not list or len(reply["inherited"]) != depth):
        raise StornoConfirmationError("refund_conflict")
    for item in (reply, *inherited):
        pseudos = item.get("pseudoElements") if isinstance(item, Mapping) else None
        if type(pseudos) is not list or len(pseudos) > _MAX_REFUND_ROWS:
            raise StornoConfirmationError("refund_conflict")
        for pseudo in pseudos:
            if (not isinstance(pseudo, Mapping) or type(pseudo.get("pseudoType")) is not str
                    or pseudo["pseudoType"] not in ("before", "after", "marker", "selection")
                    or type(pseudo.get("matches")) is not list or not 0 < len(pseudo["matches"]) <= _MAX_REFUND_ROWS):
                raise StornoConfirmationError("refund_conflict")


def _hidden_banner_content(row, node, styles, check_budget):
    """Prove that no descendant or generated content overrides inherited visibility."""
    if styles["display"] == "none":
        return None
    driver, node_id = node
    try:
        box = _refund_dom_read(driver, "DOM.getBoxModel", nodeId=node_id).get("model")
        if not isinstance(box, Mapping) or any(type(box.get(k)) is not int or box[k] < 0 for k in ("width", "height")):
            raise StornoConfirmationError("refund_conflict")
    except _RefundBoxUnavailable:
        if _has_hidden_ancestor(row, driver, node_id):
            return None
        if styles["display"] != "contents":
            raise StornoConfirmationError("refund_conflict") from None
        box = None  # The wrapper has no box, but its children can still render.

    # Pin the descendants first. describeNode alone may leave frontend IDs at
    # zero, and truncates children at the depth limit. Require both views to agree.
    path = _refund_ancestors(row, driver, node_id)
    for index, ancestor in enumerate(path):
        if check_budget is not None and index % 8 == 7:
            check_budget()
        _check_typography(driver, ancestor, index)
    descendants = _refund_node_ids(_refund_dom_read(driver, "DOM.querySelectorAll", nodeId=node_id, selector="*"))
    tree = _refund_dom_read(driver, "DOM.describeNode", nodeId=node_id, depth=16, pierce=False).get("node")
    elements, observed = [], {}

    def visit(desc, depth, *, pseudo=False, suppressed=False):
        if (not isinstance(desc, Mapping) or type(desc.get("nodeId")) is not int or desc["nodeId"] <= 0
                or type(desc.get("backendNodeId")) is not int or desc["backendNodeId"] <= 0
                or type(desc.get("nodeType")) is not int or desc["nodeType"] != 1
                or type(desc.get("childNodeCount")) is not int or desc["childNodeCount"] < 0
                or desc["nodeId"] in observed or len(observed) >= _MAX_REFUND_ROWS):
            raise StornoConfirmationError("refund_conflict")
        nid = desc["nodeId"]
        if check_budget is not None and len(observed) % 8 == 7:
            check_budget()
        current = None
        if not suppressed:
            current = styles if nid == node_id else _refund_styles(driver, nid, banner=True)
            suppressed = current["display"] == "none"
            if not suppressed and current["visibility"] not in ("hidden", "collapse"):
                raise StornoConfirmationError("refund_conflict")
            if not suppressed and not pseudo:
                _check_typography(driver, nid, depth)
        observed[nid] = current
        if not suppressed and any(k in desc for k in ("shadowRoots", "contentDocument", "templateContent",
                                                       "distributedNodes", "assignedSlot")):
            raise StornoConfirmationError("refund_conflict")
        if pseudo:
            if (desc.get("pseudoType") not in ("before", "after", "marker") or desc["childNodeCount"]
                    or desc.get("children", []) != [] or desc.get("pseudoElements", []) != []):
                raise StornoConfirmationError("refund_conflict")
            return
        elements.append(nid)
        children, generated = desc.get("children"), desc.get("pseudoElements", [])
        if (type(children) is not list or len(children) != desc["childNodeCount"]
                or type(generated) is not list or "pseudoType" in desc
                or len(children) + len(generated) > _MAX_REFUND_ROWS):
            raise StornoConfirmationError("refund_conflict")
        for item in generated:
            visit(item, depth, pseudo=True, suppressed=suppressed)
        for child in children:
            if not isinstance(child, Mapping) or type(child.get("nodeType")) is not int:
                raise StornoConfirmationError("refund_conflict")
            if child["nodeType"] == 1:
                visit(child, depth + 1, suppressed=suppressed)
            elif child["nodeType"] not in (3, 8):  # Text inherits its parent's style; comments never render.
                raise StornoConfirmationError("refund_conflict")

    visit(tree, len(path))
    if elements != [node_id, *descendants]:
        raise StornoConfirmationError("refund_conflict")
    return path, box, tree, observed


def _check_hidden_banner(row, node, error_scan, attrs, styles, check_budget):
    driver, node_id = node
    html = _refund_html(node)
    content = _hidden_banner_content(row, node, styles, check_budget)
    if check_budget is not None:
        check_budget()
    if (_hidden_banner_content(row, node, styles, check_budget) != content
            or not _same_banner_members(row, error_scan, driver, node_id)
            or _refund_dom_read(driver, "DOM.getAttributes", nodeId=node_id).get("attributes") != attrs
            or _refund_html(node) != html or _refund_styles(driver, node_id, banner=True) != styles):
        raise StornoConfirmationError("refund_conflict")
    if check_budget is not None:
        check_budget()


def refund_visible(row: Any, *, error_scan: tuple[str, Sequence[Any]] | tuple[str, Sequence[Any], Any] | None = None,
                   check_budget: Callable[[], None] | None = None) -> bool:
    """A read failure cannot hide a conflicting dialog or prove visibility."""
    from ..adapters.driver import PlaywrightElement

    node = _refund_cdp_node(row)
    if not node:
        if isinstance(row, PlaywrightElement) and hasattr(row, "_locator"):
            if error_scan is not None:  # Alert scans require the pinned Chromium view below.
                raise StornoConfirmationError("refund_conflict")
            row = row._locator
        visible = row.is_visible()
        if type(visible) is not bool or (error_scan is not None and not visible):
            raise StornoConfirmationError("refund_conflict")
        return visible
    driver, node_id = node
    attrs = _refund_dom_read(driver, "DOM.getAttributes", nodeId=node_id).get("attributes")
    if type(attrs) is not list or len(attrs) % 2 or not all(type(a) is str for a in attrs):
        raise StornoConfirmationError("refund_conflict")
    values = _refund_styles(driver, node_id, banner=error_scan is not None)
    if values["display"] == "none" or values["visibility"] in ("hidden", "collapse"):
        if error_scan is not None:
            try:
                _check_hidden_banner(row, node, error_scan, attrs, values, check_budget)
            except RefundNodeDetached:
                # We already observed the wrapper. Losing part of its content
                # cannot be repaired by observing a different, empty template.
                raise StornoConfirmationError("refund_conflict") from None
        return False
    # CSS can override the hidden attribute. Conflicting signals cannot
    # suppress a visible alert or supply affirmative evidence.
    if any(key.lower() == "hidden" for key in attrs[::2]):
        raise StornoConfirmationError("refund_conflict")
    transparent = float(values["opacity"]) == 0
    if transparent and error_scan is None:
        return False
    try:
        box = _refund_dom_read(driver, "DOM.getBoxModel", nodeId=node_id).get("model")
    except _RefundBoxUnavailable:
        if _has_hidden_ancestor(row, driver, node_id):
            if error_scan is not None:
                _check_hidden_banner(row, node, error_scan, attrs, values, check_budget)
            return False
        # E.g. display:contents can have visible, actionable children.
        raise StornoConfirmationError("refund_conflict") from None
    if not isinstance(box, Mapping) or any(type(box.get(k)) is not int or box[k] < 0 for k in ("width", "height")):
        raise StornoConfirmationError("refund_conflict")
    if error_scan is not None and _empty_refund_banner(row, error_scan, attrs, values, box, check_budget):
        return False
    # Opacity alone may be the first frame of an incoming refusal.
    if transparent or not box["width"] or not box["height"]:
        raise StornoConfirmationError("refund_conflict")
    quad = box.get("border")
    if type(quad) is not list or len(quad) != 8 or any(type(n) not in (int, float) for n in quad):
        raise StornoConfirmationError("refund_conflict")
    # Positive x/y extents alone also describe a line or crossed edges.
    # A border quad must turn consistently, in either orientation.
    try:
        coords = [float(n) for n in quad]
    except OverflowError:
        raise StornoConfirmationError("refund_conflict") from None
    points = list(zip(coords[::2], coords[1::2]))
    edges = [(x - u, y - v) for (u, v), (x, y) in zip(points, points[1:] + points[:1])]
    turns = [a * d - b * c for (a, b), (c, d) in zip(edges, edges[1:] + edges[:1])]
    if not all(map(math.isfinite, turns)) or not (min(turns) > 0 or max(turns) < 0):
        raise StornoConfirmationError("refund_conflict")
    return True


def refund_banner_text(scope, selector, check_budget, *, veto_only=False) -> str | None:
    """Read the first refusal or conflict. Only a proven inactive slot may be skipped."""
    from ..adapters.driver import PlaywrightPageDriver, ReadOnlyDriverPageView

    if isinstance(scope, ReadOnlyDriverPageView):
        scope = scope._driver
    rows = refund_nodes(scope, selector)

    def inspect(pinned, owner):
        if len(pinned) != len(rows):
            raise StornoConfirmationError("refund_conflict")
        for row, candidate in zip(rows, pinned):
            selected = True
            try:
                node = _refund_cdp_node(candidate)
                if node and node[0] is not owner:
                    # A composite driver may lend a provisional handle from
                    # another document. Confirm selection on that document
                    # too. A lost handle cannot prove a negative selection.
                    native = refund_nodes(node[0], ",".join((selector, ".storno-error", *GENERIC_ALERT_SELECTORS)))
                    if not native:
                        _refund_html(node)
                        selected = False
                    elif node not in [_refund_cdp_node(r) for r in native]:
                        raise StornoConfirmationError("refund_conflict")
                if refund_visible(candidate, error_scan=(selector, pinned, owner), check_budget=check_budget):
                    if veto_only:
                        raise StornoConfirmationError("refund_conflict")
                    text = refund_text(row, inner=True)
                    if not text.strip():
                        raise StornoConfirmationError("refund_conflict")
                    return text
            except RefundNodeDetached:
                if not selected:
                    raise
                raise RefundAlertDetached("refund_conflict") from None
        return None

    if not rows or not isinstance(scope, PlaywrightPageDriver):
        return inspect(rows, scope)
    # Playwright's is_visible() loses both zero-area semantics and children
    # overriding visibility. Pin the whole selection in one read-only session.
    with scope.refund_banner_frame() as frame:
        pinned = refund_nodes(frame, selector)
        text = inspect(pinned, frame)
        if (len(refund_nodes(scope, selector)) != len(rows)
                or [_refund_cdp_node(r) for r in refund_nodes(frame, selector)] != [_refund_cdp_node(r) for r in pinned]):
            raise StornoConfirmationError("refund_conflict")
    if check_budget is not None:
        check_budget()
    return text


def refund_attributes(row: Any) -> Callable[[str], str | None]:
    # Driver wrappers and CDP normally conflate a failed get_attribute with
    # an absent field. Never retry a failed snapshot one attribute at a time.
    if hasattr(row, "_first_element"):  # ReadOnlyDriverPageView
        row = row._first_element()
    serialize = getattr(row, "outer_html", None) or getattr(row, "_outer_html", None)
    if serialize is None:
        # A native Playwright locator raises on read failure.
        return row.get_attribute
    node = _refund_cdp_node(row)
    html = _refund_html(node) if node else serialize()
    if type(html) is not str or not html or len(html) > 65536:
        raise StornoConfirmationError("refund_conflict")
    parser = _RowAttributes()
    parser.feed(html)
    parser.close()
    if parser.attributes is None:
        raise StornoConfirmationError("refund_conflict")
    return parser.attributes.get


_MAX_REFUND_ROWS = 100


def _refund_node_ids(reply: Mapping) -> list[int]:
    ids = reply.get("nodeIds")
    if (type(ids) is not list or len(ids) > _MAX_REFUND_ROWS
            or any(type(n) is not int or n <= 0 for n in ids) or len(set(ids)) != len(ids)):
        raise StornoConfirmationError("refund_conflict")
    return ids


def refund_nodes(scope: Any, selector: str) -> list[Any]:
    """Strict bounded CSS union. Session evidence has a separate, smaller limit."""
    from ..adapters.driver import (ActiveCdpElement, ActiveCdpPageDriver, PlaywrightElement,
                                   PlaywrightPageDriver, ReadOnlyDriverPageView)
    from .cdp import ReadOnlyCdpFrame, _SessionNode

    if isinstance(scope, ReadOnlyDriverPageView):
        scope = scope._driver
    if isinstance(scope, ActiveCdpPageDriver):
        # _read_document can silently refresh a stale root mid-observation.
        root = scope._root_node_id()
        if type(root) is not int or root <= 0:
            raise StornoConfirmationError("refund_conflict")
        try:
            reply = _refund_dom_read(scope, "DOM.querySelectorAll", nodeId=root, selector=selector)
        except RefundNodeDetached:
            scope._invalidate_doc_cache()
            raise
        return [ActiveCdpElement(scope, n) for n in _refund_node_ids(reply)]
    if isinstance(scope, ActiveCdpElement):
        reply = _refund_dom_read(scope._driver, "DOM.querySelectorAll", nodeId=scope._node_id, selector=selector)
        return [ActiveCdpElement(scope._driver, n) for n in _refund_node_ids(reply)]
    if isinstance(scope, (ReadOnlyCdpFrame, _SessionNode)):
        frame = scope._scope if isinstance(scope, _SessionNode) else scope
        root = frame._get_root_node_id()
        if type(root) is not int or root <= 0:
            raise StornoConfirmationError("refund_conflict")
        parent = scope._resolve_single_node_id() if isinstance(scope, _SessionNode) else root
        reply = _refund_dom_read(frame, "DOM.querySelectorAll", nodeId=parent, selector=selector)
        return [_SessionNode(frame, root, n) for n in _refund_node_ids(reply)]
    # Playwright driver query_all() treats count errors as an empty result,
    # including failures while looking for contradictory child fields.
    wrapped = isinstance(scope, PlaywrightPageDriver) or (isinstance(scope, PlaywrightElement) and hasattr(scope, "_locator"))
    if wrapped:
        scope = scope._page if isinstance(scope, PlaywrightPageDriver) else scope._locator
    elif hasattr(scope, "session_nodes") or hasattr(scope, "query_all"):
        nodes = scope.session_nodes(selector) if hasattr(scope, "session_nodes") else scope.query_all(selector)
        if len(nodes) > _MAX_REFUND_ROWS:
            raise StornoConfirmationError("refund_conflict")
        return nodes
    loc = scope.locator(selector)
    count = loc.count()
    if type(count) is not int or not 0 <= count <= _MAX_REFUND_ROWS:
        raise StornoConfirmationError("refund_conflict")
    return [PlaywrightElement(loc.nth(i)) if wrapped else loc.nth(i) for i in range(count)]


def refund_field(row: Any, selectors: Sequence[str]) -> str | None:
    from .selectors import TICKET_ID_SUBSELECTORS, TICKET_STATUS_SUBSELECTORS

    # Never choose the first of several different DOM fields. A selector
    # union returns a single node once, even when it matches several aliases.
    fields = refund_nodes(row, ",".join(selectors))
    if not fields:
        return None
    if len(fields) != 1:
        raise StornoConfirmationError("refund_conflict")
    value = refund_text(fields[0])
    if not value.strip() or not refund_visible(fields[0]):
        raise StornoConfirmationError("refund_conflict")
    if selectors == TICKET_ID_SUBSELECTORS:
        attr = refund_attributes(fields[0])
        if any(attr(k) not in (None, value) for k in ("data-ticket-id", "data-id")):
            raise StornoConfirmationError("refund_conflict")
    if selectors == TICKET_STATUS_SUBSELECTORS:
        # Only display spacing is cosmetic. Identifiers, native attributes,
        # times and other evidence retain their exact representation.
        return re.sub(r"[ \t\r\n\u00a0\u202f\u2009]+", " ", value).strip(" ")
    return value


def refund_collision(identifier: str, *aliases: str | None) -> bool:
    """Veto only. Never use a folded or trimmed identifier to bind a proof."""
    return any(alias is not None and alias.strip().casefold() == identifier.casefold() for alias in aliases)


def refund_ticket_snapshots(
    scope: Any, selector: str, bookmaker: str, ticket_id: str, *, require_present: bool = False,
    check_budget: Callable[[], None] | None = None,
) -> list[tuple[Any, Callable[[str], str | None]]]:
    """Retain the exact attributes checked during enumeration, including status."""
    from .selectors import TICKET_ID_SUBSELECTORS

    candidates = refund_nodes(scope, selector)
    if require_present and not candidates:
        raise RefundRowsEmpty("refund_unbound")
    matched = []
    for row in candidates:
        if check_budget is not None:
            check_budget()
        if any(row is prior for prior, _ in matched):
            continue
        attr = refund_attributes(row)
        tid, other = attr("data-ticket-id"), attr("data-id")
        if not tid or tid != tid.strip() or other not in (None, tid):
            raise StornoConfirmationError("refund_conflict")
        foreign = tid != ticket_id
        if foreign:
            # Duplicated/empty child labels on a demonstrably different
            # ticket need not block cancellation. Still inspect every child,
            # including hidden aliases and text; a failed read is terminal.
            if refund_collision(ticket_id, tid) or _mentions(ticket_id, refund_text(row)):
                raise StornoConfirmationError("refund_conflict")
        fields = refund_nodes(row, ",".join(TICKET_ID_SUBSELECTORS))
        if not foreign and (matched or len(fields) > 1):
            raise StornoConfirmationError("refund_conflict")
        for child in fields:
            text = refund_text(child)
            alias = refund_attributes(child)
            if ((text.strip() not in ("", tid) if foreign else text != tid)
                    or any(alias(k) not in (None, tid) for k in ("data-ticket-id", "data-id"))
                    or (not foreign and not refund_visible(child))):
                raise StornoConfirmationError("refund_conflict")
        if foreign:
            continue
        if attr("data-bookmaker") not in (None, bookmaker) or not refund_visible(row):
            raise StornoConfirmationError("refund_conflict")
        matched.append((row, attr))
    return matched


def refund_ticket_rows(scope: Any, selector: str, bookmaker: str, ticket_id: str) -> list[Any]:
    return [row for row, _ in refund_ticket_snapshots(scope, selector, bookmaker, ticket_id)]


def active_refund_ticket(row: Any, attr: Callable, *, visible_status=...) -> bool:
    """Only consistent, explicit active labels can authorize either storno press."""
    from .selectors import CANCELLATION_REF_SUBSELECTORS, TICKET_STATUS_SUBSELECTORS

    if visible_status is ...:
        visible_status = refund_field(row, TICKET_STATUS_SUBSELECTORS)
    labels = [v for v in (attr("data-ticket-status"), attr("data-status"), visible_status) if v is not None]
    # The display parser groups pending tickets with open tickets. A pending
    # status cannot authorize a press.
    if not labels or any(re.match(r"pending|[čc]ak", v, re.I) for v in labels):
        return False
    return ((all(_OPEN_WORD_RE.fullmatch(v) for v in labels) or all(_ACCEPTED_WORD_RE.fullmatch(v) for v in labels))
            and all(attr(k) is None for k in ("data-cancellation-ref", "data-storno-ref", "data-cancelled-at"))
            and refund_field(row, CANCELLATION_REF_SUBSELECTORS) is None)


def _proof_time(raw: str | None, observed_at: float) -> float | None:
    """Only explicit epoch seconds. Never convert milliseconds or redate a row."""
    if (type(raw) is not str or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", raw)
            or not _is_finite_number(observed_at)):
        return None
    value = Decimal(raw)
    if not 0 < value <= Decimal(str(observed_at)) or Decimal(str(float(value))) != value:
        return None
    return float(value)


def _cancelled_label(value: str) -> bool:
    return type(value) is str and (value.lower() == "storno" or _CANCELLED_STRICT_RE.fullmatch(value) is not None)


def pilot_cancelled_proof(
    attr: Callable[[str], str | None], *, ticket_id: str, bookmaker: str, observed_at: float,
    raw_status: str, page_url: str, visible_ref: str | None, visible_status: str | None, visible_ticket: str | None,
) -> TicketIdCancelledProof | None:
    """Shared F/N receipt contract. Missing provenance is not a cancellation."""
    refs = [v for v in (attr("data-cancellation-ref"), attr("data-storno-ref"), visible_ref) if v is not None]
    statuses = (raw_status, attr("data-ticket-status"), attr("data-status"), visible_status)
    at = _proof_time(attr("data-cancelled-at"), observed_at)
    kind = attr("data-evidence-type")
    if (attr("data-bookmaker") != bookmaker or attr("data-ticket-id") != ticket_id
            or attr("data-id") not in (None, ticket_id) or visible_ticket not in (None, ticket_id)
            or not refs or not refs[0] or len(set(refs)) != 1
            or at is None or not kind
            or any(v is not None and not _cancelled_label(v) for v in statuses)):
        return None
    try:
        proof = TicketIdCancelledProof(ticket_id, bookmaker, refs[0], at, kind, raw_status, page_url)
        ev = DualProofCancellationEvidence(cancellation_proof=proof.to_cancellation_proof())
        return proof if ev.explicit_provider_evidence(observed_at=observed_at, completed_at=observed_at) else None
    except (ExecutionError, ValueError, TypeError):
        return None


def _matches_euro_amount(text: str, cents: int) -> bool:
    # Corroboration only: a visible number can never replace an absent/bad cents field.
    match = re.fullmatch(r"\+?\s*(?:(?:EUR|€)\s*([0-9]+[.,][0-9]{2})|([0-9]+[.,][0-9]{2})\s*(?:EUR|€))", text.strip())
    return bool(match and (match[1] or match[2]).replace(",", "").replace(".", "").lstrip("0") == str(cents))


def _consistent_credit_text(text: str, ticket_id: str, entry: str, cents: int) -> bool:
    if type(text) is not str:
        return False
    # Positive grammar for corroborating labels. An unidentified word, amount
    # or status is a conflict even when there are no numeric tokens.
    for identifier in (entry, ticket_id):
        text = re.sub(r"(?<![\w-])" + re.escape(identifier) + r"(?![\w-])", " ", text)
    amount = r"\+?\s*(?:EUR\s*\d+[.,]\d{2}|\d+[.,]\d{2}\s*(?:EUR|€))"
    if any(not _matches_euro_amount(t, cents) for t in re.findall(amount, text)):
        return False
    label = " ".join(re.sub(amount, " ", text).casefold().split())
    return label in {"", "storno", "refund", "refund for ticket — attributed", "vrátenie storno",
                     "storno vrátenie", "vrátenie vkladu - storno tiketu"}


def consistent_refund_metadata(cp: CancellationProof | None, lr: LedgerRefundConfirmation | None) -> bool:
    """Reject contradictions before dropping diagnostic text on the wire."""
    if cp is not None:
        if cp.metadata.keys() - {"raw_status_text"}:
            return False
        status = cp.metadata.get("raw_status_text", "")
        if status != "" and not _cancelled_label(status):
            return False
    if lr is not None:
        if lr.metadata.keys() - {"raw_description"}:
            return False
        description = lr.metadata.get("raw_description", "")
        if type(description) is not str or not _consistent_credit_text(
            description, lr.ticket_id, lr.ledger_entry_id, lr.refunded_cents,
        ):
            return False
    return True


_STATUS_ALIASES = ("data-credit-status", "data-ledger-status", "data-state")
_CREDIT_FLAGS = ("data-reversed", "data-pending")
_ENTRY_ALIASES = ("data-ledger-entry-id", "data-entry-id", "data-id")


def pilot_ledger_credit(
    attr: Callable[[str], str | None], *, ticket_id: str, bookmaker: str, observed_at: float,
    description: str, row_text: str, amount_text: str | None, visible_ticket: str | None,
    visible_entry: str | None,
) -> LedgerCreditProof | None:
    """Validate the same evidence in the active adapter and read-only reader."""
    entry = attr("data-ledger-entry-id")
    raw = attr("data-refunded-cents")
    at = _proof_time(attr("data-confirmed-at"), observed_at)
    currency, source = attr("data-currency"), attr("data-ledger-source")
    direction, kind = attr("data-direction"), attr("data-entry-type")
    status = attr("data-status")
    if (attr("data-bookmaker") != bookmaker or attr("data-ticket-id") != ticket_id
            or not status or attr("data-ledger-complete") != "true" or visible_ticket not in (None, ticket_id)
            or attr("data-id") not in (None, entry) or attr("data-reversal-of") is not None
            or any(attr(k) not in (None, status) for k in _STATUS_ALIASES)
            or any(attr(k) not in (None, "false") for k in (*_CREDIT_FLAGS, "data-has-more", "aria-busy"))
            or attr("data-ledger-empty") not in (None, "false")
            or not entry or visible_entry not in (None, entry) or attr("data-entry-id") not in (None, entry)
            or at is None or not source or not currency or type(raw) is not str
            or not re.fullmatch(r"[1-9][0-9]*", raw) or attr("data-amount-cents") not in (None, raw)
            or attr("data-evidence-type") not in (None, source)
            or any(attr(k) not in (None, "credit", "storno_refund") for k in ("data-tx-type", "data-type", "data-kind"))):
        return None
    try:
        cents = int(raw)
        for amount in (amount_text, attr("data-amount")):
            if amount is not None and not _matches_euro_amount(amount, cents):
                return None
        # Adjacent inline identity fields can run together in innerText. Only
        # remove the exact, separately verified pair; retain the amount and description.
        if visible_entry and visible_ticket:
            row_text = row_text.replace(visible_entry + visible_ticket, " ", 1)
        if set((attr("class") or "").split()) - {"ledger-row", "ledger-entry", "ledger-credit-row", "tx-credit"}:
            return None
        if not all(_consistent_credit_text(t, ticket_id, entry, cents) for t in (description, row_text)):
            return None
        proof = LedgerCreditProof(ticket_id, bookmaker, entry, cents, at, currency, source,
                                  sanitize_text(description), direction, kind,
                                  credit_finality(bookmaker, source, status), status, observed_at, REFUND_SCHEMA)
        ev = DualProofCancellationEvidence(ledger_refund=proof.to_ledger_refund_confirmation())
        return proof if ev.explicit_provider_evidence(observed_at=observed_at, completed_at=observed_at) else None
    except (ExecutionError, ValueError, TypeError):
        return None


def ledger_selector(selectors: Sequence[str], ticket_rows: Sequence[str] = ()) -> str:
    """Include unknown statuses on entry aliases and status-only counter-entries."""
    identifiers = ("data-ledger-entry-id", "data-entry-id", "data-ledger-status", "data-credit-status",
                   *_CREDIT_FLAGS, "data-reversal-of",
                   "data-ledger-source", "data-ledger-complete", "data-refunded-cents")
    statuses = sorted(REVERSED_CREDIT_STATUSES | PENDING_CREDIT_STATUSES)
    # Also inspect text on otherwise unclassified ticket rows. Ticket selectors
    # exclude only this catch-all, never explicit ledger or reversal signals.
    unclassified = "[data-ticket-id]" + "".join(f":not({s})" for s in ticket_rows)
    # Keep navigation controls in the collision scan. An accounting marker
    # always wins, even on a hidden control.
    generic_control = (":is(button,a[href]:not([hidden],[aria-label],[title],[data-state],[class],"
                       "[data-kind],[data-type],[data-confirmed-at],[data-cancellation-ref],[data-storno-ref],"
                       "[data-evidence-type],[aria-busy],[data-has-more],[data-ledger-empty]))"
                       ":not([data-ticket-id],[data-bookmaker],[data-status],[data-direction],"
                       "[data-entry-type],[data-tx-type],[data-amount],[data-amount-cents],[data-currency])")
    candidates = (*selectors, ".ledger-row", unclassified, *(f"[{k}]" for k in identifiers),
                  f"[data-id]:not({generic_control})", f"[data-state]:not({generic_control})",
                  *(f'[data-status="{s}" i]' for s in statuses),
                  "[data-has-more=true]", '[data-ledger-empty="true"]')
    return ",".join(dict.fromkeys(candidates))


def refund_selector(spec: Any) -> str:
    return ledger_selector(spec.ledger_credit_row, (*spec.open_ticket_row, *spec.ticket_receipt))


def _check_proof_document(frame, spec, check_budget):
    """Reject uninspected contexts and generated content absent from proof text."""
    from .cdp import ReadOnlyCdpFrame

    root = frame._get_root_node_id() if isinstance(frame, ReadOnlyCdpFrame) else frame._root_node_id()
    if type(root) is not int or root <= 0:
        raise StornoConfirmationError("refund_conflict")

    def selection():
        # Keep the existing independent limits for ticket and accounting rows.
        return tuple(_refund_node_ids(_refund_dom_read(frame, "DOM.querySelectorAll", nodeId=root, selector=sel))
                     for sel in (",".join((*spec.open_ticket_row, *spec.ticket_receipt)), refund_selector(spec)))

    pinned = selection()
    proof_ids = set(pinned[0]) | set(pinned[1])
    found = set()
    for i, (element, path) in enumerate(_refund_document(frame, root)):
        if i % 128 == 0:
            check_budget()
        if (element["localName"].lower() in ("iframe", "frame", "fencedframe", "object", "embed", "portal")
                or "contentDocument" in element or "shadowRoots" in element):
            raise StornoConfirmationError("refund_conflict")
        nid = element["nodeId"]
        if nid in proof_ids:
            found.add(nid)
        if (nid in proof_ids or proof_ids.intersection(path)) and "pseudoElements" in element:
            # Do not parse generated text, counters or images as provider data.
            raise StornoConfirmationError("refund_conflict")
    if found != proof_ids or pinned != selection():
        raise StornoConfirmationError("refund_conflict")


def require_clear_refund_view(scope, spec, check_budget=None):
    """Veto only: never turn a clean view into a receipt or a credit."""
    from ..adapters.driver import ActiveCdpPageDriver, PlaywrightPageDriver, ReadOnlyDriverPageView
    from .cdp import ReadOnlyCdpFrame

    if isinstance(scope, ReadOnlyDriverPageView):
        scope = scope._driver
    elif hasattr(scope, "context") and hasattr(scope, "locator"):  # Playwright Page in the read-only reader
        scope = PlaywrightPageDriver(scope)

    if check_budget is None:
        until = time.monotonic() + 3.0

        def check_budget():
            if time.monotonic() >= until:
                raise StornoConfirmationError("refund_conflict")

    selectors = tuple(dict.fromkeys((*getattr(spec, "storno_error_banner", ()), ".storno-error",
                                     *GENERIC_ALERT_SELECTORS)))
    try:
        check_budget()
        # Preserve the individual selector observations of the rejection
        # scan. Re-query their union afterwards to also catch new siblings.
        for selector in selectors:
            refund_banner_text(scope, selector, check_budget, veto_only=True)
        view = (nullcontext(scope) if isinstance(scope, (ActiveCdpPageDriver, ReadOnlyCdpFrame))
                else scope.refund_banner_frame())
        with view as frame:
            _check_proof_document(frame, spec, check_budget)
        refund_banner_text(scope, ",".join(selectors), check_budget, veto_only=True)
        check_budget()
    except Exception:
        # No diagnostic from a browser, CSS rule or an embedded page can escape.
        raise StornoConfirmationError("refund_conflict") from None


def _empty_panel(attr: Callable, bookmaker: str, ticket_id: str) -> bool:
    return (attr("data-ledger-empty") == "true" and attr("data-ledger-complete") == "true"
            and attr("data-bookmaker") == bookmaker
            and attr("data-ticket-id") == ticket_id
            and all(attr(k) in (None, "false") for k in ("data-has-more", "aria-busy"))
            and all(attr(k) is None for k in (*_ENTRY_ALIASES, *_STATUS_ALIASES, *_CREDIT_FLAGS,
                                              "data-reversal-of", "data-refunded-cents", "data-status",
                                              "data-ledger-source", "data-entry-type", "data-direction")))


def complete_empty_ledger(scope: Any, spec: Any, bookmaker: str, ticket_id: str) -> bool:
    # Re-check the whole union. A successful empty-panel lookup cannot repair
    # a failed or incomplete read of the other rows.
    rows = refund_nodes(scope, refund_selector(spec))
    if len(rows) != 1 or not refund_visible(rows[0]) or not _empty_panel(refund_attributes(rows[0]), bookmaker, ticket_id):
        return False
    _check_credit_mentions(scope, spec, None, ticket_id, rows)
    return True


def _mentions(identifier: str, text: str) -> bool:
    token = r"(?<![\w-])" + re.escape(identifier.casefold()) + r"(?![\w-])"
    return re.search(token, text.casefold()) is not None


def _check_credit_mentions(scope: Any, spec: Any, entry: str | None, ticket_id: str, scanned: Sequence[Any]) -> None:
    from .selectors import LEDGER_ENTRY_ID_SUBSELECTORS

    # Ticket summaries and arbitrary status labels are never proof. They can
    # still contradict an otherwise valid credit, in either DOM order. Bound
    # them separately so 100 tickets do not consume the ledger row allowance.
    extra = ",".join((*spec.open_ticket_row, *spec.ticket_receipt, "[data-status]", "[data-id]", "[data-state]"))
    for row in refund_nodes(scope, f":is({extra}):not(:is({refund_selector(spec)}))"):
        # A driver returning the very same object across selector unions
        # must not turn a verified entry's own label into a counter-entry.
        if any(row is prior for prior in scanned):
            continue
        attr = refund_attributes(row)
        # CSS equality cannot see padded statuses. Folding is a veto only;
        # neither a complete empty panel nor a credit can override it.
        statuses = (attr("data-status") or "", attr("data-state") or "")
        if any(s.strip().casefold() in REVERSED_CREDIT_STATUSES | PENDING_CREDIT_STATUSES for s in statuses):
            raise StornoConfirmationError("refund_conflict")
        texts = (refund_text(row, inner=True), refund_text(row), *statuses)
        if attr("href") is not None and attr("data-id") is not None:
            # Only plain navigation labels are known to be unrelated. No
            # descendants (including hidden ones), amount or status prose.
            if (refund_nodes(row, "*") or texts[1].strip().casefold() not in
                    {"menu", "home", "settings", "help", "domov", "nastavenia", "pomoc"}):
                raise StornoConfirmationError("refund_conflict")
            texts += (attr("href"), attr("data-id"))
        child_entry = refund_field(row, LEDGER_ENTRY_ID_SUBSELECTORS)
        if ((entry is None and child_entry is not None)
                or (entry is not None and (refund_collision(entry, attr("data-id"), attr("data-ticket-id"), child_entry)
                                           or any(_mentions(entry, text) for text in texts)))
                or (attr("data-ticket-id") != ticket_id and
                    (refund_collision(ticket_id, attr("data-id"), child_entry) or any(_mentions(ticket_id, t) for t in texts)))):
            raise StornoConfirmationError("refund_conflict")


def scan_refund_rows(scope: Any, spec: Any, *, bookmaker: str, ticket_id: str, observed_at: float,
                     strict: bool) -> LedgerCreditProof | None:
    """None means absent. At an ingestion boundary any invalid row aborts the pair."""
    from .selectors import (LEDGER_AMOUNT_SUBSELECTORS, LEDGER_DESCRIPTION_SUBSELECTORS,
                            LEDGER_ENTRY_ID_SUBSELECTORS, LEDGER_TICKET_ID_SUBSELECTORS)

    match = None
    empty = False
    seen = set()
    other_entries = set()
    other_text = []
    try:
        rows = refund_nodes(scope, refund_selector(spec))
        for row in rows:
            if id(row) in seen:
                continue
            seen.add(id(row))
            attr = refund_attributes(row)
            if attr("data-ledger-empty") == "true":
                if empty or match is not None or not refund_visible(row) or not _empty_panel(attr, bookmaker, ticket_id):
                    raise StornoConfirmationError("refund_conflict")
                empty = True
                continue
            if (attr("data-ledger-complete") not in (None, "true")
                    or any(attr(k) not in (None, "false") for k in ("data-has-more", "aria-busy"))):
                raise StornoConfirmationError("refund_conflict")
            raw = refund_text(row, inner=True)
            content = refund_text(row)
            desc = refund_field(row, LEDGER_DESCRIPTION_SUBSELECTORS) or raw
            visible = refund_field(row, LEDGER_TICKET_ID_SUBSELECTORS)
            visible_entry = refund_field(row, LEDGER_ENTRY_ID_SUBSELECTORS)
            tid = attr("data-ticket-id")
            other_ticket = (tid and tid.strip() and not refund_collision(ticket_id, tid, visible)
                            and not any(_mentions(ticket_id, value) for value in (raw, desc, content))
                            and attr("data-reversal-of") is None)
            # A separately identifiable original wager is not a refund candidate.
            wager = (re.fullmatch(r"Podanie tiketu " + re.escape(ticket_id) + r" \d+[.,]\d\d €", raw)
                    and desc == raw and attr("data-ticket-id") == ticket_id
                    and attr("data-tx-type") in (None, "debit")
                    and attr("class") in ("ledger-entry", "ledger-entry tx-debit")
                    and all(attr(k) is None for k in ("data-refunded-cents", "data-status", "data-reversal-of",
                                                       "data-entry-type", "data-direction", *_STATUS_ALIASES, *_CREDIT_FLAGS)))
            if other_ticket or wager:
                # Ticket labels cannot disown a ledger entry. Keep every alias,
                # even on a hidden row or a debit encountered before the credit.
                other_entries.update(attr(k) for k in _ENTRY_ALIASES)
                other_entries.add(visible_entry)
                other_text.extend((raw, desc, content))
                continue
            if empty or match is not None or not refund_visible(row):
                raise StornoConfirmationError("refund_conflict")
            match = pilot_ledger_credit(
                attr, ticket_id=ticket_id, bookmaker=bookmaker, observed_at=observed_at, description=desc,
                row_text=raw, amount_text=refund_field(row, LEDGER_AMOUNT_SUBSELECTORS),
                visible_ticket=visible, visible_entry=visible_entry,
            )
            if match is None:
                status = credit_finality(bookmaker, attr("data-ledger-source"), attr("data-status"))
                if status is CreditFinality.REVERSED:
                    raise StornoConfirmationError("refund_reversed")
                raise StornoConfirmationError("refund_nonfinal" if status is not CreditFinality.FINAL else "refund_conflict")
        if match is not None:
            entry = match.ledger_entry_id
            if refund_collision(entry, *other_entries) or any(_mentions(entry, value) for value in other_text):
                raise StornoConfirmationError("refund_conflict")
            _check_credit_mentions(scope, spec, entry, ticket_id, rows)
        return match
    except StornoConfirmationError:
        if strict:
            raise
        return None
    except Exception:
        if strict:
            raise StornoConfirmationError("refund_conflict") from None
        return None


@dataclass(frozen=True)
class DualProofRefundObservation:
    """Strictly separates ``ticket_id_cancelled_proof`` from ``ledger_credit_proof``.

    ``balance_delta_cents`` alone NEVER confirms a refund and raises ``BalanceDeltaInsufficientError``.
    """

    ticket_id: str
    bookmaker: str
    ticket_id_cancelled_proof: Optional[TicketIdCancelledProof]
    ledger_credit_proof: Optional[LedgerCreditProof]
    balance_delta_cents: Optional[int] = None
    observed_at: float = 0.0

    def __post_init__(self) -> None:
        object.__setattr__(self, "bookmaker", canonical_bookmaker(self.bookmaker))
        if self.balance_delta_cents is not None and (
            isinstance(self.balance_delta_cents, bool)
            or not isinstance(self.balance_delta_cents, int)
        ):
            raise TypeError("DualProofRefundObservation.balance_delta_cents must be an int or None")
        if not _is_finite_number(self.observed_at):
            raise ValueError("DualProofRefundObservation.observed_at must be a finite number")

    def to_evidence(self) -> DualProofCancellationEvidence:
        """Convert observed fields into ``DualProofCancellationEvidence`` without bypassing validation."""
        c_proof = (
            self.ticket_id_cancelled_proof.to_cancellation_proof()
            if self.ticket_id_cancelled_proof is not None
            else None
        )
        l_proof = (
            self.ledger_credit_proof.to_ledger_refund_confirmation()
            if self.ledger_credit_proof is not None
            else None
        )
        b_delta = (
            BalanceDeltaObservation(
                bookmaker=self.bookmaker,
                delta_cents=self.balance_delta_cents,
                observed_at=self.observed_at,
                ticket_id=self.ticket_id,
            )
            if self.balance_delta_cents is not None
            else None
        )
        evidence = DualProofCancellationEvidence(
            cancellation_proof=c_proof,
            ledger_refund=l_proof,
            balance_delta=b_delta,
        )
        if uses_pilot_refund_contract(self.bookmaker):
            validate_refund_finality(c_proof, l_proof, bookmaker=self.bookmaker, ticket_id=self.ticket_id,
                                     observed_at=self.observed_at, received_at=self.observed_at)
        return evidence

    def validate_or_raise(
        self,
        expected_stake_cents: int,
        accepted_at: float,
    ) -> DualProofCancellationEvidence:
        """Validate BOTH independent proofs strictly or raise fail-closed storno/balance-delta error."""
        if (
            self.balance_delta_cents is not None
            and (self.ticket_id_cancelled_proof is None or self.ledger_credit_proof is None)
        ):
            raise BalanceDeltaInsufficientError(
                "Balance delta alone cannot confirm storno refund; both ticket_id_cancelled_proof "
                "and independent ledger_credit_proof are required"
            )
        if self.ticket_id_cancelled_proof is None:
            raise StornoConfirmationError(
                "Missing ticket_id_cancelled_proof; independent ledger credit alone is insufficient"
            )
        if self.ledger_credit_proof is None:
            raise StornoConfirmationError(
                "Missing ledger_credit_proof; ticket-ID cancellation proof alone is insufficient"
            )

        evidence = self.to_evidence()
        evidence.validate_complete(
            ticket_id=self.ticket_id,
            bookmaker=canonical_bookmaker(self.bookmaker),
            expected_refund_cents=expected_stake_cents,
            accepted_at=accepted_at,
            received_at=self.observed_at if uses_pilot_refund_contract(self.bookmaker) else None,
        )
        return evidence

    def is_dual_proof_complete(self, expected_stake_cents: int, accepted_at: float) -> bool:
        try:
            self.validate_or_raise(
                expected_stake_cents=expected_stake_cents,
                accepted_at=accepted_at,
            )
        except (ExecutionError, ValueError, TypeError):
            return False
        return True


@dataclass(frozen=True)
class TicketReceiptSnapshot:
    """Read-only snapshot of a ticket receipt, storno state, cap banner, and dual-proof refund evidence."""

    bookmaker: str
    observed_at: float
    ticket_id: Optional[str]
    status: TicketReadStatus
    match_text: Optional[str]
    selection_text: Optional[str]
    odds: Optional[Decimal]
    stake_cents: Optional[int]
    offered_max_stake_cents: Optional[int]
    stake_cap_banner: StakeCapBanner
    storno_state: StornoButtonState
    ticket_id_cancelled_proof: Optional[TicketIdCancelledProof]
    ledger_credit_proof: Optional[LedgerCreditProof]
    dual_proof_refund: Optional[DualProofRefundObservation]
    gate: AccessGateVerdict
    page_url: str
    frame_origin: Optional[str] = None
    selector_status: str = SELECTOR_STATUS_PROVISIONAL_PILOT
    warnings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "bookmaker", canonical_bookmaker(self.bookmaker))
        if not _is_finite_number(self.observed_at):
            raise ValueError("TicketReceiptSnapshot.observed_at must be a finite number")
        if not isinstance(self.status, TicketReadStatus):
            raise TypeError("TicketReceiptSnapshot.status must be a TicketReadStatus")
        if self.odds is not None:
            object.__setattr__(self, "odds", coerce_exact_odds(self.odds, "odds"))
        _require_optional_strict_int(self.stake_cents, "stake_cents", allow_zero=True)
        _require_optional_strict_int(
            self.offered_max_stake_cents, "offered_max_stake_cents", allow_zero=True
        )
        if not isinstance(self.stake_cap_banner, StakeCapBanner):
            raise TypeError("TicketReceiptSnapshot.stake_cap_banner must be a StakeCapBanner")
        if not isinstance(self.storno_state, StornoButtonState):
            raise TypeError("TicketReceiptSnapshot.storno_state must be a StornoButtonState")
        if not isinstance(self.gate, AccessGateVerdict):
            raise TypeError("TicketReceiptSnapshot.gate must be an AccessGateVerdict")
        object.__setattr__(self, "warnings", tuple(self.warnings))

    def to_provider_outcome_proof(
        self,
        *,
        proof_ref: Optional[str] = None,
        evidence_type: str = "provider_receipt",
    ) -> Optional[ProviderOutcomeProof]:
        """Build a ``ProviderOutcomeProof`` if the receipt was read cleanly without an access gate."""
        if self.gate.blocked or any(w in _REFUND_ERRORS for w in self.warnings):
            return None
        ref = proof_ref or (
            f"ro-receipt:{self.bookmaker}:{self.ticket_id}" if self.ticket_id else None
        )
        if not ref:
            return None
        return ProviderOutcomeProof(
            bookmaker=self.bookmaker,
            proof_ref=ref,
            observed_at=self.observed_at,
            ticket_id=self.ticket_id,
            evidence_type=evidence_type,
            metadata={
                "status": self.status.value,
                "page_url": sanitize_text(self.page_url),
                "frame_origin": self.frame_origin,
                "selector_status": self.selector_status,
            },
        )

    def to_ticket_status_result(
        self,
        *,
        accepted_at: Optional[float] = None,
    ) -> TicketStatusResult:
        """Convert this read-only receipt snapshot into a ``TicketStatusResult`` DTO."""
        meta = {
            "page_url": sanitize_text(self.page_url),
            "frame_origin": self.frame_origin,
            "selector_status": self.selector_status,
            "gate_kind": self.gate.kind.value,
            "warnings": list(self.warnings),
        }
        if self.gate.blocked:
            return TicketStatusResult(
                status=TicketStatus.UNKNOWN,
                bookmaker=self.bookmaker,
                observed_at=self.observed_at,
                ticket_id=self.ticket_id,
                reason=f"access_gate_blocked:{self.gate.kind.value}:{self.gate.reason}",
                metadata=meta,
            )

        dual_ev: Optional[DualProofCancellationEvidence] = None
        if self.dual_proof_refund is not None:
            try:
                dual_ev = self.dual_proof_refund.to_evidence()
            except ExecutionError:
                dual_ev = None

        provider_proof = self.to_provider_outcome_proof()

        has_confirmed_fields = (
            bool(self.ticket_id)
            and self.stake_cents is not None
            and self.stake_cents > 0
            and self.odds is not None
            and accepted_at is not None
        )

        if self.status == TicketReadStatus.CANCELLED:
            return TicketStatusResult(
                status=TicketStatus.CANCELLED,
                bookmaker=self.bookmaker,
                observed_at=self.observed_at,
                ticket_id=self.ticket_id,
                provider_proof=provider_proof,
                dual_proof=dual_ev,
                reason="ticket_cancelled",
                metadata=meta,
            )
        if self.status == TicketReadStatus.REJECTED:
            return TicketStatusResult(
                status=TicketStatus.REJECTED,
                bookmaker=self.bookmaker,
                observed_at=self.observed_at,
                ticket_id=self.ticket_id,
                provider_proof=provider_proof,
                reason="ticket_rejected",
                metadata=meta,
            )
        if self.status == TicketReadStatus.ACCEPTED:
            if has_confirmed_fields:
                is_capped = (
                    self.stake_cap_banner.detected
                    and self.offered_max_stake_cents is not None
                    and self.stake_cents is not None
                    and self.stake_cents <= self.offered_max_stake_cents
                )
                return TicketStatusResult(
                    status=TicketStatus.CAPPED if is_capped else TicketStatus.CONFIRMED,
                    bookmaker=self.bookmaker,
                    observed_at=self.observed_at,
                    ticket_id=self.ticket_id,
                    accepted_cents=self.stake_cents,
                    accepted_odds=self.odds,
                    accepted_at=accepted_at,
                    provider_proof=provider_proof,
                    reason="ticket_capped" if is_capped else "ticket_confirmed",
                    metadata=meta,
                )
            return TicketStatusResult(
                status=TicketStatus.UNKNOWN,
                bookmaker=self.bookmaker,
                observed_at=self.observed_at,
                ticket_id=self.ticket_id,
                provider_proof=provider_proof,
                reason="accepted_receipt_missing_required_fields",
                metadata=meta,
            )
        if self.status == TicketReadStatus.OPEN:
            return TicketStatusResult(
                status=TicketStatus.PENDING,
                bookmaker=self.bookmaker,
                observed_at=self.observed_at,
                ticket_id=self.ticket_id,
                accepted_cents=self.stake_cents if (self.stake_cents and self.stake_cents > 0) else None,
                accepted_odds=self.odds,
                accepted_at=accepted_at,
                provider_proof=provider_proof,
                reason="ticket_open",
                metadata=meta,
            )
        if self.status == TicketReadStatus.SETTLED and has_confirmed_fields:
            return TicketStatusResult(
                status=TicketStatus.CONFIRMED,
                bookmaker=self.bookmaker,
                observed_at=self.observed_at,
                ticket_id=self.ticket_id,
                accepted_cents=self.stake_cents,
                accepted_odds=self.odds,
                accepted_at=accepted_at,
                provider_proof=provider_proof,
                reason="ticket_settled",
                metadata=meta,
            )
        return TicketStatusResult(
            status=TicketStatus.UNKNOWN,
            bookmaker=self.bookmaker,
            observed_at=self.observed_at,
            ticket_id=self.ticket_id,
            provider_proof=provider_proof,
            dual_proof=dual_ev,
            reason=f"ticket_status_{self.status.value}",
            metadata=meta,
        )


# ---------------------------------------------------------------------------
# Secret sanitization & ReadOnlyProbeReport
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
        "refresh_token",
        "id_token",
        "auth_token",
        "csrf_token",
        "xsrf_token",
        "session",
        "session_id",
        "sessionid",
        "phpsessid",
        "jsessionid",
        "cf_clearance",
        "password",
        "passwd",
        "pwd",
        "pass",
        "secret",
        "client_secret",
        "api_key",
        "apikey",
        "x-api-key",
        "x-auth-token",
        "private_key",
        "credential",
        "credentials",
        "proxy_password",
        "proxy_pass",
        "proxy_auth",
        "jwt",
        "bearer",
    }
)
_SENSITIVE_KEY_TOKENS: frozenset[str] = frozenset(
    {
        "cookie",
        "cookies",
        "authorization",
        "token",
        "password",
        "passwd",
        "pwd",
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

_URL_CREDS_RE = re.compile(
    r"\b([a-zA-Z][a-zA-Z0-9+.-]*://)([^\s/@:]+):([^\s/@]+)@"
)
_AUTH_SCHEME_RE = re.compile(
    r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{4,}\b",
    re.IGNORECASE,
)
_JWT_RE = re.compile(
    r"\beyJ[A-Za-z0-9_-]{6,}\.eyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\b"
)
_QUERY_SECRET_RE = re.compile(
    r"([?&](?:token|access_token|refresh_token|id_token|auth|password|passwd|pwd|secret|session|session_id|sid|cookie|api_key|apikey|jwt)=)[^&#\s]+",
    re.IGNORECASE,
)
_HEADER_SECRET_LINE_RE = re.compile(
    r"(?im)^((?:set-cookie|cookie|authorization|proxy-authorization)\s*:\s*).+$"
)
_INLINE_KV_SECRET_RE = re.compile(
    r"(?i)\b((?:password|passwd|pwd|cookie|set-cookie|authorization|proxy-authorization|access_token|refresh_token|api_key|apikey|session_id|sessionid|cf_clearance)\s*[:=]\s*)([^\s,;\"']+)"
)


def _is_sensitive_key(key: str) -> bool:
    norm = key.strip().lower()
    if norm in _SENSITIVE_KEY_EXACT:
        return True
    parts = [p for p in re.split(r"[^a-z0-9]+", norm) if p]
    return any(p in _SENSITIVE_KEY_TOKENS for p in parts)


def sanitize_text(value: str) -> str:
    """Strip proxy credentials, Bearer/Basic tokens, JWTs, cookies, and passwords from text."""
    if not isinstance(value, str) or not value:
        return value
    out = _URL_CREDS_RE.sub(r"\1<REDACTED>@", value)
    out = _JWT_RE.sub("<REDACTED_JWT>", out)
    out = _AUTH_SCHEME_RE.sub(lambda m: f"{m.group(1)} <REDACTED>", out)
    out = _QUERY_SECRET_RE.sub(r"\1<REDACTED>", out)
    out = _HEADER_SECRET_LINE_RE.sub(r"\1<REDACTED>", out)
    out = _INLINE_KV_SECRET_RE.sub(r"\1<REDACTED>", out)
    return out


def sanitize_payload(value: Any) -> Any:
    """Recursively serialize and sanitize any payload/dataclass into JSON-safe secret-free data."""
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, Fraction):
        return f"{value.numerator}/{value.denominator}"
    if isinstance(value, Enum):
        return sanitize_payload(value.value)
    if isinstance(value, str):
        return sanitize_text(value)
    if isinstance(value, bytes):
        return "<REDACTED_BYTES>"
    if is_dataclass(value) and not isinstance(value, type):
        return sanitize_payload(asdict(value))
    if isinstance(value, Mapping):
        clean: dict[str, Any] = {}
        for k, v in value.items():
            ks = str(k)
            if _is_sensitive_key(ks):
                clean[ks] = "<REDACTED>"
            else:
                clean[ks] = sanitize_payload(v)
        return clean
    if isinstance(value, (list, tuple, set, frozenset)):
        return [sanitize_payload(item) for item in value]
    return sanitize_text(str(value))


@dataclass(frozen=True)
class ReadOnlyProbeReport:
    """Full structured read-only inspection report emitted by ``probe_readonly_page``."""

    bookmaker: str
    page_url: str
    observed_at: float
    readonly_mode: bool = True
    gate: AccessGateVerdict = field(default_factory=AccessGateVerdict.clear)
    betslip: Optional[BetslipSnapshot] = None
    open_tickets: Optional[OpenTicketsSnapshot] = None
    ticket_receipt: Optional[TicketReceiptSnapshot] = None
    storno_state: Optional[StornoButtonState] = None
    stake_cap_banner: Optional[StakeCapBanner] = None
    frame_origin: Optional[str] = None
    page_title: str = ""
    warnings: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "bookmaker", canonical_bookmaker(self.bookmaker))
        if not _is_finite_number(self.observed_at):
            raise ValueError("ReadOnlyProbeReport.observed_at must be a finite number")
        if self.readonly_mode is not True:
            raise ReadOnlyLockViolationError("ReadOnlyProbeReport.readonly_mode must be True")
        if not isinstance(self.gate, AccessGateVerdict):
            raise TypeError("ReadOnlyProbeReport.gate must be an AccessGateVerdict")
        object.__setattr__(self, "warnings", tuple(self.warnings))

    def to_sanitized_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict with all secrets/tokens/cookies/proxy creds stripped."""
        result = sanitize_payload(self)
        assert isinstance(result, dict)
        return result


__all__ = [
    "ALL_READONLY_BOOKMAKERS",
    "AccessGateBlockedError",
    "AccessGateKind",
    "AccessGateSignals",
    "AccessGateVerdict",
    "BetslipSelection",
    "BetslipSnapshot",
    "DualProofRefundObservation",
    "LedgerCreditProof",
    "OpenTicketRecord",
    "OpenTicketsSnapshot",
    "PHASE_B_LIVE_EXECUTION_ENV",
    "PHASE_B_READONLY_ONLY_ENV",
    "ReadOnlyLockViolationError",
    "ReadOnlyProbeReport",
    "ReadOnlyProxyConfigError",
    "SELECTOR_STATUS_PROVISIONAL_PILOT",
    "SELECTOR_STATUS_VERIFIED_R18",
    "StakeCapBanner",
    "StornoButtonState",
    "TicketIdCancelledProof",
    "TicketReadStatus",
    "TicketReceiptSnapshot",
    "assert_readonly_pilot_locks",
    "build_storno_policy_summary",
    "get_storno_capability",
    "parse_countdown_seconds",
    "parse_eur_cents",
    "parse_odds_decimal",
    "parse_stake_cap_text",
    "parse_ticket_status",
    "sanitize_payload",
    "sanitize_text",
]
