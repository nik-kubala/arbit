"""Exact integer-cent / Decimal / Fraction whole-euro stake math.

Matches ``surebet/inspector/static/execution.js`` (including ``lab-lean``
BUG-07 and BUG-08 exact rational BigInt/Fraction fixes) with zero
floating-point representation or rounding drift. Pure Python stdlib only.
"""
from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Any

# ASCII-only digit patterns (rejects Unicode digits like Arabic-Indic/superscripts).
_CENTS_RE = re.compile(r"^([0-9]+)(?:[.,]([0-9]*))?$")
_SCI_CENTS_RE = re.compile(r"^[0-9]+(?:[.,][0-9]+)?[eE][+-]?[0-9]+$")
_PRICE_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?$")
_SCI_PRICE_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?[eE][+-]?[0-9]+$")
_MAX_DECIMAL_EXP = 100


@dataclass(frozen=True)
class CapSpec:
    """Whole-euro leg cap and cent-exact total cap for stake calculation."""

    leg_cap_euros: int | None = None
    total_cap_cents: int | None = None
    total_cap_euros: int | None = None

    def __post_init__(self) -> None:
        for fname in ("leg_cap_euros", "total_cap_cents", "total_cap_euros"):
            val = getattr(self, fname)
            if val is not None and (isinstance(val, bool) or not isinstance(val, int) or val < 0):
                raise ValueError(f"CapSpec.{fname} must be None or a non-negative integer, got {val!r}")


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


def _fraction_from_decimal(d: Decimal) -> Fraction | None:
    if not d.is_finite():
        return None
    exp = d.as_tuple().exponent
    if isinstance(exp, int) and abs(exp) > _MAX_DECIMAL_EXP:
        if exp < -_MAX_DECIMAL_EXP:
            # Tiny positive value (< 10^-100) — exact sign preserved; handled by caller.
            return Fraction(0, 1) if d == 0 else None
        return None
    return Fraction(d)


def _decimal_to_exact_cents_floor(d: Decimal) -> int | None:
    if not d.is_finite() or d < 0:
        return None
    if d == 0:
        return 0
    adj = d.adjusted()
    if adj < -2:
        # Strictly positive value < 0.01 EUR floors to exactly 0 cents without huge Fraction expansion.
        return 0
    if adj > _MAX_DECIMAL_EXP:
        return None
    f = Fraction(d)
    return (f.numerator * 100) // f.denominator


def parse_cents(value: Any) -> int | None:
    """Parse EUR value ('4,13' / '4.139' / '1e-7' / '1.5e2' / 4.13 / Decimal / Fraction) to floored integer cents."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value * 100 if value >= 0 else None
    if isinstance(value, Fraction):
        if value < 0:
            return None
        return (value.numerator * 100) // value.denominator
    if isinstance(value, float):
        if not math.isfinite(value) or value < 0:
            return None
        return _decimal_to_exact_cents_floor(Decimal(str(value)))
    if isinstance(value, Decimal):
        return _decimal_to_exact_cents_floor(value)
    if not isinstance(value, str):
        return None

    s = re.sub(r"\s+", "", value.strip())
    m = _CENTS_RE.fullmatch(s)
    if m:
        euros_part = int(m.group(1))
        frac = ((m.group(2) or "") + "00")[:2]
        return euros_part * 100 + int(frac)
    if _SCI_CENTS_RE.fullmatch(s):
        try:
            d = Decimal(s.replace(",", "."))
        except InvalidOperation:
            return None
        return _decimal_to_exact_cents_floor(d)
    return None


def _parse_nonneg_exact_rational(value: Any) -> Fraction | None:
    """Parse a finite numeric/string EUR value into an exact Fraction (None if invalid/negative)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return Fraction(value, 1) if value >= 0 else None
    if isinstance(value, Fraction):
        return value if value >= 0 else None
    if isinstance(value, float):
        if not math.isfinite(value) or value < 0:
            return None
        d = Decimal(str(value))
        if d > 0 and d.adjusted() < -_MAX_DECIMAL_EXP:
            return Fraction(1, 10 ** (_MAX_DECIMAL_EXP + 1))
        return _fraction_from_decimal(d)
    if isinstance(value, Decimal):
        if not value.is_finite() or value < 0:
            return None
        if value > 0 and value.adjusted() < -_MAX_DECIMAL_EXP:
            return Fraction(1, 10 ** (_MAX_DECIMAL_EXP + 1))
        return _fraction_from_decimal(value)
    if not isinstance(value, str):
        return None
    s = re.sub(r"\s+", "", value.strip())
    if not s:
        return None
    if _CENTS_RE.fullmatch(s) or _SCI_CENTS_RE.fullmatch(s):
        norm = s.replace(",", ".")
        if norm.endswith("."):
            norm += "0"
        try:
            d = Decimal(norm)
        except InvalidOperation:
            return None
        if not d.is_finite() or d < 0:
            return None
        if d > 0 and d.adjusted() < -_MAX_DECIMAL_EXP:
            return Fraction(1, 10 ** (_MAX_DECIMAL_EXP + 1))
        return _fraction_from_decimal(d)
    return None


def parse_price_fraction(value: Any) -> Fraction | None:
    """Parse decimal/rational odds strictly > 1 as an exact ``Fraction``."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Fraction):
        return value if value > 1 else None
    if isinstance(value, int):
        return Fraction(value, 1) if value > 1 else None
    if isinstance(value, Decimal):
        if not value.is_finite() or value <= 1:
            return None
        return _fraction_from_decimal(value)
    if isinstance(value, float):
        if not math.isfinite(value) or value <= 1.0:
            return None
        d = Decimal(str(value))
        return _fraction_from_decimal(d) if d > 1 else None
    if not isinstance(value, str):
        return None
    s = re.sub(r"\s+", "", value.strip()).replace(",", ".")
    if not (_PRICE_RE.fullmatch(s) or _SCI_PRICE_RE.fullmatch(s)):
        return None
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None
    if not d.is_finite() or d <= 1:
        return None
    return _fraction_from_decimal(d)


def _terminating_decimal(value: Fraction) -> Decimal | None:
    """Return the exact base-10 expansion, or None for a repeating fraction."""
    den = value.denominator
    twos = fives = 0
    while den % 2 == 0:
        den //= 2
        twos += 1
    while den % 5 == 0:
        den //= 5
        fives += 1
    if den != 1:
        return None
    scale = max(twos, fives)
    coefficient = value.numerator * 2 ** (scale - twos) * 5 ** (scale - fives)
    # Construct the exponent directly: scaleb would round to the active context.
    sign, digits, _ = Decimal(coefficient).as_tuple()
    return Decimal((sign, digits, -scale))


def parse_price(value: Any) -> Decimal | None:
    """Parse decimal odds > 1 as exact Decimal (supporting ',' or '.' and finite scientific notation)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        if not value.is_finite() or value <= Decimal("1"):
            return None
        exp = value.as_tuple().exponent
        if isinstance(exp, int) and abs(exp) > _MAX_DECIMAL_EXP:
            return None
        return value
    if isinstance(value, int):
        d = Decimal(value)
        return d if d > Decimal("1") else None
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        d = Decimal(str(value))
        return d if d > Decimal("1") else None
    if isinstance(value, Fraction):
        return _terminating_decimal(value) if value > 1 else None
    if not isinstance(value, str):
        return None
    s = re.sub(r"\s+", "", value.strip()).replace(",", ".")
    if not (_PRICE_RE.fullmatch(s) or _SCI_PRICE_RE.fullmatch(s)):
        return None
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None
    if not d.is_finite() or d <= Decimal("1"):
        return None
    exp = d.as_tuple().exponent
    if isinstance(exp, int) and abs(exp) > _MAX_DECIMAL_EXP:
        return None
    return d


def valid_price(value: Any) -> bool:
    """Return True iff value represents finite decimal/rational odds strictly > 1."""
    return parse_price_fraction(value) is not None


def format_eur(cents: int) -> str:
    """Format integer EUR cents in repository style ('-1,25 €' / '4,13 €')."""
    if isinstance(cents, bool) or not isinstance(cents, int):
        raise TypeError("cents must be an integer")
    sign = "-" if cents < 0 else ""
    a = abs(cents)
    return f"{sign}{a // 100},{a % 100:02d} €"


def _parse_policy_eur_cap(value: Any, *, field_name: str) -> int | None:
    """Parse an EUR cap from a policy dict fail-closed (BUG-08 & BUG-16).

    - ``None``, ``""``, ``0``, ``0.0``, ``"0"`` -> disabled (``None``).
    - Strictly positive finite value (including ``1e-7`` / ``"0.004"`` / ``"4,13"``) ->
      exact floored cents (``0`` cents for ``1e-7``, NEVER silently ``None``!).
    - Negative, ``bool``, ``NaN``, ``Inf``, or unparseable -> raises ``ValueError``.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field_name} cannot be a boolean")
    rat = _parse_nonneg_exact_rational(value)
    if rat is None:
        raise ValueError(f"Invalid cap value for {field_name}: {value!r}")
    if rat == 0:
        return None
    c = parse_cents(value)
    if c is None:
        raise ValueError(f"Invalid cap value for {field_name}: {value!r}")
    return c


def _parse_policy_int_cents_cap(value: Any, *, field_name: str) -> int | None:
    """Parse an integer-cent cap fail-closed: None/0 disables; negative/bool/non-int raises."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field_name} must be a non-negative integer, got {value!r}")
    return value if value > 0 else None


def caps_whole(
    policy: Any = None,
    *,
    per_leg_cap_cents: int | None = None,
    per_arb_cap_cents: int | None = None,
    daily_turnover_cap_cents: int | None = None,
    daily_turnover_remaining_cents: int | None = None,
) -> CapSpec:
    """Build whole-euro / cent caps from ExecutionPolicy, R16 policy dict, or explicit cents.

    Semantics (matching ``execution.js`` BUG-08 and ``bettracker_policy.py`` BUG-16):
    - ``0`` or ``None`` disables the corresponding limit.
    - Strictly positive finite EUR caps smaller than ``0.01`` (e.g. ``1e-7``) floor to ``0`` cents
      (``0`` whole euros) rather than silently becoming unlimited.
    - Negative, boolean, non-finite, or unparseable cap values fail closed with ``ValueError``.
    """
    leg_cents: int | None = None
    total_candidates: list[int] = []

    if policy is not None:
        if isinstance(policy, Mapping):
            if "per_leg_cap_cents" in policy:
                leg_cents = _parse_policy_int_cents_cap(policy["per_leg_cap_cents"], field_name="per_leg_cap_cents")
            elif "leg_limit" in policy:
                leg_cents = _parse_policy_eur_cap(policy["leg_limit"], field_name="leg_limit")

            if "per_arb_cap_cents" in policy:
                c = _parse_policy_int_cents_cap(policy["per_arb_cap_cents"], field_name="per_arb_cap_cents")
                if c is not None:
                    total_candidates.append(c)
            elif "stake" in policy:
                c = _parse_policy_eur_cap(policy["stake"], field_name="stake")
                if c is not None:
                    total_candidates.append(c)

            if "daily_turnover_cap_cents" in policy:
                c = _parse_policy_int_cents_cap(
                    policy["daily_turnover_cap_cents"], field_name="daily_turnover_cap_cents"
                )
                if c is not None:
                    total_candidates.append(c)
            elif "daily_cap" in policy:
                c = _parse_policy_eur_cap(policy["daily_cap"], field_name="daily_cap")
                if c is not None:
                    total_candidates.append(c)
        else:
            p_leg = getattr(policy, "per_leg_cap_cents", None)
            leg_cents = _parse_policy_int_cents_cap(p_leg, field_name="per_leg_cap_cents")
            p_arb = getattr(policy, "per_arb_cap_cents", None)
            c_arb = _parse_policy_int_cents_cap(p_arb, field_name="per_arb_cap_cents")
            if c_arb is not None:
                total_candidates.append(c_arb)
            p_daily = getattr(policy, "daily_turnover_cap_cents", None)
            c_daily = _parse_policy_int_cents_cap(p_daily, field_name="daily_turnover_cap_cents")
            if c_daily is not None:
                total_candidates.append(c_daily)

    if per_leg_cap_cents is not None:
        leg_cents = _parse_policy_int_cents_cap(per_leg_cap_cents, field_name="per_leg_cap_cents")

    if per_arb_cap_cents is not None:
        c_arb_ov = _parse_policy_int_cents_cap(per_arb_cap_cents, field_name="per_arb_cap_cents")
        if c_arb_ov is not None:
            total_candidates.append(c_arb_ov)

    if daily_turnover_cap_cents is not None:
        c_daily_ov = _parse_policy_int_cents_cap(daily_turnover_cap_cents, field_name="daily_turnover_cap_cents")
        if c_daily_ov is not None:
            total_candidates.append(c_daily_ov)

    if daily_turnover_remaining_cents is not None:
        if (
            isinstance(daily_turnover_remaining_cents, bool)
            or not isinstance(daily_turnover_remaining_cents, int)
            or daily_turnover_remaining_cents < 0
        ):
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
    """Compute exact conservative floored net profit in integer cents for both outcomes (BUG-07)."""
    if (
        isinstance(stake1_cents, bool)
        or isinstance(stake2_cents, bool)
        or not isinstance(stake1_cents, int)
        or not isinstance(stake2_cents, int)
        or stake1_cents <= 0
        or stake2_cents <= 0
    ):
        return None
    f_p1 = parse_price_fraction(price1)
    f_p2 = parse_price_fraction(price2)
    if f_p1 is None or f_p2 is None:
        return None
    net1 = math.floor(Fraction(stake1_cents) * (f_p1 - 1) - Fraction(stake2_cents))
    net2 = math.floor(Fraction(stake2_cents) * (f_p2 - 1) - Fraction(stake1_cents))
    return (net1, net2)


def worst_net_cents(
    stake1_cents: int,
    price1: Any,
    stake2_cents: int,
    price2: Any,
) -> int | None:
    """Return exact worst-case net outcome in cents, or None if inputs are invalid."""
    nets = scenario_nets_cents(stake1_cents, price1, stake2_cents, price2)
    return min(nets) if nets is not None else None


class NetVeto(ValueError):
    """Stable, redacted failure shared by allocation, repricing and accounting."""

    def __init__(self, reason_code: str):
        self.reason_code = reason_code
        super().__init__(reason_code)


_COMPLETIONS = frozenset(("leg1", "leg2", "draw", "refund_leg1", "refund_leg2", "refund_both"))


@dataclass(frozen=True)
class NetOutcome:
    """net_outcome/v1: disjoint credits and refunds; only fees not already deducted.

    Internal accounting evidence, never authority to accept settlement terms.
    Negative and zero realized results are retained. The LIVE gate checks the floor.
    """

    outcome: str
    credited_cents: int
    refund_cents: int
    fee_cents: int
    total_stake_cents: int
    net_cents: int
    schema: str = "net_outcome/v1"

    def __post_init__(self):
        if type(self.schema) is not str or self.schema != "net_outcome/v1":
            raise NetVeto("schema_invalid")
        if type(self.outcome) is not str or self.outcome not in _COMPLETIONS:
            raise NetVeto("outcome_unknown")
        if self.fee_cents is None:
            raise NetVeto("fees_unknown")
        amounts = self.credited_cents, self.refund_cents, self.fee_cents, self.total_stake_cents
        if (any(type(n) is not int or n < 0 for n in amounts)
                or not self.total_stake_cents or self.refund_cents > self.total_stake_cents
                or type(self.net_cents) is not int
                or self.net_cents != self.credited_cents + self.refund_cents - self.fee_cents - self.total_stake_cents):
            raise NetVeto("schema_invalid")

    @classmethod
    def from_wire(cls, record: dict) -> NetOutcome:
        """Require the explicit version even though local construction supplies it."""
        if type(record) is not dict or record.keys() != {f.name for f in fields(cls)}:
            raise NetVeto("schema_invalid")
        return cls(**record)


def net_outcome(outcome, credited_cents, refund_cents, fee_cents, total_stake_cents) -> NetOutcome:
    """Common cent equation for a projection or a fully reconciled accounting row."""
    if fee_cents is None:
        raise NetVeto("fees_unknown")
    if any(type(n) is not int for n in (credited_cents, refund_cents, fee_cents, total_stake_cents)):
        raise NetVeto("schema_invalid")
    net = credited_cents + refund_cents - fee_cents - total_stake_cents
    return NetOutcome(outcome, credited_cents, refund_cents, fee_cents, total_stake_cents, net)


def _net_price(value) -> Fraction:
    if type(value) is str and _PRICE_RE.fullmatch(value):
        value = parse_price_fraction(value)
    if type(value) is Decimal:
        value = parse_price_fraction(value)
    if type(value) is not Fraction or value <= 1:
        raise NetVeto("schema_invalid")
    return value


def completed_outcomes(first, price1, second, price2, *, outcomes=None, fees=None) -> tuple[NetOutcome, ...]:
    """Project the explicitly proven set of completions for opposite selections.

    leg1/leg2 win in execution order; draw means neither wins. A returned
    stake is a refund, not a second payout. Other settlement rules veto.
    `fees` maps each permitted outcome to the total remaining cost across
    both legs, or is a trusted local tariff (first, second) -> such a map.
    No zero default. Callers must verify scope, provenance and rounding.
    """
    if (type(outcomes) not in (tuple, list)
            or any(type(o) is not str or o not in _COMPLETIONS for o in outcomes)
            or not {"leg1", "leg2"}.issubset(outcomes)):
        raise NetVeto("outcome_unknown")
    if len(set(outcomes)) != len(outcomes):
        raise NetVeto("schema_invalid")
    if any(type(n) is not int or n <= 0 or n % 100 for n in (first, second)):
        raise NetVeto("schema_invalid")
    a, b = _net_price(price1), _net_price(price2)
    costs = fees(first, second) if callable(fees) else fees
    if costs is None:
        raise NetVeto("fees_unknown")
    if type(costs) is not dict or costs.keys() - set(outcomes):
        raise NetVeto("schema_invalid")
    total = first + second
    branches = {
        "leg1": (first * a.numerator // a.denominator, 0),
        "leg2": (second * b.numerator // b.denominator, 0),
        "draw": (0, 0),
        "refund_leg1": (0, first),
        "refund_leg2": (0, second),
        "refund_both": (0, total),
    }
    return tuple(net_outcome(o, *branches[o], costs.get(o), total) for o in outcomes)


def best_counterpart(
    anchor_cents: int,
    anchor_price: Any,
    counter_price: Any,
    cap: CapSpec | None = None,
) -> CounterpartResult:
    """Find globally optimal whole-euro Leg 2 stake maximizing ``worst_net_cents`` within caps."""
    cap = cap or CapSpec()
    f_anchor = parse_price_fraction(anchor_price)
    f_counter = parse_price_fraction(counter_price)
    if (
        isinstance(anchor_cents, bool)
        or not isinstance(anchor_cents, int)
        or anchor_cents <= 0
        or f_anchor is None
        or f_counter is None
    ):
        return CounterpartResult(0, 0, None)

    max_e: int | None = cap.leg_cap_euros
    if cap.total_cap_cents is not None:
        rem_e = whole_euros(cap.total_cap_cents - anchor_cents)
        max_e = rem_e if max_e is None else min(max_e, rem_e)
    if max_e is not None and max_e < 1:
        return CounterpartResult(0, 0, None)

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
        w = worst_net_cents(anchor_cents, f_anchor, e * 100, f_counter)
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
    f0, f1 = parse_price_fraction(prices[0]), parse_price_fraction(prices[1])
    if a < 1 or f0 is None or f1 is None:
        return (stakes[0], stakes[1])
    f_prices = (f0, f1)
    other = 1 - anchor_idx
    cp = best_counterpart(a * 100, f_prices[anchor_idx], f_prices[other], cap)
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
    for s in stakes_cents:
        if isinstance(s, bool) or not isinstance(s, int) or s < 0:
            raise ValueError(f"stakes_cents must contain non-negative integers, got {s!r}")
    if cap.total_cap_cents is not None and sum(stakes_cents) > cap.total_cap_cents:
        return True
    if cap.leg_cap_euros is not None and any(s > cap.leg_cap_euros * 100 for s in stakes_cents):
        return True
    return False


def _fraction_floor_decimal_4(value: Fraction) -> Decimal:
    """Floor an exact ``Fraction`` to 4 decimal places using pure integer division (no context precision drift)."""
    scaled = (value.numerator * 10_000) // value.denominator
    sign = "-" if scaled < 0 else ""
    a = abs(scaled)
    return Decimal(f"{sign}{a // 10_000}.{a % 10_000:04d}")


def implied_roi_fraction(price1: Any, price2: Any) -> Fraction | None:
    """Compute exact rational theoretical two-leg ROI% from decimal/rational odds."""
    f1, f2 = parse_price_fraction(price1), parse_price_fraction(price2)
    if f1 is None or f2 is None:
        return None
    inv_sum = Fraction(1, 1) / f1 + Fraction(1, 1) / f2
    return (Fraction(1, 1) / inv_sum - Fraction(1, 1)) * 100


def actual_roi_fraction(
    stake1_cents: int,
    price1: Any,
    stake2_cents: int,
    price2: Any,
) -> Fraction | None:
    """Compute exact rational conservative worst-case ROI% from integer stakes and odds."""
    w = worst_net_cents(stake1_cents, price1, stake2_cents, price2)
    if w is None:
        return None
    total = stake1_cents + stake2_cents
    if total <= 0:
        return None
    return Fraction(w * 100, total)


def implied_roi_pct(price1: Any, price2: Any) -> Decimal | None:
    """Compute exact floored theoretical two-leg ROI% (4 decimal places) from decimal odds."""
    roi = implied_roi_fraction(price1, price2)
    return _fraction_floor_decimal_4(roi) if roi is not None else None


def actual_roi_pct(
    stake1_cents: int,
    price1: Any,
    stake2_cents: int,
    price2: Any,
) -> Decimal | None:
    """Compute conservative floored worst-case ROI% (4 decimal places) from integer stakes and odds."""
    roi = actual_roi_fraction(stake1_cents, price1, stake2_cents, price2)
    return _fraction_floor_decimal_4(roi) if roi is not None else None
