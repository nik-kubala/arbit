#!/usr/bin/env python3
"""Adversarial exact-rational verifier for Domains 2 & 3:
  - Exact Stake Allocation & Tick-Step / Whole-Euro Rounding
  - Reduced / Capped Stake & Live Odds-Move Recalculation
  - Impossibility / Storno Ordering & Minimax Hedge
  - Fixed-Vector Verification (`verify_fixed`) & Exposure Bounds

Directly imports and hammers live production code in:
  - surebet/inspector/allocation.py
  - surebet/inspector/static/execution.js  (executed directly via local `node`)
  - surebet/inspector/static/assisted.js   (executed directly via local `node`)
  - surebet/telegram_calc.py
  - surebet/owner_stake.py
  - surebet/inspector/arb.py

Strictly local and offline. Zero network calls.
Exit code: 0 iff 0 divergences; 1 if any divergence is detected.
"""
from __future__ import annotations

import itertools
import json
import math
import os
import random
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from surebet import config, execution_policy, owner_stake, telegram_calc
from surebet.inspector import allocation as al
from surebet.inspector.arb import Lane
from surebet.inspector.redesign.bettracker_store import BetError
from surebet.models import Event, Leg, Surebet


# ---------------------------------------------------------------------------
# Exact Rational & Lean-4-Matching Oracles
# ---------------------------------------------------------------------------

def frac(x) -> Fraction:
    return Fraction(Decimal(str(x)))


def floor_payout(f: Fraction, stake_minor: int) -> int:
    return (f.numerator * stake_minor) // f.denominator


def ceil_div(a: int, d: int) -> int:
    return (a + d - 1) // d


def lean_min_floor_euro(s1: int, o2: Fraction) -> int:
    return ceil_div((s1 + 1) * o2.denominator, 100 * (o2.numerator - o2.denominator))


def lean_max_floor_euro(s1: int, o1: Fraction) -> int:
    fp = floor_payout(o1, s1)
    return max(0, (fp - s1 - 1) // 100) if fp >= s1 + 1 else 0


def lean_worst_floor_net(s1: int, o1: Fraction, o2: Fraction, e: int) -> int:
    return min(floor_payout(o1, s1) - (s1 + 100 * e),
               floor_payout(o2, 100 * e) - (s1 + 100 * e))


def make_row(prices, *, market="h2h", sport=None):
    n = len(prices)
    outs = ("home", "away") if n == 2 else ("home", "draw", "away")
    if sport is None:
        sport = "tennis" if n == 2 else "soccer"
    return {
        "canonical_market": market,
        "settlement": "verified",
        "klass": "confirmed",
        "event": {"sport": sport},
        "legs": [
            {
                "price": p, "bookmaker": f"B{i}", "outcome": o, "market": market,
                "source": "src", "fixture": f"f{i}", "market_id": f"m{i}", "selection_id": o,
            }
            for i, (o, p) in enumerate(zip(outs, prices))
        ],
    }


def make_acc(i, *, step=1, stake_min=100, stake_max=1000000, preferred=1,
             min_roi_bp=0, partial_loss_max=1000000, max_minor=None,
             eligible=True, payout_verified=True, odds_min="1.01", odds_max="1000"):
    return {
        "id": f"acc{i}", "book": f"B{i}", "eligible": eligible,
        "max_minor": stake_max if max_minor is None else max_minor,
        "rules": {
            "stake_min": stake_min, "stake_max": stake_max, "step": step,
            "preferred_step": preferred, "odds_min": odds_min, "odds_max": odds_max,
            "min_roi_bp": min_roi_bp, "partial_loss_max": partial_loss_max,
            "payout_verified": payout_verified,
        },
    }


class Report:
    def __init__(self):
        self.suites: dict[str, dict] = {}
        self.divergences: list[dict] = []

    def record(self, suite: str, cases: int):
        entry = self.suites.setdefault(suite, {"cases": 0, "failures": 0})
        entry["cases"] += cases

    def fail(self, suite: str, location: str, bug_id: str, detail: str, counterexample):
        entry = self.suites.setdefault(suite, {"cases": 0, "failures": 0})
        entry["failures"] += 1
        self.divergences.append({
            "suite": suite, "location": location, "bug_id": bug_id,
            "detail": detail, "counterexample": counterexample,
        })

    @property
    def total_cases(self) -> int:
        return sum(s["cases"] for s in self.suites.values())

    @property
    def total_failures(self) -> int:
        return sum(s["failures"] for s in self.suites.values())


# ---------------------------------------------------------------------------
# Suite 1: surebet/inspector/allocation.py
# ---------------------------------------------------------------------------

def brute_grid(frs, steps, mins, maxs, budget, thr_bp, plim=None, forced=None):
    best = None
    ranges = [range(mins[i], maxs[i] + 1, steps[i]) for i in range(len(frs))]
    for stakes in itertools.product(*ranges):
        tot = sum(stakes)
        if tot > budget:
            continue
        pays = [floor_payout(f, s) for f, s in zip(frs, stakes)]
        z = min(pays) - tot
        if z < 1 or 10000 * z < thr_bp * tot:
            continue
        if forced is not None:
            run = mp = 0
            for k in forced[:-1]:
                run += stakes[k]
                mp = max(mp, run)
        else:
            mp = tot - max(stakes)
        if plim is not None and mp > plim:
            continue
        key = (-z, -Fraction(10000 * z, tot), mp, tot, tuple(stakes))
        if best is None or key < best[0]:
            best = (key, list(stakes), z)
    return None if best is None else (best[1], best[2])


def verify_allocation_solve_grid(rep: Report, rng: random.Random):
    suite = "1A_allocation_solve_grid_vs_bruteforce"
    cases = 0
    # Deterministic boundary cases + random 2-way, 3-way, 4-way grids
    boundary_grids = [
        ([2.00, 2.00], [1, 1], [100, 100], [130, 130], 260, 0, None, None),
        ([1.9999, 2.0001], [1, 1], [100, 100], [140, 140], 260, 0, None, None),
        ([2.0001, 2.0001], [100, 100], [100, 100], [5000, 5000], 10000, 0, None, None),
        ([1.52, 3.10], [100, 100], [100, 100], [1500, 1500], 2500, 0, None, None),
        ([1.02, 52.0], [1, 1], [100, 2], [200, 10], 210, 0, None, None),
        ([1.01, 105.0], [100, 100], [100, 100], [10000, 200], 10200, 0, None, None),
        ([10.0, 1.12], [100, 100], [100, 100], [1000, 5000], 5000, 50, 1000, None),
        ([100.0, 1.02], [100, 100], [100, 100], [500, 10000], 10100, 0, None, None),
        ([3.10, 3.10, 3.10], [100, 100, 100], [100, 100, 100], [1000, 1000, 1000], 2500, 100, 1500, None),
        ([4.10, 4.90, 4.75, 4.20], [5, 7, 3, 11], [100, 91, 93, 110], [120, 119, 111, 132], 460, 50, 330, [3, 1, 0, 2]),
    ]
    for prices, steps, mins, maxs, budget, thr, plim, forced in boundary_grids:
        cases += 1
        frs = [frac(p) for p in prices]
        exp = brute_grid(frs, steps, mins, maxs, budget, thr, plim, forced)
        got, err = al._solve_grid(frs, steps, mins, maxs, budget, thr, plim, forced, time.monotonic() + 10)
        got_v = None if got is None else (got[1], got[2])
        if err is not None or got_v != exp:
            rep.fail(suite, "surebet/inspector/allocation.py:366-435", "solve_grid_mismatch",
                     f"_solve_grid disagreed with brute force: got={got_v}, err={err}, exp={exp}",
                     {"prices": prices, "steps": steps, "mins": mins, "maxs": maxs, "budget": budget, "thr": thr, "plim": plim})

    for _ in range(1500):
        cases += 1
        n = rng.choice([2, 2, 2, 3])
        if n == 2:
            p1 = round(rng.uniform(1.02, 12.0), rng.choice([2, 3, 4]))
            p2 = round(max(1.01, (1 / (1 - 1 / p1)) * rng.uniform(0.98, 1.10)), rng.choice([2, 3, 4]))
            prices = [p1, p2]
        else:
            p1 = round(rng.uniform(2.2, 6.0), 2)
            p2 = round(rng.uniform(2.2, 6.0), 2)
            rem = 1 - 1 / p1 - 1 / p2
            p3 = round((1 / max(0.05, rem)) * rng.uniform(0.98, 1.12), 2)
            prices = [p1, p2, max(1.02, p3)]
        steps = [rng.choice([1, 2, 5, 10, 25, 100]) for _ in range(n)]
        mins = [steps[i] * rng.randint(1, 3) for i in range(n)]
        span = 18 if n == 2 else 6
        maxs = [mins[i] + steps[i] * rng.randint(2, span) for i in range(n)]
        budget = sum(mins) + rng.randint(0, max(1, sum(maxs) - sum(mins)))
        thr = rng.choice([0, 1, 50, 100, 250])
        plim = rng.choice([None, 0, rng.randint(sum(mins) - max(mins), max(1, sum(maxs)))])
        forced = rng.choice([None, list(range(n)), list(reversed(range(n)))])
        frs = [frac(p) for p in prices]
        exp = brute_grid(frs, steps, mins, maxs, budget, thr, plim, forced)
        got, err = al._solve_grid(frs, steps, mins, maxs, budget, thr, plim, forced, time.monotonic() + 10)
        got_v = None if got is None else (got[1], got[2])
        if err is not None or got_v != exp:
            rep.fail(suite, "surebet/inspector/allocation.py:366-435", "solve_grid_mismatch",
                     f"_solve_grid mismatch: got={got_v}, exp={exp}",
                     {"prices": prices, "steps": steps, "mins": mins, "maxs": maxs, "budget": budget, "thr": thr, "plim": plim, "forced": forced})
    rep.record(suite, cases)


def verify_allocation_end_to_end(rep: Report, rng: random.Random):
    suite = "1B_allocation_allocate_exact_invariants"
    cases = 0
    # 1) Boundary q >= 1 must NEVER produce variants
    q_ge_1_cases = [
        (2.0, 2.0), (1.9999, 2.0001), (1.5, 3.0), (1.01, 101.0), (1.02, 51.0),
        (1.9, 1.9), (1.9999, 1.9999), (3.0, 3.0, 3.0), (2.0, 4.0, 4.0), (2.5, 2.5, 5.0),
    ]
    for prices in q_ge_1_cases:
        for budget in (200, 1000, 10000, 100000):
            cases += 1
            n = len(prices)
            accs = [make_acc(i, stake_max=budget) for i in range(n)]
            res = al.allocate(make_row(prices), accs, budget, 1000, min_profit_pct=0.0)
            if res["variants"]:
                rep.fail(suite, "surebet/inspector/allocation.py:507-509", "q_ge_1_variant",
                         "allocate() emitted variant for q >= 1", {"prices": prices, "budget": budget, "res": res})

    # 2) 2500 random + boundary allocate() invariant checks
    for _ in range(2500):
        cases += 1
        n = rng.choice([2, 2, 2, 3])
        if n == 2:
            p1 = rng.choice([1.01, 1.02, 1.52, 1.9999, 2.0, 2.0001, 2.0002, 10.0, 100.0,
                             round(rng.uniform(1.03, 15.0), rng.choice([2, 3, 4]))])
            p2 = round(max(1.01, (1 / (1 - 1 / p1)) * rng.uniform(0.995, 1.08)), rng.choice([2, 3, 4]))
            prices = [p1, p2]
        else:
            p1 = round(rng.uniform(2.2, 6.0), 2)
            p2 = round(rng.uniform(2.2, 6.0), 2)
            rem = 1 - 1 / p1 - 1 / p2
            if rem <= 0.03:
                p3 = 100.0
            else:
                p3 = round((1 / rem) * rng.uniform(0.995, 1.08), 2)
            prices = [p1, p2, max(1.02, p3)]
        budget = rng.choice([200, 300, 500, 1000, 2500, 5000, 10000, 50000])
        steps = [rng.choice([1, 100, 500]) for _ in range(n)]
        smins = [rng.choice([100, 200, 500]) for _ in range(n)]
        smaxs = [rng.choice([1000, 2500, 5000, 10000, 50000]) for _ in range(n)]
        plim = rng.choice([100000, 500, 1500, 2500, 4000])
        min_p = rng.choice([0.0, 0.25, 0.5, 1.0, 1.005, 2.0])
        acc_rois = [rng.choice([0, 50, 100, 200]) for _ in range(n)]
        accs = [make_acc(i, step=steps[i], stake_min=smins[i], stake_max=smaxs[i],
                         preferred=rng.choice([1, 100]), min_roi_bp=acc_rois[i],
                         partial_loss_max=plim) for i in range(n)]
        res = al.allocate(make_row(prices), accs, budget, 1000, min_profit_pct=min_p)
        frs = [frac(p) for p in prices]
        q = sum(Fraction(1, 1) / f for f in frs)
        eff_thr = res["threshold_bp"]
        exp_thr = max(al._global_threshold_bp(min_p), *acc_rois)
        if eff_thr != exp_thr:
            rep.fail(suite, "surebet/inspector/allocation.py:204-211", "threshold_bp_mismatch",
                     f"eff_thr={eff_thr} != exp_thr={exp_thr}", {"prices": prices, "min_p": min_p, "acc_rois": acc_rois})
        if q >= 1 and res["variants"]:
            rep.fail(suite, "surebet/inspector/allocation.py:507-509", "q_ge_1_variant",
                     "variant emitted with exact q >= 1", {"prices": prices, "q": str(q), "res": res})
        for v in res["variants"]:
            st = v["stakes_minor"]
            tot = sum(st)
            pays = [floor_payout(f, s) for f, s in zip(frs, st)]
            z = min(pays) - tot
            if tot > budget or any(st[i] < smins[i] or st[i] > smaxs[i] or st[i] % steps[i] != 0 for i in range(n)):
                rep.fail(suite, "surebet/inspector/allocation.py:532-575", "bound_violation",
                         "variant violates budget/cap/step", {"prices": prices, "st": st, "budget": budget, "smins": smins, "smaxs": smaxs, "steps": steps})
            if z < 1 or 10000 * z < eff_thr * tot:
                rep.fail(suite, "surebet/inspector/allocation.py:419", "profit_or_roi_violation",
                         f"variant z={z}, tot={tot}, thr={eff_thr}", {"prices": prices, "st": st, "v": v})
            if v["worst_minor"] != z or v["payouts_minor"] != pays or v["total_minor"] != tot:
                rep.fail(suite, "surebet/inspector/allocation.py:446-455", "variant_field_mismatch",
                         "variant fields disagree with exact Fraction", {"v": v, "z": z, "pays": pays, "tot": tot})
            if not v["orders"] or any(o["max_partial_loss_minor"] > plim for o in v["orders"]):
                rep.fail(suite, "surebet/inspector/allocation.py:428-431", "partial_loss_violation",
                         "admissible order exceeds partial_loss_max", {"v": v, "plim": plim})
    rep.record(suite, cases)


def verify_fixed_and_rank_orders(rep: Report, rng: random.Random):
    suite = "1C_allocation_verify_fixed_and_rank_orders"
    cases = 0

    # Bug check: verify_fixed MUST enforce account rules.min_roi_bp
    cases += 1
    row = make_row((2.20, 2.00))
    accs_high_roi = [make_acc(0, min_roi_bp=600), make_acc(1, min_roi_bp=100)]
    try:
        v = al.verify_fixed(row, [4760, 5236], 100, accounts=accs_high_roi)
        rep.fail(suite, "surebet/inspector/allocation.py:661-666", "verify_fixed_ignores_min_roi_bp",
                 "verify_fixed accepted 4.76% vector despite account min_roi_bp=600 (6.00%)",
                 {"stakes": [4760, 5236], "threshold_bp": 100, "acc0_min_roi_bp": 600, "returned_worst": v["worst_minor"]})
    except Exception as e:
        if getattr(e, "code", None) != "infeasible":
            rep.fail(suite, "surebet/inspector/allocation.py:661-666", "verify_fixed_wrong_error",
                     f"expected infeasible, got {e}", {})

    # Bug check: verify_fixed MUST reject non-int / bool / None threshold_bp instead of coercing to 0
    for bad_thr in (None, 500.0, True, False, "500"):
        cases += 1
        try:
            v = al.verify_fixed(row, [4760, 5236], bad_thr)
            rep.fail(suite, "surebet/inspector/allocation.py:649", "verify_fixed_coerces_bad_threshold",
                     f"verify_fixed silently coerced invalid threshold_bp={bad_thr!r} to 0 and accepted",
                     {"threshold_bp": bad_thr, "stakes": [4760, 5236], "returned_worst": v["worst_minor"]})
        except Exception as e:
            if getattr(e, "code", None) != "infeasible":
                rep.fail(suite, "surebet/inspector/allocation.py:649", "verify_fixed_bad_thr_wrong_code",
                         f"expected infeasible for bad_thr={bad_thr!r}, got {e}", {})

    # Bug check: verify_fixed MUST reject mismatched prices override length
    cases += 1
    try:
        v = al.verify_fixed(row, [4760, 5236], 100, prices=[2.20])
        rep.fail(suite, "surebet/inspector/allocation.py:650", "verify_fixed_partial_prices_fallback",
                 "verify_fixed silently accepted truncated prices=[2.20] for 2-leg row",
                 {"prices": [2.20], "n_legs": 2, "returned_worst": v["worst_minor"]})
    except Exception as e:
        if getattr(e, "code", None) != "infeasible":
            rep.fail(suite, "surebet/inspector/allocation.py:650", "verify_fixed_partial_prices_wrong_code",
                     f"expected infeasible, got {e}", {})

    # Bug check: rank_orders MUST NOT treat bool limits (False/True) as integer partial_loss_max (0/1)
    legs_r = [
        {"stake_minor": 5000, "price": 2.0, "outcome": "home", "bookmaker": "A", "account": "acc0"},
        {"stake_minor": 5000, "price": 2.0, "outcome": "away", "bookmaker": "B", "account": "acc1"},
    ]
    for bad_lim in (False, True):
        cases += 1
        orders = al.rank_orders(legs_r, None, bad_lim)
        if not all(o["admissible"] is True for o in orders):
            rep.fail(suite, "surebet/inspector/allocation.py:330-331", "rank_orders_bool_limit",
                     f"rank_orders treated bool limits={bad_lim!r} as int partial_limit={int(bad_lim)}",
                     {"limits": bad_lim, "admissible": [o["admissible"] for o in orders]})

    # 1500 randomized verify_fixed consistency checks against exact Fraction oracle
    for _ in range(1500):
        cases += 1
        p1 = round(rng.uniform(1.05, 8.0), rng.choice([2, 3, 4]))
        p2 = round(max(1.02, (1 / (1 - 1 / p1)) * rng.uniform(0.95, 1.10)), rng.choice([2, 3, 4]))
        s1 = rng.choice([100, 400, 413, 1000, 2500, 4760, 5000])
        s2 = rng.choice([100, 400, 500, 1000, 2500, 5236, 5000])
        thr = rng.choice([0, 50, 100, 300, 500])
        acc_roi0 = rng.choice([0, 100, 300])
        acc_roi1 = rng.choice([0, 100])
        step0 = rng.choice([1, 100])
        plim = rng.choice([100000, 500, 3000, 5000])
        budget = rng.choice([None, s1 + s2, s1 + s2 - 1, 10000])
        accs = [make_acc(0, step=step0, stake_min=100, stake_max=10000, min_roi_bp=acc_roi0, partial_loss_max=plim),
                make_acc(1, step=1, stake_min=100, stake_max=10000, min_roi_bp=acc_roi1, partial_loss_max=plim)]
        f1, f2 = frac(p1), frac(p2)
        tot = s1 + s2
        z = min(floor_payout(f1, s1), floor_payout(f2, s2)) - tot
        eff_thr = max(thr, acc_roi0, acc_roi1)
        exact_ok = (
            (budget is None or tot <= budget)
            and s1 >= 100 and s1 <= 10000 and s1 % step0 == 0
            and s2 >= 100 and s2 <= 10000
            and z >= 1 and 10000 * z >= eff_thr * tot
            and min(s1, s2) <= plim
        )
        try:
            v = al.verify_fixed(make_row((p1, p2)), [s1, s2], thr, accounts=accs, budget_minor=budget)
            got_ok = True
        except Exception:
            v = None
            got_ok = False
        if got_ok and not exact_ok:
            # Only report non-min_roi_bp unexpected acceptances if not already flagged
            if z < 1 or 10000 * z < thr * tot or (budget is not None and tot > budget) or s1 % step0 != 0 or min(s1, s2) > plim:
                rep.fail(suite, "surebet/inspector/allocation.py:592-679", "verify_fixed_false_accept",
                         "verify_fixed accepted infeasible vector",
                         {"prices": (p1, p2), "stakes": (s1, s2), "thr": thr, "eff_thr": eff_thr, "z": z, "budget": budget})
        elif not got_ok and exact_ok:
            rep.fail(suite, "surebet/inspector/allocation.py:592-679", "verify_fixed_false_reject",
                     "verify_fixed rejected feasible exact vector",
                     {"prices": (p1, p2), "stakes": (s1, s2), "thr": thr, "eff_thr": eff_thr, "z": z, "budget": budget})
    rep.record(suite, cases)


def verify_capped_floor_interval(rep: Report):
    """Leg 1 is fixed by its bounds. Compare public decisions to every euro on Leg 2."""
    suite = "1E_allocation_capped_floor_interval"
    s1, o1 = 413, Fraction(2)
    # At e=4 the second payout crosses 814 cents exactly at 2.035.
    for price, field, cap in itertools.product(
        ("1.9", "2.034999", "2.035", "2.1"),
        ("stake_max", "max_minor"),
        ("missing", None, False, True, "399", -1, 0, 399, 400, 401, 500),
    ):
        row = make_row(("2", price))
        accounts = [make_acc(0, stake_min=s1, stake_max=s1), make_acc(1, step=100, stake_max=500)]
        source = accounts[1]["rules"] if field == "stake_max" else accounts[1]
        if cap == "missing":
            del source[field]
        else:
            source[field] = cap
        o2 = frac(price)
        lo, hi = lean_min_floor_euro(s1, o2), lean_max_floor_euro(s1, o1)
        cap_euros = cap // 100 if type(cap) is int and cap > 0 else 0
        allowed = []
        case = {"price": price, "field": field, "cap": cap}
        for e in range(1, 6):
            stakes = [s1, 100 * e]
            net = lean_worst_floor_net(s1, o1, o2, e)
            # Independent of the interval: check both raw cent caps and floored payouts.
            fits = all(type(c) is int and stakes[1] <= c for c in
                       (accounts[1].get("max_minor"), accounts[1]["rules"].get("stake_max")))
            expected = fits and net >= 1
            if expected:
                allowed.append(stakes)
            try:
                fixed = al.verify_fixed(row, stakes, 0, accounts=accounts)
            except BetError as exc:
                if exc.code != "infeasible":
                    raise
                fixed = None
            rep.record(suite, 1)
            if ((lo <= e <= min(hi, cap_euros)) != expected or (fixed is not None) != expected
                    or (fixed is not None and fixed["worst_minor"] != net)):
                rep.fail(suite, "allocation.verify_fixed", "capped_floor_interval",
                         "Capped interval, direct enumeration and fixed vector disagree", dict(case, e=e))
        variants = al.allocate(row, accounts, s1 + 500, 0, min_profit_pct=0)["variants"]
        rep.record(suite, 1)
        if bool(variants) != bool(allowed) or any(v["stakes_minor"] not in allowed for v in variants):
            rep.fail(suite, "allocation.allocate", "capped_floor_variants",
                     "Automatic allocation disagrees with admissible whole euros", case)


def verify_exposure_exact(rep: Report, rng: random.Random):
    suite = "1D_allocation_exposure_void_and_unknown"
    cases = 0

    def oracle_exposure(open_legs, bounded_unknowns, outcomes, realized=0):
        # Exact enumeration over all outcomes & unknown branches
        tot_open = sum(s for _, s, _ in open_legs)
        worsts = []
        for oc in outcomes:
            gross = sum(floor_payout(fr, s) for o, s, fr in open_legs if o == oc)
            base = realized + gross - tot_open
            w = base
            for uoc, obs, upper, prices in bounded_unknowns:
                opts = [0]
                if not prices:
                    opts.append(-upper)
                else:
                    for fr in prices:
                        for st in ({obs, upper} - {None}):
                            opts.append((floor_payout(fr, st) if uoc == oc else 0) - st)
                w += min(opts)
            worsts.append(w)
        worst_all = min(worsts) if worsts else realized

        # Single-ticket void worst across BOTH open_legs AND bounded_unknowns
        void_worsts = []
        # Case A: void open leg k (refunded -> excluded), keep all other open_legs + all bounded_unknowns
        for k in range(len(open_legs)):
            rem_open = open_legs[:k] + open_legs[k + 1:]
            tot_rem = sum(s for _, s, _ in rem_open)
            for oc in outcomes:
                gross = sum(floor_payout(fr, s) for o, s, fr in rem_open if o == oc)
                w = realized + gross - tot_rem
                for uoc, obs, upper, prices in bounded_unknowns:
                    opts = [0]
                    if not prices:
                        opts.append(-upper)
                    else:
                        for fr in prices:
                            for st in ({obs, upper} - {None}):
                                opts.append((floor_payout(fr, st) if uoc == oc else 0) - st)
                    w += min(opts)
                void_worsts.append(w)
        # Case B: void unknown leg u (net 0 whether accepted or not), keep all open_legs + other unknowns
        for u in range(len(bounded_unknowns)):
            rem_unk = bounded_unknowns[:u] + bounded_unknowns[u + 1:]
            for oc in outcomes:
                gross = sum(floor_payout(fr, s) for o, s, fr in open_legs if o == oc)
                w = realized + gross - tot_open
                for uoc, obs, upper, prices in rem_unk:
                    opts = [0]
                    if not prices:
                        opts.append(-upper)
                    else:
                        for fr in prices:
                            for st in ({obs, upper} - {None}):
                                opts.append((floor_payout(fr, st) if uoc == oc else 0) - st)
                    w += min(opts)
                void_worsts.append(w)
        void_worst = min(void_worsts) if void_worsts else realized
        return worst_all, void_worst

    # Concrete bug check: accepted Leg 1 + bounded unknown Leg 2
    cases += 1
    t1 = {"ordinal": 0, "submission": "accepted", "result": "open", "native": {"outcome": "home"},
          "accepted_minor": 4760, "accepted_odds": "2.20", "open_minor": 4760, "pnl": 0}
    unk2 = {"ordinal": 1, "submission": "unknown", "result": "none", "native": {"outcome": "away"},
            "planned_minor": 5236, "planned_odds": "2.00", "upper_minor": 6000,
            "observed_minor": 5236, "observed_odds": "2.00", "attempts": []}
    ex = al.exposure([t1, unk2])
    ow, ov = oracle_exposure([("home", 4760, frac("2.20"))],
                             [("away", 5236, 6000, [frac("2.00")])], ["home", "away"])
    if ex["worst_minor"] != ow or ex["void_worst_minor"] != ov:
        rep.fail(suite, "surebet/inspector/allocation.py:796-803,817-818", "exposure_void_ignores_bounded_unknown",
                 f"exposure([accepted, bounded_unknown]) returned void_worst_minor={ex['void_worst_minor']} (expected {ov})",
                 {"got_worst": ex["worst_minor"], "exp_worst": ow, "got_void_worst": ex["void_worst_minor"], "exp_void_worst": ov})

    # 1000 randomized bounded exposure scenarios (1-3 tickets mixing accepted + bounded unknowns)
    for _ in range(1000):
        cases += 1
        n_outs = rng.choice([2, 3])
        outcomes = ["home", "away"] if n_outs == 2 else ["home", "draw", "away"]
        tickets = []
        open_legs = []
        b_unks = []
        for idx, oc in enumerate(outcomes):
            kind = rng.choice(["accepted", "unknown", "planned"])
            price = round(rng.uniform(1.5, 5.0), 2)
            st = rng.randint(100, 10000)
            if kind == "accepted":
                tickets.append({"ordinal": idx, "submission": "accepted", "result": "open",
                                "native": {"outcome": oc}, "accepted_minor": st,
                                "accepted_odds": str(price), "open_minor": st, "pnl": 0})
                open_legs.append((oc, st, frac(price)))
            elif kind == "unknown":
                upper = st + rng.randint(0, 2000)
                tickets.append({"ordinal": idx, "submission": "unknown", "result": "none",
                                "native": {"outcome": oc}, "planned_minor": st,
                                "planned_odds": str(price), "upper_minor": upper,
                                "observed_minor": st, "observed_odds": str(price), "attempts": []})
                b_unks.append((oc, st, upper, [frac(price)]))
            else:
                tickets.append({"ordinal": idx, "submission": "planned", "result": "none",
                                "native": {"outcome": oc}, "planned_minor": st,
                                "planned_odds": str(price), "open_minor": 0, "pnl": 0})
        ex = al.exposure(tickets, outcomes=outcomes)
        ow, ov = oracle_exposure(open_legs, b_unks, outcomes)
        if ex["worst_minor"] != ow:
            rep.fail(suite, "surebet/inspector/allocation.py:772-795", "exposure_worst_mismatch",
                     f"worst_minor={ex['worst_minor']} != {ow}", {"tickets": tickets})
        elif ex["void_worst_minor"] != ov:
            # Record first few detailed failures to keep output compact
            if rep.suites[suite]["failures"] < 5:
                rep.fail(suite, "surebet/inspector/allocation.py:796-803,817-818", "exposure_void_ignores_bounded_unknown",
                         f"void_worst_minor={ex['void_worst_minor']} != {ov}",
                         {"n_open": len(open_legs), "n_unk": len(b_unks), "got": ex["void_worst_minor"], "exp": ov})
            else:
                rep.suites[suite]["failures"] += 1
    rep.record(suite, cases)


# ---------------------------------------------------------------------------
# Suite 2 & 3: execution.js & assisted.js directly executed in Node.js
# ---------------------------------------------------------------------------

NODE_HARNESS = r"""
const fs = require('fs');
const path = require('path');

const repo = process.argv[1];
new Function(fs.readFileSync(path.join(repo, 'surebet/inspector/static/execution.js'), 'utf8'))();
new Function(fs.readFileSync(path.join(repo, 'surebet/inspector/static/assisted.js'), 'utf8'))();
const {calc, mount} = globalThis.SurebetExecution;
const Assisted = globalThis.Assisted;

// Exact BigInt rational helpers
function toRat(x) {
  const s = typeof x === 'string' ? x.trim().replace(',', '.') : String(x);
  if (s.includes('e') || s.includes('E')) {
    const [m, eStr] = s.split(/[eE]/);
    const e = parseInt(eStr, 10);
    const [ip, fp = ''] = m.split('.');
    const digits = BigInt(ip + fp);
    const sc = fp.length - e;
    return sc >= 0 ? [digits, 10n ** BigInt(sc)] : [digits * (10n ** BigInt(-sc)), 1n];
  }
  const [ip, fp = ''] = s.split('.');
  return [BigInt(ip + fp), 10n ** BigInt(fp.length)];
}
function floorDiv(a, b) {
  if (b < 0n) { a = -a; b = -b; }
  const q = a / b, r = a % b;
  return (r !== 0n && a < 0n) ? q - 1n : q;
}
function ceilDiv(a, b) {
  if (b < 0n) { a = -a; b = -b; }
  return (a + b - 1n) / b;
}
function exactNets(s1, p1, s2, p2) {
  const [n1, d1] = toRat(p1), [n2, d2] = toRat(p2);
  const b1 = BigInt(s1), b2 = BigInt(s2);
  const w1 = floorDiv(b1 * (n1 - d1) - b2 * d1, d1);
  const w2 = floorDiv(b2 * (n2 - d2) - b1 * d2, d2);
  return [Number(w1), Number(w2)];
}

// Deterministic PRNG (Mulberry32)
function makeRng(seed) {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6D2B79F5) >>> 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}
const rng = makeRng(20261215);

const out = { suites: {}, divergences: [] };
function rec(suite, n) {
  if (!out.suites[suite]) out.suites[suite] = { cases: 0, failures: 0 };
  out.suites[suite].cases += n;
}
function fail(suite, location, bug_id, detail, counterexample) {
  if (!out.suites[suite]) out.suites[suite] = { cases: 0, failures: 0 };
  out.suites[suite].failures += 1;
  if (out.divergences.filter(d => d.bug_id === bug_id).length < 5) {
    out.divergences.push({ suite, location, bug_id, detail, counterexample });
  }
}

// --- Suite 2A: scenarioNets & worstNetCents vs Exact BigInt (20,000+ cases) ---
{
  const suite = '2A_execution_js_scenarioNets_vs_exact_bigint';
  let cases = 0;
  const edgeCases = [
    [100, 2.009999995, 100, 2.009999995],
    [1000, 2.0009999995, 1000, 2.0009999995],
    [10000, 2.00009999995, 10000, 2.00009999995],
    [100, 1.999999995, 100, 2.0],
    [100, 1.99999999, 100, 2.0],
    [413, 2.0, 400, 1.9],
    [413, 2.0, 400, 2.1],
    [413, 1.9999, 400, 2.0001],
    [100000000, 100.14, 100000000, 2.0],
    [100000000, 500.14, 100, 2.0],
  ];
  for (const [s1, p1, s2, p2] of edgeCases) {
    cases++;
    const js = calc.scenarioNets(s1, p1, s2, p2);
    const ex = exactNets(s1, p1, s2, p2);
    if (!js || js[0] !== ex[0] || js[1] !== ex[1]) {
      const jsW = js ? Math.min(...js) : null, exW = Math.min(...ex);
      fail(suite, 'surebet/inspector/static/execution.js:23,44-51',
        jsW > 0 && exW <= 0 ? 'execution_js_false_positive_profit' : 'execution_js_floor_cent_divergence',
        `scenarioNets(${s1},${p1},${s2},${p2})=${JSON.stringify(js)} != exact ${JSON.stringify(ex)}`,
        {s1, p1, s2, p2, js, ex, jsW, exW});
    }
  }
  const bPrices = [1.01, 1.02, 1.14, 1.15, 1.29, 1.5, 1.85, 1.9, 1.9999, 2.0, 2.0001, 2.0002, 2.50025, 3.01, 10.0, 50.0, 100.0];
  const bStakes = [100, 200, 300, 400, 413, 500, 999, 1000, 1500, 2500, 5000, 10000, 100000, 10000000];
  for (let i = 0; i < 20000; i++) {
    cases++;
    const s1 = i < 5000 ? bStakes[i % bStakes.length] : Math.floor(1 + rng() * 100000);
    const s2 = i < 5000 ? bStakes[(i * 7) % bStakes.length] : Math.floor(1 + rng() * 100000);
    const p1 = i < 5000 ? bPrices[(i * 3) % bPrices.length] : Number((1.01 + rng() * 25).toFixed(2 + Math.floor(rng() * 3)));
    const p2 = i < 5000 ? bPrices[(i * 11) % bPrices.length] : Number((1.01 + rng() * 25).toFixed(2 + Math.floor(rng() * 3)));
    const js = calc.scenarioNets(s1, p1, s2, p2);
    const ex = exactNets(s1, p1, s2, p2);
    if (!js || js[0] !== ex[0] || js[1] !== ex[1]) {
      fail(suite, 'surebet/inspector/static/execution.js:23,44-51', 'execution_js_floor_cent_divergence',
        `scenarioNets mismatch: js=${JSON.stringify(js)} != ex=${JSON.stringify(ex)}`, {s1, p1, s2, p2, js, ex});
    }
  }
  rec(suite, cases);
}

// --- Suite 2B: bestCounterpart vs Exhaustive Integer Search + Lean Minimax Oracle (15,000+ cases) ---
{
  const suite = '2B_execution_js_bestCounterpart_minimax_and_caps';
  let cases = 0;
  const cap25 = calc.capsWhole({leg_limit: 15, stake: 25});
  // Direct counterexample: suboptimal minimax & missed profitable hedge
  {
    cases++;
    const r = calc.bestCounterpart(100, 3.01, 2.009999995, cap25);
    const rExW = Math.min(...exactNets(100, 3.01, r.stakeEuros * 100, 2.009999995));
    const optExW = Math.min(...exactNets(100, 3.01, 200, 2.009999995));
    if (r.stakeEuros !== 2 || r.worstNetCents !== 1 || rExW < optExW) {
      fail(suite, 'surebet/inspector/static/execution.js:54-73', 'execution_js_suboptimal_minimax_missed_profit',
        `bestCounterpart(100, 3.01, 2.009999995, cap25) picked e=${r.stakeEuros} (exact worst=${rExW}, claimed=${r.worstNetCents}) instead of e=2 (exact worst=${optExW})`,
        {anchorCents: 100, p1: 3.01, p2: 2.009999995, got: r, gotExactWorst: rExW, optE: 2, optExactWorst: optExW});
    }
  }
  const caps = [
    calc.capsWhole({leg_limit: 15, stake: 25}),
    calc.capsWhole({leg_limit: 4.13, stake: 25}),
    calc.capsWhole({leg_limit: 20, stake: 30, daily_cap: 22}),
    calc.capsWhole({leg_limit: 50, stake: 50}),
    calc.capsWhole({leg_limit: 100, stake: 100.99}),
  ];
  const anchors = [100, 200, 400, 413, 499, 500, 750, 1000, 1234, 1500, 2000, 2400, 2499];
  const oddsList = [1.01, 1.02, 1.15, 1.5, 1.52, 1.85, 1.9, 1.9999, 2.0, 2.0001, 2.1, 2.5, 3.0, 3.1, 5.0, 10.0, 50.0, 100.0];
  for (let i = 0; i < 15000; i++) {
    cases++;
    const cap = caps[i % caps.length];
    const a = i < 5000 ? anchors[i % anchors.length] : Math.floor(100 + rng() * 3000);
    const p1 = i < 5000 ? oddsList[(i * 5) % oddsList.length] : Number((1.01 + rng() * 15).toFixed(2 + Math.floor(rng() * 3)));
    const p2 = i < 5000 ? oddsList[(i * 13) % oddsList.length] : Number((1.01 + rng() * 15).toFixed(2 + Math.floor(rng() * 3)));
    const maxE = Math.min(cap.legCapEuros, Math.floor((cap.totalCapCents - a) / 100));
    const res = calc.bestCounterpart(a, p1, p2, cap);
    if (maxE < 1) {
      if (res.stakeEuros !== 0 || res.worstNetCents !== null) {
        fail(suite, 'surebet/inspector/static/execution.js:55-59', 'execution_js_cap_violation',
          `bestCounterpart returned non-zero when maxE=${maxE}`, {a, p1, p2, cap, res});
      }
      continue;
    }
    if (res.stakeEuros < 1 || res.stakeEuros > cap.legCapEuros || a + res.stakeEuros * 100 > cap.totalCapCents) {
      fail(suite, 'surebet/inspector/static/execution.js:55-72', 'execution_js_cap_violation',
        `bestCounterpart violated cap: e=${res.stakeEuros}, maxE=${maxE}`, {a, p1, p2, cap, res});
      continue;
    }
    // Exhaustive exact integer search over [1, maxE]
    let optW = -Infinity, optE = 1;
    for (let e = 1; e <= maxE; e++) {
      const w = Math.min(...exactNets(a, p1, e * 100, p2));
      if (w > optW) { optW = w; optE = e; }
    }
    // Also cross-check Lean closed-form floor-profitable interval
    const [n1, d1] = toRat(p1), [n2, d2] = toRat(p2);
    const fp1 = floorDiv(BigInt(a) * n1, d1);
    const minFl = Number(ceilDiv((BigInt(a) + 1n) * d2, 100n * (n2 - d2)));
    const maxFl = fp1 >= BigInt(a) + 1n ? Number((fp1 - BigInt(a) - 1n) / 100n) : 0;
    const leanHasProfit = minFl <= Math.min(maxE, maxFl);
    const gotExW = Math.min(...exactNets(a, p1, res.stakeEuros * 100, p2));
    if (leanHasProfit !== (optW >= 1)) {
      fail(suite, 'formal/lean/WholeEuroAlloc.lean', 'lean_interval_oracle_mismatch',
        `Lean interval disagreed with brute force`, {a, p1, p2, maxE, minFl, maxFl, optW});
    }
    if (gotExW < optW || res.worstNetCents !== gotExW) {
      fail(suite, 'surebet/inspector/static/execution.js:54-73', 'execution_js_suboptimal_minimax',
        `bestCounterpart suboptimal or wrong worst: got=${JSON.stringify(res)} (exact=${gotExW}), optE=${optE} (optW=${optW})`,
        {a, p1, p2, maxE, res, gotExW, optE, optW});
    }
  }
  rec(suite, cases);
}

// --- Suite 2C: capsWhole, parseCents, fitSuggested, fitFixed, and DOM mount() ---
{
  const suite = '2C_execution_js_caps_fitSuggested_and_mount';
  let cases = 0;

  // Bug checks: capsWhole scientific notation & comma-decimal string
  cases++;
  const capSci = calc.capsWhole({leg_limit: 1e-7, stake: 25});
  if (capSci.legCapEuros !== 0) {
    fail(suite, 'surebet/inspector/static/execution.js:13-17,33-43', 'execution_js_capsWhole_sci_infinity',
      `capsWhole({leg_limit: 1e-7}).legCapEuros=${capSci.legCapEuros} (expected 0, turned tiny cap into Infinity!)`,
      {policy: {leg_limit: 1e-7, stake: 25}, got: capSci});
  }
  cases++;
  const capComma = calc.capsWhole({leg_limit: '4,13', stake: '25,00'});
  if (capComma.legCapEuros !== 4 || capComma.totalCapCents !== 2500) {
    fail(suite, 'surebet/inspector/static/execution.js:33-43', 'execution_js_capsWhole_comma_infinity',
      `capsWhole({leg_limit: '4,13', stake: '25,00'})=${JSON.stringify(capComma)} (expected legCapEuros=4, totalCapCents=2500)`,
      {policy: {leg_limit: '4,13', stake: '25,00'}, got: capComma});
  }
  // Bug check: fitSuggested non-integer & NaN anchorEuros
  const cap25 = calc.capsWhole({leg_limit: 15, stake: 25});
  cases++;
  const fsFrac = calc.fitSuggested(0, 4.9, [2.1, 2.1], cap25);
  if (!Number.isInteger(fsFrac[0]) || fsFrac[0] % 100 !== 0 || fsFrac[0] !== 400) {
    fail(suite, 'surebet/inspector/static/execution.js:76-86', 'execution_js_fitSuggested_non_whole_anchor',
      `fitSuggested(0, 4.9, [2.1, 2.1], cap25)=${JSON.stringify(fsFrac)} (violates whole-euro integer invariant!)`,
      {anchorEuros: 4.9, got: fsFrac});
  }
  cases++;
  const fsNan = calc.fitSuggested(0, NaN, [2.1, 2.1], cap25);
  if (!Number.isFinite(fsNan[0]) || fsNan[0] !== 0) {
    fail(suite, 'surebet/inspector/static/execution.js:76-86', 'execution_js_fitSuggested_nan_anchor',
      `fitSuggested(0, NaN, [2.1, 2.1], cap25)=${JSON.stringify(fsNan)} (propagates NaN!)`,
      {anchorEuros: 'NaN', got: fsNan});
  }

  // Simulated minimal DOM to test mount() live odds-move & fixed-leg invariants
  function makeDoc() {
    function makeEl(tag) {
      const listeners = {};
      const el = {
        tagName: tag.toUpperCase(), style: {}, attrs: {}, children: [], textContent: '', value: '',
        ownerDocument: null,
        setAttribute(k, v) { this.attrs[k] = String(v); },
        append(...nodes) {
          for (const n of nodes) {
            if (typeof n === 'string') this.children.push({textContent: n});
            else { n.parentNode = this; this.children.push(n); }
          }
          if (this.children.length) this.firstChild = this.children[0];
        },
        addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
        dispatch(ev) { for (const fn of (listeners[ev] || [])) fn(); },
        getRootNode() { return { activeElement: null }; },
      };
      return el;
    }
    const doc = { createElement(tag) { const e = makeEl(tag); e.ownerDocument = doc; return e; } };
    return doc;
  }
  // Test 500 randomized live odds moves with Leg 0 fixed at 4.13 EUR
  for (let i = 0; i < 500; i++) {
    cases++;
    const doc = makeDoc();
    const container = doc.createElement('div');
    const s1Fixed = i === 0 ? '4,13' : String((1 + rng() * 14).toFixed(2));
    const p1 = i === 0 ? 2.0 : Number((1.2 + rng() * 4).toFixed(2));
    const p2Init = i === 0 ? 2.1 : Number((1.2 + rng() * 4).toFixed(2));
    const p2Move = i === 0 ? 1.9 : Number((1.05 + rng() * 4).toFixed(2));
    const ctrl = mount(container, [
      {bookmaker: 'FortunaSK', price: p1, stake: s1Fixed, fixed: true, order: 1},
      {bookmaker: 'NikeSK', price: p2Init, stake: '4', fixed: false, order: 2},
    ], {leg_limit: 15, stake: 25});
    const before = ctrl.snapshot();
    ctrl.update(0, 9.99); // MUST NOT alter fixed leg 0!
    const afterFixedUpdate = ctrl.snapshot();
    if (afterFixedUpdate.legs[0].price !== p1 || afterFixedUpdate.stakesCents[0] !== before.stakesCents[0]) {
      fail(suite, 'surebet/inspector/static/execution.js:251-257', 'execution_js_mutated_fixed_leg',
        'update(0, ...) modified already-fixed leg 0', {before, afterFixedUpdate});
    }
    ctrl.update(1, p2Move);
    const after = ctrl.snapshot();
    if (after.stakesCents[0] !== before.stakesCents[0]) {
      fail(suite, 'surebet/inspector/static/execution.js:251-257', 'execution_js_resized_fixed_leg',
        'live odds move on leg 1 resized fixed leg 0', {before, after});
    }
    if (after.stakesCents[1] % 100 !== 0) {
      fail(suite, 'surebet/inspector/static/execution.js:129-135', 'execution_js_partner_not_whole_euro',
        'rebalanced partner stake not whole euro', {after});
    }
    if (after.stakesCents[1] > 1500 || after.stakesCents[0] + after.stakesCents[1] > 2500) {
      if (after.stakesCents[1] > 0) {
        fail(suite, 'surebet/inspector/static/execution.js:54-73', 'execution_js_partner_exceeds_cap',
          'rebalanced partner violated cap', {after});
      }
    }
  }
  rec(suite, cases);
}

// --- Suite 3A: assisted.js storno ordering & hours() DST checks (5,000+ cases) ---
{
  const suite = '3A_assisted_js_storno_order_and_hours';
  let cases = 0;
  const expectedOrder = ['FortunaSK', 'NikeSK', 'Tipos', 'MonacoBetSK', 'TipsportSK', 'Synottip', 'Stake', 'UnknownBook'];
  // Test all 2-leg pairs & 3-leg triples of bookmakers
  for (let i = 0; i < expectedOrder.length; i++) {
    for (let j = 0; j < expectedOrder.length; j++) {
      if (i === j) continue;
      cases++;
      const res = Assisted.ordered([{bookmaker: expectedOrder[j]}, {bookmaker: expectedOrder[i]}]);
      const wantFirst = i < j ? expectedOrder[i] : expectedOrder[j];
      if (res[0].bookmaker !== wantFirst || res[0].order !== 1 || res[1].order !== 2) {
        fail(suite, 'surebet/inspector/static/assisted.js:87-93', 'assisted_wrong_storno_order',
          `ordered([${expectedOrder[j]}, ${expectedOrder[i]}]) put ${res[0].bookmaker} first instead of ${wantFirst}`,
          {res});
      }
    }
  }
  // Test missing/undefined bookmaker crash
  cases++;
  try {
    const res = Assisted.ordered([{}, {}]);
    if (res.length !== 2) {
      fail(suite, 'surebet/inspector/static/assisted.js:87-93', 'assisted_missing_bookmaker',
        'unexpected length for missing bookmakers', {res});
    }
  } catch (e) {
    fail(suite, 'surebet/inspector/static/assisted.js:89', 'assisted_undefined_bookmaker_crash',
      `Assisted.ordered([{}, {}]) threw ${e.name}: ${e.message}`, {error: String(e)});
  }
  // Test hours() across 3 full days (winter, spring-forward DST, fall-back DST) = 4320 minutes
  for (const iso of ['2026-01-15T00:00:00Z', '2026-03-29T00:00:00Z', '2026-10-25T00:00:00Z']) {
    const base = Date.parse(iso) / 1000;
    for (let m = 0; m < 1440; m++) {
      cases++;
      const ep = base + m * 60;
      const h1 = Assisted.hours({start: '08:00', end: '22:00'}, ep);
      const h2 = Assisted.hours({start: '22:00', end: '08:00'}, ep);
      if (h1 === h2) {
        fail(suite, 'surebet/inspector/static/assisted.js:95-99', 'assisted_hours_partition_bug',
          `Complementary windows agreed at ${iso}+${m}m`, {iso, m, h1, h2});
      }
    }
  }
  rec(suite, cases);
}

console.log(JSON.stringify(out));
"""


def verify_js_modules(rep: Report):
    proc = subprocess.run(
        ["node", "-e", NODE_HARNESS, str(REPO_ROOT)],
        capture_output=True, text=True, check=False, timeout=60,
    )
    if proc.returncode != 0:
        rep.fail("2_node_harness", "execution.js/assisted.js", "node_harness_error",
                 f"Node harness exited {proc.returncode}: {proc.stderr[:500]}", {})
        return
    data = json.loads(proc.stdout)
    for sname, sdata in data["suites"].items():
        rep.suites[sname] = sdata
    for d in data["divergences"]:
        rep.divergences.append(d)


# ---------------------------------------------------------------------------
# Suite 4: surebet/telegram_calc.py
# ---------------------------------------------------------------------------

def verify_telegram_calc(rep: Report, rng: random.Random):
    suite = "4A_telegram_calc_rescale_and_stakes_text"
    cases = 0
    ev = Event("e1", "tennis", "L", "Home", "Away", datetime(2030, 1, 1, 18, 0, tzinfo=timezone.utc))

    # Targeted boundary + float-cliff counterexamples
    targeted = [
        ((2.0002, 2.0002), 100.01),
        ((1.9999, 2.0002), 100.01),
        ((2.0001, 2.0001), 100.0),
        ((2.00012, 2.00012), 100.0),
        ((2.0002, 2.0002), 50.0),
        ((2.0, 2.0), 100.0),
        ((1.01, 101.0), 100.0),
        ((1.02, 51.01), 2.0),
        ((1.52, 3.10), 25.0),
        ((3.01, 3.01, 3.01), 10.0),
        ((3.0001, 3.0001, 3.0001), 99.0),
    ]
    # Add 5000 random 2-way & 3-way cases
    test_items = list(targeted)
    for _ in range(5000):
        n = rng.choice([2, 2, 3])
        if n == 2:
            p1 = round(rng.uniform(1.01, 25.0), rng.choice([2, 3, 4]))
            p2 = round(max(1.01, (1 / (1 - 1 / p1)) * rng.uniform(0.999, 1.06)), rng.choice([2, 3, 4]))
            prices = (p1, p2)
        else:
            p1 = round(rng.uniform(1.8, 8.0), 2)
            p2 = round(rng.uniform(1.8, 8.0), 2)
            rem = 1 - 1 / p1 - 1 / p2
            if rem <= 0.02:
                continue
            p3 = round(max(1.02, (1 / rem) * rng.uniform(0.999, 1.06)), 2)
            prices = (p1, p2, p3)
        amt = rng.choice([2.0, 3.0, 5.0, 10.0, 25.0, 50.0, 100.0, 100.01, 250.5, 1000.0])
        test_items.append((prices, amt))

    fp_raw_logged = 0
    fp_text_logged = 0
    for prices, amt in test_items:
        cases += 1
        outs = ("home", "away") if len(prices) == 2 else ("home", "draw", "away")
        sb = Surebet(ev, "h2h", 1.0, 10.0 * len(prices), [Leg(o, f"B{i}", p, 10.0) for i, (o, p) in enumerate(zip(outs, prices))])
        rs = telegram_calc.rescale(sb, amt)
        stakes = [l.stake for l in rs.legs]
        f_stakes = [frac(s) for s in stakes]
        f_prices = [frac(p) for p in prices]
        tot_f = sum(f_stakes)
        raw_net = min(s * p for s, p in zip(f_stakes, f_prices)) - tot_f
        tot_c = sum(int(s * 100) for s in f_stakes)
        floor_c = min(floor_payout(p, int(s * 100)) for s, p in zip(f_stakes, f_prices)) - tot_c

        if tot_f != frac(round(amt, 2)):
            rep.fail(suite, "surebet/telegram_calc.py:153-157", "telegram_sum_mismatch",
                     f"sum(stakes)={tot_f} != round(amt,2)={round(amt,2)}", {"prices": prices, "amt": amt, "stakes": stakes})
        if rs.profit_pct > 0 and raw_net <= 0:
            if fp_raw_logged < 5:
                rep.fail(suite, "surebet/telegram_calc.py:153-157", "telegram_rescale_false_positive_profit",
                         f"rescale() reported profit_pct={rs.profit_pct!r} > 0 while exact raw_net={raw_net} <= 0",
                         {"prices": prices, "amt": amt, "stakes": stakes, "profit_pct": rs.profit_pct, "exact_raw_net": str(raw_net), "floor_net_cents": floor_c})
                fp_raw_logged += 1
            else:
                rep.suites.setdefault(suite, {"cases": 0, "failures": 0})["failures"] += 1
        # Check stakes_text conservative floor display (must not display +0.01+ when floor_c <= 0)
        txt = telegram_calc.stakes_text({"best": sb}, amt)
        m = re.search(r"zisk\s+([+-]\d+\.\d{2})\s+", txt)
        if m:
            shown_z = Decimal(m.group(1))
            if shown_z > 0 and floor_c <= 0:
                if fp_text_logged < 5:
                    rep.fail(suite, "surebet/telegram_calc.py:241-242", "telegram_stakes_text_inflates_subcent_profit",
                             f"stakes_text displayed profit {shown_z:+.2f} > 0 when exact cent-floor profit is {floor_c} cents",
                             {"prices": prices, "amt": amt, "stakes": stakes, "floor_net_cents": floor_c, "line": txt.splitlines()[-1]})
                    fp_text_logged += 1
                else:
                    rep.suites.setdefault(suite, {"cases": 0, "failures": 0})["failures"] += 1

    # Check make_parts tail bug
    cases += 1
    sbs = [Surebet(ev, "h2h", 1.0 + i, 100.0, [Leg("home", "B0", 2.1, 50.0), Leg("away", "B1", 2.1, 50.0)]) for i in range(6)]
    parts = telegram_calc.make_parts(sbs[0], sbs, tail=True)
    if not parts["tail"]:
        rep.fail(suite, "surebet/telegram_calc.py:194-199", "telegram_make_parts_tail_dropped",
                 "make_parts(..., tail=True) with 6 surebets returned empty 'tail' due to variable shadowing",
                 {"n_group": 6, "tail": parts["tail"]})

    rep.record(suite, cases)


# ---------------------------------------------------------------------------
# Suite 5: owner_stake.py & arb.py
# ---------------------------------------------------------------------------

def verify_owner_stake_and_arb(rep: Report):
    suite = "5A_owner_stake_and_arb_preliminary"
    cases = 0

    # Check owner_stake cent-precision consistency with execution_policy & execution.js
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "stake.json"
        with patch.dict(os.environ, SUREBET_OWNER_STAKE_FILE=str(p)):
            # Invalid inputs must raise ValueError
            for bad in (0, 0.99, -10, 1_000_000.01, float("nan"), float("inf"), True, False, "50"):
                cases += 1
                try:
                    owner_stake.total_stake(bad)
                    rep.fail(suite, "surebet/owner_stake.py:27-28", "owner_stake_accepted_invalid",
                             f"total_stake accepted invalid value {bad!r}", {"value": bad})
                except ValueError:
                    pass
            # Sub-cent divergence check: owner_stake(25.555) causes calc_stakes (25.56) vs execution.js (25.55) split!
            for subcent in (25.555, 10.001, 100.999):
                cases += 1
                try:
                    v = owner_stake.total_stake(subcent)
                    rep.fail(suite, "surebet/owner_stake.py:27-28", "owner_stake_accepts_subcent_float",
                             f"total_stake accepted sub-cent value {subcent!r} -> {v!r} (calc_stakes rounds to {round(v, 2)}, execution.js floors to {math.floor(v*100)/100:.2f})",
                             {"value": subcent, "calc_stakes_total": round(v, 2), "execution_js_cents": math.floor(v * 100)})
                except ValueError:
                    pass
            # Valid whole-euro and exact-cent values must succeed
            for good in (1, 1.0, 25, 25.5, 25.99, 100.0, 1_000_000, 1_000_000.0):
                cases += 1
                out = owner_stake.total_stake(good)
                if out != float(good):
                    rep.fail(suite, "surebet/owner_stake.py:20-49", "owner_stake_roundtrip_mismatch",
                             f"total_stake({good}) returned {out}", {"good": good, "out": out})

    # Check arb.py _preliminary_allocation guards
    class DummySearch:
        revalidator = None
        params = {"min_profit": 1.0, "stake": 100.0}

    lane = Lane.__new__(Lane)
    lane.search = DummySearch()
    arb_checks = [
        ("valid_2way_tennis", {
            "market": "h2h", "live": False, "budget": 100.0, "stake": 100.0,
            "settlement": "verified", "klass": "confirmed", "event": {"sport": "tennis"},
            "legs": [
                {"outcome": "home", "bookmaker": "FortunaSK", "price": 2.1, "fixture": "f1", "market_id": "m1", "selection_id": "s1", "updated": 100.0},
                {"outcome": "away", "bookmaker": "NikeSK", "price": 2.1, "fixture": "f2", "market_id": "m2", "selection_id": "s2", "updated": 100.0},
            ],
        }, True),
        ("incomplete_soccer_2way_h2h", {
            "market": "h2h", "live": False, "budget": 100.0, "stake": 100.0,
            "settlement": "verified", "klass": "confirmed", "event": {"sport": "soccer"},
            "legs": [
                {"outcome": "home", "bookmaker": "FortunaSK", "price": 2.1, "fixture": "f1", "market_id": "m1", "selection_id": "s1", "updated": 100.0},
                {"outcome": "away", "bookmaker": "NikeSK", "price": 2.1, "fixture": "f2", "market_id": "m2", "selection_id": "s2", "updated": 100.0},
            ],
        }, False),
        ("stale_budget_mismatch", {
            "market": "h2h", "live": False, "budget": 50.0, "stake": 50.0,
            "settlement": "verified", "klass": "confirmed", "event": {"sport": "tennis"},
            "legs": [
                {"outcome": "home", "bookmaker": "FortunaSK", "price": 2.1, "fixture": "f1", "market_id": "m1", "selection_id": "s1", "updated": 100.0},
                {"outcome": "away", "bookmaker": "NikeSK", "price": 2.1, "fixture": "f2", "market_id": "m2", "selection_id": "s2", "updated": 100.0},
            ],
        }, False),
        ("bool_budget_live", {
            "market": "h2h", "live": True, "budget": True, "stake": 100.0,
            "settlement": "verified", "klass": "confirmed", "event": {"sport": "tennis"},
            "legs": [
                {"outcome": "home", "bookmaker": "FortunaSK", "price": 2.1, "fixture": "f1", "market_id": "m1", "selection_id": "s1", "updated": 100.0},
                {"outcome": "away", "bookmaker": "NikeSK", "price": 2.1, "fixture": "f2", "market_id": "m2", "selection_id": "s2", "updated": 100.0},
            ],
        }, False),
        ("inf_budget_live", {
            "market": "h2h", "live": True, "budget": float("inf"), "stake": 100.0,
            "settlement": "verified", "klass": "confirmed", "event": {"sport": "tennis"},
            "legs": [
                {"outcome": "home", "bookmaker": "FortunaSK", "price": 2.1, "fixture": "f1", "market_id": "m1", "selection_id": "s1", "updated": 100.0},
                {"outcome": "away", "bookmaker": "NikeSK", "price": 2.1, "fixture": "f2", "market_id": "m2", "selection_id": "s2", "updated": 100.0},
            ],
        }, False),
    ]
    for label, row, want_non_none in arb_checks:
        cases += 1
        res = lane._preliminary_allocation(row)
        if (res is not None) != want_non_none:
            rep.fail(suite, "surebet/inspector/arb.py:1065-1103", "arb_preliminary_guard_mismatch",
                     f"_preliminary_allocation({label}) returned {res is not None}, expected {want_non_none}",
                     {"label": label})
    rep.record(suite, cases)


def verify_live_net_grid(rep: Report):
    """Independent cent oracle: all caps, both directions, every possible first fill."""
    from surebet.execution import live_policy as live
    from surebet.execution.calculator import CapSpec, NetVeto

    suite = "6A_live_net_grid_and_fixed_fill"
    # Odds in millionths. Include exact equality, sub-cent cliffs, equal ROI,
    # a tariff with a discontinuity away from equal payout and asymmetric limits.
    cases = (
        (2020000, 2020000, 100, 0, 0, 1, 1, 45, 45),
        (2039999, 2100000, 101, 1, 0, 1, 1, 45, 45),
        (3040000, 1690000, 140, 0, 1, 1, 1, 45, 45),
        (4100000, 4100000, 100, 0, 0, 1, 1, 45, 45),
        (1520001, 3100000, 115, 3, 5, 2, 1, 17, 7),
    )
    for (a, b, bp, fa, fb, lo, ro, hi, rh), reverse in itertools.product(cases, (False, True)):
        if reverse:
            a, b, fa, fb, lo, ro, hi, rh = b, a, fb, fa, ro, lo, rh, hi
        x, y = (f"{v // 1000000}.{v % 1000000:06d}" for v in (a, b))

        def tariff(i, j):
            if a == 4100000 and {i, j} != {100, 300}:
                return {"leg1": 20000, "leg2": 20000}
            return {"leg1": fa, "leg2": fb}

        terms = dict(outcomes=("leg1", "leg2"), fees=tariff)
        for limit in range(2, 46):
            best = None
            for i in range(100 * lo, min(hi, limit - 1) * 100 + 1, 100):
                fixed = None
                for j in range(100 * ro, min(rh * 100, 100 * limit - i) + 1, 100):
                    cost = tariff(i, j)
                    total = i + j
                    net = min(i * a // 1000000 - cost["leg1"], j * b // 1000000 - cost["leg2"]) - total
                    valid = net > 0 and net * 10000 >= bp * total
                    try:
                        got = live.check_net(i, x, j, y, bp, **terms).net_cents
                    except NetVeto as veto:
                        got = veto.reason_code
                    expected = net if valid else ("net_nonpositive" if net <= 0 else "net_roi_below_floor")
                    rep.record(suite, 1)
                    if got != expected:
                        rep.fail(suite, "check_net", "cent_floor", "wrong gate or net", (i, j, x, y))
                    if valid:
                        rank = (Fraction(net, total), net, -i, j)
                        fixed = max(fixed, rank) if fixed else rank
                        best = max(best, rank) if best else rank
                cap = CapSpec(leg_cap_euros=rh, total_cap_cents=limit * 100)
                try:
                    hedge = live.net_fixed_hedge_cents(i, x, y, cap, bp, min_right=ro, **terms)
                except NetVeto:
                    hedge = None
                rep.record(suite, 1)
                if hedge != (fixed[3] if fixed else None):
                    rep.fail(suite, "net_fixed_hedge_cents", "fixed_fill", "wrong hedge", (i, limit, x, y))
            try:
                plan = live.net_allocation(x, y, limit, bp, hi, rh, min_left=lo, min_right=ro, **terms)
            except NetVeto:
                plan = None
            rep.record(suite, 1)
            if (plan and plan[:3]) != ((-best[2], best[3], best[1]) if best else None):
                rep.fail(suite, "net_allocation", "live_rank", "wrong optimum", (limit, x, y))

    for fees, reason in ((None, "fees_unknown"), (1, "net_roi_below_floor"), (2, "net_nonpositive")):
        rep.record(suite, 1)
        try:
            live.net_allocation("2.02", "2.02", 2, 100, outcomes=("leg1", "leg2"),
                                fees={"leg1": fees, "leg2": 0})
        except NetVeto as veto:
            if veto.reason_code == reason:
                continue
        rep.fail(suite, "net_allocation", "fee_veto", "missing cost veto", reason)


def main() -> int:
    t0 = time.monotonic()
    rng = random.Random(20261215)
    rep = Report()

    verify_allocation_solve_grid(rep, rng)
    verify_allocation_end_to_end(rep, rng)
    verify_fixed_and_rank_orders(rep, rng)
    verify_exposure_exact(rep, rng)
    verify_capped_floor_interval(rep)
    verify_js_modules(rep)
    verify_telegram_calc(rep, rng)
    verify_owner_stake_and_arb(rep)
    verify_live_net_grid(rep)

    dt = time.monotonic() - t0
    print("=" * 78)
    print("DOMAINS 2 & 3 ADVERSARIAL VERIFICATION REPORT (verify_whole_euro_alloc.py)")
    print("=" * 78)
    for name, s in rep.suites.items():
        status = "PASS" if s["failures"] == 0 else f"FAIL ({s['failures']} divergences)"
        print(f"  {name:52s}  cases={s['cases']:6d}  {status}")
    print("-" * 78)
    print(f"  TOTAL CASES: {rep.total_cases}   TOTAL DIVERGENCES: {rep.total_failures}   ELAPSED: {dt:.2f}s")
    print("=" * 78)
    if rep.divergences:
        print("\nDETAILED DIVERGENCES (capped per bug_id):")
        for i, d in enumerate(rep.divergences, 1):
            print(f"  [{i}] {d['bug_id']} @ {d['location']} ({d['suite']})")
            print(f"      {d['detail']}")
            print(f"      counterexample: {json.dumps(d['counterexample'], default=str)}")
    return 0 if rep.total_failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
