#!/usr/bin/env python3
"""Differential allocation check, with an independent, exhaustive integer oracle.

Run from the checkout: python3 formal/verify/verify_r21_parity.py --require-native
Without the flag, a missing native library is reported as SKIPPED, never as parity.
No private data, clocks, collectors or live services are needed.
"""
from __future__ import annotations

import argparse
from collections import Counter
from fractions import Fraction
from hashlib import sha256
import json
import math
from pathlib import Path
import random
import sys
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from surebet import _native_accel as native, arbitrage  # noqa: E402
from surebet.inspector import allocation  # noqa: E402

SEED = 210219
SCALE = 10**9
EXTREMES = (1_001_000_000, 1_010_000_000, 1_150_000_000, 1_500_000_000, 1_999_999_999,
            2_000_000_000, 2_000_000_001, 2_000_100_000, 2_001_000_000, 2_190_000_000,
            2_999_999_999, 3_000_000_000, 3_000_000_001, 4_999_999_999, 500_000_000_000)


class Case(NamedTuple):
    prices: tuple[Fraction, ...]
    budget: int
    mins: tuple[int, ...]
    maxs: tuple[int, ...]
    threshold_bp: int
    partial: int | None
    order: tuple[int, ...] | None
    fees_bp: tuple[int, ...]
    rounding: float


def cases(count: int, seed: int):
    rng = random.Random(seed)
    for i in range(count):
        n = 2 + i % 2
        k = (i // 2) % 10
        euros = 25 if k == 0 else 15 if k in (1, 2, 3) else rng.randint(1, 15)
        if k == 1:  # exactly at or either side of the zero-margin boundary
            raw = [n * SCALE + rng.choice((-1, 0, 1, 100000)) for _ in range(n)]
        elif k in (2, 4):
            raw = [rng.choice(EXTREMES) for _ in range(n)]
        elif k == 5:
            raw = [rng.randint(1001, 500000) * 10**6 for _ in range(n)]
        elif k == 6:  # decimal prices around an exact cent of *floor* profit
            unit = rng.randint(1, 8)
            raw = [n * SCALE + (SCALE // (100 * unit)) + rng.randint(-1, 1)] * n
        else:
            raw = [rng.randint(1001, 2400 * n) * 10**6 for _ in range(n)]
        # Synthetic fee on winnings, not an assertion about any provider's rules.
        fees = tuple(rng.choice((0, 25, 100, 250, 500)) if k in (3, 5, 7) else 0 for _ in raw)
        prices = tuple(1 + Fraction((p - SCALE) * (10000 - fee), SCALE * 10000)
                       for p, fee in zip(raw, fees))
        mins = tuple(100 * (rng.randint(1, 3) if k in (0, 3, 4, 9) else 1) for _ in raw)
        maxs = tuple(100 * (rng.randint(1, euros) if k in (0, 2, 3, 9) else euros) for _ in raw)
        threshold = rng.choice((0, 1, 50, 100, 150, 300, 2000)) if k in (0, 3, 5, 8, 9) else 0
        partial = 100 * rng.randint(0, euros) if k in (0, 3, 7) else None
        order = tuple(rng.sample(range(n), n)) if k in (0, 2, 5, 7) else None
        yield Case(prices, euros * 100, mins, maxs, threshold, partial, order, fees,
                   rng.choice((0.0, .1, .5, 1.0)))


def oracle(c: Case):
    """Enumerate all stake tuples, not the solver's merged payout sequences.

    Independently compute whole-euro payouts by integer division. No use of
    market ranking helpers, the allocation solver or its partial-loss code.
    """
    n = len(c.prices)
    if sum(c.mins) > c.budget or any(a > b for a, b in zip(c.mins, c.maxs)):
        return None
    tables = []
    for price, lo, hi in zip(c.prices, c.mins, c.maxs):
        tables.append([(s, price.numerator * s // price.denominator)
                       for s in range(lo, min(hi, c.budget) + 1, 100)])
    best = None
    # A dummy third leg is not a payout candidate in a two-leg problem.
    third = tables[2] if n == 3 else [(0, None)]
    for s1, p1 in tables[0]:
        for s2, p2 in tables[1]:
            if s1 + s2 > c.budget:
                break
            for s3, p3 in third:
                total = s1 + s2 + s3
                if total > c.budget:
                    break
                net = (min(p1, p2, p3) if n == 3 else min(p1, p2)) - total
                if net < 1 or 10000 * net < c.threshold_bp * total:
                    continue
                stakes = (s1, s2, s3) if n == 3 else (s1, s2)
                # With nonnegative stakes the largest incomplete prefix is
                # everything except the last leg; minimize over the last leg.
                last = stakes[c.order[-1]] if c.order is not None else max(stakes)
                exposure = total - last
                if c.partial is not None and exposure > c.partial:
                    continue
                if best is not None and net < best[2]:
                    continue
                key = (-net, Fraction(-10000 * net, total), exposure, total, stakes)
                if best is None or key < best[0]:
                    best = (key, list(stakes), net)
    return best


def check_one(c: Case):
    n = len(c.prices)
    actual, error = allocation._solve_grid(c.prices, [100] * n, c.mins, c.maxs, c.budget,
                                            c.threshold_bp, c.partial, c.order, math.inf)
    expected = oracle(c)
    if error or actual != expected:
        raise AssertionError(f"grid: {actual!r}, {error!r}; expected {expected!r}")

    # calc_stakes is a scanner preview, not a cent-floored execution guarantee.
    prices = list(map(float, c.prices))
    pct, stakes = arbitrage.calc_stakes(prices, c.budget / 100, c.rounding)
    cents = [Fraction(str(s)) * 100 for s in stakes]
    if len(cents) != n or sum(cents) != c.budget or any(s < 1 or s.denominator != 1 for s in cents):
        raise AssertionError(f"stake conservation: {stakes!r}")
    gross = min(s * Fraction(str(p)) for s, p in zip(cents, prices))
    exact_pct = (gross - c.budget) * 100 / c.budget
    # The public API returns a float from a 28-digit Decimal division. Check
    # the exact sign including zero and permit at most a single final ULP.
    target = float(exact_pct)
    if (not math.isfinite(pct) or (pct > 0) != (exact_pct > 0) or (pct < 0) != (exact_pct < 0)
            or abs(pct - target) > math.ulp(target)):
        raise AssertionError(f"scanner ROI: {pct!r} vs {exact_pct!r}")
    chosen = None if actual is None else (actual[1], actual[2])
    return chosen, pct.hex(), [s.hex() for s in stakes], 0 < gross - c.budget < 1


def invalid_inputs():
    """Reject malformed prices before the FFI, and malformed outcomes at the public allocation boundary."""
    checks = 0
    for bad in (math.nan, math.inf, -math.inf, 0, -1, 1, None, False, True):
        for prices in ([bad, 2.2], [3.3, bad, 3.3]):
            try:
                arbitrage.calc_stakes(prices, 15, 1.0)
            except ValueError:
                pass
            else:
                raise AssertionError(f"invalid price accepted: {prices!r}")
            if allocation._frac_price(bad) is not None:
                raise AssertionError(f"invalid rational price accepted: {bad!r}")
            checks += 1
    accounts = [dict(id=str(i), eligible=True, rules=dict(payout_verified=True, stake_min=100,
                                                          stake_max=1500, step=100)) for i in range(3)]
    for outcomes in (("home", "home"), ("home", None), ("home", "draw", "draw"), ("home", "draw", None)):
        legs = [dict(bookmaker=str(i), price=3.3, **({"outcome": o} if o else {}))
                for i, o in enumerate(outcomes)]
        row = dict(legs=legs, market="h2h", sport="soccer" if len(legs) == 3 else "tennis",
                   settlement="verified", klass="confirmed")
        if allocation.allocate(row, accounts[:len(legs)], 1500, 0)["variants"]:
            raise AssertionError(f"non-partition accepted: {outcomes!r}")
        checks += 1
    return checks


def exercise(count: int, seed: int, use_native: bool, reference=None):
    mode = "on" if use_native else "off"
    if native.set_override(mode) != use_native:
        raise RuntimeError(f"{mode} unavailable")
    native.reset_stats()
    rejected = invalid_inputs()
    if native.status()["panics"] or (use_native and not native.is_enabled()):
        raise RuntimeError("native panic or deactivation in invalid-input checks")
    native.reset_stats()
    digest = sha256()
    stats = Counter()
    for i, c in enumerate(cases(count, seed)):
        try:
            result = check_one(c)
        except Exception as exc:
            raise AssertionError(f"seed={seed} index={i} native={mode} case={c!r}: {exc}") from exc
        stats[f"legs_{len(c.prices)}"] += 1
        stats["budget_15"] += c.budget == 1500
        stats["budget_25"] += c.budget == 2500
        stats["fee_cases"] += any(c.fees_bp)
        stats["admitted_grids"] += result[0] is not None
        stats["preview_subcent"] += result[3]
        row = (json.dumps(result, separators=(",", ":"), allow_nan=False) + "\n").encode()
        digest.update(row)
        if reference is not None:
            fingerprint = sha256(row).digest()
            if not use_native:
                reference.append(fingerprint)
            elif reference[i] != fingerprint:
                raise AssertionError(f"cross-language mismatch: seed={seed} index={i} case={c!r} "
                                     f"result={result!r}")
    status = native.status()
    if use_native and (not status["enabled"] or status["panics"] or status["total_fallbacks"]
                       or any(status["calls"][k] != count for k in ("alloc_solve_grid", "calc_stakes"))):
        raise RuntimeError(f"incomplete native coverage: {status}")
    if not use_native and status["total_calls"]:
        raise RuntimeError("native kernel in Python-only pass")
    return dict(cases=count, rejected=rejected, sha256=digest.hexdigest(), divergences=0, stats=dict(stats),
                native_calls=status["calls"], fallbacks=status["total_fallbacks"], panics=status["panics"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=int, default=200_000)
    parser.add_argument("--seed", type=int, default=SEED)
    native_mode = parser.add_mutually_exclusive_group()
    native_mode.add_argument("--require-native", action="store_true")
    native_mode.add_argument("--python-only", action="store_true")
    args = parser.parse_args()
    if args.cases < 1:
        parser.error("--cases must be positive")
    available = not args.python_only and native.set_override("auto")
    if args.require_native and not available:
        parser.error("native accelerator unavailable; no native parity claim")
    reference = [] if available else None
    result = {"seed": args.seed, "python": exercise(args.cases, args.seed, False, reference)}
    if available:
        result["rust"] = exercise(args.cases, args.seed, True, reference)
        if result["rust"]["sha256"] != result["python"]["sha256"]:
            raise AssertionError(f"native and Python outputs differ: {result}")
    else:
        result["rust"] = {"status": "disabled" if args.python_only else "skipped", "cases": 0}
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
