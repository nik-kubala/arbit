"""Exact integer-cent / Decimal / Fraction whole-euro stake math.

Matches ``surebet/inspector/static/execution.js`` semantics 100% without
floating-point representation errors. Pure Python stdlib only.
"""
from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
from fractions import Fraction
from typing import Any

_CENTS_RE = re.compile(r"^(\d+)(?:[.,](\d*))?$")
_PRICE_RE = re.compile(r"^\d+(?:\.\d+)?$")


@dataclass(frozen=True)
class CapSpec:
    """Whole-euro leg cap and cent-exact total cap for stake calculation."""

    leg_cap_euros: int | None = None
    total_cap_cents: int | None = None
    total_cap_euros: int | None = None


@dataclass(frozen=True)
class CounterpartResult:
    """Best whole-euro counterpart stake and resulting worst-case net profit in cents."""

    stake_euros: int
    stake_cents: int
    worst_net_cents: int | None


def whole_euros(cents: int) -> int:
    """Floor integer EUR cents to whole euros (e.g. 413 -> 4)."""
    if isinstance(cents, bool) or not isinstance(cents, int):
        raise TypeError("cents must be an integer")
    return cents // 100


def parse_cents(value: Any) -> int | None:
    """Parse EUR value ('4,13' / '4.139' / 4.13 / Decimal) to floored integer cents."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value * 100 if value >= 0 else None
    if isinstance(value, float):
        if not math.isfinite(value) or value < 0:
            return None
        s = format(Decimal(str(value)), "f")
    elif isinstance(value, Decimal):
        if not value.is_finite() or value < 0:
            return None
        s = format(value, "f")
    else:
        s = re.sub(r"\s+", "", str(value).strip())
    m = _CENTS_RE.fullmatch(s)
    if not m:
        return None
    euros_part = int(m.group(1))
    frac = ((m.group(2) or "") + "00")[:2]
    return euros_part * 100 + int(frac)


def parse_price(value: Any) -> Decimal | None:
    """Parse decimal odds > 1 as exact Decimal (supporting ',' or '.')."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() and value > Decimal("1") else None
    if isinstance(value, int):
        d = Decimal(value)
        return d if d > Decimal("1") else None
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        d = Decimal(str(value))
        return d if d > Decimal("1") else None
    s = re.sub(r"\s+", "", str(value).strip()).replace(",", ".")
    if not _PRICE_RE.fullmatch(s):
        return None
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None
    return d if d.is_finite() and d > Decimal("1") else None


def valid_price(value: Any) -> bool:
    """Return True iff value represents finite decimal odds strictly > 1."""
    return parse_price(value) is not None


def format_eur(cents: int) -> str:
    """Format integer EUR cents in repository style ('-1,25 €' / '4,13 €')."""
    if isinstance(cents, bool) or not isinstance(cents, int):
        raise TypeError("cents must be an integer")
    sign = "-" if cents < 0 else ""
    a = abs(cents)
    return f"{sign}{a // 100},{a % 100:02d} €"


def _positive_cents(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        if isinstance(value, float) and not math.isfinite(value):
            return None
        if value <= 0:
            return None
    c = parse_cents(value)
    return c if c is not None and c > 0 else None


def caps_whole(
    policy: Any = None,
    *,
    per_leg_cap_cents: int | None = None,
    per_arb_cap_cents: int | None = None,
    daily_turnover_remaining_cents: int | None = None,
) -> CapSpec:
    """Build whole-euro / cent caps from ExecutionPolicy, R16 policy dict, or explicit cents.

    Note: ``0`` or ``None`` disables the corresponding limit, matching ``execution.js``.
    """
    leg_cents: int | None = None
    total_candidates: list[int] = []

    if policy is not None:
        if isinstance(policy, Mapping):
            if "per_leg_cap_cents" in policy and policy["per_leg_cap_cents"]:
                v = policy["per_leg_cap_cents"]
                if isinstance(v, int) and not isinstance(v, bool) and v > 0:
                    leg_cents = v
            elif "leg_limit" in policy:
                leg_cents = _positive_cents(policy["leg_limit"])

            if "per_arb_cap_cents" in policy and policy["per_arb_cap_cents"]:
                v = policy["per_arb_cap_cents"]
                if isinstance(v, int) and not isinstance(v, bool) and v > 0:
                    total_candidates.append(v)
            elif "stake" in policy:
                c = _positive_cents(policy["stake"])
                if c is not None:
                    total_candidates.append(c)

            if "daily_turnover_cap_cents" in policy and policy["daily_turnover_cap_cents"]:
                v = policy["daily_turnover_cap_cents"]
                if isinstance(v, int) and not isinstance(v, bool) and v > 0:
                    total_candidates.append(v)
            elif "daily_cap" in policy:
                c = _positive_cents(policy["daily_cap"])
                if c is not None:
                    total_candidates.append(c)
        else:
            p_leg = getattr(policy, "per_leg_cap_cents", None)
            if isinstance(p_leg, int) and not isinstance(p_leg, bool) and p_leg > 0:
                leg_cents = p_leg
            p_arb = getattr(policy, "per_arb_cap_cents", None)
            if isinstance(p_arb, int) and not isinstance(p_arb, bool) and p_arb > 0:
                total_candidates.append(p_arb)
            p_daily = getattr(policy, "daily_turnover_cap_cents", None)
            if isinstance(p_daily, int) and not isinstance(p_daily, bool) and p_daily > 0:
                total_candidates.append(p_daily)

    if per_leg_cap_cents is not None:
        if isinstance(per_leg_cap_cents, bool) or not isinstance(per_leg_cap_cents, int) or per_leg_cap_cents < 0:
            raise ValueError("per_leg_cap_cents must be a non-negative integer")
        leg_cents = per_leg_cap_cents if per_leg_cap_cents > 0 else None

    if per_arb_cap_cents is not None:
        if isinstance(per_arb_cap_cents, bool) or not isinstance(per_arb_cap_cents, int) or per_arb_cap_cents < 0:
            raise ValueError("per_arb_cap_cents must be a non-negative integer")
        if per_arb_cap_cents > 0:
            total_candidates.append(per_arb_cap_cents)

    if daily_turnover_remaining_cents is not None:
        if isinstance(daily_turnover_remaining_cents, bool) or not isinstance(daily_turnover_remaining_cents, int) or daily_turnover_remaining_cents < 0:
            raise ValueError("daily_turnover_remaining_cents must be a non-negative integer")
        total_candidates.append(daily_turnover_remaining_cents)

    leg_cap_euros = whole_euros(leg_cents) if leg_cents is not None else None
    total_cap_cents = min(total_candidates) if total_candidates else None
    total_cap_euros = whole_euros(total_cap_cents) if total_cap_cents is not None else None
    return CapSpec(
        leg_cap_euros=leg_cap_euros,
        total_cap_cents=total_cap_cents,
        total_cap_euros=total_cap_euros,
    )


def scenario_nets_cents(
    stake1_cents: int,
    price1: Any,
    stake2_cents: int,
    price2: Any,
) -> tuple[int, int] | None:
    """Compute conservative floored net profit in integer cents for both outcomes."""
    if (
        isinstance(stake1_cents, bool)
        or isinstance(stake2_cents, bool)
        or not isinstance(stake1_cents, int)
        or not isinstance(stake2_cents, int)
        or stake1_cents <= 0
        or stake2_cents <= 0
    ):
        return None
    d_p1 = parse_price(price1)
    d_p2 = parse_price(price2)
    if d_p1 is None or d_p2 is None:
        return None
    f_p1 = Fraction(d_p1)
    f_p2 = Fraction(d_p2)
    net1 = math.floor(Fraction(stake1_cents) * (f_p1 - 1) - Fraction(stake2_cents))
    net2 = math.floor(Fraction(stake2_cents) * (f_p2 - 1) - Fraction(stake1_cents))
    return (net1, net2)


def worst_net_cents(
    stake1_cents: int,
    price1: Any,
    stake2_cents: int,
    price2: Any,
) -> int | None:
    """Return worst-case net outcome in cents, or None if inputs are invalid."""
    nets = scenario_nets_cents(stake1_cents, price1, stake2_cents, price2)
    return min(nets) if nets is not None else None


def best_counterpart(
    anchor_cents: int,
    anchor_price: Any,
    counter_price: Any,
    cap: CapSpec | None = None,
) -> CounterpartResult:
    """Find best whole-euro Leg 2 stake maximizing ``worst_net_cents`` within caps."""
    cap = cap or CapSpec()
    d_anchor = parse_price(anchor_price)
    d_counter = parse_price(counter_price)
    if (
        isinstance(anchor_cents, bool)
        or not isinstance(anchor_cents, int)
        or anchor_cents <= 0
        or d_anchor is None
        or d_counter is None
    ):
        return CounterpartResult(0, 0, None)

    max_e: int | None = cap.leg_cap_euros
    if cap.total_cap_cents is not None:
        rem_e = whole_euros(cap.total_cap_cents - anchor_cents)
        max_e = rem_e if max_e is None else min(max_e, rem_e)
    if max_e is not None and max_e < 1:
        return CounterpartResult(0, 0, None)

    f_anchor = Fraction(d_anchor)
    f_counter = Fraction(d_counter)
    exact = (Fraction(anchor_cents) * f_anchor) / (Fraction(100) * f_counter)

    raw_cands = [math.floor(exact), math.ceil(exact), 1]
    if max_e is not None:
        raw_cands.append(max_e)

    seen: set[int] = set()
    cands: list[int] = []
    for cand in raw_cands:
        e = max(1, cand)
        if max_e is not None:
            e = min(max_e, e)
        if e not in seen:
            seen.add(e)
            cands.append(e)

    best_e = 0
    best_w: int | None = None
    best_dist: Fraction | None = None
    for e in cands:
        w = worst_net_cents(anchor_cents, d_anchor, e * 100, d_counter)
        assert w is not None
        dist = abs(Fraction(e) - exact)
        if (
            best_w is None
            or w > best_w
            or (w == best_w and best_dist is not None and dist < best_dist)
        ):
            best_e = e
            best_w = w
            best_dist = dist

    if best_w is None:
        return CounterpartResult(0, 0, None)
    return CounterpartResult(best_e, best_e * 100, best_w)


def clamp_whole(cents: int | None, cap: CapSpec | None = None) -> int:
    """Clamp cent amount down to whole euros and at most ``cap.leg_cap_euros``."""
    cap = cap or CapSpec()
    e = 0 if cents is None else max(0, whole_euros(cents))
    if cap.leg_cap_euros is not None:
        e = min(cap.leg_cap_euros, e)
    return e


def fit_suggested(
    anchor_idx: int,
    anchor_euros: int,
    prices: Sequence[Any],
    cap: CapSpec | None = None,
) -> tuple[int, int]:
    """Compute whole-euro suggested stakes (in cents) anchored at ``anchor_idx``."""
    if anchor_idx not in (0, 1):
        raise ValueError("anchor_idx must be 0 or 1")
    if len(prices) != 2:
        raise ValueError("prices must have length 2")
    if isinstance(anchor_euros, bool) or not isinstance(anchor_euros, int):
        raise TypeError("anchor_euros must be an integer")
    cap = cap or CapSpec()

    a = max(0, anchor_euros)
    if cap.leg_cap_euros is not None:
        a = min(a, max(0, cap.leg_cap_euros))
    if cap.total_cap_euros is not None:
        a = min(a, max(0, cap.total_cap_euros - 1))

    stakes = [0, 0]
    stakes[anchor_idx] = a * 100
    d0, d1 = parse_price(prices[0]), parse_price(prices[1])
    if a < 1 or d0 is None or d1 is None:
        return (stakes[0], stakes[1])
    d_prices = (d0, d1)
    other = 1 - anchor_idx
    cp = best_counterpart(a * 100, d_prices[anchor_idx], d_prices[other], cap)
    stakes[other] = cp.stake_cents
    return (stakes[0], stakes[1])


def fit_fixed(
    fixed_idx: int,
    fixed_cents: int,
    prices: Sequence[Any],
    cap: CapSpec | None = None,
) -> tuple[int, int]:
    """Preserve exact accepted cents on ``fixed_idx`` and fit whole-euro counterpart."""
    if fixed_idx not in (0, 1):
        raise ValueError("fixed_idx must be 0 or 1")
    if len(prices) != 2:
        raise ValueError("prices must have length 2")
    if isinstance(fixed_cents, bool) or not isinstance(fixed_cents, int) or fixed_cents <= 0:
        raise ValueError("fixed_cents must be a positive integer")
    cap = cap or CapSpec()

    stakes = [0, 0]
    stakes[fixed_idx] = fixed_cents
    other = 1 - fixed_idx
    cp = best_counterpart(fixed_cents, prices[fixed_idx], prices[other], cap)
    stakes[other] = cp.stake_cents
    return (stakes[0], stakes[1])


def is_over_cap_fixed(stakes_cents: Sequence[int], cap: CapSpec) -> bool:
    """Return True if fixed/accepted stakes exceed total_cap_cents or leg_cap_euros."""
    if cap.total_cap_cents is not None and sum(stakes_cents) > cap.total_cap_cents:
        return True
    if cap.leg_cap_euros is not None and any(s > cap.leg_cap_euros * 100 for s in stakes_cents):
        return True
    return False


def implied_roi_pct(price1: Any, price2: Any) -> Decimal | None:
    """Compute exact theoretical two-leg ROI% from decimal odds."""
    d1, d2 = parse_price(price1), parse_price(price2)
    if d1 is None or d2 is None:
        return None
    f1, f2 = Fraction(d1), Fraction(d2)
    inv_sum = Fraction(1, 1) / f1 + Fraction(1, 1) / f2
    roi = (Fraction(1, 1) / inv_sum - Fraction(1, 1)) * 100
    return (Decimal(roi.numerator) / Decimal(roi.denominator)).quantize(
        Decimal("0.0001"), rounding=ROUND_FLOOR
    )


def actual_roi_pct(
    stake1_cents: int,
    price1: Any,
    stake2_cents: int,
    price2: Any,
) -> Decimal | None:
    """Compute conservative worst-case ROI% from integer stakes and decimal odds."""
    w = worst_net_cents(stake1_cents, price1, stake2_cents, price2)
    if w is None:
        return None
    total = stake1_cents + stake2_cents
    if total <= 0:
        return None
    return ((Decimal(w) * Decimal(100)) / Decimal(total)).quantize(
        Decimal("0.0001"), rounding=ROUND_FLOOR
    )
