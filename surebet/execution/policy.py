"""R16 execution policy evaluator (Bratislava hours/DST, caps, spacing, direction, freshness, settlement).

Matches repository contracts in ``surebet/execution_policy.py``,
``surebet/inspector/redesign/bettracker_policy.py``,
``surebet/ingestion/freshness.py``, and ``surebet/settlement_tiers.py``.
Pure Python stdlib only, 100% offline.
"""
from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from .calculator import actual_roi_pct, implied_roi_pct, parse_cents
from .storno import canonical_bookmaker, get_storno_rule

BRATISLAVA_TZ = ZoneInfo("Europe/Bratislava")
_HM_RE = re.compile(r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")


class PolicyConfigError(ValueError):
    """Raised when an execution policy configuration is invalid."""


def _is_finite_num(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
    )


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def bratislava_local_dt(ts: float) -> datetime:
    """Convert UTC Unix timestamp (seconds) to Europe/Bratislava aware datetime."""
    if not _is_finite_num(ts):
        raise ValueError(f"Invalid timestamp: {ts!r}")
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).astimezone(BRATISLAVA_TZ)


def bratislava_day_bounds(ts: float) -> tuple[float, float]:
    """Return ``(day_start_ts, next_day_start_ts)`` for Europe/Bratislava day containing ``ts``.

    Handles 23-hour spring-forward and 25-hour fall-back DST transition days accurately.
    """
    local = bratislava_local_dt(ts)
    d = local.date()
    start_dt = datetime(d.year, d.month, d.day, tzinfo=BRATISLAVA_TZ)
    next_d = d + timedelta(days=1)
    end_dt = datetime(next_d.year, next_d.month, next_d.day, tzinfo=BRATISLAVA_TZ)
    return (start_dt.timestamp(), end_dt.timestamp())


def is_within_active_hours(ts: float, start_hm: str, end_hm: str) -> tuple[bool, str]:
    """Evaluate ``[start_hm, end_hm)`` in Europe/Bratislava, including overnight windows."""
    if not _HM_RE.fullmatch(start_hm) or not _HM_RE.fullmatch(end_hm):
        raise PolicyConfigError(f"Invalid HH:MM window: {start_hm!r}..{end_hm!r}")
    if start_hm == end_hm:
        raise PolicyConfigError("active_hours start and end must differ")
    hm = bratislava_local_dt(ts).strftime("%H:%M")
    if start_hm < end_hm:
        return (start_hm <= hm < end_hm, hm)
    return (hm >= start_hm or hm < end_hm, hm)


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
    require_online_cancellable_leg1: bool = False
    block_jurisdiction_blocked: bool = False
    require_review_approval_for_incomparable: bool = False
    enforce_storno_window_before_leg2: bool = True
    storno_safety_margin_sec: float = 0.0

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
            "require_online_cancellable_leg1",
            "block_jurisdiction_blocked",
            "require_review_approval_for_incomparable",
            "enforce_storno_window_before_leg2",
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
        if self.high_profit_max_age_sec > self.max_odds_age_sec:
            raise PolicyConfigError("high_profit_max_age_sec cannot exceed max_odds_age_sec")
        if self.high_roi_reconfirm_max_age_sec > self.max_odds_age_sec:
            raise PolicyConfigError("high_roi_reconfirm_max_age_sec cannot exceed max_odds_age_sec")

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

        leg_cents = parse_cents(raw["leg_limit"]) if raw["leg_limit"] != 0 else 0
        daily_cap_cents = parse_cents(raw["daily_cap"]) if raw["daily_cap"] != 0 else 0
        stake_cents = parse_cents(raw["stake"])
        if leg_cents is None or daily_cap_cents is None or stake_cents is None or stake_cents <= 0:
            raise PolicyConfigError("Invalid EUR cap values in R16 policy")

        return cls(
            daily_ticket_limit=daily_limit,
            daily_turnover_cap_cents=daily_cap_cents,
            per_arb_cap_cents=stake_cents,
            per_leg_cap_cents=leg_cents,
            active_hours_start=raw["start"],
            active_hours_end=raw["end"],
            spacing_sec=spacing_min * 60,
            two_leg_only=raw["two_only"],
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
    effective_roi_pct: float | None
    daily_accepted_count: int
    daily_turnover_cents: int
    last_external_accepted_at: float | None

    @property
    def block_codes(self) -> tuple[str, ...]:
        return tuple(b.code for b in self.blocks)

    @property
    def warning_codes(self) -> tuple[str, ...]:
        return tuple(w.code for w in self.warnings)


def extract_direction(semantics: Mapping[str, Any] | None, outcome: str | None = None) -> str:
    """Extract team direction ('home', 'away', 'draw', or 'unknown').

    Matches ``surebet/inspector/redesign/bettracker_policy.py::direction`` 100%.
    """
    if not isinstance(semantics, Mapping):
        if isinstance(outcome, str):
            o = outcome.strip().lower()
            if o in ("1", "1w", "home") or o.startswith("home"):
                return "home"
            if o in ("2", "2w", "away") or o.startswith("away"):
                return "away"
            if o in ("x", "draw"):
                return "draw"
        return "unknown"

    fam = semantics.get("family")
    if fam in ("winner", "draw_no_bet", "handicap"):
        if isinstance(outcome, str) and outcome:
            o = outcome.strip().lower()
            if o in ("home", "1", "1w") or o.startswith("home"):
                return "home"
            if o in ("away", "2", "2w") or o.startswith("away"):
                return "away"
            if o in ("draw", "x"):
                return "draw"
        side = semantics.get("side")
        if side in ("home", "away"):
            return side
        return "unknown"

    if fam == "double_chance" and isinstance(outcome, str):
        o = outcome.strip().upper()
        if o == "1X":
            return "home"
        if o == "X2":
            return "away"
        return "unknown"

    return "unknown"


def _ev_attr(ev: EventIdentity | Mapping[str, Any], key: str, default: Any = None) -> Any:
    if isinstance(ev, Mapping):
        return ev.get(key, default)
    return getattr(ev, key, default)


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
        if isinstance(bm, str) and bm.strip() and isinstance(fx, str) and fx.strip():
            pairs.add((canonical_bookmaker(bm), fx.strip()))
    return pairs


def same_event(ev_a: EventIdentity | Mapping[str, Any], ev_b: EventIdentity | Mapping[str, Any]) -> bool:
    """Check strict event identity match via exact IDs or (bookmaker, fixture) link."""
    ea_id = _ev_attr(ev_a, "event_id")
    eb_id = _ev_attr(ev_b, "event_id")
    if ea_id and eb_id and ea_id == eb_id:
        return True

    ca_id = _ev_attr(ev_a, "canonical_id")
    cb_id = _ev_attr(ev_b, "canonical_id")
    if ca_id and cb_id and ca_id == cb_id:
        return True

    ta = (_ev_attr(ev_a, "sport"), _ev_attr(ev_a, "home"), _ev_attr(ev_a, "away"), _ev_attr(ev_a, "start"))
    tb = (_ev_attr(ev_b, "sport"), _ev_attr(ev_b, "home"), _ev_attr(ev_b, "away"), _ev_attr(ev_b, "start"))
    if ta[0] and ta[1] and ta[2] and ta[3] is not None and ta == tb:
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


def _compute_effective_roi_pct(
    legs: Sequence[LegQuote],
    stakes_cents: Sequence[int] | None,
    explicit_roi_pct: float | None,
) -> float | None:
    if explicit_roi_pct is not None:
        if not _is_finite_num(explicit_roi_pct):
            return None
        return float(explicit_roi_pct)
    if len(legs) == 2:
        imp = implied_roi_pct(legs[0].price, legs[1].price)
        act: Decimal | None = None
        if stakes_cents is not None and len(stakes_cents) == 2:
            act = actual_roi_pct(stakes_cents[0], legs[0].price, stakes_cents[1], legs[1].price)
        vals = [v for v in (imp, act) if v is not None]
        if vals:
            return float(max(vals))
    return None


def evaluate_policy(
    policy: ExecutionPolicy,
    legs: Sequence[LegQuote],
    now_ts: float,
    *,
    stakes_cents: Sequence[int] | None = None,
    accepted_leg_indices: set[int] | frozenset[int] = frozenset(),
    current_op_id: str = "",
    event: EventIdentity | Mapping[str, Any] | None = None,
    accepted_tickets: Sequence[AcceptedTicketRecord] = (),
    open_exposures: Sequence[OpenExposure] = (),
    detected_at: float | None = None,
    roi_pct: float | None = None,
    settlement_completed: str | None = "verified",
    settlement_status: str | None = None,
    identity_verified: bool = True,
    is_live: bool = False,
    review_approved: bool = False,
    daily_accepted_count_override: int | None = None,
    daily_turnover_cents_override: int | None = None,
    last_external_accepted_at_override: float | None = None,
) -> PolicyEvaluation:
    """Evaluate all R16 policy, exposure, freshness, and settlement gates fail-closed."""
    if not isinstance(policy, ExecutionPolicy):
        raise TypeError("policy must be an ExecutionPolicy")
    if not _is_finite_num(now_ts):
        raise ValueError(f"now_ts must be finite, got {now_ts!r}")

    blocks: list[PolicyIssue] = []
    warnings: list[PolicyIssue] = []
    requires_review = False

    if policy.two_leg_only and len(legs) != 2:
        blocks.append(PolicyIssue("policy_two_only", "Execution policy requires exactly 2 legs", {"count": len(legs)}))

    if len(legs) < 2:
        blocks.append(PolicyIssue("invalid_leg_count", "At least 2 legs are required", {"count": len(legs)}))

    if is_live or any(leg.is_live for leg in legs):
        blocks.append(PolicyIssue("live_not_allowed", "PREMATCH execution policy rejects LIVE markets"))

    if not identity_verified:
        blocks.append(PolicyIssue("identity_unverified", "Opportunity identity is not verified"))

    if policy.require_verified_completed_settlement:
        if settlement_completed == "incompatible" or settlement_status == "incompatible":
            blocks.append(
                PolicyIssue(
                    "settlement_completed_incompatible",
                    "Settlement rules are incompatible",
                    {"settlement_completed": settlement_completed, "settlement_status": settlement_status},
                )
            )
        elif settlement_completed != "verified":
            blocks.append(
                PolicyIssue(
                    "settlement_completed_unverified",
                    "Settlement completed tier must be 'verified'",
                    {"settlement_completed": settlement_completed},
                )
            )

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
        )

    accepted_set = {i for i in accepted_leg_indices if 0 <= i < len(legs)}
    remaining_indices = [i for i in range(len(legs)) if i not in accepted_set]
    remaining_count = len(remaining_indices)
    remaining_cents = sum(stakes_cents[i] for i in remaining_indices)

    for idx in remaining_indices:
        leg = legs[idx]
        if leg.currency != "EUR":
            blocks.append(PolicyIssue("policy_non_eur_currency", "Only EUR legs are permitted", {"leg": idx, "currency": leg.currency}))
        if leg.status != "open":
            blocks.append(PolicyIssue("selection_unavailable", "Leg selection is not open", {"leg": idx, "status": leg.status}))
        if leg.event_start_at is not None and float(now_ts) >= float(leg.event_start_at):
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
        in_hours, local_hm = is_within_active_hours(now_ts, policy.active_hours_start, policy.active_hours_end)
        if not in_hours:
            blocks.append(
                PolicyIssue(
                    "policy_hours",
                    "Outside Europe/Bratislava active hours",
                    {"window": f"{policy.active_hours_start}-{policy.active_hours_end}", "local_hm": local_hm},
                )
            )

    # Daily ticket limit, EUR daily turnover cap, and cross-midnight spacing.
    day_start, day_end = bratislava_day_bounds(now_ts)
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

    daily_count = computed_count if daily_accepted_count_override is None else daily_accepted_count_override
    daily_turnover = computed_turnover if daily_turnover_cents_override is None else daily_turnover_cents_override
    last_ext = computed_last_ext if last_external_accepted_at_override is None else last_external_accepted_at_override

    if policy.daily_ticket_limit is not None and daily_count + remaining_count > policy.daily_ticket_limit:
        blocks.append(
            PolicyIssue(
                "policy_daily_limit",
                "Daily ticket limit exceeded",
                {"used": daily_count, "needed": remaining_count, "limit": policy.daily_ticket_limit},
            )
        )

    if (
        policy.daily_turnover_cap_cents is not None
        and policy.daily_turnover_cap_cents > 0
        and daily_turnover + remaining_cents > policy.daily_turnover_cap_cents
    ):
        blocks.append(
            PolicyIssue(
                "policy_daily_cap",
                "Daily EUR turnover cap exceeded",
                {"turnover_cents": daily_turnover, "needed_cents": remaining_cents, "cap_cents": policy.daily_turnover_cap_cents},
            )
        )

    if policy.spacing_sec > 0 and last_ext is not None:
        elapsed = float(now_ts) - float(last_ext)
        if elapsed < float(policy.spacing_sec):
            blocks.append(
                PolicyIssue(
                    "policy_spacing",
                    "Minimum spacing between accepted operations not satisfied",
                    {"elapsed_sec": elapsed, "required_sec": policy.spacing_sec},
                )
            )

    # Bookmaker storno / jurisdiction advisories (or optional hard blocks).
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

    # Same-bookmaker same-match direction exposure check.
    if open_exposures:
        base_ev = _event_to_mapping_with_legs(event, legs)
        my_by_book: dict[str, set[str]] = {}
        for leg in legs:
            cb = canonical_bookmaker(leg.bookmaker)
            my_by_book.setdefault(cb, set()).add(extract_direction(leg.semantics, leg.outcome))

        for exp in open_exposures:
            if exp.op_id == current_op_id or exp.open_cents <= 0:
                continue
            exp_ev = _event_to_mapping_with_legs(exp.event, None, extra_book=exp.bookmaker, extra_fixture=exp.fixture)
            if not same_event(exp_ev, base_ev):
                continue
            cb = canonical_bookmaker(exp.bookmaker)
            if cb not in my_by_book:
                warnings.append(
                    PolicyIssue(
                        "same_direction_disjoint_books",
                        "Open exposure exists on same event at a different bookmaker",
                        {"bookmaker": cb, "op_id": exp.op_id},
                    )
                )
                continue
            old_dir = extract_direction(exp.semantics, exp.outcome)
            if old_dir == "unknown":
                ev_legs = _ev_attr(exp.event, "legs", ()) or ()
                dirs = set()
                for el in ev_legs:
                    el_book = el.get("bookmaker") if isinstance(el, Mapping) else getattr(el, "bookmaker", None)
                    if isinstance(el_book, str) and canonical_bookmaker(el_book) == cb:
                        el_sem = el.get("semantics") if isinstance(el, Mapping) else getattr(el, "semantics", None)
                        el_out = el.get("outcome") if isinstance(el, Mapping) else getattr(el, "outcome", None)
                        dirs.add(extract_direction(el_sem, el_out))
                if len(dirs) == 1:
                    old_dir = next(iter(dirs))

            my_dirs = my_by_book[cb]
            my_dir = next(iter(my_dirs)) if len(my_dirs) == 1 else "unknown"
            if (
                my_dir != old_dir
                and my_dir in ("home", "away", "draw")
                and old_dir in ("home", "away", "draw")
            ):
                blocks.append(
                    PolicyIssue(
                        "same_direction_opposite",
                        "Opposite betting direction on same bookmaker and same match",
                        {"bookmaker": cb, "new_direction": my_dir, "open_direction": old_dir, "op_id": exp.op_id},
                    )
                )
            elif my_dir == "unknown" or old_dir == "unknown":
                requires_review = True
                issue = PolicyIssue(
                    "same_direction_unknown",
                    "Incomparable direction on same bookmaker and same match requires review",
                    {"bookmaker": cb, "new_direction": my_dir, "open_direction": old_dir, "op_id": exp.op_id},
                )
                if policy.require_review_approval_for_incomparable and not review_approved:
                    blocks.append(issue)
                else:
                    warnings.append(issue)

    # Freshness gate (<= 30s max age; >= 10% -> <= 15s; >= 20% -> post-detection reconfirm <= 15s).
    effective_roi = _compute_effective_roi_pct(legs, stakes_cents, roi_pct)
    if effective_roi is not None and effective_roi >= policy.high_roi_reconfirm_threshold_pct:
        age_limit = policy.high_roi_reconfirm_max_age_sec
        needs_post_detect = True
    elif effective_roi is not None and effective_roi >= policy.high_profit_threshold_pct:
        age_limit = policy.high_profit_max_age_sec
        needs_post_detect = False
    else:
        age_limit = policy.max_odds_age_sec
        needs_post_detect = False

    for idx in remaining_indices:
        leg = legs[idx]
        if leg.confirmed_at is None or not _is_finite_num(leg.confirmed_at):
            blocks.append(
                PolicyIssue("freshness_missing_confirmed_at", "Missing per-market confirmed_at timestamp", {"leg": idx})
            )
            continue
        delta = float(now_ts) - float(leg.confirmed_at)
        if delta < -policy.clock_ahead_sec:
            blocks.append(
                PolicyIssue("freshness_clock_ahead", "Quote confirmation timestamp is ahead of clock", {"leg": idx, "delta_sec": delta})
            )
            continue
        age = max(0.0, delta)
        if age > age_limit:
            code = "freshness_stale_high_roi" if needs_post_detect else (
                "freshness_stale_high_profit" if age_limit < policy.max_odds_age_sec else "freshness_stale"
            )
            blocks.append(
                PolicyIssue(code, "Leg quote age exceeds freshness limit", {"leg": idx, "age_sec": age, "limit_sec": age_limit})
            )
        if needs_post_detect:
            if detected_at is None or not _is_finite_num(detected_at) or float(leg.confirmed_at) <= float(detected_at):
                blocks.append(
                    PolicyIssue(
                        "freshness_reconfirmation_required",
                        "ROI >= 20% requires fresh confirmation strictly after detection",
                        {"leg": idx, "confirmed_at": leg.confirmed_at, "detected_at": detected_at, "roi_pct": effective_roi},
                    )
                )

    return PolicyEvaluation(
        allowed=len(blocks) == 0,
        blocks=tuple(blocks),
        warnings=tuple(warnings),
        requires_review=requires_review,
        effective_roi_pct=effective_roi,
        daily_accepted_count=daily_count,
        daily_turnover_cents=daily_turnover,
        last_external_accepted_at=last_ext,
    )
