#!/usr/bin/env python3
"""Offline R21 proof-to-code checks: exact pair optimum, gate, one-day counter.

No executable broker, browser, ledger, network or submit path is invoked.
"""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import replace
from decimal import Decimal
from fractions import Fraction
from itertools import product
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from formal.verify.verify_r21_parity import SEED, cases  # noqa: E402
from surebet.execution.pilot_contracts import (  # noqa: E402
    PILOT_BOOKMAKERS, PILOT_HARD_DAILY_LIMIT, PILOT_HARD_MAX_STAKE_EUR,
    PilotLegInput, PilotOpportunity,
)
from surebet.execution.pilot_engine import PilotGate, solve_whole_euro_pilot_stakes  # noqa: E402

NOW = 1_798_000_000.0


def brute_pair(a: Fraction, b: Fraction, cap: int, cap1: int, cap2: int):
    """Independent enumeration in cents; max positive net, exact ROI, least total, least leg 1."""
    limit = min(cap, 15)
    best = None
    for e1 in range(1, min(cap1, limit - 1) + 1):
        p1 = a.numerator * e1 * 100 // a.denominator
        for e2 in range(1, min(cap2, limit - e1) + 1):
            p2 = b.numerator * e2 * 100 // b.denominator
            total = 100 * (e1 + e2)
            net = min(p1, p2) - total
            if net < 1:
                continue
            key = (net, Fraction(net, total), -total, -e1)
            if best is None or key > best[0]:
                best = (key, e1, e2, total)
    if best is None:
        return None
    key, e1, e2, total = best
    net = key[0]
    return (100 * e1, 100 * e2, net, Decimal(1_000_000 * net // total) / 10_000)


def verify_pairs(count: int, seed: int):
    stats = Counter()
    for i, c in enumerate(cases(2 * count, seed)):
        if len(c.prices) != 2:
            continue
        a, b = c.prices
        cap = c.budget // 100
        cap1, cap2 = (s // 100 for s in c.maxs)
        expected = brute_pair(a, b, cap, cap1, cap2)
        actual = solve_whole_euro_pilot_stakes(a, b, max_stake_eur=cap,
                                              leg1_max_eur=cap1, leg2_max_eur=cap2)
        if actual != expected:
            raise AssertionError(f"seed={seed} index={i} {a=} {b=} {cap=} {cap1=} {cap2=} "
                                 f"oracle={expected!r}, pilot={actual!r}")
        stats["pairs"] += 1
        stats["above_cap_requested"] += cap > 15
        stats["admitted"] += actual is not None
    if stats["pairs"] != count:
        raise AssertionError(f"unexpected number of pairs: {stats}")
    return dict(stats)


def verify_cent_grid():
    """All ordered pairs with two decimal places from 1.01 to 5.00 at the 15 EUR cap."""
    stats = Counter()
    prices = tuple(Fraction(tick, 100) for tick in range(101, 501))
    for a, b in product(prices, repeat=2):
        expected = brute_pair(a, b, 15, 14, 14)
        actual = solve_whole_euro_pilot_stakes(a, b)
        if actual != expected:
            raise AssertionError(f"cent grid {a=} {b=} oracle={expected!r}, pilot={actual!r}")
        stats["pairs"] += 1
        stats["admitted"] += actual is not None
    return dict(stats)


def fixture(price="2.10", age=1.0, detected_at=None):
    teams = dict(home="Alpine United", away="Forest City", event_start_at=NOW + 7200.0)
    legs = tuple(PilotLegInput(bookmaker=book, price=price, outcome=side, fixture="obs-" + side,
                               market_id="total", selection_id=side, confirmed_at=NOW - age, **teams)
                 for book, side in zip(PILOT_BOOKMAKERS, ("over", "under")))
    return PilotOpportunity(opportunity_id="synthetic", sport="soccer", market="totals_2.5", legs=legs,
                            detected_at=detected_at, settlement="verified", settlement_status="compatible",
                            settlement_completed="verified", identity_verified=True, identity_status="verified",
                            **teams)


def evaluate(opp, allow=False):
    return PilotGate.evaluate(opp, allow_unverified_pilot=allow, max_stake_eur=25, now_ts=NOW)


def verify_gate():
    reference = fixture()
    stats = Counter()
    states = ("verified", "unverified", " INCOMPATIBLE ")
    for allow in (False, True):
        normal = evaluate(reference, allow)
        if not normal.allowed or not 0 < normal.leg1_stake_cents + normal.leg2_stake_cents <= 1500:
            raise AssertionError(f"positive control failed: {normal.blocks}")
        for values in product(states, repeat=5):
            if states[-1] not in values:
                continue
            fields = dict(settlement=values[0], settlement_status=values[1], settlement_completed=values[2],
                          settlement_tiers=dict(completed=values[3], postponement=values[4]))
            for opp in (replace(reference, **fields), replace(reference, event=fields)):
                decision = evaluate(opp, allow)
                if decision.allowed or "settlement_incompatible" not in decision.blocks:
                    raise AssertionError(f"incompatibility missed: {allow=} {fields=} {decision.blocks=}")
                stats["incompatible"] += 1
        for price, limit, code in (("2.10", 30, "freshness_stale"),
                                   ("2.20", 15, "freshness_stale_high_profit"),
                                   ("2.40", 15, "freshness_stale_high_roi")):
            for age in (limit, limit + .001, 300):
                decision = evaluate(fixture(price, age, NOW - 400), allow)
                if decision.allowed != (age <= limit) or (age > limit and code not in decision.blocks):
                    raise AssertionError(f"age boundary: {allow=} {price=} {age=} {decision.blocks=}")
                stats["freshness"] += 1
        for detected in (None, NOW - 1, NOW - .5):
            decision = evaluate(fixture("2.40", 1, detected), allow)
            if decision.allowed or "freshness_reconfirmation_required" not in decision.blocks:
                raise AssertionError(f"missing strict post-detection: {allow=} {detected=}")
            stats["reconfirmation"] += 1
        for changes in (dict(identity_conflict=True), dict(identity_valid_until=NOW),
                        dict(identity_status="mismatch")):
            if evaluate(replace(reference, **changes), allow).allowed:
                raise AssertionError(f"hard identity conflict ignored: {changes=}")
            stats["identity"] += 1
    return dict(stats)


def verify_daily_model():
    """Bounded trace check of the Lean counter, not a test of SQLite or DST."""
    if PILOT_HARD_DAILY_LIMIT != 3 or PILOT_HARD_MAX_STAKE_EUR != 15:
        raise AssertionError("hard caps changed")
    traces = 0
    for initial in range(4):
        for charges in product((False, True), repeat=8):
            used = initial
            for i, charge in enumerate(charges):
                prev = used
                if charge and used < PILOT_HARD_DAILY_LIMIT:
                    used += 1
                if used < prev or used != min(initial + sum(charges[:i + 1]), 3):
                    raise AssertionError(f"counter invariant: {initial=} {charges=} {i=}")
            traces += 1
    return traces


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pairs", type=int, default=20_000)
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument("--cent-grid", action="store_true", help="also check all 160,000 ordinary price pairs")
    args = parser.parse_args()
    if args.pairs < 1:
        parser.error("--pairs must be positive")
    result = {"seed": args.seed, "gate": verify_gate(), "model_day_traces": verify_daily_model(),
              "pilot": verify_pairs(args.pairs, args.seed), "divergences": 0}
    if args.cent_grid:
        result["cent_grid"] = verify_cent_grid()
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
