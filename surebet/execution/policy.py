"""R16/R18 execution policy evaluator (Bratislava hours/DST, caps, holds, spacing, direction, pair risk, freshness, two-tier settlement).

Matches repository contracts in ``surebet/execution_policy.py``,
``surebet/inspector/redesign/bettracker_policy.py`` (including ``lab-lean``
BUG-16 active holds / negative-cap fail-closed and BUG-17 exposure symmetry),
``surebet/ingestion/freshness.py``, and ``surebet/settlement_tiers.py``
(including R18 Tier-2 postponement honesty).
Pure Python stdlib only, 100% offline.
"""
from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from fractions import Fraction
from typing import Any
from zoneinfo import ZoneInfo

from . import pilot_settlement, settlement_gate
from .calculator import (
    _fraction_floor_decimal_4,
    parse_price_fraction,
)
from .storno import canonical_bookmaker, get_storno_rule

BRATISLAVA_TZ = ZoneInfo("Europe/Bratislava")
_HM_RE = re.compile(r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
_PAIR_SPLIT_RE = re.compile(r"\s*(?:×|\||/)\s*|\s+[xX]\s+")
DEFAULT_BLOCKED_BOOKMAKER_PAIRS: tuple[tuple[str, str], ...] = (("Stake", "Synottip"),)
_MAX_EUR_POLICY = Fraction(1_000_000, 1)

# R18 documented calendar postponement windows per canonical bookmaker
# (aligned with ``surebet/settlement_tiers.py:_BOOKS`` and ``docs/SETTLEMENT_COVERAGE_LEDGER.md``).
# Matching a single calendar window NEVER auto-proves postponement='verified'.
BOOKMAKER_POSTPONEMENT_WINDOWS: dict[str, str | None] = {
    "FortunaSK": "D+1",
    "Tipos": "D+2",
    "NikeSK": "24h",
    "MonacoBetSK": "12h",
    "TipsportSK": "12h",
    "Synottip": None,
    "Stake": "48h",
}


class PolicyConfigError(ValueError):
    """Raised when an execution policy configuration is invalid."""


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite_num(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, Decimal):
        return value.is_finite()
    if isinstance(value, Fraction):
        return True
    if isinstance(value, (int, float)):
        try:
            return math.isfinite(float(value))
        except OverflowError:
            return False
    return False


def _to_exact_decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, int):
        try:
            if not math.isfinite(float(value)):
                return None
        except OverflowError:
            return None
        return Decimal(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return Decimal(str(value))
    return None


def _to_exact_fraction(value: Any) -> Fraction | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, Fraction):
        return value
    if isinstance(value, int):
        return Fraction(value, 1)
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None
        return Fraction(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return Fraction(Decimal(str(value)))
    return None


def _normalize_timestamp(ts: float | int | datetime) -> float:
    """Validate and convert UTC Unix epoch or aware datetime (rejecting naive & nonexistent DST wall times)."""
    if isinstance(ts, datetime):
        if ts.tzinfo is None or ts.utcoffset() is None:
            raise ValueError("Naive datetime is forbidden; provide an aware datetime or UTC Unix timestamp")
        rt = ts.astimezone(timezone.utc).astimezone(ts.tzinfo)
        if rt.replace(tzinfo=None) != ts.replace(tzinfo=None):
            raise ValueError(f"Nonexistent DST wall time is forbidden: {ts!r}")
        return ts.timestamp()
    if not _is_finite_num(ts):
        raise ValueError(f"Invalid timestamp: {ts!r}")
    return float(ts)


def bratislava_local_dt(ts: float | int | datetime) -> datetime:
    """Convert UTC Unix timestamp or aware datetime to Europe/Bratislava aware datetime."""
    if isinstance(ts, datetime):
        _normalize_timestamp(ts)
        return ts.astimezone(BRATISLAVA_TZ)
    if not _is_finite_num(ts):
        raise ValueError(f"Invalid timestamp: {ts!r}")
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).astimezone(BRATISLAVA_TZ)
    except (OverflowError, OSError, ValueError) as exc:
        raise ValueError(f"Invalid timestamp: {ts!r}") from exc


def bratislava_day_bounds(ts: float | int | datetime) -> tuple[float, float]:
    """Return ``(day_start_ts, next_day_start_ts)`` for Europe/Bratislava day containing ``ts``.

    Handles 23-hour spring-forward and 25-hour fall-back DST transition days accurately.
    """
    local = bratislava_local_dt(ts)
    d = local.date()
    start_dt = datetime(d.year, d.month, d.day, tzinfo=BRATISLAVA_TZ)
    next_d = d + timedelta(days=1)
    end_dt = datetime(next_d.year, next_d.month, next_d.day, tzinfo=BRATISLAVA_TZ)
    return (start_dt.timestamp(), end_dt.timestamp())


def is_within_active_hours(ts: float | int | datetime, start_hm: str, end_hm: str) -> tuple[bool, str]:
    """Evaluate ``[start_hm, end_hm)`` in Europe/Bratislava, including overnight windows."""
    if not isinstance(start_hm, str) or not isinstance(end_hm, str):
        raise PolicyConfigError(f"Invalid HH:MM window types: {start_hm!r}..{end_hm!r}")
    if not _HM_RE.fullmatch(start_hm) or not _HM_RE.fullmatch(end_hm):
        raise PolicyConfigError(f"Invalid HH:MM window: {start_hm!r}..{end_hm!r}")
    if start_hm == end_hm:
        raise PolicyConfigError("active_hours start and end must differ")
    hm = bratislava_local_dt(ts).strftime("%H:%M")
    if start_hm < end_hm:
        return (start_hm <= hm < end_hm, hm)
    return (hm >= start_hm or hm < end_hm, hm)


def _parse_pair_spec(item: Any) -> tuple[str, str]:
    """Parse a 2-bookmaker pair from a 2-element iterable or R18 pair string (e.g. ``'Stake × Synottip'``)."""
    if isinstance(item, str):
        parts = [part.strip() for part in _PAIR_SPLIT_RE.split(item.strip()) if part.strip()]
        if len(parts) != 2:
            raise PolicyConfigError(f"Invalid blocked bookmaker pair: {item!r}")
        members: list[Any] = parts
    elif isinstance(item, bytes) or not isinstance(item, Iterable):
        raise PolicyConfigError(f"Invalid blocked bookmaker pair: {item!r}")
    else:
        members = list(item)
        if len(members) != 2:
            raise PolicyConfigError(f"Each blocked pair must have exactly 2 bookmakers, got {item!r}")
    try:
        c1 = canonical_bookmaker(members[0])
        c2 = canonical_bookmaker(members[1])
    except (TypeError, ValueError) as exc:
        raise PolicyConfigError(f"Invalid bookmaker in blocked_bookmaker_pairs: {item!r}") from exc
    if c1.casefold() == c2.casefold():
        raise PolicyConfigError(f"Blocked pair must contain 2 distinct bookmakers, got {item!r}")
    a, b = sorted((c1, c2))
    return (a, b)


def _normalize_blocked_pairs(raw: Any) -> tuple[tuple[str, str], ...]:
    if raw is None:
        return ()
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Iterable):
        raise PolicyConfigError("blocked_bookmaker_pairs must be an iterable of 2-bookmaker pairs")
    pairs: set[tuple[str, str]] = set()
    for item in raw:
        pairs.add(_parse_pair_spec(item))
    return tuple(sorted(pairs))


def infer_r18_postponement_tier(legs: Sequence[Any], sport: str | None = None) -> str:
    """Return honest R18 Tier-2 postponement status (``'different'`` or ``'unverified'``; NEVER ``'verified'``).

    Mirrors ``surebet/settlement_tiers.py`` and ``docs/SETTLEMENT_COVERAGE_LEDGER.md``:
    - ``tennis`` and ``tabletennis`` always return ``'unverified'``.
    - On other sports, >= 2 distinct known bookmaker calendar windows return ``'different'``.
    - A shared window does not override different abandonment obligations.
    """
    sport_norm = sport.strip().lower() if isinstance(sport, str) else ""
    if sport_norm in ("tennis", "tabletennis"):
        return "unverified"
    books: set[str] = set()
    windows: set[str] = set()
    for leg in legs:
        raw_bm = leg.get("bookmaker") if isinstance(leg, Mapping) else getattr(leg, "bookmaker", None)
        if not isinstance(raw_bm, str) or not raw_bm.strip():
            continue
        cb = canonical_bookmaker(raw_bm)
        books.add(cb)
        win = BOOKMAKER_POSTPONEMENT_WINDOWS.get(cb)
        if cb == "Stake" and sport_norm and sport_norm not in ("soccer", "volleyball"):
            win = None
        if win:
            windows.add(win)
    if len(books) < 2:
        return "unverified"
    from ..settlement_profiles import TEAM_SPORTS, postponement_status
    if sport_norm in TEAM_SPORTS:
        families = {("PERIX" if b == "MonacoBetSK" else b.removesuffix("SK")) for b in books
                    if b != "Stake" or sport_norm in ("soccer", "volleyball")}
        return "different" if postponement_status(sport_norm, "", families) == "different" else "unverified"
    return "different" if len(windows) > 1 else "unverified"


def _parse_r16_exact_eur_cents(value: Any, *, field_name: str, min_eur: Fraction, max_eur: Fraction) -> int:
    """Validate R16 EUR setting with exact cent precision (BUG-12 & BUG-16)."""
    if isinstance(value, bool):
        raise PolicyConfigError(f"{field_name} cannot be a boolean")
    if not isinstance(value, (int, float, Decimal, Fraction)):
        raise PolicyConfigError(f"{field_name} must be numeric, got {value!r}")
    rat = _to_exact_fraction(value)
    if rat is None:
        raise PolicyConfigError(f"{field_name} must be finite, got {value!r}")
    if rat < min_eur or rat > max_eur:
        raise PolicyConfigError(f"{field_name} out of allowed bounds [{min_eur}, {max_eur}]: {value!r}")
    scaled = rat * 100
    if scaled.denominator != 1:
        raise PolicyConfigError(f"{field_name} must have exact cent precision (<= 2 decimals), got {value!r}")
    return int(scaled.numerator)


@dataclass(frozen=True)
class ExecutionPolicy:
    """R16 execution policy parameters and safety thresholds."""

    daily_ticket_limit: int | None = 4
    daily_turnover_cap_cents: int | None = 0
    per_arb_cap_cents: int | None = 2500
    per_leg_cap_cents: int | None = 1500
    active_hours_start: str | None = "08:00"
    active_hours_end: str | None = "22:00"
    spacing_sec: int = 0
    two_leg_only: bool = True
    max_odds_age_sec: float = 30.0
    high_profit_threshold_pct: float = 10.0
    high_profit_max_age_sec: float = 15.0
    high_roi_reconfirm_threshold_pct: float = 20.0
    high_roi_reconfirm_max_age_sec: float = 15.0
    clock_ahead_sec: float = 5.0
    require_verified_completed_settlement: bool = True
    require_verified_postponement_settlement: bool = False
    require_verified_identity: bool = True
    require_online_cancellable_leg1: bool = True
    block_jurisdiction_blocked: bool = True
    require_review_approval_for_incomparable: bool = True
    enforce_storno_window_before_leg2: bool = True
    storno_safety_margin_sec: float = 0.0
    blocked_bookmaker_pairs: tuple[tuple[str, str], ...] = DEFAULT_BLOCKED_BOOKMAKER_PAIRS
    kill_switch_active: bool = False

    def __post_init__(self) -> None:
        if self.daily_ticket_limit is not None:
            if not _is_strict_int(self.daily_ticket_limit) or self.daily_ticket_limit < 0:
                raise PolicyConfigError("daily_ticket_limit must be None or non-negative int")
        for fname in ("daily_turnover_cap_cents", "per_arb_cap_cents", "per_leg_cap_cents"):
            val = getattr(self, fname)
            if val is not None and (not _is_strict_int(val) or val < 0):
                raise PolicyConfigError(f"{fname} must be None or non-negative int")
        if (self.active_hours_start is None) != (self.active_hours_end is None):
            raise PolicyConfigError("active_hours_start and active_hours_end must both be set or both None")
        if self.active_hours_start is not None and self.active_hours_end is not None:
            if not isinstance(self.active_hours_start, str) or not _HM_RE.fullmatch(self.active_hours_start):
                raise PolicyConfigError(f"Invalid active_hours_start: {self.active_hours_start!r}")
            if not isinstance(self.active_hours_end, str) or not _HM_RE.fullmatch(self.active_hours_end):
                raise PolicyConfigError(f"Invalid active_hours_end: {self.active_hours_end!r}")
            if self.active_hours_start == self.active_hours_end:
                raise PolicyConfigError("active_hours_start and active_hours_end must differ")
        if not _is_strict_int(self.spacing_sec) or self.spacing_sec < 0:
            raise PolicyConfigError("spacing_sec must be a non-negative int")
        for bname in (
            "two_leg_only",
            "require_verified_completed_settlement",
            "require_verified_postponement_settlement",
            "require_verified_identity",
            "require_online_cancellable_leg1",
            "block_jurisdiction_blocked",
            "require_review_approval_for_incomparable",
            "enforce_storno_window_before_leg2",
            "kill_switch_active",
        ):
            if type(getattr(self, bname)) is not bool:
                raise PolicyConfigError(f"{bname} must be a bool")
        if not _is_finite_num(self.storno_safety_margin_sec) or float(self.storno_safety_margin_sec) < 0:
            raise PolicyConfigError("storno_safety_margin_sec must be a non-negative finite number")
        for fname in (
            "max_odds_age_sec",
            "high_profit_threshold_pct",
            "high_profit_max_age_sec",
            "high_roi_reconfirm_threshold_pct",
            "high_roi_reconfirm_max_age_sec",
            "clock_ahead_sec",
        ):
            val = getattr(self, fname)
            if not _is_finite_num(val) or float(val) <= 0:
                raise PolicyConfigError(f"{fname} must be a positive finite number")
        if _to_exact_fraction(self.high_profit_max_age_sec) > _to_exact_fraction(self.max_odds_age_sec):  # type: ignore[operator]
            raise PolicyConfigError("high_profit_max_age_sec cannot exceed max_odds_age_sec")
        if _to_exact_fraction(self.high_roi_reconfirm_max_age_sec) > _to_exact_fraction(self.max_odds_age_sec):  # type: ignore[operator]
            raise PolicyConfigError("high_roi_reconfirm_max_age_sec cannot exceed max_odds_age_sec")
        norm_pairs = _normalize_blocked_pairs(self.blocked_bookmaker_pairs)
        object.__setattr__(self, "blocked_bookmaker_pairs", norm_pairs)

    @classmethod
    def from_r16_dict(cls, raw: Mapping[str, Any]) -> ExecutionPolicy:
        """Build ExecutionPolicy from ``surebet/execution_policy.py`` dict representation."""
        if not isinstance(raw, Mapping):
            raise PolicyConfigError("R16 policy must be a mapping")
        required = {"leg_limit", "daily_limit", "daily_cap", "start", "end", "spacing", "two_only", "stake"}
        missing = required - set(raw.keys())
        if missing:
            raise PolicyConfigError(f"Missing R16 policy keys: {sorted(missing)}")
        if type(raw["two_only"]) is not bool:
            raise PolicyConfigError("two_only must be a bool")
        daily_limit = raw["daily_limit"]
        if not _is_strict_int(daily_limit) or not 1 <= daily_limit <= 10000:
            raise PolicyConfigError("daily_limit must be int in 1..10000")
        spacing_min = raw["spacing"]
        if not _is_strict_int(spacing_min) or not 0 <= spacing_min <= 1440:
            raise PolicyConfigError("spacing must be int minutes in 0..1440")

        leg_cents = _parse_r16_exact_eur_cents(
            raw["leg_limit"], field_name="leg_limit", min_eur=Fraction(0, 1), max_eur=_MAX_EUR_POLICY
        )
        daily_cap_cents = _parse_r16_exact_eur_cents(
            raw["daily_cap"], field_name="daily_cap", min_eur=Fraction(0, 1), max_eur=_MAX_EUR_POLICY
        )
        stake_cents = _parse_r16_exact_eur_cents(
            raw["stake"], field_name="stake", min_eur=Fraction(1, 1), max_eur=_MAX_EUR_POLICY
        )

        # Reconcile optional R18 pair-risk fields from ``surebet/execution_policy.py`` fail-closed
        # (never silently dropping DEFAULT_BLOCKED_BOOKMAKER_PAIRS).
        blocked_pairs_list: list[tuple[str, str]] = list(DEFAULT_BLOCKED_BOOKMAKER_PAIRS)
        if "double_no_storno_action" in raw and raw["double_no_storno_action"] is not None:
            action = raw["double_no_storno_action"]
            if not isinstance(action, str) or action not in ("warn", "block"):
                raise PolicyConfigError(f"Invalid double_no_storno_action: {action!r}")
        if "blocked_pairs" in raw and raw["blocked_pairs"] is not None:
            raw_bp = raw["blocked_pairs"]
            if isinstance(raw_bp, (str, bytes)) or not isinstance(raw_bp, Iterable):
                raise PolicyConfigError("blocked_pairs must be an iterable of bookmaker pairs")
            for item in raw_bp:
                blocked_pairs_list.append(_parse_pair_spec(item))
        if "pair_risk_overrides" in raw and raw["pair_risk_overrides"] is not None:
            raw_ov = raw["pair_risk_overrides"]
            if not isinstance(raw_ov, Mapping):
                raise PolicyConfigError("pair_risk_overrides must be a mapping")
            for raw_pair, raw_action in raw_ov.items():
                pair_spec = _parse_pair_spec(raw_pair)
                if not isinstance(raw_action, str) or raw_action not in ("warn", "block", "allow"):
                    raise PolicyConfigError(f"Invalid pair_risk_overrides action: {raw_action!r}")
                if raw_action == "block":
                    blocked_pairs_list.append(pair_spec)

        return cls(
            daily_ticket_limit=daily_limit,
            daily_turnover_cap_cents=daily_cap_cents,
            per_arb_cap_cents=stake_cents,
            per_leg_cap_cents=leg_cents,
            active_hours_start=raw["start"],
            active_hours_end=raw["end"],
            spacing_sec=spacing_min * 60,
            two_leg_only=raw["two_only"],
            blocked_bookmaker_pairs=tuple(blocked_pairs_list),
        )


@dataclass(frozen=True)
class LegQuote:
    """Native leg quote & identity snapshot evaluated by policy and state machine."""

    bookmaker: str
    price: Any
    outcome: str = ""
    fixture: str = ""
    market_id: str = ""
    selection_id: str = ""
    confirmed_at: float | None = None
    status: str = "open"
    currency: str = "EUR"
    semantics: Mapping[str, Any] | None = None
    event_start_at: float | None = None
    is_live: bool = False
    storno_verified: bool = True
    storno_activated: bool = True
    ticket_storno_deadline_at: float | None = None


@dataclass(frozen=True)
class EventIdentity:
    """Exact event identifiers for same-event matching (no fuzzy/name-only links)."""

    event_id: str = ""
    canonical_id: str = ""
    sport: str = ""
    home: str = ""
    away: str = ""
    start: float | int | None = None
    legs: tuple[Mapping[str, Any], ...] = ()


@dataclass(frozen=True)
class AcceptedTicketRecord:
    """Historical accepted ticket entry used for daily count, EUR turnover, and spacing."""

    op_id: str
    accepted_at: float
    stake_cents: int
    currency: str = "EUR"
    bookmaker: str = ""


@dataclass(frozen=True)
class ActiveHoldRecord:
    """Active in-flight hold on another open execution for prospective daily limit/cap safety (BUG-16)."""

    op_id: str
    stake_cents: int
    currency: str = "EUR"
    bookmaker: str = ""
    ticket_count: int = 1
    kind: str = "reserved"


@dataclass(frozen=True)
class OpenExposure:
    """Currently open ticket exposure on an event/bookmaker for direction safety."""

    op_id: str
    bookmaker: str
    event: EventIdentity | Mapping[str, Any]
    outcome: str = ""
    semantics: Mapping[str, Any] | None = None
    fixture: str = ""
    open_cents: int = 1


@dataclass(frozen=True)
class PolicyIssue:
    """Structured block or warning reason emitted by policy evaluation."""

    code: str
    message: str
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PolicyEvaluation:
    """Deterministic result of pre-submit or LEG2_RECALC policy gate."""

    allowed: bool
    blocks: tuple[PolicyIssue, ...]
    warnings: tuple[PolicyIssue, ...]
    requires_review: bool
    effective_roi_pct: Decimal | None
    daily_accepted_count: int
    daily_turnover_cents: int
    last_external_accepted_at: float | None
    active_held_count: int = 0
    active_held_turnover_cents: int = 0
    effective_roi_fraction: Fraction | None = None

    @property
    def block_codes(self) -> tuple[str, ...]:
        return tuple(b.code for b in self.blocks)

    @property
    def warning_codes(self) -> tuple[str, ...]:
        return tuple(w.code for w in self.warnings)


def _exposure_book_key(name: Any) -> str | None:
    if not isinstance(name, str) or not name.strip():
        return None
    return canonical_bookmaker(name).casefold()


def _outcome_dir(outcome: Any) -> str:
    """Exact port of ``lab-lean`` ``72579e8`` ``_outcome_dir`` (BUG-17)."""
    if not isinstance(outcome, str) or not outcome.strip():
        return "unknown"
    o = outcome.strip().lower()
    if o in ("12", "home_or_away", "away_or_home"):
        return "unknown"
    if o in ("1x", "home_or_draw", "draw_or_home"):
        return "home"
    if o in ("x2", "draw_or_away", "away_or_draw"):
        return "away"
    if o in ("1", "1w", "home") or o.startswith("home"):
        return "home"
    if o in ("2", "2w", "away") or o.startswith("away"):
        return "away"
    if o in ("x", "draw"):
        return "draw"
    return "unknown"


def extract_direction(semantics: Mapping[str, Any] | None, outcome: str | None = None) -> str:
    """Extract team direction ('home', 'away', 'draw', or 'unknown').

    Team logic matches BetTracker; LIVE also compares totals and BTTS on the same axis.
    """
    if not isinstance(semantics, Mapping):
        return _outcome_dir(outcome)

    axis = semantics.get('live_axis') or ''
    if axis.endswith((':total', ':btts')):
        side = str(outcome).strip().lower()
        allowed = ('over', 'under') if axis.endswith(':total') else ('yes', 'no')
        return side if side in allowed else 'unknown'
    fam = semantics.get("family")
    if fam in ("winner", "draw_no_bet", "handicap"):
        d = _outcome_dir(outcome)
        if d != "unknown":
            return d
        side = semantics.get("side")
        if side in ("home", "away"):
            return side
        return "unknown"

    if fam == "double_chance" and isinstance(outcome, str):
        o = outcome.strip().lower()
        if o in ("1x", "home_or_draw", "draw_or_home"):
            return "home"
        if o in ("x2", "draw_or_away", "away_or_draw"):
            return "away"
        return "unknown"

    return "unknown"


def _ev_attr(ev: EventIdentity | Mapping[str, Any], key: str, default: Any = None) -> Any:
    if isinstance(ev, Mapping):
        return ev.get(key, default)
    return getattr(ev, key, default)


def _norm_team(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    s = value.strip().casefold()
    return s or None


def _norm_sport(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    s = value.strip().casefold()
    return s or None


def _is_swapped_orientation(ev_a: EventIdentity | Mapping[str, Any], ev_b: EventIdentity | Mapping[str, Any]) -> bool:
    """Return True iff two event representations have swapped (home, away) orientation (BUG-17)."""
    ah, aa = _norm_team(_ev_attr(ev_a, "home")), _norm_team(_ev_attr(ev_a, "away"))
    bh, ba = _norm_team(_ev_attr(ev_b, "home")), _norm_team(_ev_attr(ev_b, "away"))
    return bool(ah and aa and bh and ba and ah != aa and ah == ba and aa == bh)


def _align_dir(direction: str, swapped: bool) -> str:
    if not swapped:
        return direction
    if direction == "home":
        return "away"
    if direction == "away":
        return "home"
    return direction


def _book_fixture_pairs(ev: EventIdentity | Mapping[str, Any]) -> set[tuple[str, str]]:
    legs = _ev_attr(ev, "legs", ()) or ()
    pairs: set[tuple[str, str]] = set()
    for leg in legs:
        if isinstance(leg, Mapping):
            bm = leg.get("bookmaker")
            fx = leg.get("fixture")
        else:
            bm = getattr(leg, "bookmaker", None)
            fx = getattr(leg, "fixture", None)
        cb = _exposure_book_key(bm)
        if cb and isinstance(fx, str) and fx.strip():
            pairs.add((cb, fx.strip()))
    return pairs


def same_event(ev_a: EventIdentity | Mapping[str, Any], ev_b: EventIdentity | Mapping[str, Any]) -> bool:
    """Check strict event identity match via exact IDs, swapped-orientation tuple, or (bookmaker, fixture) link."""
    ea_id = _ev_attr(ev_a, "event_id")
    eb_id = _ev_attr(ev_b, "event_id")
    if ea_id and eb_id and ea_id == eb_id:
        return True

    ca_id = _ev_attr(ev_a, "canonical_id")
    cb_id = _ev_attr(ev_b, "canonical_id")
    if ca_id and cb_id and ca_id == cb_id:
        return True

    sa, sb = _norm_sport(_ev_attr(ev_a, "sport")), _norm_sport(_ev_attr(ev_b, "sport"))
    ah, aa = _norm_team(_ev_attr(ev_a, "home")), _norm_team(_ev_attr(ev_a, "away"))
    bh, ba = _norm_team(_ev_attr(ev_b, "home")), _norm_team(_ev_attr(ev_b, "away"))
    st_a, st_b = _ev_attr(ev_a, "start"), _ev_attr(ev_b, "start")
    if (
        sa
        and sb
        and sa == sb
        and ah
        and aa
        and bh
        and ba
        and st_a is not None
        and st_b is not None
        and not isinstance(st_a, bool)
        and not isinstance(st_b, bool)
        and st_a == st_b
        and ((ah, aa) == (bh, ba) or (ah, aa) == (ba, bh))
    ):
        return True

    pairs_a = _book_fixture_pairs(ev_a)
    pairs_b = _book_fixture_pairs(ev_b)
    return bool(pairs_a & pairs_b)


def _event_to_mapping_with_legs(
    ev: EventIdentity | Mapping[str, Any] | None,
    legs: Sequence[LegQuote] | None,
    *,
    extra_book: str = "",
    extra_fixture: str = "",
) -> dict[str, Any]:
    ev_legs: list[Mapping[str, Any]] = []
    if ev is not None:
        ev_legs.extend(_ev_attr(ev, "legs", ()) or ())
    if legs:
        for leg in legs:
            if leg.fixture:
                ev_legs.append({"bookmaker": leg.bookmaker, "fixture": leg.fixture})
    if extra_book and extra_fixture:
        ev_legs.append({"bookmaker": extra_book, "fixture": extra_fixture})
    if ev is None:
        return {"legs": ev_legs}
    return {
        "event_id": _ev_attr(ev, "event_id", ""),
        "canonical_id": _ev_attr(ev, "canonical_id", ""),
        "sport": _ev_attr(ev, "sport", ""),
        "home": _ev_attr(ev, "home", ""),
        "away": _ev_attr(ev, "away", ""),
        "start": _ev_attr(ev, "start"),
        "legs": ev_legs,
    }


def _compute_effective_roi_fraction(
    legs: Sequence[LegQuote],
    stakes_cents: Sequence[int] | None,
    explicit_roi_pct: float | int | Decimal | Fraction | None,
) -> tuple[Fraction | None, bool]:
    """Compute exact rational effective ROI% as ``max(explicit, implied, actual)`` across all >= 2 legs.

    Returns ``(roi_fraction, explicit_invalid)``. Never lets a lower explicit ROI hide a higher
    implied/actual ROI or bypass >=10% / >=20% freshness gates.
    """
    candidates: list[Fraction] = []
    if explicit_roi_pct is not None:
        exp_frac = _to_exact_fraction(explicit_roi_pct)
        if exp_frac is None:
            return None, True
        candidates.append(exp_frac)

    if len(legs) >= 2:
        f_prices = [parse_price_fraction(lg.price) for lg in legs]
        if all(fp is not None for fp in f_prices):
            inv_sum = sum((Fraction(1, 1) / fp for fp in f_prices), Fraction(0, 1))  # type: ignore[operator]
            if inv_sum > 0:
                imp = (Fraction(1, 1) / inv_sum - Fraction(1, 1)) * 100
                candidates.append(imp)
            if (
                stakes_cents is not None
                and len(stakes_cents) == len(legs)
                and all(_is_strict_int(s) and s > 0 for s in stakes_cents)
            ):
                total = sum(stakes_cents)
                nets = [
                    math.floor(Fraction(s) * (fp - 1) - Fraction(total - s))  # type: ignore[operator]
                    for s, fp in zip(stakes_cents, f_prices)
                ]
                candidates.append(Fraction(min(nets) * 100, total))

    return (max(candidates) if candidates else None), False


_LEGACY = object()


def evaluate_pilot_policy(policy: ExecutionPolicy, legs: Sequence[LegQuote], now_ts, **kwargs) -> PolicyEvaluation:
    """L8: use at both pilot barriers, even for an old or incomplete publication.

    Supply settlement_proof explicitly or on event. The event mapping must
    independently carry the current v1 scope (market_id is canonical) and
    settlement_risk_codes. Pair and sides come from the ordered quotes.
    is_live means in-play and cannot identify real-money execution.
    """
    event = kwargs.get("event")
    if not isinstance(event, Mapping) or ("settlement_proof" not in event
                                         and not pilot_settlement.is_v2(event.get("pilot_plan"))):
        kwargs.setdefault("settlement_proof", None)
    return evaluate_policy(policy, legs, now_ts, **kwargs)


def _pilot_settlement_risks(legs, event, proof, completed, postponement, status):
    row = event if isinstance(event, Mapping) else {}
    revalidation = row.get("revalidation")
    if (proof is _LEGACY and "settlement_proof" not in row and "settlement_risk_codes" not in row
            and "pilot" not in row and "pilot_plan" not in row
            and not (isinstance(revalidation, Mapping) and "pilot" in revalidation)):
        return ()  # Old R16/R18 and replay; never a pilot authorization.
    codes = []
    if proof is not _LEGACY and "settlement_proof" in row:
        codes.append("schema_invalid")
    if proof is _LEGACY:
        proof = row.get("settlement_proof")
    current = dict(row, pair=tuple(leg.bookmaker for leg in legs), sides=tuple(leg.outcome for leg in legs))
    for key in ("pair", "sides"):
        if key in row and row[key] not in (current[key], list(current[key])):
            codes.append("settlement_side_mismatch" if key == "sides" else "settlement_scope_mismatch")
    codes.extend(settlement_gate.evaluate_settlement(proof, current=current).risk_codes)
    codes.extend(settlement_gate.published_risks(row.get("settlement_risk_codes")))

    # Do not let an explicit verified tier erase conflicting publication data.
    tiers = row.get("settlement_tiers")
    if "settlement_tiers" in row and not isinstance(tiers, Mapping):
        codes.append("schema_invalid")
    for key, value, aliases in (
        ("completion", completed, ("settlement", "settlement_completed")),
        ("postponement", postponement, ("settlement_postponement", "postponement_tier")),
    ):
        values = [value, *(row[k] for k in aliases if k in row)]
        if isinstance(tiers, Mapping):
            values.append(tiers.get("completed" if key == "completion" else key))
        for state in values:
            if state != "verified":
                reason = state if state in ("different", "incompatible", "unverified") else "missing"
                codes.append(f"settlement_{key}_{reason}")
    for value in (status, row.get("settlement_status"), row.get("settlement_compatibility")):
        if value is not None and value not in ("compatible", "verified"):
            codes.append("settlement_completion_incompatible" if value == "incompatible" else "settlement_risk_unknown")
    return tuple(dict.fromkeys(codes))


def _v2_issues(plan, event, legs, stakes, now, identity_verified, proof, completed, status, postponement, tiers):
    """Validate the original observations independently of the caller's policy flags."""
    codes = pilot_settlement.risks(plan, quotes=legs, stakes=stakes)
    if codes:
        return [PolicyIssue(c, "Invalid pilot evidence") for c in codes], []
    blocks, warnings = [], []
    if (proof is not _LEGACY or pilot_settlement.event_conflict(event, plan)
            or event.get("sport") != plan["sport"] or identity_verified is not plan["identity_verified"]
            or completed is not None and completed != (plan["settlement_completed"] or
                                                       (plan["settlement_tiers"] or {}).get("completed") or "unverified")
            or status is not None and status != plan["settlement_status"]
            or tiers is not None and tiers != plan["settlement_tiers"]
            or postponement is not None and postponement != (plan["settlement_tiers"] or {}).get("postponement")):
        blocks.append(PolicyIssue("pilot_evidence_conflict", "Conflicting pilot observations"))
    if plan["identity_valid_until"] is not None and now >= plan["identity_valid_until"]:
        blocks.append(PolicyIssue("identity_expired", "Identity expired before submission"))
    if event.get("start") is not None and (not _is_finite_num(event["start"]) or now >= event["start"]):
        blocks.append(PolicyIssue("event_already_started", "Invalid or elapsed event start"))
    if not identity_verified:
        warnings.append(PolicyIssue("identity_unverified", "Identity is scored but unverified"))
    warnings.extend(PolicyIssue(c, "Settlement risk") for c in pilot_settlement.warnings(plan))
    return blocks, warnings


def _settlement_label(value: object) -> str | None:
    if value is None:
        return None
    return value if type(value) is str and value in ("compatible", "verified", "incompatible",
                                                      "different", "unverified") else "unknown"


def evaluate_policy(
    policy: ExecutionPolicy,
    legs: Sequence[LegQuote],
    now_ts: float | int | datetime,
    *,
    stakes_cents: Sequence[int] | None = None,
    accepted_leg_indices: set[int] | frozenset[int] = frozenset(),
    current_op_id: str = "",
    event: EventIdentity | Mapping[str, Any] | None = None,
    accepted_tickets: Sequence[AcceptedTicketRecord] = (),
    active_holds: Sequence[ActiveHoldRecord] = (),
    open_exposures: Sequence[OpenExposure] = (),
    detected_at: float | None = None,
    roi_pct: float | int | Decimal | Fraction | None = None,
    settlement_completed: str | None = None,
    settlement_status: str | None = None,
    settlement_postponement: str | None = None,
    settlement_tiers: Mapping[str, Any] | None = None,
    settlement_proof: object = _LEGACY,
    identity_verified: bool = False,
    is_live: bool = False,
    review_approved: bool = False,
    kill_switch_active: bool = False,
    daily_accepted_count_override: int | None = None,
    daily_turnover_cents_override: int | None = None,
    last_external_accepted_at_override: float | None = None,
) -> PolicyEvaluation:
    """Evaluate all R16/R18 policy, hold, pair-risk, exposure, freshness, kill-switch, and two-tier settlement gates fail-closed."""
    if not isinstance(policy, ExecutionPolicy):
        raise TypeError("policy must be an ExecutionPolicy")
    if type(kill_switch_active) is not bool:
        raise TypeError("kill_switch_active must be a bool")
    is_review_approved = review_approved is True
    norm_now_ts = _normalize_timestamp(now_ts)
    d_now = _to_exact_decimal(norm_now_ts)
    if d_now is None:
        raise ValueError(f"now_ts must be finite, got {now_ts!r}")

    # Validate accepted_leg_indices fail-closed (no bools, no out-of-range indices).
    accepted_set: set[int] = set()
    for raw_idx in accepted_leg_indices:
        if not _is_strict_int(raw_idx) or not (0 <= raw_idx < len(legs)):
            raise ValueError(f"Invalid index in accepted_leg_indices: {raw_idx!r}")
        accepted_set.add(raw_idx)

    blocks: list[PolicyIssue] = []
    warnings: list[PolicyIssue] = []
    requires_review = False

    # Master fail-closed kill-switch: blocks new entries (no leg accepted yet) without stranding open Leg 1s.
    if (policy.kill_switch_active or kill_switch_active) and not accepted_set:
        blocks.append(
            PolicyIssue(
                "policy_kill_switch",
                "Execution kill-switch is active; new executions are blocked",
            )
        )

    if policy.two_leg_only and len(legs) != 2:
        blocks.append(PolicyIssue("policy_two_only", "Execution policy requires exactly 2 legs", {"count": len(legs)}))

    if len(legs) < 2:
        blocks.append(PolicyIssue("invalid_leg_count", "At least 2 legs are required", {"count": len(legs)}))

    if is_live or any(leg.is_live for leg in legs):
        blocks.append(PolicyIssue("live_not_allowed", "PREMATCH execution policy rejects LIVE markets"))

    plan = event.get("pilot_plan") if isinstance(event, Mapping) else None
    v2 = pilot_settlement.is_v2(plan)
    if v2:
        issues, notices = _v2_issues(plan, event, legs, stakes_cents, norm_now_ts, identity_verified,
                                     settlement_proof, settlement_completed, settlement_status,
                                     settlement_postponement, settlement_tiers)
        blocks.extend(issues)
        warnings.extend(notices)
    elif policy.require_verified_identity and identity_verified is not True:
        blocks.append(
            PolicyIssue(
                "identity_unverified",
                "Opportunity identity is not verified",
                {"identity_verified": identity_verified},
            )
        )

    # Extract optional R18 settlement_tiers / postponement / compatibility metadata from event Mapping if not passed explicitly.
    tiers_explicit = settlement_tiers is not None
    eff_tiers: Any = settlement_tiers
    if not tiers_explicit and isinstance(event, Mapping) and "settlement_tiers" in event:
        tiers_explicit = True
        eff_tiers = event.get("settlement_tiers")

    postp_explicit = settlement_postponement is not None
    eff_postponement: Any = settlement_postponement
    if not postp_explicit and isinstance(event, Mapping):
        if "settlement_postponement" in event:
            postp_explicit = True
            eff_postponement = event.get("settlement_postponement")
        elif "postponement_tier" in event:
            postp_explicit = True
            eff_postponement = event.get("postponement_tier")

    status_explicit = settlement_status is not None
    eff_status: Any = settlement_status
    if not status_explicit and isinstance(event, Mapping):
        if "settlement_status" in event:
            status_explicit = True
            eff_status = event.get("settlement_status")
        elif "settlement_compatibility" in event:
            status_explicit = True
            eff_status = event.get("settlement_compatibility")

    postp_from_arg_or_event = postp_explicit
    tiers_completed: Any = None
    tiers_postponement: Any = None
    tiers_valid = True
    if tiers_explicit:
        if not isinstance(eff_tiers, Mapping):
            tiers_valid = False
            requires_review = True
            blocks.append(
                PolicyIssue(
                    "settlement_tiers_invalid",
                    "settlement_tiers must be a mapping with 'completed' and 'postponement'",
                    {"settlement_tiers": "invalid"},
                )
            )
        else:
            tiers_completed = eff_tiers.get("completed")
            tiers_postponement = eff_tiers.get("postponement")
            if not postp_explicit:
                postp_explicit = True
                eff_postponement = tiers_postponement

    # Normalize Tier-1 completed settlement & overall settlement status (fail-closed on conflict).
    sc_direct = settlement_completed.strip().lower() if isinstance(settlement_completed, str) else None
    sc_from_tiers = tiers_completed.strip().lower() if isinstance(tiers_completed, str) else None
    sc_conflict = bool(
        settlement_completed is not None and tiers_explicit and tiers_valid and sc_direct != sc_from_tiers
    )
    if settlement_completed is not None:
        sc_norm = sc_direct
    elif tiers_explicit and tiers_valid:
        sc_norm = sc_from_tiers
    else:
        sc_norm = None

    ss_norm = eff_status.strip().lower() if isinstance(eff_status, str) else None

    # Normalize Tier-2 postponement settlement (fail-closed on conflict).
    sp_direct = eff_postponement.strip().lower() if isinstance(eff_postponement, str) else None
    sp_from_tiers = tiers_postponement.strip().lower() if isinstance(tiers_postponement, str) else None
    sp_conflict = bool(
        postp_from_arg_or_event and tiers_explicit and tiers_valid and sp_direct != sp_from_tiers
    )
    sp_norm = sp_direct

    # Tier-1 settlement compatibility gate: ALWAYS block incompatible regardless of require_verified_completed_settlement.
    if sc_direct == "incompatible" or sc_from_tiers == "incompatible" or ss_norm == "incompatible":
        blocks.append(
            PolicyIssue(
                "settlement_completed_incompatible",
                "Settlement rules are incompatible",
                {
                    "settlement_completed": _settlement_label(settlement_completed),
                    "settlement_status": _settlement_label(eff_status),
                    "tiers_completed": _settlement_label(tiers_completed),
                },
            )
        )
    elif not v2 and policy.require_verified_completed_settlement:
        if sc_conflict or sc_norm != "verified":
            blocks.append(
                PolicyIssue(
                    "settlement_completed_unverified",
                    "Settlement completed tier must be 'verified'",
                    {
                        "settlement_completed": _settlement_label(settlement_completed),
                        "tiers_completed": _settlement_label(tiers_completed),
                    },
                )
            )
        if status_explicit and ss_norm not in ("verified", "compatible"):
            blocks.append(
                PolicyIssue(
                    "settlement_status_unverified",
                    "Settlement status must be 'verified' or 'compatible'",
                    {"settlement_status": _settlement_label(eff_status)},
                )
            )

    pilot_risks = () if v2 else _pilot_settlement_risks(legs, event, settlement_proof, sc_norm, sp_norm, eff_status)
    # R41: differences are informational only for the historical non-pilot policy.
    if sp_direct == "incompatible" or sp_from_tiers == "incompatible":
        requires_review = True
        blocks.append(
            PolicyIssue(
                "settlement_postponement_incompatible",
                "Tier-2 postponement settlement rules are incompatible",
                {
                    "settlement_postponement": _settlement_label(eff_postponement),
                    "tiers_postponement": _settlement_label(tiers_postponement),
                },
            )
        )
    elif not v2 and (postp_explicit or policy.require_verified_postponement_settlement):
        postp_verified = (sp_norm == "verified") and not sp_conflict and tiers_valid
        if not postp_verified:
            is_different = sp_direct == "different" or sp_from_tiers == "different"
            p_code = "settlement_postponement_different" if is_different else "settlement_postponement_unverified"
            p_msg = (
                "Tier-2 postponement windows differ across bookmakers (R18 honesty gate)"
                if is_different
                else "Tier-2 postponement settlement rules are not verified (R18 honesty gate)"
            )
            p_issue = PolicyIssue(
                p_code,
                p_msg,
                {
                    "settlement_postponement": _settlement_label(eff_postponement),
                    "tiers_postponement": _settlement_label(tiers_postponement),
                },
            )
            if (pilot_risks or policy.require_verified_postponement_settlement or sp_conflict
                    or sp_norm not in ("unverified", "different")):
                requires_review = True
                blocks.append(p_issue)
            else:
                warnings.append(p_issue)

    if pilot_risks:
        requires_review = True
        existing = {issue.code for issue in blocks}
        blocks.extend(PolicyIssue(code, "Pilot requires matching settlement proof and no open risks")
                      for code in pilot_risks if code not in existing)

    # Pair risk block (e.g. Stake x SYNOTtip — symmetric, canonical/alias-safe).
    if legs and policy.blocked_bookmaker_pairs:
        blocked_set = {frozenset((a.casefold(), b.casefold())) for a, b in policy.blocked_bookmaker_pairs}
        canon_books = [canonical_bookmaker(lg.bookmaker) for lg in legs]
        seen_blocked: set[tuple[str, str]] = set()
        for i in range(len(canon_books)):
            for j in range(i + 1, len(canon_books)):
                pair_key = frozenset((canon_books[i].casefold(), canon_books[j].casefold()))
                if pair_key in blocked_set:
                    label = tuple(sorted((canon_books[i], canon_books[j])))
                    if label not in seen_blocked:
                        seen_blocked.add(label)
                        blocks.append(
                            PolicyIssue(
                                "policy_blocked_pair",
                                f"High-risk bookmaker pair {label[0]} x {label[1]} is blocked",
                                {"pair": list(label)},
                            )
                        )

    # Bookmaker storno / SR jurisdiction blocks (evaluated before stakes early-return so callers always see them).
    if legs:
        leg1_rule = get_storno_rule(legs[0].bookmaker)
        if not (leg1_rule.is_verified_online_cancellable and legs[0].storno_verified and legs[0].storno_activated and not legs[0].is_live):
            issue = PolicyIssue(
                "leg1_not_online_cancellable",
                "Leg 1 does not have verified online storno",
                {"bookmaker": legs[0].bookmaker},
            )
            if policy.require_online_cancellable_leg1:
                blocks.append(issue)
            else:
                warnings.append(issue)

        for idx, leg in enumerate(legs):
            r = get_storno_rule(leg.bookmaker)
            if r.jurisdiction_blocked:
                issue = PolicyIssue(
                    "jurisdiction_blocked",
                    "Bookmaker is blocked in SR jurisdiction",
                    {"leg": idx, "bookmaker": leg.bookmaker},
                )
                if policy.block_jurisdiction_blocked:
                    blocks.append(issue)
                else:
                    warnings.append(issue)

    if stakes_cents is None or len(stakes_cents) != len(legs) or any(
        not _is_strict_int(s) or s <= 0 for s in stakes_cents
    ):
        blocks.append(PolicyIssue("policy_stake_unknown", "Exact positive integer cent stakes are required"))
        return PolicyEvaluation(
            allowed=False,
            blocks=tuple(blocks),
            warnings=tuple(warnings),
            requires_review=requires_review,
            effective_roi_pct=None,
            daily_accepted_count=0,
            daily_turnover_cents=0,
            last_external_accepted_at=None,
            active_held_count=0,
            active_held_turnover_cents=0,
            effective_roi_fraction=None,
        )

    remaining_indices = [i for i in range(len(legs)) if i not in accepted_set]
    remaining_count = len(remaining_indices)
    remaining_cents = sum(stakes_cents[i] for i in remaining_indices)

    for idx in remaining_indices:
        leg = legs[idx]
        if parse_price_fraction(leg.price) is None:
            blocks.append(PolicyIssue("invalid_leg_price", "Leg odds must be finite and strictly > 1", {"leg": idx}))
        if leg.currency != "EUR":
            blocks.append(PolicyIssue("policy_non_eur_currency", "Only EUR legs are permitted", {"leg": idx, "currency": leg.currency}))
        if leg.status != "open":
            blocks.append(PolicyIssue("selection_unavailable", "Leg selection is not open", {"leg": idx, "status": leg.status}))
        if leg.event_start_at is not None:
            d_start = _to_exact_decimal(leg.event_start_at)
            if d_start is None:
                blocks.append(PolicyIssue("invalid_event_start", "Invalid non-finite event_start_at", {"leg": idx}))
            elif d_now >= d_start:
                blocks.append(PolicyIssue("event_already_started", "Event has already started", {"leg": idx}))

    # Per-leg and per-arb caps (already accepted legs are preserved, total cap still bounded).
    if policy.per_leg_cap_cents is not None and policy.per_leg_cap_cents > 0:
        for idx in remaining_indices:
            if stakes_cents[idx] > policy.per_leg_cap_cents:
                blocks.append(
                    PolicyIssue(
                        "policy_leg_limit",
                        "Leg stake exceeds per-leg cap",
                        {"leg": idx, "stake_cents": stakes_cents[idx], "cap_cents": policy.per_leg_cap_cents},
                    )
                )

    total_stake_cents = sum(stakes_cents)
    if policy.per_arb_cap_cents is not None and policy.per_arb_cap_cents > 0 and total_stake_cents > policy.per_arb_cap_cents:
        blocks.append(
            PolicyIssue(
                "policy_total_stake",
                "Total arb stake exceeds per-arb cap",
                {"total_cents": total_stake_cents, "cap_cents": policy.per_arb_cap_cents},
            )
        )

    # Europe/Bratislava active hours window (handles DST transitions and cross-midnight).
    if policy.active_hours_start is not None and policy.active_hours_end is not None:
        in_hours, local_hm = is_within_active_hours(norm_now_ts, policy.active_hours_start, policy.active_hours_end)
        if not in_hours:
            blocks.append(
                PolicyIssue(
                    "policy_hours",
                    "Outside Europe/Bratislava active hours",
                    {"window": f"{policy.active_hours_start}-{policy.active_hours_end}", "local_hm": local_hm},
                )
            )

    # Validate overrides fail-closed.
    if daily_accepted_count_override is not None and (
        not _is_strict_int(daily_accepted_count_override) or daily_accepted_count_override < 0
    ):
        blocks.append(PolicyIssue("invalid_ledger_override", "daily_accepted_count_override must be non-negative int"))
    if daily_turnover_cents_override is not None and (
        not _is_strict_int(daily_turnover_cents_override) or daily_turnover_cents_override < 0
    ):
        blocks.append(PolicyIssue("invalid_ledger_override", "daily_turnover_cents_override must be non-negative int"))
    if last_external_accepted_at_override is not None and not _is_finite_num(last_external_accepted_at_override):
        blocks.append(PolicyIssue("invalid_ledger_override", "last_external_accepted_at_override must be finite"))

    # Daily ticket limit, EUR daily turnover cap, active other-op holds (BUG-16), and cross-midnight spacing.
    day_start, day_end = bratislava_day_bounds(norm_now_ts)
    include_self_in_daily = bool(accepted_set)
    computed_count = 0
    computed_turnover = 0
    computed_last_ext: float | None = None
    for rec in accepted_tickets:
        if not _is_finite_num(rec.accepted_at) or not _is_strict_int(rec.stake_cents) or rec.stake_cents < 0:
            blocks.append(PolicyIssue("invalid_ledger_record", "Invalid historical accepted ticket record"))
            break
        is_self = bool(current_op_id and rec.op_id == current_op_id)
        if not is_self:
            computed_last_ext = rec.accepted_at if computed_last_ext is None else max(computed_last_ext, rec.accepted_at)
        if (not is_self or include_self_in_daily) and day_start <= rec.accepted_at < day_end:
            computed_count += 1
            if rec.currency == "EUR":
                computed_turnover += rec.stake_cents

    held_count = 0
    held_turnover_cents = 0
    for hold in active_holds:
        if (
            not _is_strict_int(hold.stake_cents)
            or hold.stake_cents < 0
            or not _is_strict_int(hold.ticket_count)
            or hold.ticket_count < 0
        ):
            blocks.append(PolicyIssue("invalid_hold_record", "Invalid active hold record"))
            break
        if current_op_id and hold.op_id == current_op_id:
            continue
        if hold.kind == "legacy_unknown" or hold.stake_cents == 0 or hold.ticket_count == 0:
            continue
        held_count += hold.ticket_count
        if hold.currency == "EUR":
            held_turnover_cents += hold.stake_cents

    daily_count = (
        computed_count
        if (daily_accepted_count_override is None or not _is_strict_int(daily_accepted_count_override) or daily_accepted_count_override < 0)
        else daily_accepted_count_override
    )
    daily_turnover = (
        computed_turnover
        if (daily_turnover_cents_override is None or not _is_strict_int(daily_turnover_cents_override) or daily_turnover_cents_override < 0)
        else daily_turnover_cents_override
    )
    last_ext = (
        computed_last_ext
        if (last_external_accepted_at_override is None or not _is_finite_num(last_external_accepted_at_override))
        else float(last_external_accepted_at_override)
    )

    if policy.daily_ticket_limit is not None and daily_count + held_count + remaining_count > policy.daily_ticket_limit:
        blocks.append(
            PolicyIssue(
                "policy_daily_limit",
                "Daily ticket limit exceeded",
                {
                    "used": daily_count,
                    "held": held_count,
                    "needed": remaining_count,
                    "limit": policy.daily_ticket_limit,
                },
            )
        )

    if (
        policy.daily_turnover_cap_cents is not None
        and policy.daily_turnover_cap_cents > 0
        and daily_turnover + held_turnover_cents + remaining_cents > policy.daily_turnover_cap_cents
    ):
        blocks.append(
            PolicyIssue(
                "policy_daily_cap",
                "Daily EUR turnover cap exceeded",
                {
                    "turnover_cents": daily_turnover,
                    "held_cents": held_turnover_cents,
                    "needed_cents": remaining_cents,
                    "cap_cents": policy.daily_turnover_cap_cents,
                },
            )
        )

    if policy.spacing_sec > 0 and last_ext is not None:
        d_last = _to_exact_decimal(last_ext)
        assert d_last is not None
        d_elapsed = d_now - d_last
        if d_elapsed < Decimal(policy.spacing_sec):
            blocks.append(
                PolicyIssue(
                    "policy_spacing",
                    "Minimum spacing between accepted operations not satisfied",
                    {"elapsed_sec": float(d_elapsed), "required_sec": policy.spacing_sec},
                )
            )

    # Same-bookmaker same-match direction exposure check (BUG-17: intra-op + swapped orientation + multi-leg).
    my_by_book: dict[str, set[str]] = {}
    my_book_label: dict[str, str] = {}
    for leg in legs:
        cb = _exposure_book_key(leg.bookmaker)
        if cb:
            my_by_book.setdefault(cb, set()).add(extract_direction(leg.semantics, leg.outcome))
            my_book_label.setdefault(cb, canonical_bookmaker(leg.bookmaker))

    # Intra-operation opposite legs on the same canonical bookmaker are ALWAYS blocked.
    for cb, dirs in my_by_book.items():
        concrete = sorted(d for d in dirs if d in ("home", "away", "draw"))
        if len(concrete) > 1:
            blocks.append(
                PolicyIssue(
                    "same_direction_opposite",
                    "Opposite betting directions on same bookmaker within one operation",
                    {"bookmaker": my_book_label[cb], "directions": concrete},
                )
            )

    if open_exposures:
        base_ev = _event_to_mapping_with_legs(event, legs)
        for exp in open_exposures:
            if (current_op_id and exp.op_id == current_op_id) or exp.open_cents <= 0:
                continue
            exp_ev = _event_to_mapping_with_legs(exp.event, None, extra_book=exp.bookmaker, extra_fixture=exp.fixture)
            if not same_event(exp_ev, base_ev):
                continue
            cb = _exposure_book_key(exp.bookmaker)
            if not cb:
                continue
            cb_label = canonical_bookmaker(exp.bookmaker)
            if cb not in my_by_book:
                warnings.append(
                    PolicyIssue(
                        "same_direction_disjoint_books",
                        "Open exposure exists on same event at a different bookmaker",
                        {"bookmaker": cb_label, "op_id": exp.op_id},
                    )
                )
                continue

            old_axis = (exp.semantics or {}).get('live_axis')
            if old_axis and all((leg.semantics or {}).get('live_axis') not in (None, '', old_axis)
                                for leg in legs if _exposure_book_key(leg.bookmaker) == cb):
                continue
            old_dirs: set[str] = set()
            direct_old = extract_direction(exp.semantics, exp.outcome)
            has_explicit_exp_dir = bool(
                (isinstance(exp.outcome, str) and exp.outcome.strip())
                or isinstance(exp.semantics, Mapping)
            )
            if direct_old != "unknown":
                old_dirs.add(direct_old)
            elif has_explicit_exp_dir:
                # Preserve explicit unknown/non-directional market (e.g. Totals, Double Chance 12)
                # rather than overwriting it with unrelated legs from exp.event.
                old_dirs.add("unknown")
            else:
                ev_legs = _ev_attr(exp.event, "legs", ()) or ()
                for el in ev_legs:
                    el_book = el.get("bookmaker") if isinstance(el, Mapping) else getattr(el, "bookmaker", None)
                    if _exposure_book_key(el_book) == cb:
                        el_sem = el.get("semantics") if isinstance(el, Mapping) else getattr(el, "semantics", None)
                        el_out = el.get("outcome") if isinstance(el, Mapping) else getattr(el, "outcome", None)
                        old_dirs.add(extract_direction(el_sem, el_out))
                if not old_dirs:
                    old_dirs.add("unknown")

            swapped = _is_swapped_orientation(exp_ev, base_ev)
            aligned_old_dirs = {_align_dir(d, swapped) for d in old_dirs}
            my_dirs = my_by_book[cb]

            opposing_pairs = [
                (md, od)
                for md in sorted(my_dirs)
                for od in sorted(aligned_old_dirs)
                if "unknown" not in (md, od) and md != od
            ]
            if opposing_pairs:
                new_d, open_d = opposing_pairs[0]
                blocks.append(
                    PolicyIssue(
                        "same_direction_opposite",
                        "Opposite betting direction on same bookmaker and same match",
                        {
                            "bookmaker": cb_label,
                            "new_direction": new_d,
                            "open_direction": open_d,
                            "op_id": exp.op_id,
                            "swapped_orientation": swapped,
                        },
                    )
                )
            elif "unknown" in my_dirs or "unknown" in aligned_old_dirs:
                requires_review = True
                issue = PolicyIssue(
                    "same_direction_unknown",
                    "Incomparable direction on same bookmaker and same match requires review",
                    {
                        "bookmaker": cb_label,
                        "new_directions": sorted(my_dirs),
                        "open_directions": sorted(aligned_old_dirs),
                        "op_id": exp.op_id,
                    },
                )
                if policy.require_review_approval_for_incomparable and not is_review_approved:
                    blocks.append(issue)
                else:
                    warnings.append(issue)

    # Freshness gate (exact Fraction ROI comparison: <= 30s normal; >= 10% -> <= 15s; >= 20% -> post-detection <= 15s).
    eff_roi_frac, explicit_roi_invalid = _compute_effective_roi_fraction(legs, stakes_cents, roi_pct)
    if explicit_roi_invalid:
        blocks.append(PolicyIssue("invalid_roi_pct", "Explicit roi_pct must be a finite numeric value", {"roi_pct": repr(roi_pct)}))
    eff_roi_dec = _fraction_floor_decimal_4(eff_roi_frac) if eff_roi_frac is not None else None

    hi_reconf_thresh = _to_exact_fraction(policy.high_roi_reconfirm_threshold_pct)
    hi_profit_thresh = _to_exact_fraction(policy.high_profit_threshold_pct)
    assert hi_reconf_thresh is not None and hi_profit_thresh is not None

    if eff_roi_frac is not None and eff_roi_frac >= hi_reconf_thresh:
        d_age_limit = _to_exact_decimal(policy.high_roi_reconfirm_max_age_sec)
        needs_post_detect = True
    elif eff_roi_frac is not None and eff_roi_frac >= hi_profit_thresh:
        d_age_limit = _to_exact_decimal(policy.high_profit_max_age_sec)
        needs_post_detect = False
    else:
        d_age_limit = _to_exact_decimal(policy.max_odds_age_sec)
        needs_post_detect = False
    assert d_age_limit is not None
    d_max_odds_age = _to_exact_decimal(policy.max_odds_age_sec)
    d_clock_ahead = _to_exact_decimal(policy.clock_ahead_sec)
    assert d_max_odds_age is not None and d_clock_ahead is not None

    d_detected = _to_exact_decimal(detected_at) if detected_at is not None else None

    for idx in remaining_indices:
        leg = legs[idx]
        if v2 and leg.confirmed_at is None:
            continue  # No publication required. The post-fill hedge read is enforced separately.
        d_conf = _to_exact_decimal(leg.confirmed_at) if leg.confirmed_at is not None else None
        if d_conf is None:
            blocks.append(
                PolicyIssue("freshness_missing_confirmed_at", "Missing per-market confirmed_at timestamp", {"leg": idx})
            )
            continue
        d_delta = d_now - d_conf
        if d_delta < -d_clock_ahead:
            blocks.append(
                PolicyIssue("freshness_clock_ahead", "Quote confirmation timestamp is ahead of clock", {"leg": idx, "delta_sec": float(d_delta)})
            )
            continue
        if v2:
            continue
        d_age = d_delta if d_delta > 0 else Decimal(0)
        if d_age > d_age_limit:
            code = "freshness_stale_high_roi" if needs_post_detect else (
                "freshness_stale_high_profit" if d_age_limit < d_max_odds_age else "freshness_stale"
            )
            blocks.append(
                PolicyIssue(code, "Leg quote age exceeds freshness limit", {"leg": idx, "age_sec": float(d_age), "limit_sec": float(d_age_limit)})
            )
        if needs_post_detect:
            if d_detected is None or d_conf <= d_detected:
                blocks.append(
                    PolicyIssue(
                        "freshness_reconfirmation_required",
                        "ROI >= 20% requires fresh confirmation strictly after detection",
                        {"leg": idx, "confirmed_at": leg.confirmed_at, "detected_at": detected_at, "roi_pct": str(eff_roi_dec)},
                    )
                )

    return PolicyEvaluation(
        allowed=len(blocks) == 0,
        blocks=tuple(blocks),
        warnings=tuple(warnings),
        requires_review=requires_review,
        effective_roi_pct=eff_roi_dec,
        daily_accepted_count=daily_count,
        daily_turnover_cents=daily_turnover,
        last_external_accepted_at=last_ext,
        active_held_count=held_count,
        active_held_turnover_cents=held_turnover_cents,
        effective_roi_fraction=eff_roi_frac,
    )
