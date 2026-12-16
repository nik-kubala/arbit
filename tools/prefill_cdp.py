"""Exact R16 whole-euro stake/drift math and CDP OOPIF FrameBridge (R19).

Two cohesive responsibilities live here so ``tools/prefill.py`` stays lean:
1. Exact rational-cent stake sizing, live unfavorable odds-drift guard, and
   readback/payout verification — byte-for-byte parity with
   ``surebet/inspector/static/execution.js`` (zero float epsilon).
2. Fail-closed cross-origin / nested iframe (OOPIF) discovery, origin
   verification, and CDP isolated-world bridging (``FrameBridge``).
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction
import math
import re
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit

try:
    from .prefill_selectors import iframe_origins
except ImportError:
    from prefill_selectors import iframe_origins


# ---------------------------------------------------------------------------
# Exact rational-cent R16 math (mirror of static/execution.js:13-151)
# ---------------------------------------------------------------------------

_SIMPLE_NUM_RE = re.compile(r"^[+-]?(?:\d+(?:[.,]\d+)?|\d+[.,]\d*)(?:[eE][+-]?\d+)?$")
_UNSIGNED_SIMPLE_RE = re.compile(r"^\d+(?:[.,]\d+)?$")
_SPACE_THOUSANDS_RE = re.compile(r"^\d{1,3}(?: \d{3})+(?:[.,]\d{1,2})?$")
_EU_THOUSANDS_RE = re.compile(r"^\d{1,3}(?:\.\d{3})+,\d{1,2}$")
_US_THOUSANDS_RE = re.compile(r"^\d{1,3}(?:,\d{3})+\.\d{1,2}$")
_CURRENCY_PREFIX_RE = re.compile(r"^(?:€|eur)\s+", re.IGNORECASE)
_CURRENCY_SUFFIX_RE = re.compile(r"\s*(?:€|eur)$", re.IGNORECASE)
_AMOUNT_TOKEN_RE = re.compile(
    r"(?<![0-9A-Za-z.,])"
    r"(?:\d{1,3}(?:[ \u00a0\u202f]\d{3})+(?:[.,]\d{1,2})?"
    r"|\d{1,3}(?:\.\d{3})+,\d{1,2}"
    r"|\d{1,3}(?:,\d{3})+\.\d{1,2}"
    r"|\d+(?:[.,]\d{1,2})?)"
    r"(?![0-9A-Za-z.,])"
)


def to_rat(val: Any) -> Fraction:
    """Convert numeric or decimal string ``val`` to an exact ``Fraction``.

    Uses decimal string representation for ``float`` (matching JS ``toRat``
    over ``String(value)``) so ``to_rat(2.1) == Fraction(21, 10)``.
    Raises ``ValueError`` for ``None``, ``bool``, non-finite, or malformed values.
    """
    if val is None or isinstance(val, bool):
        raise ValueError("Invalid rational value")
    if isinstance(val, Fraction):
        return val
    if isinstance(val, int):
        return Fraction(val, 1)
    if isinstance(val, Decimal):
        if not val.is_finite():
            raise ValueError("Non-finite Decimal")
        return Fraction(val)
    if isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError("Non-finite float")
        return Fraction(Decimal(str(val)))
    if isinstance(val, str):
        s = val.strip()
        if not s:
            raise ValueError("Empty numeric string")
        # Reject whitespace inside numeric token (e.g. "12 34").
        if any(ch.isspace() for ch in s):
            raise ValueError("Whitespace inside numeric string")
        if s.count(",") + s.count(".") > 1:
            raise ValueError("Multiple decimal separators")
        if not _SIMPLE_NUM_RE.fullmatch(s):
            raise ValueError("Malformed numeric string")
        normalized = s.replace(",", ".")
        if normalized.endswith("."):
            normalized += "0"
        try:
            d = Decimal(normalized)
        except InvalidOperation as exc:
            raise ValueError("Invalid decimal value") from exc
        if not d.is_finite():
            raise ValueError("Non-finite decimal value")
        return Fraction(d)
    raise ValueError(f"Unsupported rational type: {type(val).__name__}")


def parse_cents(val: Any) -> int | None:
    """Mirror ``execution.js`` ``parseCents()``: conservative floor to integer cents."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, str):
        compact = re.sub(r"\s+", "", val.strip())
        if not compact:
            return None
        val = compact
    try:
        frac = to_rat(val)
    except ValueError:
        return None
    if frac < 0:
        return None
    return math.floor(frac * 100)


def parse_currency_rat(raw: Any, *, allow_labeled_text: bool = False) -> Fraction | None:
    """Parse a stake or payout DOM readout (e.g. ``'12,00 €'``, ``'1 200,50 EUR'``) to ``Fraction``.

    Returns ``None`` on negative, empty, malformed, or ambiguous inputs.
    When ``allow_labeled_text=True`` (for payout ``innerText`` like ``'Výhra: 25,20 €'``),
    extracts the amount ONLY if the text contains strictly one unambiguous amount token.
    """
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float, Decimal, Fraction)):
        try:
            r = to_rat(raw)
        except ValueError:
            return None
        return r if r >= 0 else None
    if not isinstance(raw, str):
        return None
    text = raw.replace("\u00a0", " ").replace("\u202f", " ").replace("\u2009", " ").strip()
    if not text:
        return None
    # Reject explicit negative sign anywhere in stake/payout text.
    if "-" in text or "−" in text:
        return None

    def _parse_clean(candidate: str) -> Fraction | None:
        s = re.sub(r"\s+", " ", candidate.strip())
        s = _CURRENCY_PREFIX_RE.sub("", s).strip()
        s = _CURRENCY_SUFFIX_RE.sub("", s).strip()
        if not s:
            return None
        if _UNSIGNED_SIMPLE_RE.fullmatch(s):
            num_str = s.replace(",", ".")
        elif _SPACE_THOUSANDS_RE.fullmatch(s):
            num_str = s.replace(" ", "").replace(",", ".")
        elif _EU_THOUSANDS_RE.fullmatch(s):
            num_str = s.replace(".", "").replace(",", ".")
        elif _US_THOUSANDS_RE.fullmatch(s):
            num_str = s.replace(",", "")
        else:
            return None
        try:
            r = to_rat(num_str)
        except ValueError:
            return None
        return r if r >= 0 else None

    direct = _parse_clean(text)
    if direct is not None:
        return direct
    if not allow_labeled_text:
        return None
    tokens = _AMOUNT_TOKEN_RE.findall(text)
    if len(tokens) != 1:
        return None
    return _parse_clean(tokens[0])


def parse_currency_cents(raw: Any, *, allow_labeled_text: bool = False) -> int | None:
    """Parse a currency readout and floor to integer cents (``None`` if invalid)."""
    r = parse_currency_rat(raw, allow_labeled_text=allow_labeled_text)
    if r is None:
        return None
    return math.floor(r * 100)


def _caps_detail(policy: Mapping[str, Any] | None) -> tuple[int | None, int | None, int | None]:
    """Internal caps tuple: ``(leg_cap_eur, total_cap_cents, total_cap_eur)``."""
    p = policy if isinstance(policy, Mapping) else {}

    def _pos_cents(raw: Any) -> int | None:
        if raw is None or raw == "" or isinstance(raw, bool):
            return None
        if isinstance(raw, str):
            compact = re.sub(r"\s+", "", raw.strip())
            if not compact:
                return None
            raw = compact
        try:
            frac = to_rat(raw)
        except ValueError:
            return None
        if frac <= 0:
            return None
        return math.floor(frac * 100)

    leg_c = _pos_cents(p.get("leg_limit"))
    raw_stake = p.get("stake") if "stake" in p and p.get("stake") is not None else p.get("total_stake")
    stake_c = _pos_cents(raw_stake)
    daily_c = _pos_cents(p.get("daily_cap"))
    if stake_c is None:
        total_c = daily_c
    elif daily_c is None:
        total_c = stake_c
    else:
        total_c = min(stake_c, daily_c)

    leg_eur = None if leg_c is None else (leg_c // 100)
    total_eur = None if total_c is None else (total_c // 100)
    return leg_eur, total_c, total_eur


def caps_whole(policy: Mapping[str, Any] | None) -> dict[str, int | None]:
    """Mirror ``execution.js`` ``capsWhole()`` in whole euros (``None`` = unlimited)."""
    leg_eur, _total_c, total_eur = _caps_detail(policy)
    return {
        "leg_cap_eur": leg_eur,
        "total_cap_eur": total_eur,
    }


def _valid_eur(value: Any) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError("Stake in euros must be a positive int")
    return value


def _valid_price_rat(value: Any) -> Fraction:
    r = to_rat(value)
    if r <= 1:
        raise ValueError("Odds price must be strictly greater than 1")
    return r


def scenario_nets_from_cents(
    s1_cents: int,
    p1: Any,
    s2_cents: int,
    p2: Any,
) -> tuple[int, int]:
    """Exact rational floor net profit in cents for both outcomes (stakes in cents)."""
    if type(s1_cents) is not int or s1_cents <= 0 or type(s2_cents) is not int or s2_cents <= 0:
        raise ValueError("Stakes in cents must be positive ints")
    p1_r = _valid_price_rat(p1)
    p2_r = _valid_price_rat(p2)
    s1_f = Fraction(s1_cents, 1)
    s2_f = Fraction(s2_cents, 1)
    n1 = math.floor(s1_f * (p1_r - 1) - s2_f)
    n2 = math.floor(s2_f * (p2_r - 1) - s1_f)
    return n1, n2


def scenario_nets_cents(
    s1_eur: int,
    p1: Fraction | float | str,
    s2_eur: int,
    p2: Fraction | float | str,
) -> tuple[int, int]:
    """Exact rational floor net profit in cents for whole-euro stakes ``(s1_eur, s2_eur)``."""
    return scenario_nets_from_cents(_valid_eur(s1_eur) * 100, p1, _valid_eur(s2_eur) * 100, p2)


def worst_net_cents(
    s1_eur: int,
    p1: Fraction | float | str,
    s2_eur: int,
    p2: Fraction | float | str,
) -> int:
    """Minimum of both outcome net profits in integer cents."""
    n1, n2 = scenario_nets_cents(s1_eur, p1, s2_eur, p2)
    return min(n1, n2)


def best_counterpart(
    anchor_cents: int,
    anchor_price: Any,
    counter_price: Any,
    policy: Mapping[str, Any] | None = None,
) -> tuple[int, int | None]:
    """Exact mirror of ``execution.js`` ``calc.bestCounterpart()``.

    Returns ``(stake_euros, worst_net_cents)`` where ``stake_euros == 0`` signals impossibility.
    """
    if type(anchor_cents) is not int or anchor_cents <= 0:
        return 0, None
    try:
        p1_r = _valid_price_rat(anchor_price)
        p2_r = _valid_price_rat(counter_price)
    except ValueError:
        return 0, None

    leg_eur, total_c, _total_eur = _caps_detail(policy)
    max_e: int | None = leg_eur
    if total_c is not None:
        rem_e = (total_c - anchor_cents) // 100
        max_e = rem_e if max_e is None else min(max_e, rem_e)
    if max_e is not None and max_e < 1:
        return 0, None

    exact = (Fraction(anchor_cents, 1) * p1_r) / (100 * p2_r)

    def _clamp(val: int) -> int:
        if val <= 1:
            return 1
        if max_e is not None and val >= max_e:
            return max_e
        return val

    raw_cands = [_clamp(math.floor(exact)), _clamp(math.ceil(exact)), 1]
    if max_e is not None:
        raw_cands.append(max_e)
    cands = list(dict.fromkeys(raw_cands))

    best_e = 0
    best_w: int | None = None
    best_dist: Fraction | None = None
    for e in cands:
        n1, n2 = scenario_nets_from_cents(anchor_cents, p1_r, e * 100, p2_r)
        w = min(n1, n2)
        dist = abs(Fraction(e, 1) - exact)
        if best_w is None or w > best_w or (w == best_w and best_dist is not None and dist < best_dist):
            best_e, best_w, best_dist = e, w, dist
    return best_e, best_w


def fit_suggested(
    anchor_idx: int,
    anchor_euros: Any,
    prices: Sequence[Any],
    policy: Mapping[str, Any] | None = None,
) -> tuple[int, int]:
    """Exact mirror of ``execution.js`` ``calc.fitSuggested()`` returning whole euros ``(s0, s1)``."""
    if type(anchor_idx) is not int or anchor_idx not in (0, 1) or len(prices) != 2:
        return 0, 0
    try:
        p0_r = _valid_price_rat(prices[0])
        p1_r = _valid_price_rat(prices[1])
    except ValueError:
        return 0, 0
    try:
        raw_anchor = math.floor(to_rat(anchor_euros))
    except ValueError:
        raw_anchor = 0

    leg_eur, _total_c, total_eur = _caps_detail(policy)
    upper = raw_anchor
    if leg_eur is not None:
        upper = min(upper, leg_eur)
    if total_eur is not None:
        upper = min(upper, total_eur - 1)
    a = max(0, upper)

    stakes = [0, 0]
    stakes[anchor_idx] = a
    if a < 1:
        return stakes[0], stakes[1]
    other = 1 - anchor_idx
    p_pair = (p0_r, p1_r)
    counter_e, _ = best_counterpart(a * 100, p_pair[anchor_idx], p_pair[other], policy)
    stakes[other] = counter_e
    return stakes[0], stakes[1]


def _extract_allocation_stakes_cents(allocation: Mapping[str, Any] | None) -> tuple[int | None, int | None] | None:
    """Extract raw leg stakes in cents from Inspector allocation dict, or ``None`` if absent."""
    if allocation is None:
        return None
    if not isinstance(allocation, Mapping):
        return None
    legs = allocation.get("legs")
    if isinstance(legs, Sequence) and not isinstance(legs, (str, bytes)) and len(legs) == 2:
        vals: list[int | None] = []
        for item in legs:
            if not isinstance(item, Mapping):
                return None
            vals.append(parse_cents(item.get("stake")))
        return vals[0], vals[1]
    stakes = allocation.get("stakes")
    if isinstance(stakes, Sequence) and not isinstance(stakes, (str, bytes)) and len(stakes) == 2:
        return parse_cents(stakes[0]), parse_cents(stakes[1])
    return None


def compute_whole_euro_stakes(
    leg_prices: Sequence[float],
    local_index: int,
    policy: Mapping[str, Any] | None,
    allocation: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute R16 whole-euro stakes for a 2-leg opportunity matching ``execution.js``."""
    def _fail(reason: str, *, local_p: float | None = None, other_p: float | None = None,
              local_s: int | None = None, other_s: int | None = None,
              worst: int | None = None) -> dict[str, Any]:
        return {
            "ok": False,
            "local_stake_eur": local_s,
            "other_stake_eur": other_s,
            "local_price": local_p,
            "other_price": other_p,
            "worst_net_cents": worst,
            "reason": reason,
        }

    if (
        type(local_index) is not int
        or local_index not in (0, 1)
        or not isinstance(leg_prices, Sequence)
        or isinstance(leg_prices, (str, bytes))
        or len(leg_prices) != 2
    ):
        return _fail("invalid_legs")

    try:
        p0_r = _valid_price_rat(leg_prices[0])
        p1_r = _valid_price_rat(leg_prices[1])
    except ValueError:
        return _fail("invalid_price")

    p_pair = (p0_r, p1_r)
    local_p = float(p_pair[local_index])
    other_p = float(p_pair[1 - local_index])

    if isinstance(allocation, Mapping) and allocation.get("valid") is False:
        return _fail("invalid_allocation", local_p=local_p, other_p=other_p)

    leg_eur, _total_c, total_eur = _caps_detail(policy)
    if (leg_eur is not None and leg_eur < 1) or (total_eur is not None and total_eur < 2):
        return _fail("cap_too_small", local_p=local_p, other_p=other_p)

    alloc_cents = _extract_allocation_stakes_cents(allocation)
    if alloc_cents is not None:
        c0, c1 = alloc_cents
        if c0 is None or c1 is None:
            return _fail("invalid_allocation", local_p=local_p, other_p=other_p)
        a0 = c0 // 100
        a1 = c1 // 100
        if leg_eur is not None:
            a0 = min(a0, leg_eur)
            a1 = min(a1, leg_eur)
        s0, s1 = fit_suggested(0, a0, p_pair, policy)
        w = worst_net_cents(s0, p0_r, s1, p1_r) if (s0 >= 1 and s1 >= 1) else None
        # If clamping leg 0 against leg_cap artificially zeroed a genuine arb, also check
        # anchoring leg 1 (staying within both legs' clamped bounds and caps).
        if (w is None or w <= 0) and a1 >= 1:
            alt0, alt1 = fit_suggested(1, a1, p_pair, policy)
            if alt0 >= 1 and alt1 >= 1 and alt0 <= a0 and alt1 <= a1:
                alt_w = worst_net_cents(alt0, p0_r, alt1, p1_r)
                if w is None or alt_w > w:
                    s0, s1, w = alt0, alt1, alt_w
    else:
        if total_eur is not None:
            budget = total_eur
        elif leg_eur is not None:
            budget = leg_eur * 2
        else:
            return _fail("missing_stake_budget", local_p=local_p, other_p=other_p)

        ideal0 = (Fraction(budget, 1) * p1_r) / (p0_r + p1_r)
        base_a0 = math.floor(ideal0)
        cand_anchors: list[int] = []
        for delta in (0, 1, -1):
            a = base_a0 + delta
            if leg_eur is not None:
                a = min(a, leg_eur)
            a = min(a, budget - 1)
            if a >= 1 and a not in cand_anchors:
                cand_anchors.append(a)
        if not cand_anchors:
            cand_anchors.append(1)

        best_pair: tuple[int, int] = (0, 0)
        best_w: int | None = None
        for a in cand_anchors:
            c_s0, c_s1 = fit_suggested(0, a, p_pair, policy)
            if c_s0 < 1 or c_s1 < 1:
                continue
            cw = worst_net_cents(c_s0, p0_r, c_s1, p1_r)
            if best_w is None or cw > best_w:
                best_pair = (c_s0, c_s1)
                best_w = cw
        s0, s1, w = best_pair[0], best_pair[1], best_w

    stakes_pair = (s0, s1)
    local_s = stakes_pair[local_index]
    other_s = stakes_pair[1 - local_index]
    if local_s < 1 or other_s < 1 or w is None:
        return _fail("stake_below_min", local_p=local_p, other_p=other_p, local_s=local_s, other_s=other_s, worst=w)
    if w <= 0:
        return _fail("unprofitable", local_p=local_p, other_p=other_p, local_s=local_s, other_s=other_s, worst=w)

    return {
        "ok": True,
        "local_stake_eur": local_s,
        "other_stake_eur": other_s,
        "local_price": local_p,
        "other_price": other_p,
        "worst_net_cents": w,
        "reason": None,
    }


def evaluate_live_stake_guard(
    planned_stake_eur: int,
    planned_price: float,
    live_price: float,
    other_stake_eur: int | None,
    other_price: float | None,
    policy: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Fail-closed pre/post stake-typing guard against caps and unfavorable odds drift.

    Aborts with ``reason="aborted_odds_drift"`` whenever ``live_price < planned_price``
    OR ``worst_net_cents <= 0``.
    """
    if type(planned_stake_eur) is not int or planned_stake_eur < 1:
        return {
            "ok": False,
            "reason": "invalid_stake",
            "worst_net_cents": None,
            "expected_payout_cents": None,
            "unprofitable": True,
        }
    try:
        planned_r = _valid_price_rat(planned_price)
        live_r = _valid_price_rat(live_price)
    except ValueError:
        return {
            "ok": False,
            "reason": "invalid_price",
            "worst_net_cents": None,
            "expected_payout_cents": None,
            "unprofitable": True,
        }

    expected_payout_cents = math.floor(Fraction(planned_stake_eur * 100, 1) * live_r)

    w: int | None = None
    has_other = (other_stake_eur is not None) or (other_price is not None)
    if has_other:
        if type(other_stake_eur) is not int or other_stake_eur < 1:
            return {
                "ok": False,
                "reason": "invalid_counterpart",
                "worst_net_cents": None,
                "expected_payout_cents": expected_payout_cents,
                "unprofitable": True,
            }
        try:
            other_r = _valid_price_rat(other_price)
        except ValueError:
            return {
                "ok": False,
                "reason": "invalid_counterpart",
                "worst_net_cents": None,
                "expected_payout_cents": expected_payout_cents,
                "unprofitable": True,
            }
        w = worst_net_cents(planned_stake_eur, live_r, other_stake_eur, other_r)

    unprofitable = (w is not None and w <= 0)

    # Unfavorable odds drift or non-positive worst-case profit ALWAYS aborts.
    if live_r < planned_r or unprofitable:
        return {
            "ok": False,
            "reason": "aborted_odds_drift",
            "worst_net_cents": w,
            "expected_payout_cents": expected_payout_cents,
            "unprofitable": unprofitable,
        }

    # Enforce policy caps (whole-euro leg_limit and min(stake, daily_cap)).
    leg_eur, _total_c, total_eur = _caps_detail(policy)
    if leg_eur is not None and planned_stake_eur > leg_eur:
        return {
            "ok": False,
            "reason": "exceeds_leg_cap",
            "worst_net_cents": w,
            "expected_payout_cents": expected_payout_cents,
            "unprofitable": False,
        }
    if total_eur is not None:
        combined = planned_stake_eur + (other_stake_eur if other_stake_eur is not None else 0)
        if planned_stake_eur > total_eur or combined > total_eur:
            return {
                "ok": False,
                "reason": "exceeds_total_cap",
                "worst_net_cents": w,
                "expected_payout_cents": expected_payout_cents,
                "unprofitable": False,
            }

    return {
        "ok": True,
        "reason": None,
        "worst_net_cents": w,
        "expected_payout_cents": expected_payout_cents,
        "unprofitable": False,
    }


def verify_stake_readback(
    planned_stake_eur: int,
    readback_stake_raw: Any,
    live_price: float,
    readback_payout_raw: Any = None,
    payout_tolerance_cents: int = 2,
) -> dict[str, Any]:
    """Verify DOM stake readback equals ``planned_stake_eur`` and optionally verify payout."""
    if (
        type(planned_stake_eur) is not int
        or planned_stake_eur < 1
        or type(payout_tolerance_cents) is not int
        or payout_tolerance_cents < 0
    ):
        return {
            "ok": False,
            "reason": "invalid_input",
            "readback_stake_eur": None,
            "readback_stake_cents": None,
            "payout_readback": None,
            "payout_verified": False,
        }
    try:
        live_r = _valid_price_rat(live_price)
    except ValueError:
        return {
            "ok": False,
            "reason": "invalid_price",
            "readback_stake_eur": None,
            "readback_stake_cents": None,
            "payout_readback": None,
            "payout_verified": False,
        }

    # Parse optional payout first so diagnostics remain populated even on stake mismatch.
    payout_cents = parse_currency_cents(readback_payout_raw, allow_labeled_text=True)
    payout_readback = round(payout_cents / 100.0, 2) if payout_cents is not None else None

    rb_rat = parse_currency_rat(readback_stake_raw, allow_labeled_text=False)
    if rb_rat is None:
        return {
            "ok": False,
            "reason": "readback_unparseable",
            "readback_stake_eur": None,
            "readback_stake_cents": None,
            "payout_readback": payout_readback,
            "payout_verified": False,
        }

    rb_cents = math.floor(rb_rat * 100)
    rb_eur = round(float(rb_rat), 4)
    if rb_rat != Fraction(planned_stake_eur, 1):
        return {
            "ok": False,
            "reason": "readback_mismatch",
            "readback_stake_eur": rb_eur,
            "readback_stake_cents": rb_cents,
            "payout_readback": payout_readback,
            "payout_verified": False,
        }

    # Stake readback matched exactly. Now evaluate optional payout readout.
    payout_verified = False
    if payout_cents is not None:
        expected_payout_floor = math.floor(Fraction(planned_stake_eur * 100, 1) * live_r)
        if abs(payout_cents - expected_payout_floor) <= payout_tolerance_cents:
            payout_verified = True
        else:
            return {
                "ok": False,
                "reason": "payout_mismatch",
                "readback_stake_eur": float(planned_stake_eur),
                "readback_stake_cents": planned_stake_eur * 100,
                "payout_readback": payout_readback,
                "payout_verified": False,
            }

    return {
        "ok": True,
        "reason": None,
        "readback_stake_eur": float(planned_stake_eur),
        "readback_stake_cents": planned_stake_eur * 100,
        "payout_readback": payout_readback,
        "payout_verified": payout_verified,
    }


# ---------------------------------------------------------------------------
# CDP OOPIF Discovery & Isolated-World Bridge
# ---------------------------------------------------------------------------


class IframeTargetError(RuntimeError):
    """Fail-closed error raised on missing, ambiguous, mismatched, or detached iframes."""

    def __init__(self, reason: str, message: str | None = None):
        self.reason = str(reason)
        super().__init__(message or self.reason)


@dataclass(frozen=True)
class IframeTarget:
    """Verified descendant sportsbook iframe target."""

    frame: Any
    frame_id: str
    origin: str
    is_oopif: bool
    depth: int


def normalize_origin(url: str | None) -> str | None:
    """Return canonical ``scheme://netloc`` for http(s) URLs without credentials, else ``None``."""
    if not isinstance(url, str):
        return None
    raw = url.strip()
    if not raw or any(ch.isspace() or ord(ch) < 32 for ch in raw):
        return None
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return None
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is None or (scheme == "https" and port == 443) or (scheme == "http" and port == 80):
        netloc = host
    else:
        netloc = f"{host}:{port}"
    return f"{scheme}://{netloc}"


def _walk_frame_tree(node: Mapping[str, Any] | None, depth: int = 0) -> list[dict[str, Any]]:
    """Recursively flatten a CDP ``Page.getFrameTree`` tree node."""
    if not isinstance(node, Mapping):
        return []
    out: list[dict[str, Any]] = []
    frame_info = node.get("frame")
    if isinstance(frame_info, Mapping):
        fid = frame_info.get("id")
        url = frame_info.get("url")
        sec_origin = frame_info.get("securityOrigin")
        origin = normalize_origin(url) or normalize_origin(sec_origin)
        out.append({
            "frame_id": str(fid) if fid else "",
            "parent_id": str(frame_info.get("parentId") or ""),
            "url": str(url) if isinstance(url, str) else "",
            "origin": origin,
            "depth": depth,
        })
    for child in node.get("childFrames") or ():
        out.extend(_walk_frame_tree(child, depth + 1))
    return out


class FrameBridge:
    """Fail-closed CDP bridge for cross-origin and nested sportsbook iframes (OOPIFs)."""

    def __init__(
        self,
        page: Any,
        bookmaker: str,
        allowed_origins: Sequence[str] | None = None,
    ):
        self.page = page
        self.bookmaker = str(bookmaker)
        raw_origins = iframe_origins(self.bookmaker) if allowed_origins is None else allowed_origins
        normed: list[str] = []
        for entry in raw_origins:
            origin = normalize_origin(entry)
            if origin and origin not in normed:
                normed.append(origin)
        self.allowed_origins: tuple[str, ...] = tuple(normed)

        self._top_cdp: Any = None
        self._owns_top_cdp: bool = False
        self._frame_cdp: Any = None
        self._owns_frame_cdp: bool = False
        self._world_id: int | None = None
        self._world_name: str | None = None
        self._target: IframeTarget | None = None
        self._had_target: bool = False
        self._auto_attached_cdps: set[int] = set()

    @staticmethod
    def _is_frame_detached(frame: Any) -> bool:
        if frame is None:
            return True
        fn = getattr(frame, "is_detached", None)
        if callable(fn):
            try:
                return bool(fn())
            except Exception:
                return True
        return False

    def _get_or_create_top_cdp(self, top_cdp: Any = None) -> Any:
        if top_cdp is not None:
            return top_cdp
        if self._top_cdp is None:
            self._top_cdp = self.page.context.new_cdp_session(self.page)
            self._owns_top_cdp = True
        return self._top_cdp

    def _reset_frame_session(self) -> None:
        if self._frame_cdp is not None and self._owns_frame_cdp:
            try:
                self._frame_cdp.detach()
            except Exception:
                pass
        self._frame_cdp = None
        self._owns_frame_cdp = False
        self._world_id = None
        self._world_name = None
        self._target = None

    def _descendant_depth(self, frame: Any, main_frame: Any) -> int | None:
        """Return depth >= 1 iff ``frame`` is a strict descendant of ``main_frame``."""
        if frame is None or frame is main_frame:
            return None
        depth = 0
        cur = frame
        seen: set[int] = set()
        while cur is not None and cur is not main_frame:
            ident = id(cur)
            if ident in seen or depth > 16:
                return None
            seen.add(ident)
            cur = getattr(cur, "parent_frame", None)
            depth += 1
        return depth if cur is main_frame and depth >= 1 else None

    def discover(self, top_cdp: Any = None) -> IframeTarget:
        """Discover and verify the unique allowlisted descendant iframe target.

        Fail-closed reasons:
        - ``iframe_origin_mismatch``: no allowlisted origins configured, or descendant
          HTTP(S) iframes exist but none match ``allowed_origins``.
        - ``iframe_not_found``: zero descendant HTTP(S) iframes found.
        - ``iframe_ambiguous``: more than one descendant iframe matches ``allowed_origins``.
        - ``iframe_detached``: only matching iframe is already detached.
        """
        if not self.allowed_origins:
            raise IframeTargetError("iframe_origin_mismatch", "No allowlisted iframe origins")

        cdp = self._get_or_create_top_cdp(top_cdp)

        # Enable flat OOPIF auto-attach once per top CDP session (safe best-effort on mocks).
        cdp_key = id(cdp)
        if cdp_key not in self._auto_attached_cdps:
            try:
                cdp.send("Target.setAutoAttach", {
                    "autoAttach": True,
                    "waitForDebuggerOnStart": False,
                    "flatten": True,
                })
            except Exception:
                pass
            self._auto_attached_cdps.add(cdp_key)

        # Query Target.getTargets to detect OOPIF iframe targets.
        oopif_target_ids: set[str] = set()
        oopif_target_urls: set[str] = set()
        try:
            targets_res = cdp.send("Target.getTargets") or {}
            for info in targets_res.get("targetInfos") or ():
                if isinstance(info, Mapping) and info.get("type") == "iframe":
                    tid = info.get("targetId")
                    turl = info.get("url")
                    if isinstance(tid, str) and tid:
                        oopif_target_ids.add(tid)
                    if isinstance(turl, str) and turl:
                        oopif_target_urls.add(turl)
        except Exception:
            pass

        # Recursively inspect Page.getFrameTree on top_cdp.
        tree_nodes: list[dict[str, Any]] = []
        try:
            ft_res = cdp.send("Page.getFrameTree") or {}
            tree_nodes = _walk_frame_tree(ft_res.get("frameTree"), depth=0)
        except Exception:
            tree_nodes = []

        tree_children = [n for n in tree_nodes if n["depth"] >= 1]
        tree_allowed = [n for n in tree_children if n["origin"] in self.allowed_origins]
        if len(tree_allowed) > 1:
            raise IframeTargetError("iframe_ambiguous", "Multiple allowlisted iframes in Page.getFrameTree")

        main_frame = getattr(self.page, "main_frame", None)
        all_frames = list(getattr(self.page, "frames", ()) or ())
        if main_frame is None and all_frames:
            main_frame = all_frames[0]
        top_origin = normalize_origin(getattr(main_frame, "url", None) or getattr(self.page, "url", None))

        pw_allowed: list[tuple[Any, str, str, int]] = []
        detached_allowed = 0
        other_http_descendants = 0

        for frame in all_frames:
            depth = self._descendant_depth(frame, main_frame)
            if depth is None:
                continue
            furl = getattr(frame, "url", None) or ""
            origin = normalize_origin(furl)
            if self._is_frame_detached(frame):
                if origin in self.allowed_origins:
                    detached_allowed += 1
                continue
            if origin in self.allowed_origins:
                pw_allowed.append((frame, furl, origin, depth))
            elif origin is not None:
                other_http_descendants += 1

        if len(pw_allowed) > 1:
            raise IframeTargetError("iframe_ambiguous", "Multiple allowlisted descendant iframes found")

        if not pw_allowed:
            if detached_allowed > 0:
                raise IframeTargetError("iframe_detached", "Matching iframe is detached")
            tree_other_http = [
                n for n in tree_children if n["origin"] is not None and n["origin"] not in self.allowed_origins
            ]
            if other_http_descendants > 0 or tree_other_http:
                raise IframeTargetError("iframe_origin_mismatch", "No descendant iframe matches allowlisted origins")
            raise IframeTargetError("iframe_not_found", "No descendant sportsbook iframe found")

        frame, furl, origin, depth = pw_allowed[0]

        # Match CDP frame_id from Page.getFrameTree when visible at top level.
        frame_id = ""
        exact_url_nodes = [n for n in tree_allowed if n["url"] == furl and n["frame_id"]]
        if len(exact_url_nodes) == 1:
            frame_id = exact_url_nodes[0]["frame_id"]
        elif len(tree_allowed) == 1 and tree_allowed[0]["frame_id"]:
            frame_id = tree_allowed[0]["frame_id"]
        else:
            # Nested OOPIF inside another cross-origin frame may be hidden from top Page.getFrameTree;
            # real CDP frameId will be resolved authoritatively in ensure_world() via new_cdp_session(frame).
            frame_id = str(getattr(frame, "_frame_id", "") or f"oopif:{depth}:{origin}")

        is_oopif = bool(
            (top_origin is not None and origin != top_origin)
            or (frame_id in oopif_target_ids)
            or (furl in oopif_target_urls)
        )
        return IframeTarget(
            frame=frame,
            frame_id=frame_id,
            origin=origin,
            is_oopif=is_oopif,
            depth=depth,
        )

    def ensure_world(
        self,
        top_cdp: Any = None,
        world_name: str = "manual-check-frame",
    ) -> tuple[Any, int, IframeTarget]:
        """Attach to the verified iframe target and return ``(cdp_session, context_id, target)``."""
        if self._target is not None and self._frame_cdp is not None and self._world_id is not None:
            if self._world_name == world_name and not self._is_frame_detached(self._target.frame):
                cur_origin = normalize_origin(getattr(self._target.frame, "url", None))
                if cur_origin == self._target.origin and cur_origin in self.allowed_origins:
                    return self._frame_cdp, self._world_id, self._target
                # Frame navigated to a different/unallowlisted origin in place -> fail closed!
                self._reset_frame_session()
                if cur_origin is not None and cur_origin not in self.allowed_origins:
                    raise IframeTargetError("iframe_origin_mismatch", "Attached iframe navigated outside allowlist")
            else:
                self._reset_frame_session()

        try:
            target = self.discover(top_cdp=top_cdp)
        except IframeTargetError as exc:
            if self._had_target and exc.reason == "iframe_not_found":
                raise IframeTargetError("iframe_detached", "Previously attached iframe detached") from exc
            raise

        cdp = self._get_or_create_top_cdp(top_cdp)
        frame_cdp = None
        owns_frame_cdp = False
        real_frame_id = target.frame_id

        if target.is_oopif:
            try:
                frame_cdp = self.page.context.new_cdp_session(target.frame)
                owns_frame_cdp = True
            except Exception as exc:
                # Some test doubles or single-process Chromium runs report no separate CDP session
                # for a child frame that IS reachable via top_cdp's Page.getFrameTree.
                msg = str(exc).lower()
                if "separate cdp session" in msg and real_frame_id and not real_frame_id.startswith("oopif:"):
                    frame_cdp = cdp
                    owns_frame_cdp = False
                else:
                    raise IframeTargetError("iframe_detached", "Failed to attach CDP session to OOPIF") from exc

            if owns_frame_cdp:
                try:
                    ft = frame_cdp.send("Page.getFrameTree") or {}
                    root_info = (ft.get("frameTree") or {}).get("frame") or {}
                    fid = root_info.get("id")
                    if isinstance(fid, str) and fid:
                        real_frame_id = fid
                    furl = root_info.get("url")
                    sec_origin = root_info.get("securityOrigin")
                    cdp_origin = normalize_origin(furl) or normalize_origin(sec_origin)
                    if cdp_origin is not None and cdp_origin not in self.allowed_origins:
                        try:
                            frame_cdp.detach()
                        except Exception:
                            pass
                        raise IframeTargetError("iframe_origin_mismatch", "OOPIF CDP origin outside allowlist")
                except IframeTargetError:
                    raise
                except Exception as exc:
                    try:
                        frame_cdp.detach()
                    except Exception:
                        pass
                    raise IframeTargetError("iframe_detached", "OOPIF Page.getFrameTree failed") from exc
        else:
            frame_cdp = cdp
            owns_frame_cdp = False

        try:
            world = frame_cdp.send("Page.createIsolatedWorld", {
                "frameId": real_frame_id,
                "worldName": world_name,
            }) or {}
            ctx_id = world.get("executionContextId")
            if type(ctx_id) is not int:
                raise ValueError("Missing executionContextId")
        except Exception as exc:
            if owns_frame_cdp and frame_cdp is not None:
                try:
                    frame_cdp.detach()
                except Exception:
                    pass
            raise IframeTargetError("iframe_detached", "Failed to create isolated world in iframe") from exc

        verified_target = IframeTarget(
            frame=target.frame,
            frame_id=real_frame_id,
            origin=target.origin,
            is_oopif=target.is_oopif,
            depth=target.depth,
        )
        self._frame_cdp = frame_cdp
        self._owns_frame_cdp = owns_frame_cdp
        self._world_id = ctx_id
        self._world_name = world_name
        self._target = verified_target
        self._had_target = True
        return frame_cdp, ctx_id, verified_target

    def evaluate(
        self,
        expression: str,
        top_cdp: Any = None,
        *,
        return_by_value: bool = True,
    ) -> Any:
        """Evaluate ``expression`` inside the verified iframe's isolated world."""
        frame_cdp, ctx_id, _ = self.ensure_world(top_cdp=top_cdp)
        try:
            res = frame_cdp.send("Runtime.evaluate", {
                "expression": expression,
                "contextId": ctx_id,
                "returnByValue": bool(return_by_value),
                "awaitPromise": False,
            }) or {}
        except Exception as exc:
            self._reset_frame_session()
            raise IframeTargetError("iframe_detached", "Iframe evaluation failed (detached)") from exc

        if "exceptionDetails" in res:
            raise IframeTargetError("iframe_eval_failed", "Iframe isolated-world evaluation threw an exception")
        result_obj = res.get("result") or {}
        return result_obj.get("value") if return_by_value else result_obj

    def call_function(
        self,
        fn_object_id: str,
        args: Sequence[dict[str, Any]] = (),
        top_cdp: Any = None,
    ) -> Any:
        """Invoke a remote function ``fn_object_id`` inside the verified iframe's isolated world."""
        if self._frame_cdp is None or self._target is None or self._is_frame_detached(self._target.frame):
            self._reset_frame_session()
            raise IframeTargetError("iframe_detached", "Iframe session is detached")
        cur_origin = normalize_origin(getattr(self._target.frame, "url", None))
        if cur_origin != self._target.origin or cur_origin not in self.allowed_origins:
            self._reset_frame_session()
            raise IframeTargetError("iframe_origin_mismatch", "Iframe origin changed")

        cdp_args: list[dict[str, Any]] = []
        for item in args:
            if isinstance(item, Mapping) and (
                "value" in item or "objectId" in item or "unserializableValue" in item
            ):
                cdp_args.append(dict(item))
            else:
                cdp_args.append({"value": item})

        try:
            res = self._frame_cdp.send("Runtime.callFunctionOn", {
                "objectId": fn_object_id,
                "functionDeclaration": "function(){ return this.apply(null, arguments); }",
                "arguments": cdp_args,
                "returnByValue": True,
            }) or {}
        except Exception as exc:
            self._reset_frame_session()
            raise IframeTargetError("iframe_detached", "Iframe callFunctionOn failed (detached)") from exc

        if "exceptionDetails" in res:
            raise IframeTargetError("iframe_eval_failed", "Iframe function call threw an exception")
        return (res.get("result") or {}).get("value")

    def target_info(self) -> dict[str, Any]:
        """Sanitized origin-only status dict (never leaks URLs, paths, query params, or secrets)."""
        attached = bool(
            self._target is not None
            and self._world_id is not None
            and not self._is_frame_detached(self._target.frame)
            and normalize_origin(getattr(self._target.frame, "url", None)) in self.allowed_origins
        )
        return {
            "origin": self._target.origin if self._target is not None else None,
            "attached": attached,
        }

    def close(self) -> None:
        """Detach any CDP sessions owned by this bridge (idempotent)."""
        self._reset_frame_session()
        if self._top_cdp is not None and self._owns_top_cdp:
            try:
                self._top_cdp.detach()
            except Exception:
                pass
        self._top_cdp = None
        self._owns_top_cdp = False
        self._auto_attached_cdps.clear()
