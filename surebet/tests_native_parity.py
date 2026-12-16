"""Differential fuzzing, exact-Fraction math verification, and memory-safety soak suite
for surebet-scanner's zero-dependency Rust native accelerator.

Run via:
    python3 -B -m unittest -v surebet.tests_native_parity
    python3 -B -m surebet.tests_native_parity
    python3 -B -c "import surebet.tests_native_parity as m; m.run()"

Strictly local & offline (zero network, zero external deps).
"""
from __future__ import annotations

import array
import contextlib
import ctypes
import gc
import itertools
import math
import os
import random
import resource
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from unittest import mock

from . import _native_accel, arbitrage, incremental
from .incremental import ArbMemo, _NativeSigMap, _price_bits, market_signature, signature
from .inspector import allocation as al
from .models import Event, Leg, ProvisionalGroup, Quote, SnapshotMarkets, Surebet

SEED = 20261215
REPO_ROOT = Path(__file__).resolve().parent.parent
T0 = datetime(2030, 6, 1, 15, 0, tzinfo=timezone.utc)
BASE_NOW = 1_900_000_000.0

BOOKS = (
    "FortunaSK",
    "TipsportSK",
    "TipsportCZ",
    "NikeSK",
    "TiposSK",
    "SYNOTtip",
    "Stake",
    "Pinnacle",
    "Bet365",
    "DOXXbet",
)

# Shared deterministic counters printed as a summary report at the end of the suite.
CATEGORY_COUNTS: dict[str, int] = {}
DIVERGENCE_COUNT: int = 0
SOAK_METRICS: dict[str, float | int] = {}


def _record_category(name: str, count: int) -> None:
    CATEGORY_COUNTS[name] = CATEGORY_COUNTS.get(name, 0) + count


def _f64_bits(x: float) -> int:
    return struct.unpack("!Q", struct.pack("!d", float(x)))[0]


def _f64_bit_equal(a: float, b: float) -> bool:
    if math.isnan(a) and math.isnan(b):
        return True
    return _f64_bits(a) == _f64_bits(b)


def _fraction_round2(x: float) -> float:
    """Exact mathematical IEEE-754 binary64 -> decimal round-half-to-even at 10^-2."""
    if not math.isfinite(x) or x == 0.0:
        return x
    n = round(Fraction(x) * 100)
    if n == 0:
        return math.copysign(0.0, x)
    return float(Fraction(n, 100))


def _rss_mib() -> float:
    """Current live RSS in MiB (via ps on POSIX, falling back to ru_maxrss)."""
    try:
        out = subprocess.check_output(
            ["ps", "-o", "rss=", "-p", str(os.getpid())],
            text=True,
            timeout=5,
        ).strip()
        if out:
            return int(out) / 1024.0
    except Exception:
        pass
    ru = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == "darwin":
        return ru / (1024.0 * 1024.0)
    return ru / 1024.0


@contextlib.contextmanager
def _native_enabled(flag: bool):
    """Fast toggle of _native_accel.ENABLED without re-dlopen'ing the library per case."""
    prev = _native_accel.ENABLED
    _native_accel.ENABLED = flag
    try:
        yield
    finally:
        _native_accel.ENABLED = prev


def _surebet_tuple(sb: Surebet | None) -> tuple | None:
    if sb is None:
        return None
    return (
        sb.event.id,
        sb.market,
        sb.profit_pct,
        sb.total_stake,
        sb.klass,
        sb.settlement,
        sb.basis,
        tuple(sb.reasons),
        tuple(sb.risks),
        tuple(sb.assumptions),
        sb.identity_verified,
        sb.identity_valid_until,
        tuple(
            (l.outcome, l.bookmaker, l.price, l.stake, l.link, l.updated, l.slip, l.where)
            for l in sb.legs
        ),
    )


def _surebets_list(sbs: list[Surebet]) -> list[tuple]:
    return [_surebet_tuple(s) for s in sbs]


def _verify_leg_quote_identity(ev: Event, sb: Surebet) -> None:
    """Every leg.quote must be the exact Quote/_SnapshotQuote object from ev.markets."""
    for leg in sb.legs:
        lm = arbitrage.leg_market(sb.market, leg.outcome)
        qs = ev.markets[lm][leg.outcome]
        if not any(q is leg.quote for q in qs):
            raise AssertionError(
                f"leg.quote identity broken for market={sb.market} lm={lm} outcome={leg.outcome}"
            )


def _make_snapshot_single(
    data: dict[str, list[tuple]],
    *,
    deadline: float | None = BASE_NOW + 600.0,
    revision: tuple = ("e1", 1),
    expiries: tuple[float | None, ...] = (BASE_NOW + 600.0,),
    updates: tuple[float | None, ...] = (BASE_NOW,),
) -> SnapshotMarkets:
    """Build a single-book SnapshotMarkets from compact rows:
    data[market] = [(role, book, price, link, slot, ref, trace, token), ...].
    """
    return SnapshotMarkets.native(data, deadline, revision, expiries, updates)


def _event_to_snapshot(
    ev: Event,
    *,
    swap_second: bool = False,
    deadlines: dict[str, float | None] | None = None,
    empty_market_first: bool = False,
) -> Event:
    """Convert a plain-dict Event into a multi-part SnapshotMarkets Event with optional swap."""
    from .markets import swapped_key, swapped_outcome

    by_book: dict[str, dict[str, list[tuple]]] = {}
    slots_exp: dict[str, list[float | None]] = {}
    slots_upd: dict[str, list[float | None]] = {}
    slot_map: dict[tuple[str, float | None, float | None], int] = {}

    for m, outs in ev.markets.items():
        for o, qs in outs.items():
            for q in qs:
                b = q.bookmaker
                by_book.setdefault(b, {})
                exps = slots_exp.setdefault(b, [])
                upds = slots_upd.setdefault(b, [])
                skey = (b, q.expires, q.updated)
                sid = slot_map.get(skey)
                if sid is None:
                    sid = len(exps)
                    slot_map[skey] = sid
                    exps.append(q.expires)
                    upds.append(q.updated)
                by_book[b].setdefault(m, []).append(
                    (o, b, q.price, q.link, sid, q.ref or f"fx-{b}", q.trace or f"{b}|{m}|{o}", q.continuity)
                )

    if not by_book:
        return ev

    parts: list[tuple[SnapshotMarkets, bool]] = []
    for idx, (b, bdata) in enumerate(by_book.items()):
        sw = swap_second and idx == 1
        if sw:
            sw_data: dict[str, list[tuple]] = {}
            for m, rows in bdata.items():
                sm = swapped_key(m)
                sw_rows = []
                for role, bk, pr, lk, sid, rf, tr, tok in rows:
                    sw_rows.append((swapped_outcome(m, role), bk, pr, lk, sid, rf, tr, tok))
                sw_data[sm] = sw_rows
            bdata = sw_data
        if empty_market_first and idx == 0:
            bdata = {"empty_unused_mkt": [], **bdata}
        # SnapshotMarkets.native requires float expiries/updates (deadlines may be None).
        # Use math.nan for undated float slots so _snapshot_key and _dated work identically.
        exps = [BASE_NOW + 600.0 if x is None else float(x) for x in slots_exp[b]]
        upds = [math.nan if x is None else float(x) for x in slots_upd[b]]
        dl = None if deadlines is None else deadlines.get(b)
        sn = SnapshotMarkets.native(
            bdata,
            dl,
            (f"r-{b}", idx + 1),
            tuple(exps),
            tuple(upds),
        )
        parts.append((sn, sw))

    mk = parts[0][0]
    for sn, sw in parts[1:]:
        mk = mk.join(sn, sw)

    return Event(
        ev.id,
        ev.sport,
        ev.league,
        ev.home,
        ev.away,
        ev.start,
        markets=mk,
        live=ev.live,
        score=ev.score,
        clock=ev.clock,
        members=list(ev.members),
        canonical_id=ev.canonical_id,
        registry_revision=ev.registry_revision,
    )


def _brute_alloc(
    fractions: list[Fraction],
    steps: list[int],
    mins: list[int],
    maxs: list[int],
    budget: int,
    threshold_bp: int,
    partial_limit: int | None = None,
    forced: list[int] | None = None,
):
    """Exact Cartesian Fraction brute-force oracle for small allocation grids."""
    n = len(fractions)
    sum_min = sum(mins)
    caps = [((min(maxs[i], budget - (sum_min - mins[i])) // steps[i]) * steps[i]) for i in range(n)]
    ranges = [range(mins[i], caps[i] + 1, steps[i]) for i in range(n)]
    best = None
    partial_rejected = False
    for stakes in itertools.product(*ranges):
        total = sum(stakes)
        if total > budget:
            continue
        pays = [(fractions[i].numerator * stakes[i]) // fractions[i].denominator for i in range(n)]
        z = min(pays) - total
        if z < 1 or 10000 * z < threshold_bp * total:
            continue
        if forced is not None:
            run = max_partial = 0
            for k in forced[:-1]:
                run += stakes[k]
                if run > max_partial:
                    max_partial = run
        else:
            max_partial = total - max(stakes)
        if partial_limit is not None and max_partial > partial_limit:
            partial_rejected = True
            continue
        key = (-z, -Fraction(10000 * z, total), max_partial, total, tuple(stakes))
        if best is None or key < best[0]:
            best = (key, list(stakes), z)
    return best, partial_rejected


def _verify_alloc_fraction(
    best: tuple,
    fractions: list[Fraction],
    steps: list[int],
    mins: list[int],
    maxs: list[int],
    budget: int,
    threshold_bp: int,
    partial_limit: int | None,
    forced: list[int] | None,
) -> None:
    """Validate every winning allocation solution with exact Fraction arithmetic."""
    key, stakes, z = best
    n = len(fractions)
    assert len(stakes) == n
    total = sum(stakes)
    assert total <= budget, (stakes, total, budget)
    for i in range(n):
        assert mins[i] <= stakes[i] <= maxs[i], (i, stakes[i], mins[i], maxs[i])
        assert stakes[i] == mins[i] or stakes[i] % steps[i] == 0, (i, stakes[i], mins[i], steps[i])
    pays = [int(fractions[i] * stakes[i]) for i in range(n)]
    assert z == min(pays) - total, (z, pays, total)
    assert z >= 1, (z, stakes)
    assert 10000 * z >= threshold_bp * total, (z, threshold_bp, total)
    if forced is not None:
        run = max_partial = 0
        for k in forced[:-1]:
            run += stakes[k]
            if run > max_partial:
                max_partial = run
    else:
        max_partial = total - max(stakes)
    if partial_limit is not None:
        assert max_partial <= partial_limit, (max_partial, partial_limit)
    expected_key = (-z, -Fraction(10000 * z, total), max_partial, total, tuple(stakes))
    assert key == expected_key, (key, expected_key)


class TestNativeParitySuite(unittest.TestCase):
    """Complete 6-category differential fuzzing, math-oracle, fallback, and soak test suite."""

    @classmethod
    def setUpClass(cls) -> None:
        CATEGORY_COUNTS.clear()
        SOAK_METRICS.clear()
        cls._orig_env_mode = os.environ.get("SUREBET_NATIVE_ACCEL")
        cls._orig_env_lib = os.environ.get("SUREBET_NATIVE_LIB")
        loaded = _native_accel.set_override("on")
        if not loaded or not _native_accel.ENABLED:
            raise AssertionError(
                f"Native accelerator library MUST be built & loadable for parity tests: {_native_accel.status()}"
            )
        _native_accel.reset_stats()

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._orig_env_mode is None:
            os.environ.pop("SUREBET_NATIVE_ACCEL", None)
        else:
            os.environ["SUREBET_NATIVE_ACCEL"] = cls._orig_env_mode
        if cls._orig_env_lib is None:
            os.environ.pop("SUREBET_NATIVE_LIB", None)
        else:
            os.environ["SUREBET_NATIVE_LIB"] = cls._orig_env_lib
        _native_accel.reload_from_env()
        if CATEGORY_COUNTS or SOAK_METRICS:
            _print_summary()

    # =========================================================================
    # Category 1 (>= 15,000 cases): surebet_round2 + arbitrage.calc_stakes
    # =========================================================================

    def test_cat1_round2_and_calc_stakes_parity(self) -> None:
        rng = random.Random(SEED + 1)
        fn_round2 = _native_accel._fn_round2
        self.assertIsNotNone(fn_round2)

        # --- 1A: surebet_round2 vs Python round(x, 2) AND exact Fraction oracle ---
        round2_cases: list[float] = [
            0.0,
            -0.0,
            math.inf,
            -math.inf,
            math.nan,
            math.copysign(math.nan, -1.0),
            5e-324,
            -5e-324,
            1e-310,
            -1e-310,
            2.225073858507201e-308,   # largest subnormal
            -2.225073858507201e-308,
            2.2250738585072014e-308,  # smallest normal
            -2.2250738585072014e-308,
            2.0 ** -9,
            -(2.0 ** -9),
            2.0 ** -8,
            -(2.0 ** -8),
            0.004999999999999999,
            0.005,
            0.005000000000000001,
            -0.004999999999999999,
            -0.005,
            -0.005000000000000001,
            1.005,
            -1.005,
            2.675,
            -2.675,
            2.685,
            35.855,
            -35.855,
            0.015,
            0.025,
            0.145,
            0.285,
            9.995,
            99.995,
            999.995,
            # Large boundary near decimal_cents_to_f64 threshold (2^53 / 100) and 2^52
            (1 << 53) / 100.0,
            -((1 << 53) / 100.0),
            float(1 << 52) - 1.0,
            float(1 << 52) - 0.5,
            float(1 << 52) - 0.25,
            float(1 << 52),
            float(1 << 52) + 0.5,
            float(1 << 52) + 1.0,
            -(float(1 << 52) - 0.5),
            -(float(1 << 52)),
            -(float(1 << 52) + 0.5),
            1e14 + 0.005,
            1e14 + 0.125,
            2.5e15 + 0.5,
            4.5e15 - 0.5,
            1e20,
            -1e20,
            1e308,
            -1e308,
        ]

        # Exact binary64 half-even ties: (2k+1)/8 * 100 = 25k + 12.5 (exact .5!) + nextafters
        for k in range(-450, 450):
            base = (2 * k + 1) / 8.0
            round2_cases.append(base)
            round2_cases.append(math.nextafter(base, math.inf))
            round2_cases.append(math.nextafter(base, -math.inf))

        # Decimal half-cent cliffs k + 0.005 and nextafter neighbors
        for k in range(0, 600):
            v = k + 0.005
            round2_cases.append(v)
            round2_cases.append(math.nextafter(v, math.inf))
            round2_cases.append(math.nextafter(v, -math.inf))
            round2_cases.append(-v)

        # Threshold around 2^53 / 100 (decimal_cents_to_f64 slow path)
        thresh = (1 << 53) / 100.0
        cur_p = thresh
        cur_m = thresh
        for _ in range(200):
            cur_p = math.nextafter(cur_p, math.inf)
            cur_m = math.nextafter(cur_m, -math.inf)
            round2_cases.extend((cur_p, -cur_p, cur_m, -cur_m))

        # Randomized floats across wide binary exponents
        for _ in range(2600):
            exp = rng.randint(-18, 54)
            mant = rng.uniform(1.0, 2.0)
            v = math.ldexp(mant, exp)
            if rng.random() < 0.5:
                v = -v
            round2_cases.append(v)

        r2_checked = 0
        for x in round2_cases:
            got = fn_round2(x)
            py_ref = round(x, 2) if math.isfinite(x) else x
            self.assertTrue(
                _f64_bit_equal(got, py_ref),
                f"surebet_round2 mismatch vs Python round({x!r}, 2): got={got!r} ({_f64_bits(got):#x}) "
                f"ref={py_ref!r} ({_f64_bits(py_ref):#x})",
            )
            if math.isfinite(x):
                frac_ref = _fraction_round2(x)
                self.assertTrue(
                    _f64_bit_equal(got, frac_ref),
                    f"surebet_round2 mismatch vs Fraction oracle for {x!r}: got={got!r} frac={frac_ref!r}",
                )
            r2_checked += 1

        # --- 1B: arbitrage.calc_stakes differential (on vs off) + Fraction invariants ---
        cs_checked = 0
        calls_before = _native_accel.status()["calls"]["calc_stakes"]

        # Targeted adversarial & _cents tie-break cliff cases
        adv_cs: list[tuple[list[float], float, float]] = [
            ([2.0, 2.0], 0.02, 0),
            ([2.0, 2.0], 0.03, 0),
            ([2.0, 2.0], 0.05, 0),
            ([2.0, 2.0], 0.024, 0),
            ([2.0, 2.0], 0.025, 0),
            ([2.0, 2.0], 0.026, 0),
            ([3.0, 3.0, 3.0], 0.03, 0),
            ([3.0, 3.0, 3.0], 0.04, 0),
            ([3.0, 3.0, 3.0], 100.0, 0),
            ([3.0, 3.0, 3.0], 100.0, 1),
            ([4.0, 4.0, 4.0, 4.0], 100.01, 0),
            ([4.0, 4.0, 4.0, 4.0], 100.02, 0),
            ([2.2, 2.73], 100.0, 0),
            ([1.5333, 3.35], 100.0, 1),
            ([1.00001, 100000.0], 100.0, 0),
            ([1.00001, 1e6], 1000.0, 1),
            ([1.0000000000000002, 1e12], 100.0, 0),
            ([1e308, 1e308], 100.0, 0),       # triggers SB_OVERFLOW -> Python fallback
            ([1e308, 2.0], 100.0, 0),
            ([10**308, 2], 100, 0),
            ([2.1, 2.1], 1e12, 0),
            ([2.1, 2.1], 1e13, 0),
            ([2.1, 2.1], 1e14, 0),            # > MAX_SAFE_TOTAL_STAKE -> SB_OVERFLOW fallback
            ([2.05], 100.0, 0),               # 1 leg
            ([2.05], 0.01, 0),                # 1 leg min cent
            ([2.05], 100.0, 5),               # 1 leg rounded
            ([12.5] * 12, 100.0, 1),          # 12 legs (> 10 -> no step rounding)
            ([18.5] * 17, 100.0, 0),          # 17 legs (> 16 scratch -> dynamic array path)
            ([19.5] * 18, 250.0, 5),          # 18 legs
        ]
        # Add tie-break cliffs on _cents (exact equal payouts across 2..6 legs)
        for n in range(2, 7):
            p = float(n) + 0.1
            for tot in (round(n * 0.01, 2), round(n * 0.01 + 0.01, 2), 1.0, 10.01, 99.99, 100.0, 100.01):
                adv_cs.append(([p] * n, tot, 0))
                adv_cs.append(([p] * n, tot, 1))

        round_choices = (0, 0.01, 0.25, 0.5, 1, 5, 10, 25, 100)
        tot_choices = (0.05, 0.12, 0.50, 1.0, 2.55, 10.0, 25.0, 50.0, 100.0, 250.55, 1000.0, 10000.0)

        def _check_calc_stakes(prices, total_stake, round_to, check_fraction: bool = True) -> None:
            with _native_enabled(True):
                p_on, s_on = arbitrage.calc_stakes(prices, total_stake, round_to)
            with _native_enabled(False):
                p_off, s_off = arbitrage.calc_stakes(prices, total_stake, round_to)
            self.assertTrue(
                _f64_bit_equal(p_on, p_off),
                f"calc_stakes profit divergence for prices={prices} total={total_stake} rt={round_to}: "
                f"on={p_on!r} ({_f64_bits(p_on):#x}) off={p_off!r} ({_f64_bits(p_off):#x})",
            )
            self.assertEqual(
                len(s_on), len(s_off),
                f"calc_stakes len divergence: {s_on} vs {s_off}",
            )
            for k, (a, b) in enumerate(zip(s_on, s_off)):
                self.assertTrue(
                    _f64_bit_equal(a, b),
                    f"calc_stakes stake[{k}] divergence for {prices} {total_stake} {round_to}: on={s_on} off={s_off}",
                )
            if check_fraction and float(total_stake) <= 1e12 and all(float(x) <= 1e12 for x in prices):
                tot_f = Fraction(str(round(float(total_stake), 2)))
                sum_s = sum(Fraction(str(s)) for s in s_on)
                self.assertEqual(sum_s, tot_f, (prices, total_stake, round_to, s_on))
                for s in s_on:
                    self.assertGreaterEqual(s, 0.01)
                    self.assertEqual(s, round(s, 2))
                inv_exact = sum(Fraction(1) / Fraction(p) for p in prices)
                theo_exact = (Fraction(1) / inv_exact - 1) * 100
                self.assertLessEqual(
                    p_on,
                    float(theo_exact) + 1e-6 * max(1.0, abs(float(theo_exact))),
                    (prices, total_stake, round_to, p_on, float(theo_exact)),
                )
                worst_pay = min(Fraction(str(s)) * Fraction(p) for s, p in zip(s_on, prices))
                exact_profit = float((worst_pay - sum_s) / sum_s * 100)
                if math.isfinite(p_on):
                    self.assertAlmostEqual(
                        p_on,
                        exact_profit,
                        delta=1e-7 * max(1.0, abs(exact_profit)),
                        msg=f"Fraction payout check failed: {prices} {total_stake} {round_to} {s_on}",
                    )

        for prices, tot, rt in adv_cs:
            _check_calc_stakes(prices, tot, rt)
            cs_checked += 1

        # Randomized calc_stakes fuzzing across 1..12 legs (7,600 cases)
        for idx in range(7600):
            if idx % 15 == 0:
                n = rng.randint(5, 12)
            elif idx % 7 == 0:
                n = 1
            else:
                n = rng.choice((2, 2, 3, 3, 4))
            mode = idx % 10
            if mode == 0:
                prices = [round(rng.uniform(1.001, 1.05), 5) for _ in range(n)]
            elif mode == 1:
                prices = [round(rng.uniform(50.0, 1000.0), 3) for _ in range(n)]
            elif mode == 2:
                # Realistic arb-prone odds around n * (1.0 .. 1.15)
                base = max(1.02, float(n) * rng.uniform(0.92, 1.18))
                prices = [max(1.01, round(base * rng.uniform(0.7, 1.4), rng.choice((2, 3, 4)))) for _ in range(n)]
            elif mode == 3:
                # Highly asymmetric odds (tiny favorite vs giant longshot)
                prices = [round(rng.uniform(1.001, 1.12), 4)] + [
                    round(rng.uniform(10.0, 500.0), 2) for _ in range(n - 1)
                ]
            elif mode == 4:
                # Mix int and float odds
                prices = [rng.randint(2, 15) if k % 2 == 0 else round(rng.uniform(1.05, 9.0), 3) for k in range(n)]
            else:
                prices = [round(rng.uniform(1.01, 25.0), rng.choice((2, 3, 4))) for _ in range(n)]

            if idx % 20 == 0:
                total = round(n * 0.01 + rng.choice((0.0, 0.01, 0.02, 0.03, 0.05)), 3)
            elif idx % 25 == 0:
                total = round(rng.uniform(n * 0.01 + 0.01, 5.0), 3)
            else:
                total = max(round(n * 0.01, 2), rng.choice(tot_choices))
            rt = rng.choice(round_choices)
            _check_calc_stakes(prices, total, rt, check_fraction=(idx < 2500))
            cs_checked += 1

        # Invalid inputs: MUST raise identical ValueError in both on and off
        bad_prices_list = [
            [],
            [0.0, 2.0],
            [-1.5, 2.0],
            [1.0, 2.0],
            [0.999999, 2.0],
            [math.nan, 2.0],
            [math.inf, 2.0],
            [-math.inf, 2.0],
            [True, 2.0],
            [False, 2.0],
            [Decimal("2.0"), 2.0],
            [Decimal("2.5"), Decimal("2.5")],
            [None, 2.0],
            ["2.0", 2.0],
            [2.0, 1.0],
            [2.0, math.nan],
        ]
        bad_totals = [0, 0.0, -0.0, -10.0, 0.004, 0.01, math.nan, math.inf, -math.inf, True, False, Decimal("100"), None, "100"]
        bad_rounds = [-0.01, -1, math.nan, math.inf, -math.inf, True, False, Decimal("1"), None, "1"]

        for bp in bad_prices_list:
            for flag in (True, False):
                with _native_enabled(flag), self.assertRaises(ValueError, msg=f"flag={flag} bp={bp!r}"):
                    arbitrage.calc_stakes(bp, 100.0, 0)
            cs_checked += 1
        for bt in bad_totals:
            for flag in (True, False):
                with _native_enabled(flag), self.assertRaises(ValueError, msg=f"flag={flag} bt={bt!r}"):
                    arbitrage.calc_stakes([2.0, 2.0], bt, 0)
            cs_checked += 1
        for br in bad_rounds:
            for flag in (True, False):
                with _native_enabled(flag), self.assertRaises(ValueError, msg=f"flag={flag} br={br!r}"):
                    arbitrage.calc_stakes([2.0, 2.0], 100.0, br)
            cs_checked += 1
        # Total too small for n legs (e.g. n=5, total=0.04)
        for n in range(2, 13):
            too_small = round(n * 0.01 - 0.01, 2)
            for flag in (True, False):
                with _native_enabled(flag), self.assertRaises(ValueError):
                    arbitrage.calc_stakes([float(n) + 0.5] * n, too_small, 0)
            cs_checked += 1

        # Huge int > f64 max raises identical OverflowError in both on and off
        for flag in (True, False):
            with _native_enabled(flag), self.assertRaises(OverflowError):
                arbitrage.calc_stakes([10**400, 2], 100, 0)
        cs_checked += 1

        calls_after = _native_accel.status()["calls"]["calc_stakes"]
        self.assertGreater(calls_after - calls_before, 7000, "native calc_stakes kernel did not execute")

        total_cat1 = r2_checked + cs_checked
        self.assertGreaterEqual(total_cat1, 15000)
        _record_category("cat1_round2_and_calc_stakes", total_cat1)

    # =========================================================================
    # Category 2 (>= 10,000 cases): allocation._solve_grid & allocation.allocate
    # =========================================================================

    def test_cat2_allocation_solver_parity(self) -> None:
        rng = random.Random(SEED + 2)
        calls_before = _native_accel.status()["calls"]["alloc_solve_grid"]
        checked = 0

        def _compare_solve_grid(
            fractions,
            steps,
            mins,
            maxs,
            budget,
            threshold_bp,
            partial_limit,
            forced,
            *,
            budget_steps_init: int | None = None,
            check_brute: bool = False,
        ) -> None:
            nonlocal checked
            dl = time.monotonic() + 30.0
            bs_on = [budget_steps_init] if budget_steps_init is not None else None
            bs_off = [budget_steps_init] if budget_steps_init is not None else None
            st_on: dict = {}
            st_off: dict = {}
            with _native_enabled(True):
                res_on, err_on = al._solve_grid(
                    fractions, steps, mins, maxs, budget, threshold_bp, partial_limit, forced,
                    dl, budget_steps=bs_on, proof_deadline_mono=None, stats=st_on,
                )
            with _native_enabled(False):
                res_off, err_off = al._solve_grid(
                    fractions, steps, mins, maxs, budget, threshold_bp, partial_limit, forced,
                    dl, budget_steps=bs_off, proof_deadline_mono=None, stats=st_off,
                )
            self.assertEqual(
                (res_on, err_on, bs_on, st_on),
                (res_off, err_off, bs_off, st_off),
                f"_solve_grid divergence: fr={fractions} st={steps} mn={mins} mx={maxs} b={budget} "
                f"thr={threshold_bp} pl={partial_limit} forced={forced} bs={budget_steps_init}\n"
                f"  ON:  {(res_on, err_on, bs_on, st_on)}\n"
                f"  OFF: {(res_off, err_off, bs_off, st_off)}",
            )
            if res_on is not None:
                _verify_alloc_fraction(
                    res_on, fractions, steps, mins, maxs, budget, threshold_bp, partial_limit, forced
                )
            if check_brute and err_on is None:
                brute, b_prej = _brute_alloc(
                    fractions, steps, mins, maxs, budget, threshold_bp, partial_limit, forced
                )
                self.assertEqual(res_on, brute, f"Brute mismatch: fr={fractions} res={res_on} brute={brute}")
                if b_prej and res_on is None:
                    self.assertTrue(st_on.get("partial_rejected", False))
            checked += 1

        # --- 2A: 1,000 small-grid brute-force exact Fraction optimality checks (2/3/4-way) ---
        for i in range(1000):
            n = (2, 2, 3, 3, 4)[i % 5]
            base_p = float(n) * rng.uniform(0.95, 1.35)
            fractions = [
                Fraction(Decimal(f"{max(1.05, base_p * rng.uniform(0.75, 1.35)):.2f}"))
                for _ in range(n)
            ]
            if n == 4:
                steps = [rng.choice((5, 7, 10, 11, 13)) for _ in range(n)]
                mins = [steps[k] * rng.randint(0, 5) for k in range(n)]
                maxs = [mins[k] + steps[k] * rng.randint(1, 5) for k in range(n)]
            elif n == 3:
                steps = [rng.choice((1, 2, 3, 5, 7, 10)) for _ in range(n)]
                mins = [steps[k] * rng.randint(0, 8) for k in range(n)]
                maxs = [mins[k] + steps[k] * rng.randint(1, 10) for k in range(n)]
            else:
                steps = [rng.choice((1, 2, 3, 5, 10)) for _ in range(n)]
                mins = [steps[k] * rng.randint(0, 12) for k in range(n)]
                maxs = [mins[k] + steps[k] * rng.randint(1, 20) for k in range(n)]
            budget = sum(mins) + rng.randint(0, max(10, sum(maxs) - sum(mins)))
            thr = rng.choice((0, 50, 100, 200, 500))
            pl_mode = i % 5
            if pl_mode == 0:
                pl = None
            elif pl_mode == 1:
                pl = 0
            elif pl_mode == 2:
                pl = rng.randint(1, max(2, budget // 2))
            else:
                pl = rng.randint(budget // 3, budget)
            forced = None
            if i % 3 == 0:
                forced = list(range(n))
                rng.shuffle(forced)
            _compare_solve_grid(fractions, steps, mins, maxs, budget, thr, pl, forced, check_brute=True)

        # --- 2B: 7,500 randomized medium/large 2/3/4-way _solve_grid differential cases ---
        for i in range(7500):
            n = (2, 2, 3, 3, 4)[i % 5]
            if i % 11 == 0:
                # Awkward prime denominators
                fractions = [Fraction(rng.randint(110, 997), rng.randint(13, 97)) for _ in range(n)]
            else:
                base_p = float(n) * rng.uniform(0.92, 1.30)
                fractions = [
                    Fraction(Decimal(f"{max(1.01, base_p * rng.uniform(0.6, 1.5)):.3f}"))
                    for _ in range(n)
                ]
            step_pool = (1, 5, 10, 25, 50, 100, 250, 500)
            steps = [rng.choice(step_pool) for _ in range(n)]
            if i % 17 == 0:
                mins = [0] * n
            else:
                mins = [rng.choice((0, 10, 50, 100, 200, 500)) for _ in range(n)]
            # Keep merge length bounded (~5..400 steps) so 7,500 cases run rapidly while testing full merge
            maxs = [mins[k] + steps[k] * rng.randint(0, 60) for k in range(n)]
            if i % 29 == 0:
                # Negative max or budget < sum_min -> negative cap floor-div / div_euclid test!
                if rng.random() < 0.5:
                    maxs[0] = -rng.randint(1, 500)
                else:
                    budget = max(0, sum(mins) - rng.randint(1, 300))
            else:
                budget = sum(mins) + rng.randint(0, max(50, (sum(maxs) - sum(mins)) + 100))
            thr = rng.choice((-10, 0, 25, 100, 250, 600))
            pl = rng.choice((None, None, 0, rng.randint(1, max(2, budget)), budget * 2))
            forced = None
            if i % 4 == 0:
                forced = list(range(n))
                rng.shuffle(forced)
            bs_init = rng.choice((None, None, 0, 1, 5, 25, 150, 100_000))
            _compare_solve_grid(
                fractions, steps, mins, maxs, budget, thr, pl, forced, budget_steps_init=bs_init
            )

        # --- 2C: Adversarial edge cases (partial_limit==0, non-clobber, SEARCH_STEP_LIMIT, deadlines, SB_OVERFLOW) ---
        # 1. partial_limit == 0 with mins == [0, 0] and forced/non-forced
        _compare_solve_grid(
            [Fraction(22, 10), Fraction(20, 10)], [1, 1], [100, 100], [150, 150], 280, 100, 0, None
        )
        _compare_solve_grid(
            [Fraction(22, 10), Fraction(20, 10)], [1, 1], [0, 0], [100, 100], 180, 100, 0, [0, 1]
        )

        # 2. stats["partial_rejected"] already True must NOT be clobbered by a clean grid
        for flag in (True, False):
            st = {"partial_rejected": True}
            with _native_enabled(flag):
                res, err = al._solve_grid(
                    [Fraction(22, 10), Fraction(20, 10)], [10, 10], [100, 100], [200, 200],
                    350, 100, None, None, time.monotonic() + 30.0, stats=st,
                )
            self.assertIsNone(err)
            self.assertIsNotNone(res)
            self.assertTrue(st["partial_rejected"])
        checked += 2

        # 3. Shared budget_steps across multiple sequential grids (exhausting mid-grid)
        for init_bs in (0, 1, 15, 60, 250, -1):
            bs_on, bs_off = [init_bs], [init_bs]
            grids = [
                ([Fraction(22, 10), Fraction(20, 10)], [50, 50], [100, 100], [500, 500], 900),
                ([Fraction(22, 10), Fraction(20, 10)], [10, 10], [100, 100], [500, 500], 900),
                ([Fraction(22, 10), Fraction(20, 10)], [1, 1], [100, 100], [500, 500], 900),
            ]
            for fr, stp, mn, mx, b in grids:
                dl = time.monotonic() + 30.0
                with _native_enabled(True):
                    r1 = al._solve_grid(fr, stp, mn, mx, b, 100, None, None, dl, budget_steps=bs_on)
                with _native_enabled(False):
                    r2 = al._solve_grid(fr, stp, mn, mx, b, 100, None, None, dl, budget_steps=bs_off)
                self.assertEqual((r1, bs_on), (r2, bs_off))
                checked += 1

        # 4. Dynamic SEARCH_STEP_LIMIT monkeypatch
        orig_limit = al.SEARCH_STEP_LIMIT
        try:
            for lim in (0, 1, 10, 25, 100):
                al.SEARCH_STEP_LIMIT = lim
                dl = time.monotonic() + 30.0
                args = ([Fraction(22, 10), Fraction(20, 10)], [1, 1], [100, 100], [600, 600], 1100, 100, None, None, dl)
                with _native_enabled(True):
                    r1 = al._solve_grid(*args)
                with _native_enabled(False):
                    r2 = al._solve_grid(*args)
                self.assertEqual(r1, r2, f"SEARCH_STEP_LIMIT={lim} mismatch: {r1} vs {r2}")
                checked += 1
        finally:
            al.SEARCH_STEP_LIMIT = orig_limit

        # 5. proof_deadline_mono precedence over deadline_mono (>= 1024 steps vs < 1024 steps)
        past = time.monotonic() - 10.0
        future = time.monotonic() + 60.0
        big_grid = ([Fraction(22, 10), Fraction(20, 10)], [1, 1], [100, 100], [5000, 5000], 9000, 100, None, None)
        small_grid = ([Fraction(22, 10), Fraction(20, 10)], [10, 10], [100, 100], [300, 300], 500, 100, None, None)
        for grid in (big_grid, small_grid):
            for dl_m, pdl_m in ((past, past), (future, past), (past, future), (past, None), (future, None)):
                with _native_enabled(True):
                    r1 = al._solve_grid(*grid, dl_m, proof_deadline_mono=pdl_m)
                with _native_enabled(False):
                    r2 = al._solve_grid(*grid, dl_m, proof_deadline_mono=pdl_m)
                self.assertEqual(r1, r2, f"deadline mismatch dl={dl_m<future} pdl={pdl_m}")
                checked += 1

        # 6. > (1 << 62) & huge denominator & Rust i128 SB_OVERFLOW fallback to exact Python Fraction
        huge = 1 << 63
        overflow_cases = [
            # > _I64_SAFE -> Python guard fallback
            ([Fraction(22 * huge + 1, 10 * huge), Fraction(20, 10)], [10, 10], [100, 100], [200, 200], 350, 100, None, None),
            ([Fraction(22, 10), Fraction(20, 10)], [10, 10], [100, 100], [200, 200], huge, 100, None, None),
            ([Fraction(10**25 + 7, 45 * 10**23), Fraction(10**25 + 3, 5 * 10**24)], [10, 10], [100, 100], [200, 200], 350, 50, None, None),
            # Inside _I64_SAFE (<= 1<<62) but triggers Rust i128 overflow in 10000*z or num*s!
            ([Fraction((1 << 62) - 1, 1), Fraction((1 << 62) - 1, 1)], [1 << 58, 1 << 58], [1 << 58, 1 << 58], [1 << 59, 1 << 59], 1 << 60, 100, None, None),
            # n=1 fallback
            ([Fraction(22, 10)], [10], [100], [200], 200, 100, None, None),
        ]
        for fr, stp, mn, mx, b, thr, pl, forced in overflow_cases:
            _compare_solve_grid(fr, stp, mn, mx, b, thr, pl, forced)

        # --- 2D: 2,000 full allocation.allocate() differential cases (2/3/4-way) ---
        def _mk_row(prices, outcomes, books, market="h2h", sport="tennis"):
            return {
                "canonical_market": market,
                "settlement": "verified",
                "klass": "confirmed",
                "event": {"sport": sport},
                "legs": [
                    {
                        "price": p, "bookmaker": b, "outcome": o, "market": market,
                        "source": "src", "fixture": "f1", "market_id": "m1", "selection_id": o,
                    }
                    for p, o, b in zip(prices, outcomes, books)
                ],
            }

        def _mk_acc(idx, *, step, smin, smax, pref, roi_bp, plim, max_m):
            return {
                "id": f"acc{idx}", "book": f"book{idx}", "eligible": True, "max_minor": max_m,
                "rules": {
                    "stake_min": smin, "stake_max": smax, "step": step, "preferred_step": pref,
                    "odds_min": "1.01", "odds_max": "1000", "min_roi_bp": roi_bp,
                    "partial_loss_max": plim, "payout_verified": True, "turnover_week": 10**9,
                },
            }

        for i in range(2000):
            n = (2, 2, 3, 3, 4)[i % 5]
            if n == 2:
                outs, mkt, sp = ("home", "away"), "h2h", "tennis"
            elif n == 3:
                outs, mkt, sp = ("home", "draw", "away"), "h2h", "soccer"
            else:
                outs, mkt, sp = ("home", "draw", "away", "extra"), "h2h", "soccer"
            base = float(n) * rng.uniform(0.95, 1.25)
            prices = [round(max(1.05, base * rng.uniform(0.75, 1.35)), 2) for _ in range(n)]
            books = tuple(f"Book{k}" for k in range(n))
            row = _mk_row(prices, outs, books, mkt, sp)
            budget = rng.choice((500, 1000, 2500, 5000, 10000))
            accs = [
                _mk_acc(
                    k,
                    step=rng.choice((1, 10, 50, 100)),
                    smin=rng.choice((50, 100, 200)),
                    smax=rng.choice((2000, 5000, 10000)),
                    pref=rng.choice((1, 100, 500)),
                    roi_bp=rng.choice((0, 50, 100, 250)),
                    plim=rng.choice((0, 500, 2500, 10000)),
                    max_m=rng.choice((2000, 5000, 10000)),
                )
                for k in range(n)
            ]
            forced = None
            if i % 5 == 0:
                forced = list(range(n))
                rng.shuffle(forced)
            min_p = rng.choice((None, 0.0, 0.5, 1.0, 3.0))
            with _native_enabled(True):
                r_on = al.allocate(row, accs, budget, 1_000_000, min_profit_pct=min_p, order=forced)
            with _native_enabled(False):
                r_off = al.allocate(row, accs, budget, 1_000_000, min_profit_pct=min_p, order=forced)
            self.assertEqual(r_on, r_off, f"allocate() divergence on case {i}: prices={prices} budget={budget}")
            checked += 1

        calls_after = _native_accel.status()["calls"]["alloc_solve_grid"]
        self.assertGreater(calls_after - calls_before, 8000, "native alloc_solve_grid kernel did not execute")
        self.assertGreaterEqual(checked, 10000)
        _record_category("cat2_allocation_solver", checked)

    # =========================================================================
    # Category 3 (>= 8,000 cases): arbitrage.alternative
    # =========================================================================

    def test_cat3_alternative_parity(self) -> None:
        rng = random.Random(SEED + 3)
        calls_before = _native_accel.status()["calls"]["find_alternative"]
        checked = 0

        def _compare_alt(ev: Event, sb: Surebet, **kw) -> None:
            nonlocal checked
            # Put sentinel metadata on original sb to assert it's never mutated and alt resets all fields
            sb.identity_verified = True
            sb.identity_valid_until = BASE_NOW + 999.0
            sb.settlement = "verified"
            sb.basis = "strict"
            sb.reasons = ["orig_reason"]
            sb.risks = ["orig_risk"]
            sb.assumptions = ["orig_assumption"]

            with _native_enabled(True):
                a_on = arbitrage.alternative(sb, **kw)
            with _native_enabled(False):
                a_off = arbitrage.alternative(sb, **kw)

            self.assertEqual(
                _surebet_tuple(a_on),
                _surebet_tuple(a_off),
                f"alternative() divergence for market={sb.market} kw={kw}\n"
                f"  ON:  {_surebet_tuple(a_on)}\n  OFF: {_surebet_tuple(a_off)}",
            )
            # Original untouched
            self.assertTrue(sb.identity_verified)
            self.assertEqual(sb.reasons, ["orig_reason"])

            if a_on is not None:
                # Exact metadata resets
                self.assertIs(a_on.identity_verified, False)
                self.assertIsNone(a_on.identity_valid_until)
                self.assertEqual(a_on.klass, "confirmed")
                self.assertEqual(a_on.settlement, "unverified")
                self.assertEqual(a_on.basis, "unknown")
                self.assertEqual(a_on.reasons, [])
                self.assertEqual(a_on.risks, [])
                self.assertEqual(a_on.assumptions, [])
                # Exact leg.quote object identity
                _verify_leg_quote_identity(ev, a_on)
                for l_on, l_off in zip(a_on.legs, a_off.legs):
                    self.assertIs(l_on.quote, l_off.quote)
            checked += 1

        # --- 3A: Targeted edge & cliff cases ---
        # Strict inv < 1.0 cliff (inv == 1.0 rejected, nextafter below 1.0 accepted)
        for p_cliff in (2.0, math.nextafter(2.0, math.inf), math.nextafter(2.0, -math.inf), 2.0001):
            ev = Event("cliff2", "tennis", "L", "A", "B", T0)
            ev.add_quote("h2h", "home", Quote("FortunaSK", 2.20, updated=BASE_NOW))
            ev.add_quote("h2h", "home", Quote("NikeSK", 2.0, updated=BASE_NOW))
            ev.add_quote("h2h", "away", Quote("Pinnacle", 2.20, updated=BASE_NOW))
            ev.add_quote("h2h", "away", Quote("Bet365", p_cliff, updated=BASE_NOW))
            top = Surebet(ev, "h2h", 10.0, 100.0, [
                Leg("home", "FortunaSK", 2.20, 50.0),
                Leg("away", "Pinnacle", 2.20, 50.0),
            ])
            _compare_alt(ev, top, total_stake=100.0, now=BASE_NOW)

        # top_cand_idx == -1 (missing top leg: expired, changed price, dropped out of top-7, filtered out)
        ev_m = Event("miss_top", "soccer", "L", "A", "B", T0)
        for j, b in enumerate(BOOKS):
            ev_m.add_quote("h2h", "home", Quote(b, 3.10 + j * 0.05, updated=BASE_NOW))
            ev_m.add_quote("h2h", "draw", Quote(b, 3.20 + j * 0.04, updated=BASE_NOW))
            ev_m.add_quote("h2h", "away", Quote(b, 3.15 + j * 0.03, updated=BASE_NOW))
        # Top leg bookmaker has price not matching its current quote (top_cand_idx == -1) or is 10th best
        top_missing = Surebet(ev_m, "h2h", 5.0, 100.0, [
            Leg("home", "GhostBook", 3.90, 33.33),
            Leg("draw", "FortunaSK", 3.20, 33.33),
            Leg("away", "TipsportSK", 9.99, 33.34),
        ])
        _compare_alt(ev_m, top_missing, total_stake=100.0, now=BASE_NOW)
        ev_m_snap = _event_to_snapshot(ev_m)
        top_missing_snap = Surebet(ev_m_snap, "h2h", 5.0, 100.0, list(top_missing.legs))
        _compare_alt(ev_m_snap, top_missing_snap, total_stake=100.0, now=BASE_NOW)

        # Duplicate family (TipsportSK + TipsportCZ) vs distinct books
        ev_fam = Event("fam_dup", "soccer", "L", "A", "B", T0)
        for o, b, p in (
            ("home", "TipsportSK", 3.40), ("home", "FortunaSK", 3.10), ("home", "Stake", 3.05),
            ("draw", "TipsportCZ", 3.50), ("draw", "NikeSK", 3.20), ("draw", "Bet365", 3.15),
            ("away", "Pinnacle", 3.55), ("away", "TiposSK", 3.25),
        ):
            ev_fam.add_quote("h2h", o, Quote(b, p, updated=BASE_NOW))
        top_fam = Surebet(ev_fam, "h2h", 10.0, 100.0, [
            Leg("home", "TipsportSK", 3.40, 33.33),
            Leg("draw", "TipsportCZ", 3.50, 33.33),
            Leg("away", "Pinnacle", 3.55, 33.34),
        ])
        _compare_alt(ev_fam, top_fam, total_stake=100.0, now=BASE_NOW)

        # 4-way combo market (x:totals_2.5&btts -> 4 legs!)
        ev4 = Event("alt4", "soccer", "L", "A", "B", T0)
        outs4 = ("over+yes", "over+no", "under+yes", "under+no")
        for o in outs4:
            for j, b in enumerate(BOOKS[:7]):
                ev4.add_quote("x:totals_2.5&btts", o, Quote(b, 4.10 + j * 0.12, updated=BASE_NOW))
        top4 = Surebet(ev4, "x:totals_2.5&btts", 10.0, 100.0, [
            Leg(o, BOOKS[6], 4.82, 25.0) for o in outs4
        ])
        _compare_alt(ev4, top4, total_stake=100.0, now=BASE_NOW)
        ev4_snap = _event_to_snapshot(ev4)
        top4_snap = Surebet(ev4_snap, "x:totals_2.5&btts", 10.0, 100.0, list(top4.legs))
        _compare_alt(ev4_snap, top4_snap, total_stake=100.0, now=BASE_NOW)

        # --- 3B: 8,500 randomized differential cases across 2..4 legs ---
        market_specs = (
            ("h2h", "tennis", ("home", "away")),
            ("ah_-0.5", "soccer", ("home", "away")),
            ("totals_2.5", "soccer", ("over", "under")),
            ("h2h", "soccer", ("home", "draw", "away")),
            ("eh_-1.0", "soccer", ("home", "draw", "away")),
            ("crossot_home", "icehockey", ("home", "X2")),
            ("dnb_home", "soccer", ("home", "X2")),
            ("totals_1.5~totals_2.5", "soccer", ("over", "under")),
            ("x:totals_2.5&btts", "soccer", ("over+yes", "over+no", "under+yes", "under+no")),
        )

        custom_fams = (
            arbitrage.book_family,
            lambda b: b[:4],
            {"FortunaSK": "F", "NikeSK": "F", "TipsportSK": "T", "TipsportCZ": "T"}.get,
        )

        for i in range(8500):
            mkt, sport, outs = market_specs[i % len(market_specs)]
            n_legs = len(outs)
            ev = Event(f"a{i}", sport, "L", "Home", "Away", T0)
            n_books = rng.randint(2, len(BOOKS))
            chosen_books = rng.sample(BOOKS, n_books)
            base_p = float(n_legs) * rng.uniform(0.95, 1.25)

            for o in outs:
                lm = arbitrage.leg_market(mkt, o)
                for b in chosen_books:
                    # Sometimes multiple quotes per book (valid + invalid/stale)
                    for rep in range(1 + (1 if rng.random() < 0.2 else 0)):
                        r = rng.random()
                        if r < 0.04:
                            p = rng.choice((math.nan, math.inf, -math.inf, 0.5, 1.0, 0.0))
                        elif r < 0.08:
                            p = rng.choice((1.001, 1.01, 500.0, 1000.0, 1e6))
                        else:
                            p = round(max(1.001, base_p * rng.uniform(0.75, 1.35)), rng.choice((2, 3)))
                        upd = BASE_NOW - rng.choice((0.0, 5.0, 15.0, 30.0, 60.0, 350.0))
                        if rng.random() < 0.06:
                            upd = None
                        exp = None if rng.random() < 0.5 else BASE_NOW + rng.choice((-5.0, 0.0, 10.0, 300.0))
                        ev.add_quote(lm, o, Quote(b, p, updated=upd, expires=exp, link=f"https://{b}/{i}/{rep}"))

            # Optionally add flipped h2h quotes
            if i % 19 == 0 and mkt != "h2h":
                for b in chosen_books[:3]:
                    ev.add_quote("h2h", "home", Quote(b, 1.35, updated=BASE_NOW))
                    ev.add_quote("h2h", "away", Quote(b, 3.40, updated=BASE_NOW))
                if len(chosen_books) >= 4:
                    ev.add_quote("h2h", "home", Quote(chosen_books[3], 3.50, updated=BASE_NOW))
                    ev.add_quote("h2h", "away", Quote(chosen_books[3], 1.35, updated=BASE_NOW))

            use_snap = (i % 7 == 0)
            if use_snap:
                ev = _event_to_snapshot(ev, swap_second=(i % 14 == 0))

            # Construct top Surebet: either real best, duplicate-book top, same-family top, or missing-top (-1)
            top_legs: list[Leg] = []
            top_mode = i % 6
            for leg_i, o in enumerate(outs):
                lm = arbitrage.leg_market(mkt, o)
                qs = [q for q in ev.markets.get(lm, {}).get(o, ()) if arbitrage.valid_price(q.price)]
                if top_mode == 0 and leg_i == 0:
                    # Force top_cand_idx == -1
                    top_legs.append(Leg(o, "MissingBook", 9.99, 100.0 / n_legs))
                elif top_mode == 1 and qs:
                    # Force duplicate bookmaker across legs
                    q0 = max(qs, key=lambda q: q.price)
                    bk = top_legs[0].bookmaker if top_legs else q0.bookmaker
                    top_legs.append(Leg(o, bk, q0.price, 100.0 / n_legs))
                elif top_mode == 2 and leg_i < 2 and len(outs) >= 2:
                    # Same family TipsportSK / TipsportCZ
                    bk = "TipsportSK" if leg_i == 0 else "TipsportCZ"
                    pr = max((q.price for q in qs if q.bookmaker == bk), default=base_p)
                    top_legs.append(Leg(o, bk, pr, 100.0 / n_legs))
                elif qs:
                    qbest = max(qs, key=lambda q: q.price)
                    top_legs.append(Leg(o, qbest.bookmaker, qbest.price, 100.0 / n_legs, quote=qbest))
                else:
                    top_legs.append(Leg(o, chosen_books[0], 2.0, 100.0 / n_legs))

            sb_top = Surebet(ev, mkt, 5.0, 100.0, top_legs)
            rt = rng.choice((0, 0, 0, 0.25, 0.5, 1, 5))
            tot = rng.choice((10.0, 25.0, 100.0, 250.0))
            max_age = rng.choice((None, None, 0.0, 15.0, 30.0, 300.0))
            min_p = rng.choice((0, 0, -math.inf, 0.5, 2.0, 10.0))
            max_p = rng.choice((math.inf, math.inf, 15.0, 50.0))
            books_f = None if i % 9 != 0 else ["fortuna", "tipsport", "nike", "pinnacle", "stake"]
            fam_fn = custom_fams[0] if i % 13 != 0 else rng.choice(custom_fams)

            _compare_alt(
                ev,
                sb_top,
                total_stake=tot,
                max_age_sec=max_age,
                round_to=rt,
                books=books_f,
                now=BASE_NOW,
                family=fam_fn,
                min_profit=min_p,
                max_profit=max_p,
            )

        calls_after = _native_accel.status()["calls"]["find_alternative"]
        self.assertGreater(calls_after - calls_before, 5000, "native find_alternative kernel did not execute")
        self.assertGreaterEqual(checked, 8000)
        _record_category("cat3_alternative", checked)

    # =========================================================================
    # Category 4 (>= 12,000 cases): _line_best, _axis_best/_chain, _market_surebet,
    # find_surebets, find_split, classify_opportunities, SnapshotMarkets + ArbMemo
    # =========================================================================

    def test_cat4_search_snapshot_and_memo_parity(self) -> None:
        rng = random.Random(SEED + 4)
        st_start = _native_accel.status()["calls"]
        checked = 0

        # --- 4A: _line_best differential (3,200 cases, K<=128 + K>128 + giant-odds + quarter/int AH) ---
        ah_lines = (
            -2.75, -2.5, -2.25, -2.0, -1.75, -1.5, -1.25, -1.0, -0.75, -0.5, -0.25,
            0.0, 0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0, 2.25, 2.5, 2.75,
        )
        tot_lines = (0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0, 2.25, 2.5, 2.75, 3.0, 3.25, 3.5, 3.75, 4.0, 4.5, 5.5)

        def _fmt_ah(x: float) -> str:
            if x == 0.0:
                return "ah_0.0"
            return f"ah_{x:+.1f}" if (2 * x).is_integer() else f"ah_{x:+.2f}"

        def _fmt_tot(x: float) -> str:
            return f"totals_{x:.1f}" if (2 * x).is_integer() else f"totals_{x:.2f}"

        # 4A-1: Giant-odds tie-break & K > 128 streaming ladders
        for k_big in (130, 145):
            ev_big = Event(f"big_{k_big}", "basketball", "L", "A", "B", T0)
            keys_big = [f"pts_totals_{100.5 + j * 0.5:.1f}" for j in range(k_big)]
            for j, k in enumerate(keys_big):
                ev_big.add_quote(k, "over", Quote("FortunaSK", 1.95 + (j % 7) * 0.05, updated=BASE_NOW))
                ev_big.add_quote(k, "under", Quote("TipsportSK", 1.95 + ((k_big - j) % 7) * 0.05, updated=BASE_NOW))
                if j in (10, 80, 125):
                    ev_big.add_quote(k, "over", Quote("Pinnacle", 2.40, updated=BASE_NOW))
                    ev_big.add_quote(k, "under", Quote("Bet365", 2.40, updated=BASE_NOW))
            dim_big = arbitrage._line_dim(keys_big[0])
            for snap_mode in (False, True):
                ev_cur = _event_to_snapshot(ev_big) if snap_mode else ev_big
                fresh = arbitrage._fresh_view(ev_cur, None, BASE_NOW, None, None)
                filt = arbitrage._filt_view(fresh, set())
                with _native_enabled(True):
                    r_on = arbitrage._line_best(ev_cur, dim_big, keys_big, filt, 100.0, 0.5, math.inf, 0, arbitrage.book_family)
                with _native_enabled(False):
                    r_off = arbitrage._line_best(ev_cur, dim_big, keys_big, filt, 100.0, 0.5, math.inf, 0, arbitrage.book_family)
                self.assertEqual(_surebet_tuple(r_on), _surebet_tuple(r_off))
                if r_on is not None:
                    _verify_leg_quote_identity(ev_cur, r_on)
                checked += 1

        # Giant-odds tie-break specifically (bound + 0.006 + 1e-9*(abs(bound)+100) cliff)
        for giant in (1e8, 1e9, 1e11, 1e12):
            ev_g = Event("giant_tie", "soccer", "L", "A", "B", T0)
            for k in ("totals_1.5", "totals_2.0", "totals_2.5", "totals_3.0"):
                ev_g.add_quote(k, "over", Quote("FortunaSK", giant, updated=BASE_NOW))
                ev_g.add_quote(k, "under", Quote("TipsportSK", giant, updated=BASE_NOW))
                ev_g.add_quote(k, "over", Quote("Pinnacle", giant * 0.999999, updated=BASE_NOW))
                ev_g.add_quote(k, "under", Quote("Bet365", giant * 0.999999, updated=BASE_NOW))
            keys_g = ["totals_1.5", "totals_2.0", "totals_2.5", "totals_3.0"]
            dim_g = arbitrage._line_dim(keys_g[0])
            fresh = arbitrage._fresh_view(ev_g, None, BASE_NOW, None, None)
            filt = arbitrage._filt_view(fresh, set())
            with _native_enabled(True):
                r_on = arbitrage._line_best(ev_g, dim_g, keys_g, filt, 100.0, 0.0, math.inf, 0, arbitrage.book_family)
            with _native_enabled(False):
                r_off = arbitrage._line_best(ev_g, dim_g, keys_g, filt, 100.0, 0.0, math.inf, 0, arbitrage.book_family)
            self.assertEqual(_surebet_tuple(r_on), _surebet_tuple(r_off))
            checked += 1

        # 4A-2: 3,200 randomized _line_best cases (AH quarter/int/half + totals + custom filt + SnapshotMarkets)
        for i in range(3200):
            is_ah = (i % 2 == 0)
            pool = ah_lines if is_ah else tot_lines
            k_cnt = rng.randint(2, 9)
            picked = rng.sample(pool, k_cnt)
            keys = [_fmt_ah(x) if is_ah else _fmt_tot(x) for x in picked]
            up, down = ("home", "away") if is_ah else ("over", "under")
            ev = Event(f"lb{i}", "soccer", "L", "A", "B", T0)
            sub_books = rng.sample(BOOKS, rng.randint(2, 6))
            for k in keys:
                for b in sub_books:
                    if rng.random() < 0.25:
                        continue
                    for role in (up, down):
                        r = rng.random()
                        if r < 0.04:
                            pr = rng.choice((math.nan, math.inf, 0.5, 1.0))
                        else:
                            pr = round(rng.uniform(1.15, 4.80), rng.choice((2, 3)))
                        upd = None if rng.random() < 0.06 else BASE_NOW - rng.choice((0.0, 10.0, 20.0, 40.0, 320.0))
                        exp = None if rng.random() < 0.5 else BASE_NOW + rng.choice((-1.0, 0.0, 15.0, 300.0))
                        ev.add_quote(k, role, Quote(b, pr, updated=upd, expires=exp))
            if not all(k in ev.markets for k in keys):
                for k in keys:
                    ev.markets.setdefault(k, {})

            use_snap = (i % 5 == 0)
            if use_snap:
                ev = _event_to_snapshot(ev, swap_second=(i % 10 == 0))
                keys = [k for k in ev.markets if arbitrage._line_dim(k) is not None]
                if len(keys) < 2:
                    checked += 1
                    continue

            dim = arbitrage._line_dim(keys[0])
            max_age = rng.choice((None, None, 0.0, 15.0, 30.0, 300.0))
            rt = rng.choice((0, 0, 0.5, 1, 5))
            min_p = rng.choice((-1.0, 0.0, 0.5, 1.0, 5.0))
            max_p = rng.choice((math.inf, 25.0))
            books_f = None if i % 11 != 0 else ["fortuna", "tipsport", "pinnacle", "nike"]
            excl_f = None if i % 13 != 0 else ["stake"]
            bad = frozenset({"DOXXbet"}) if i % 17 == 0 else frozenset()

            if i % 19 == 0:
                # Custom closure without _meta -> exercises non-_meta native path
                raw_fresh = arbitrage._fresh_view(ev, max_age, BASE_NOW, books_f, excl_f)
                def custom_filt(m, _rf=raw_fresh, _bad=bad):
                    return {o: [q for q in qs if q.bookmaker not in _bad] for o, qs in _rf(m).items()}
                filt = custom_filt
            else:
                fresh = arbitrage._fresh_view(ev, max_age, BASE_NOW, books_f, excl_f)
                filt = arbitrage._filt_view(fresh, bad)

            with _native_enabled(True):
                r_on = arbitrage._line_best(ev, dim, keys, filt, 100.0, min_p, max_p, rt, arbitrage.book_family)
            with _native_enabled(False):
                r_off = arbitrage._line_best(ev, dim, keys, filt, 100.0, min_p, max_p, rt, arbitrage.book_family)
            self.assertEqual(
                _surebet_tuple(r_on),
                _surebet_tuple(r_off),
                f"_line_best divergence case {i} keys={keys} snap={use_snap}\n"
                f"  ON:  {_surebet_tuple(r_on)}\n  OFF: {_surebet_tuple(r_off)}",
            )
            if r_on is not None:
                _verify_leg_quote_identity(ev, r_on)
            checked += 1

        # --- 4B: _axis_best & _chain differential (2,500 cases: 1..4-leg count/margin, always-winning, MAX_LEGS) ---
        count_roles = ("0:0", "0:1", "1:1", "1:2", "2:2", "2:3", "3:3", "3:", "4:", "0:")
        margin_roles = (":-2", ":-1", "-1:-1", "0:0", "1:1", "1:2", "2:", "3:", ":")

        for i in range(2500):
            is_count = (i % 2 == 0)
            sport = "soccer" if is_count else rng.choice(("soccer", "basketball"))
            ev = Event(f"ax{i}", sport, "L", "A", "B", T0)
            sub_books = rng.sample(BOOKS, rng.randint(2, 6))
            if is_count:
                # Mix totals + range (including always-winning "0:")
                for tl in rng.sample((0.5, 1.5, 2.0, 2.5, 3.5), rng.randint(1, 3)):
                    mk = _fmt_tot(tl)
                    for b in sub_books:
                        if rng.random() < 0.7:
                            ev.add_quote(mk, "over", Quote(b, round(rng.uniform(1.3, 6.0), 2), updated=BASE_NOW))
                        if rng.random() < 0.7:
                            ev.add_quote(mk, "under", Quote(b, round(rng.uniform(1.3, 6.0), 2), updated=BASE_NOW))
                for role in rng.sample(count_roles, rng.randint(2, 5)):
                    for b in sub_books:
                        if rng.random() < 0.7:
                            pr = round(rng.uniform(2.0, 12.0), 2) if rng.random() > 0.03 else math.nan
                            ev.add_quote("range", role, Quote(b, pr, updated=BASE_NOW))
            else:
                # Mix ah + eh + margin + dnb + h2h_regtime (including always-winning ":")
                for hl in rng.sample((-1.5, -0.5, 0.0, 0.5, 1.5), rng.randint(1, 3)):
                    mk = _fmt_ah(hl)
                    for b in sub_books:
                        if rng.random() < 0.7:
                            ev.add_quote(mk, "home", Quote(b, round(rng.uniform(1.4, 5.5), 2), updated=BASE_NOW))
                        if rng.random() < 0.7:
                            ev.add_quote(mk, "away", Quote(b, round(rng.uniform(1.4, 5.5), 2), updated=BASE_NOW))
                if rng.random() < 0.5:
                    for b in sub_books:
                        for o in ("home", "draw", "away"):
                            ev.add_quote("eh_-1.0", o, Quote(b, round(rng.uniform(1.8, 7.0), 2), updated=BASE_NOW))
                if rng.random() < 0.5:
                    for b in sub_books:
                        ev.add_quote("dnb", "home", Quote(b, round(rng.uniform(1.5, 4.0), 2), updated=BASE_NOW))
                        ev.add_quote("dnb", "away", Quote(b, round(rng.uniform(1.5, 4.0), 2), updated=BASE_NOW))
                for role in rng.sample(margin_roles, rng.randint(2, 5)):
                    for b in sub_books:
                        if rng.random() < 0.7:
                            ev.add_quote("margin", role, Quote(b, round(rng.uniform(2.2, 14.0), 2), updated=BASE_NOW))

            if i % 6 == 0:
                ev = _event_to_snapshot(ev, swap_second=(i % 12 == 0))

            max_age = rng.choice((None, None, 15.0, 30.0))
            rt = rng.choice((0, 0, 1))
            min_p = rng.choice((-2.0, 0.0, 1.0, 5.0))
            max_p = rng.choice((math.inf, 40.0))

            # Compare _axis_groups + _axis_best across ALL dims (verifying multi-axis ordering too!)
            fresh_on = arbitrage._fresh_view(ev, max_age, BASE_NOW, None, None)
            filt_on = arbitrage._filt_view(fresh_on, set())
            fresh_off = arbitrage._fresh_view(ev, max_age, BASE_NOW, None, None)
            filt_off = arbitrage._filt_view(fresh_off, set())

            with _native_enabled(True):
                g_on = arbitrage._axis_groups(ev)
                out_on = [
                    sb for dim, raw in g_on.items()
                    if (sb := arbitrage._axis_best(ev, dim, raw, filt_on, 100.0, min_p, max_p, rt, arbitrage.book_family))
                ]
            with _native_enabled(False):
                g_off = arbitrage._axis_groups(ev)
                out_off = [
                    sb for dim, raw in g_off.items()
                    if (sb := arbitrage._axis_best(ev, dim, raw, filt_off, 100.0, min_p, max_p, rt, arbitrage.book_family))
                ]
            self.assertEqual(list(g_on.keys()), list(g_off.keys()), f"_axis_groups key order divergence {i}")
            self.assertEqual(
                _surebets_list(out_on),
                _surebets_list(out_off),
                f"_axis_best divergence {i}\n  ON:  {_surebets_list(out_on)}\n  OFF: {_surebets_list(out_off)}",
            )
            for sb in out_on:
                _verify_leg_quote_identity(ev, sb)
            checked += 1

        # MAX_LEGS monkeypatch (3 and 5 fallback)
        orig_ml = arbitrage.MAX_LEGS
        try:
            ev_ml = Event("ml", "soccer", "L", "A", "B", T0)
            ev_ml.add_quote("totals_1.5", "under", Quote("FortunaSK", 4.5, updated=BASE_NOW))
            ev_ml.add_quote("range", "2:2", Quote("TipsportSK", 4.5, updated=BASE_NOW))
            ev_ml.add_quote("range", "3:3", Quote("NikeSK", 4.5, updated=BASE_NOW))
            ev_ml.add_quote("totals_3.5", "over", Quote("Pinnacle", 4.5, updated=BASE_NOW))
            for ml in (2, 3, 4, 5):
                arbitrage.MAX_LEGS = ml
                with _native_enabled(True):
                    r_on = arbitrage.find_surebets([ev_ml], 100.0, 0.0, math.inf, now=BASE_NOW)
                with _native_enabled(False):
                    r_off = arbitrage.find_surebets([ev_ml], 100.0, 0.0, math.inf, now=BASE_NOW)
                self.assertEqual(_surebets_list(r_on), _surebets_list(r_off), f"MAX_LEGS={ml}")
                checked += 1
        finally:
            arbitrage.MAX_LEGS = orig_ml

        # --- 4C: _market_surebet & find_surebets (3,500 cases: all sports, combos, overflow_legs, flipped, freshness) ---
        def _build_rich_event(idx: int, sport: str, rng_l: random.Random) -> Event:
            ev = Event(f"ev_{idx}", sport, "Liga", f"Home{idx}", f"Away{idx}", T0 + timedelta(hours=2))
            ev.members = [f"m1_{idx}", f"m2_{idx}"]
            ev.canonical_id = f"ev:c{idx:04x}"
            ev.registry_revision = "v1"
            books_ev = rng_l.sample(BOOKS, rng_l.randint(2, 6))

            def _add(m: str, o: str, base_p: float) -> None:
                for b in books_ev:
                    if rng_l.random() < 0.2:
                        continue
                    r = rng_l.random()
                    if r < 0.025:
                        p = rng_l.choice((math.nan, math.inf, -math.inf, 0.5, 1.0, True))
                    else:
                        p = round(max(1.01, base_p * rng_l.uniform(0.82, 1.25)), rng_l.choice((2, 3)))
                    # Freshness boundaries around 15s, 30s, 300s
                    age_pick = rng_l.choice((0.0, 5.0, 14.99, 15.0, 15.01, 29.99, 30.0, 30.01, 299.99, 300.0, 300.01, None))
                    upd = None if age_pick is None else BASE_NOW - age_pick
                    exp_pick = rng_l.choice((None, None, -0.001, 0.0, 0.001, 15.0, 30.0, 300.0))
                    exp = None if exp_pick is None else BASE_NOW + exp_pick
                    ev.add_quote(m, o, Quote(b, p, updated=upd, expires=exp, link=f"https://{b}/{idx}/{m}",
                                             ref=f"r-{b}-{idx}", trace=f"{b}|{m}|{o}",
                                             continuity=(b, 1, idx)))

            if sport == "soccer":
                for o in ("home", "draw", "away"):
                    _add("h2h", o, 3.15)
                if idx % 3 == 0:
                    for o in ("home", "draw", "away"):
                        _add("1h_h2h", o, 3.10)
                for o in ("home", "away"):
                    _add("dnb", o, 2.08)
                for o in ("1X", "12", "X2"):
                    _add("dc", o, 1.85)
                for o in ("yes", "no"):
                    _add("btts", o, 2.05)
                if idx % 4 == 0:
                    for o in ("home", "draw", "away"):
                        _add("eh_-1.0", o, 3.20)
                for tl in rng_l.sample((1.5, 2.0, 2.25, 2.5, 2.75, 3.5), 3):
                    mk = _fmt_tot(tl)
                    _add(mk, "over", 2.10)
                    _add(mk, "under", 2.10)
                for hl in rng_l.sample((-1.5, -0.75, -0.5, -0.25, 0.0, 0.25, 0.5, 1.5), 3):
                    mk = _fmt_ah(hl)
                    _add(mk, "home", 2.08)
                    _add(mk, "away", 2.08)
                if idx % 7 == 0:
                    for o in ("over+yes", "over+no", "under+yes", "under+no"):
                        _add("x:totals_2.5&btts", o, 4.30)
                if idx % 11 == 0:
                    # 6-way combo -> triggers overflow_legs == 1 in surebet_market_batch!
                    for o in ("home+over", "home+under", "draw+over", "draw+under", "away+over", "away+under"):
                        _add("x:h2h&totals_2.5", o, 6.40)
            elif sport == "icehockey":
                # 2-way h2h (OT-inclusive) + dc (crossot) + h2h_regtime (3-way)
                for o in ("home", "away"):
                    _add("h2h", o, 2.08)
                for o in ("1X", "12", "X2"):
                    _add("dc", o, 1.85)
                for o in ("home", "draw", "away"):
                    _add("h2h_regtime", o, 3.15)
                for tl in (4.5, 5.0, 5.5):
                    mk = _fmt_tot(tl)
                    _add(mk, "over", 2.10)
                    _add(mk, "under", 2.10)
            elif sport == "tennis":
                for o in ("home", "away"):
                    _add("h2h", o, 2.08)
                for tl in (21.5, 22.5):
                    mk = _fmt_tot(tl)
                    _add(mk, "over", 2.08)
                    _add(mk, "under", 2.08)
                for hl in (-2.5, 2.5):
                    mk = _fmt_ah(hl)
                    _add(mk, "home", 2.08)
                    _add(mk, "away", 2.08)
            else:  # basketball
                for o in ("home", "away"):
                    _add("h2h", o, 2.08)
                if idx % 5 == 0:
                    # Draw present on non-soccer h2h (mode == 2 dynamic draw check!)
                    _add("h2h", "draw", 14.0)
                for o in ("home", "draw", "away"):
                    _add("h2h_regtime", o, 3.20)

            # Inject flipped book scenario ~15% of the time
            if idx % 7 == 1 and "h2h" in ev.markets and len(books_ev) >= 3:
                for b in books_ev[:2]:
                    ev.add_quote("h2h", "home", Quote(b, 1.35, updated=BASE_NOW))
                    ev.add_quote("h2h", "away", Quote(b, 3.60, updated=BASE_NOW))
                ev.add_quote("h2h", "home", Quote(books_ev[2], 3.80, updated=BASE_NOW))
                ev.add_quote("h2h", "away", Quote(books_ev[2], 1.35, updated=BASE_NOW))

            return ev

        sports_cycle = ("soccer", "soccer", "icehockey", "tennis", "basketball")
        for i in range(3500):
            ev = _build_rich_event(i, sports_cycle[i % len(sports_cycle)], rng)
            use_snap = (i % 3 == 0)
            if use_snap:
                ev = _event_to_snapshot(ev, swap_second=(i % 6 == 0), empty_market_first=(i % 15 == 0))
            max_age = rng.choice((None, None, 0.0, 15.0, 30.0, 300.0))
            rt = rng.choice((0, 0, 0.5, 1, 5))
            min_p = rng.choice((-1.5, 0.0, 0.5, 1.0, 3.0))
            max_p = rng.choice((math.inf, 30.0))
            books_f = None if i % 8 != 0 else ["fortuna", "tipsport", "nike", "pinnacle", "bet365"]
            excl_f = None if i % 10 != 0 else ["stake", "doxx"]
            use_stats = (i % 15 == 0)
            st_on = Counter() if use_stats else None
            st_off = Counter() if use_stats else None
            fam_fn = arbitrage.book_family if i % 20 != 0 else (lambda b: b[:4])

            with _native_enabled(True):
                r_on = arbitrage.find_surebets(
                    [ev], 100.0, min_p, max_p, max_age, rt, books_f, excl_f, fam_fn, BASE_NOW, st_on
                )
            with _native_enabled(False):
                r_off = arbitrage.find_surebets(
                    [ev], 100.0, min_p, max_p, max_age, rt, books_f, excl_f, fam_fn, BASE_NOW, st_off
                )
            self.assertEqual(
                _surebets_list(r_on),
                _surebets_list(r_off),
                f"find_surebets divergence case {i} sport={ev.sport} snap={use_snap}\n"
                f"  ON:  {_surebets_list(r_on)}\n  OFF: {_surebets_list(r_off)}",
            )
            if use_stats:
                self.assertEqual(st_on, st_off, f"stats Counter divergence case {i}")
            for sb in r_on:
                _verify_leg_quote_identity(ev, sb)
            checked += 1

        # --- 4D: find_split & classify_opportunities differential (1,500 cases) ---
        for i in range(1500):
            ev1 = _build_rich_event(10000 + i * 2, sports_cycle[i % len(sports_cycle)], rng)
            ev2 = _build_rich_event(10001 + i * 2, sports_cycle[(i + 1) % len(sports_cycle)], rng)
            if i % 2 == 0:
                ev1 = _event_to_snapshot(ev1, swap_second=(i % 4 == 0))
                ev2 = _event_to_snapshot(ev2, swap_second=False)
            evs = [ev1, ev2]
            rt = rng.choice((0, 0.5, 1, 5))
            main_min = rng.choice((0.5, 1.0, 2.0))
            near_min = rng.choice((-2.0, -1.0, 0.0))
            max_age = rng.choice((None, 15.0, 30.0, 300.0))
            books_f = None if i % 7 != 0 else ["fortuna", "tipsport", "nike", "pinnacle"]
            excl_f = None if i % 9 != 0 else ["stake"]

            if i % 2 == 0:
                # find_split (both direct and with ArbMemo)
                use_memo = (i % 4 == 0)
                m_on = ArbMemo() if use_memo else None
                m_off = ArbMemo() if use_memo else None
                with _native_enabled(True):
                    main_on, near_on = arbitrage.find_split(
                        evs, 100.0, main_min, near_min, math.inf, max_age, rt, books_f, now=BASE_NOW, engine=m_on
                    )
                with _native_enabled(False):
                    main_off, near_off = arbitrage.find_split(
                        evs, 100.0, main_min, near_min, math.inf, max_age, rt, books_f, now=BASE_NOW, engine=m_off
                    )
                self.assertEqual(_surebets_list(main_on), _surebets_list(main_off), f"find_split main {i}")
                self.assertEqual(_surebets_list(near_on), _surebets_list(near_off), f"find_split near {i}")
                for sb in main_on + near_on:
                    _verify_leg_quote_identity(sb.event, sb)
            else:
                # classify_opportunities (confirmed + provisional + orientation_free + invalid["stale"])
                prov_ev = _build_rich_event(20000 + i, "soccer", rng)
                pgs = [
                    ProvisionalGroup(prov_ev, ["ambiguous_event"], ["p1", "p2"], orientation_free=(i % 3 == 0))
                ]
                m_on = ArbMemo(check_every=1) if i % 5 == 0 else None
                m_off = ArbMemo(check_every=1) if i % 5 == 0 else None
                with _native_enabled(True):
                    op_on = arbitrage.classify_opportunities(
                        evs, pgs, 100.0, main_min, math.inf, max_age, rt, books_f, excl_f,
                        now=BASE_NOW, engine=m_on,
                    )
                with _native_enabled(False):
                    op_off = arbitrage.classify_opportunities(
                        evs, pgs, 100.0, main_min, math.inf, max_age, rt, books_f, excl_f,
                        now=BASE_NOW, engine=m_off,
                    )
                self.assertEqual(_surebets_list(op_on.confirmed), _surebets_list(op_off.confirmed), f"classify conf {i}")
                self.assertEqual(_surebets_list(op_on.provisional), _surebets_list(op_off.provisional), f"classify prov {i}")
                self.assertEqual(dict(op_on.invalid), dict(op_off.invalid), f"classify invalid {i}")
                if m_on is not None:
                    self.assertEqual(m_on.mismatches, 0)
                    self.assertEqual(m_on.failures, 0)
            checked += 1

        # --- 4E: SnapshotMarkets (lazy identity, swapped, reconfirm, retime, empty rows, concurrent) + ArbMemo (2,000 cases) ---
        # 4E-1: Multi-threaded concurrent reads on SnapshotMarkets + lazy vs .items() quote identity
        for t_idx in range(40):
            s1 = _make_snapshot_single(
                {
                    "empty_m": [],
                    "h2h": [
                        ("home", "FortunaSK", 2.25, "l1", 0, "f1", "FortunaSK|m|h", ("f", 1, t_idx)),
                        ("away", "FortunaSK", 1.85, "l2", 0, "f1", "FortunaSK|m|a", ("f", 1, t_idx)),
                    ],
                    "ah_-0.5": [
                        ("home", "FortunaSK", 2.15, "l3", 0, "f1", "FortunaSK|ah|h", ("f", 1, t_idx)),
                        ("away", "FortunaSK", 1.95, "l4", 0, "f1", "FortunaSK|ah|a", ("f", 1, t_idx)),
                    ],
                },
                deadline=BASE_NOW + 60.0,
                revision=("e1", t_idx + 1),
                expiries=(BASE_NOW + 50.0,),
                updates=(BASE_NOW,),
            )
            s2 = _make_snapshot_single(
                {
                    "empty_only_in_second": [],
                    "h2h": [
                        ("home", "TipsportSK", 1.80, "r1", 0, "f2", "TipsportSK|m|h", ("t", 1, t_idx)),
                        ("away", "TipsportSK", 2.30, "r2", 0, "f2", "TipsportSK|m|a", ("t", 1, t_idx)),
                    ],
                    "ah_+0.5": [
                        ("home", "TipsportSK", 2.20, "r3", 0, "f2", "TipsportSK|ah|h", ("t", 1, t_idx)),
                        ("away", "TipsportSK", 1.90, "r4", 0, "f2", "TipsportSK|ah|a", ("t", 1, t_idx)),
                    ],
                },
                deadline=BASE_NOW + 70.0,
                revision=("e2", t_idx + 1),
                expiries=(BASE_NOW + 80.0,),
                updates=(BASE_NOW,),
            )
            swapped = (t_idx % 2 == 1)
            joined = s1.join(s2, swapped)
            with _native_enabled(True):
                # Lazy membership & empty row rules: i==0 keeps empty_m, i>0 omits empty_only_in_second!
                self.assertIn("empty_m", joined)
                self.assertNotIn("empty_only_in_second", joined)
                self.assertEqual(len(joined), len(dict(joined.items())))

                # Fresh joined for concurrent test + lazy-before-.items() identity test
                joined2 = s1.retime(BASE_NOW + 55.0).join(s2.reconfirm(BASE_NOW + 65.0, ("e2", 99), (BASE_NOW + 75.0,), (BASE_NOW + 1.0,)), swapped)
                q_lazy = joined2["h2h"]["home"][0]
                barrier = threading.Barrier(8)

                def _reader(tid):
                    barrier.wait()
                    if tid % 2 == 0:
                        return joined2["h2h"]["home"][0]
                    return dict(joined2.items())["h2h"]["home"][0]

                with ThreadPoolExecutor(8) as pool:
                    got_qs = list(pool.map(_reader, range(8)))
                for q in got_qs:
                    self.assertIs(q, q_lazy)
                self.assertIs(joined2.get("h2h")["home"][0], q_lazy)
                self.assertIsNone(joined2.get("nonexistent_market"))
            checked += 1

        # 4E-2: ArbMemo lifecycle fuzzing (cold -> warm heartbeat -> partial 1-book/1-market diff skip -> check_every=1 -> sweep)
        memo_on = ArbMemo(check_every=1)
        memo_off = ArbMemo(check_every=1)
        keep_prev_snaps: list = []  # keep previous SnapshotMarkets parts alive so weakref per-market diff-skip executes!
        prev_s1 = None
        prev_s2 = None
        for step in range(490):
            # Alternate: single-part mutation (hits len(changed_idxs)==1 diff skip),
            # dual-part mutation (hits len(changed_idxs)>1 diff skip), and Decimal("2.15") vs 2.15 type cliff!
            p_t25 = Decimal("2.15") if step % 23 == 5 else 2.15
            s1_data = {
                "h2h": [
                    ("home", "FortunaSK", round(2.05 + (step % 5) * 0.04, 2), None, 0, "f1", "F|h2h|h", ("f", 1, 1)),
                    ("away", "FortunaSK", 1.95, None, 0, "f1", "F|h2h|a", ("f", 1, 1)),
                ],
                "totals_2.5": [
                    ("over", "FortunaSK", p_t25, None, 0, "f1", "F|t25|o", ("f", 1, 1)),
                    ("under", "FortunaSK", 1.90, None, 0, "f1", "F|t25|u", ("f", 1, 1)),
                ],
                "totals_1.5": [
                    ("over", "FortunaSK", 1.40, None, 0, "f1", "F|t15|o", ("f", 1, 1)),
                    ("under", "FortunaSK", 3.40, None, 0, "f1", "F|t15|u", ("f", 1, 1)),
                ],
            }
            s2_data = {
                "h2h": [
                    ("home", "TipsportSK", 1.95, None, 0, "f2", "T|h2h|h", ("t", 1, 1)),
                    ("away", "TipsportSK", round(2.08 + ((step // 2) % 4) * 0.05, 2), None, 0, "f2", "T|h2h|a", ("t", 1, 1)),
                ],
                "totals_2.5": [
                    ("over", "TipsportSK", 1.90, None, 0, "f2", "T|t25|o", ("t", 1, 1)),
                    ("under", "TipsportSK", round(2.05 + (step % 3) * 0.06, 2), None, 0, "f2", "T|t25|u", ("t", 1, 1)),
                ],
                "totals_1.5": [
                    ("over", "TipsportSK", 1.45, None, 0, "f2", "T|t15|o", ("t", 1, 1)),
                    ("under", "TipsportSK", 3.10, None, 0, "f2", "T|t15|u", ("t", 1, 1)),
                ],
            }
            t_cur = BASE_NOW + step * 2.0
            dl1 = t_cur + rng.choice((10.0, 30.0, 300.0))
            dl2 = t_cur + rng.choice((10.0, 30.0, 300.0))
            upd2 = math.nan if step % 13 == 0 else t_cur - rng.choice((0.0, 10.0, 20.0, 35.0))
            if prev_s1 is not None and step % 4 == 1:
                # Heartbeat-only on s1 (same _data_id!), fresh data on s2 -> hits single-changed-part diff skip!
                sn1 = prev_s1.reconfirm(dl1, ("s1", step), (dl1,), (t_cur,))
                sn2 = _make_snapshot_single(s2_data, deadline=dl2, revision=("s2", step), expiries=(dl2,), updates=(upd2,))
            elif prev_s2 is not None and step % 4 == 2:
                # Heartbeat-only on s2, fresh data on s1 -> hits single-changed-part diff skip on index 0!
                sn1 = _make_snapshot_single(s1_data, deadline=dl1, revision=("s1", step), expiries=(dl1,), updates=(t_cur,))
                sn2 = prev_s2.reconfirm(dl2, ("s2", step), (dl2,), (t_cur,))
            else:
                sn1 = _make_snapshot_single(s1_data, deadline=dl1, revision=("s1", step), expiries=(dl1,), updates=(t_cur,))
                sn2 = _make_snapshot_single(s2_data, deadline=dl2, revision=("s2", step), expiries=(dl2,), updates=(upd2,))
            ev_s = Event("memo_ev", "tennis", "L", "A", "B", T0, markets=sn1.join(sn2, step % 11 == 0), members=["s1", "s2"])
            keep_prev_snaps = [prev_s1, prev_s2, sn1, sn2]
            prev_s1, prev_s2 = sn1, sn2
            age = rng.choice((None, 0.0, 15.0, 30.0))

            for sub_t in (t_cur, t_cur + 1.0, t_cur + 12.0, t_cur + 35.0):
                with _native_enabled(True):
                    sigs_on = memo_on.signatures([ev_s], sub_t, age)
                    ref_sig = [signature(ev_s, sub_t, age)]
                    self.assertEqual(sigs_on, ref_sig)
                    u_on = memo_on.undated([ev_s], age, None, None, sub_t, sigs=sigs_on)
                    f_on = memo_on.find_surebets([ev_s], 100.0, 0.5, math.inf, age, 0, now=sub_t, sigs=sigs_on)
                with _native_enabled(False):
                    sigs_off = memo_off.signatures([ev_s], sub_t, age)
                    u_off = memo_off.undated([ev_s], age, None, None, sub_t, sigs=sigs_off)
                    f_off = memo_off.find_surebets([ev_s], 100.0, 0.5, math.inf, age, 0, now=sub_t, sigs=sigs_off)
                self.assertEqual(u_on, u_off)
                self.assertEqual(_surebets_list(f_on), _surebets_list(f_off))
                for sb in f_on:
                    _verify_leg_quote_identity(ev_s, sb)
                checked += 1
            if step % 10 == 9:
                memo_on.sweep()
                memo_off.sweep()
        self.assertEqual(memo_on.mismatches, 0)
        self.assertEqual(memo_on.failures, 0)

        # Verify corruption guard on _NativeSigMap inside ArbMemo.sigs
        with _native_enabled(True):
            corr_memo = ArbMemo()
            s_a = _make_snapshot_single({"h2h": [("home", "FortunaSK", 2.1, None, 0, "f1", "t1", ("f", 1, 1))]})
            s_b = _make_snapshot_single({"h2h": [("away", "TipsportSK", 2.1, None, 0, "f2", "t2", ("t", 1, 1))]})
            ev_c = Event("corr", "tennis", "L", "A", "B", T0, markets=s_a.join(s_b, False), members=["a", "b"])
            sigs0 = corr_memo.signatures([ev_c], BASE_NOW, None)
            self.assertIsNotNone(sigs0)
            self.assertIsInstance(sigs0[0], _NativeSigMap)
            # Corrupt cached value to non-16-byte value -> signatures() catches & bumps failures!
            ekey = (ev_c.id, *ev_c.members)
            corr_memo.sigs[ekey][1]["h2h"] = ("corrupted",)
            sigs_bad = corr_memo.signatures([ev_c], BASE_NOW, None)
            self.assertIsNone(sigs_bad)
            self.assertEqual(corr_memo.failures, 1)
            checked += 1

        st_end = _native_accel.status()["calls"]
        self.assertGreater(st_end["line_best"] - st_start["line_best"], 500, "native line_best did not execute")
        self.assertGreater(st_end["axis_chain"] - st_start["axis_chain"], 1000, "native axis_chain did not execute")
        self.assertGreater(st_end["market_batch"] - st_start["market_batch"], 1000, "native market_batch did not execute")
        self.assertGreater(st_end["sig_batch"] - st_start["sig_batch"], 200, "native sig_batch did not execute")
        self.assertGreaterEqual(checked, 12000)
        _record_category("cat4_search_snapshot_memo", checked)

    # =========================================================================
    # Category 5 (>= 5,000 cases): surebet_native_sig_batch & _NativeSigMap
    # =========================================================================

    def test_cat5_sig_batch_and_native_sig_map_parity(self) -> None:
        rng = random.Random(SEED + 5)
        calls_before = _native_accel.status()["calls"]["sig_batch"]
        checked = 0

        # --- 5A: Exact _price_bits & undated parity across all edge values (3,500 cases) ---
        now = BASE_NOW
        price_pool: list = [
            1.0001, 1.01, 1.5, 2.0, 2, 10, 100.25, 1e6, 1e308,
            1.0, 1, 0.999999, 0.0, -0.0, -5.0,
            math.nan, math.inf, -math.inf,
            True, False, Decimal("2.0"), Decimal("2.5"), None,
        ]
        exp_pool: list = [
            None, now - 10.0, math.nextafter(now, -math.inf), now,
            math.nextafter(now, math.inf), now + 15.0, now + 30.0, now + 300.0,
            math.inf, -math.inf, math.nan,
        ]
        age_pool: list = [None, 0, 0.0, 15.0, 30.0, 300.0]

        def _pack_price(p) -> float:
            tp = type(p)
            if tp is float:
                return p
            if tp is int:
                return float(p) if -10**308 <= p <= 10**308 else math.nan
            if isinstance(p, (int, float)) and not isinstance(p, bool):
                return float(p)
            return math.nan

        def _direct_sig_one(p, exp, upd, t_now, max_age, tok_id=0) -> tuple[bytes, int]:
            mo = array.array("I", [0, 1])
            mids = array.array("Q", [1])
            oq = array.array("I", [0, 1])
            oids = array.array("I", [1])
            bids = array.array("I", [1])
            prs = array.array("d", [_pack_price(p)])
            if exp is None:
                exps = array.array("d", [0.0])
                he = array.array("B", [0])
            else:
                exps = array.array("d", [float(exp)])
                he = array.array("B", [1])
            if upd is None or not (isinstance(upd, (int, float)) and not isinstance(upd, bool) and math.isfinite(upd)):
                upds = array.array("d", [math.nan])
            else:
                upds = array.array("d", [float(upd)])
            toks = array.array("Q", [tok_id])
            res = _native_accel.sig_batch_native(
                float(t_now), max_age, mo, mids, oq, oids, bids, prs, exps, he, upds, None, toks
            )
            self.assertIsNotNone(res)
            return res

        # Build canonical digest table by exact Python _price_bits + canon price + tok to verify 1-to-1 bijection!
        by_py_key: dict[tuple, bytes] = {}
        by_digest: dict[bytes, tuple] = {}

        for i in range(3500):
            p = price_pool[i % len(price_pool)] if i < 500 else rng.choice(price_pool)
            exp = exp_pool[(i // 7) % len(exp_pool)] if i < 500 else rng.choice(exp_pool)
            max_age = age_pool[(i // 11) % len(age_pool)] if i < 500 else rng.choice(age_pool)
            if max_age:
                upd_pool = (
                    None, now - max_age - 1.0, math.nextafter(now - max_age, -math.inf),
                    now - max_age, math.nextafter(now - max_age, math.inf), now,
                    math.nan, math.inf, -math.inf,
                )
            else:
                upd_pool = (None, now - 10.0, now, math.nan, math.inf)
            upd = rng.choice(upd_pool)
            tok_id = rng.choice((0, 1, 2))

            bits_py = _price_bits(p, exp, upd, now, max_age)
            digest, undated_n = _direct_sig_one(p, exp, upd, now, max_age, tok_id)
            self.assertEqual(len(digest), 16)

            # Verify undated_n matches Python definition: valid & unexpired & not finite updated
            expected_undated = 1 if ((bits_py & 3) == 3 and not (isinstance(upd, (int, float)) and not isinstance(upd, bool) and math.isfinite(upd))) else 0
            self.assertEqual(
                undated_n,
                expected_undated,
                f"undated_count mismatch for p={p!r} exp={exp!r} upd={upd!r} age={max_age!r}: "
                f"native={undated_n} py={expected_undated} bits={bits_py}",
            )

            # Canonical Python equivalence key (must match digest 1-to-1!)
            canon_p = _f64_bits(float(p)) if bits_py != 0 else 0
            py_key = (bits_py, canon_p, tok_id)
            if py_key in by_py_key:
                self.assertEqual(
                    digest, by_py_key[py_key],
                    f"Same _price_bits key produced different digest: key={py_key} p={p!r} exp={exp!r} upd={upd!r} age={max_age!r}",
                )
            else:
                by_py_key[py_key] = digest
            if digest in by_digest:
                self.assertEqual(
                    by_digest[digest], py_key,
                    f"Digest collision across distinct _price_bits keys: {by_digest[digest]} vs {py_key}",
                )
            else:
                by_digest[digest] = py_key
            checked += 1

        # --- 5B: _NativeSigMap equality, swapped=True, multi-slot, and process-stable interning under churn (2,000 cases) ---
        memo = ArbMemo()
        stable_a = _make_snapshot_single(
            {
                "h2h": [
                    ("home", "FortunaSK", 2.15, None, 0, "f1", "F|h2h|h", ("f", 1, 1)),
                    ("away", "FortunaSK", 1.90, None, 0, "f1", "F|h2h|a", ("f", 1, 1)),
                ],
                "totals_2.5": [
                    ("over", "FortunaSK", 2.05, None, 0, "f1", "F|t25|o", ("f", 1, 1)),
                    ("under", "FortunaSK", 1.95, None, 0, "f1", "F|t25|u", ("f", 1, 1)),
                ],
            },
            deadline=now + 600.0, revision=("st", 1), expiries=(now + 600.0,), updates=(now,),
        )
        stable_b = _make_snapshot_single(
            {
                "h2h": [
                    ("home", "TipsportSK", 1.92, None, 0, "f2", "T|h2h|h", ("t", 1, 1)),
                    ("away", "TipsportSK", 2.18, None, 0, "f2", "T|h2h|a", ("t", 1, 1)),
                ],
            },
            deadline=now + 600.0, revision=("st", 2), expiries=(now + 600.0,), updates=(now,),
        )
        ev_stable = Event("stable_intern", "tennis", "L", "A", "B", T0, markets=stable_a.join(stable_b, False), members=["sa", "sb"])

        with _native_enabled(True):
            sig_base = memo.signatures([ev_stable], now, 30.0)[0]
            self.assertIsInstance(sig_base, _NativeSigMap)
            base_digests = dict(sig_base)
            self.assertEqual(sig_base, signature(ev_stable, now, 30.0))
            self.assertFalse(sig_base != signature(ev_stable, now, 30.0))

        # 2,000 cases mixing swapped=True, churned books/markets, Decimal/bool/NaN, expiry/age boundaries
        for i in range(2000):
            # Churn brand-new book & market strings every 4th iteration to stress process-stable interning
            churn_book = f"ChurnBook_{i % 500}" if i % 4 == 0 else rng.choice(BOOKS)
            churn_mkt = f"totals_{10 + (i % 40)}.5" if i % 4 == 0 else rng.choice(("h2h", "totals_2.5", "ah_-0.5"))
            role_a, role_b = ("over", "under") if "totals" in churn_mkt else ("home", "away")

            p1 = rng.choice((2.10, 1.95, 2, math.nan, math.inf, 0.5, Decimal("2.10"), True))
            p2 = rng.choice((2.05, 1.85, 3.0, math.nan, 1.0, Decimal("1.90"), False))
            e1 = rng.choice((now - 1.0, now, now + 10.0, now + 300.0))
            e2 = rng.choice((now - 1.0, now, now + 10.0, now + 300.0))
            if i % 7 == 0:
                u1 = u2 = math.nan
            else:
                u1 = rng.choice((now - 40.0, now - 30.0, now - 15.0, now))
                u2 = rng.choice((now - 40.0, now - 30.0, now - 15.0, now))
            sw = (i % 3 == 0)
            age = rng.choice((None, 0.0, 15.0, 30.0, 300.0))

            s1 = _make_snapshot_single(
                {churn_mkt: [(role_a, churn_book, p1, None, 0, "f1", "tr1", ("c1", 1, i % 5)),
                             (role_b, churn_book, p2, None, 1, "f1", "tr2", ("c1", 2, i % 5))]},
                deadline=now + rng.choice((5.0, 100.0)),
                revision=("c1", i),
                expiries=(e1, e2),
                updates=(u1, u2),
            )
            s2_mkt = "ah_+0.5" if (sw and churn_mkt == "ah_-0.5") else churn_mkt
            s2 = _make_snapshot_single(
                {s2_mkt: [(role_b if sw else role_a, "FortunaSK", 2.20, None, 0, "f2", "tr3", ("c2", 1, i % 3))]},
                deadline=now + 100.0,
                revision=("c2", i),
                expiries=(now + 100.0,),
                updates=(now - 5.0,),
            )
            ev_t = Event(f"sig_{i}", "soccer", "L", "A", "B", T0, markets=s1.join(s2, sw), members=[f"a{i}", f"b{i}"])
            local_memo = ArbMemo()
            with _native_enabled(True):
                sigs = local_memo.signatures([ev_t], now, age)
                self.assertIsNotNone(sigs)
                ref = signature(ev_t, now, age)
                self.assertEqual(sigs[0], ref, f"_NativeSigMap != signature on case {i} sw={sw} age={age}")
                self.assertFalse(sigs[0] != ref)
                # Confirm unchanged stable event still produces IDENTICAL digests after churn!
                if i % 200 == 199:
                    fresh_memo = ArbMemo()
                    sig_after = fresh_memo.signatures([ev_stable], now, 30.0)[0]
                    self.assertEqual(dict(sig_after), base_digests, "Process-stable interning drifted after churn!")
            checked += 1

        # Verify memo hit on stable event after 2,000 churned events
        with _native_enabled(True):
            # Re-wrap same data with new revision (heartbeat) -> must match base_digests and hit!
            re_a = stable_a.reconfirm(now + 700.0, ("st", 99), (now + 700.0,), (now + 1.0,))
            re_b = stable_b.reconfirm(now + 700.0, ("st", 100), (now + 700.0,), (now + 1.0,))
            ev_stable_re = Event("stable_intern", "tennis", "L", "A", "B", T0, markets=re_a.join(re_b, False), members=["sa", "sb"])
            hits_before = memo.sig_hits
            sig_re = memo.signatures([ev_stable_re], now + 1.0, 30.0)[0]
            self.assertEqual(dict(sig_re), base_digests)
            self.assertGreater(memo.sig_hits, hits_before)
            checked += 1

        # Verify intern_token determinism and distinctness across standard 3-tuples & exotic tokens
        self.assertEqual(_native_accel.intern_token(None), 0)
        tok_samples = [
            ("FortunaSK", 1, 1),
            ("FortunaSK", 1, 2),
            ("FortunaSK", 2, 1),
            ("TipsportSK", 1, 1),
            ("NikeSK", 0, 0),
            ("Stake", (1 << 24) - 1, (1 << 24) - 1),
            ("Stake", 1 << 25, 42),
            "raw-token-str",
            12345,
        ]
        tok_ids = [_native_accel.intern_token(t) for t in tok_samples]
        self.assertTrue(all(tid != 0 for tid in tok_ids))
        self.assertEqual(len(set(tok_ids)), len(tok_ids))
        for t, tid in zip(tok_samples, tok_ids):
            self.assertEqual(_native_accel.intern_token(t), tid)
        checked += len(tok_samples)

        calls_after = _native_accel.status()["calls"]["sig_batch"]
        self.assertGreater(calls_after - calls_before, 5000, "native sig_batch did not execute")
        self.assertGreaterEqual(checked, 5000)
        _record_category("cat5_sig_batch_and_sig_map", checked)

    # =========================================================================
    # Category 6: Fallback, ABI-mismatch, 100,000-Iteration Soak, & Build/ASan
    # =========================================================================

    def test_cat6a_modes_missing_lib_abi_mismatch_and_fallbacks(self) -> None:
        try:
            # 1. Modes: off / auto / on / unknown
            for off_val in ("off", "0", "false", "no", "OFF"):
                self.assertFalse(_native_accel.set_override(off_val))
                self.assertFalse(_native_accel.is_enabled())
                self.assertEqual(_native_accel.mode(), "off")

            for auto_val in ("auto", ""):
                self.assertTrue(_native_accel.set_override(auto_val))
                self.assertTrue(_native_accel.is_enabled())
                self.assertEqual(_native_accel.mode(), "auto")

            for on_val in ("on", "1", "true", "yes", "ON"):
                self.assertTrue(_native_accel.set_override(on_val))
                self.assertTrue(_native_accel.is_enabled())
                self.assertEqual(_native_accel.mode(), "on")

            # Unknown mode -> fail-safe to off
            self.assertFalse(_native_accel.set_override("totally_unknown_mode_xyz"))
            self.assertFalse(_native_accel.is_enabled())
            self.assertEqual(_native_accel.mode(), "off")
            self.assertIn("unknown", _native_accel.status()["error"])

            # 2. Missing SUREBET_NATIVE_LIB -> fail-closed to pure Python in both auto and on
            missing = "/nonexistent/path/to/lib_surebet_native_missing.dylib"
            for m in ("auto", "on"):
                self.assertFalse(_native_accel.set_override(m, missing))
                self.assertFalse(_native_accel.is_enabled())
                self.assertEqual(_native_accel.mode(), m)
                # Pure Python still computes exact results transparently
                p, s = arbitrage.calc_stakes([2.2, 2.73], 100.0)
                self.assertEqual(s, [55.38, 44.62])
                self.assertEqual(round(p, 2), 21.81)

            # 3. ABI-mismatch rejection (mocked surebet_native_abi_version() -> 999)
            self.assertTrue(_native_accel.set_override("on"))
            real_lib_path = _native_accel.status()["lib_path"]
            self.assertIsNotNone(real_lib_path)
            real_bind = _native_accel._bind_symbols

            def _bad_abi_bind(lib):
                syms = list(real_bind(lib))
                syms[0] = lambda: 999
                return tuple(syms)

            with mock.patch.object(_native_accel, "_bind_symbols", side_effect=_bad_abi_bind):
                self.assertFalse(_native_accel.set_override("on", real_lib_path))
                self.assertFalse(_native_accel.is_enabled())
                self.assertIn("ABI version mismatch", _native_accel.status()["error"] or "")

            # Restore real native library
            self.assertTrue(_native_accel.set_override("on"))
            self.assertEqual(_native_accel.status()["abi_version"], _native_accel.SUREBET_NATIVE_ABI_VERSION)
            self.assertEqual(_native_accel.status()["capabilities"], 0x0F)

            # 4. SB_OVERFLOW (-2) and SB_PANIC (-99) fallback counters across kernels
            _native_accel.reset_stats()
            with mock.patch.object(_native_accel, "_fn_calc_stakes", side_effect=lambda *a: _native_accel.SB_OVERFLOW):
                p, s = arbitrage.calc_stakes([2.2, 2.73], 100.0)
                self.assertEqual(s, [55.38, 44.62])
            st = _native_accel.status()
            self.assertEqual(st["fallbacks"]["calc_stakes"], 1)
            self.assertEqual(st["panics"], 0)

            with mock.patch.object(_native_accel, "_fn_calc_stakes", side_effect=lambda *a: _native_accel.SB_PANIC):
                p, s = arbitrage.calc_stakes([2.2, 2.73], 100.0)
                self.assertEqual(s, [55.38, 44.62])
            st = _native_accel.status()
            self.assertEqual(st["fallbacks"]["calc_stakes"], 2)
            self.assertEqual(st["panics"], 1)

            # Test alloc_solve_grid SB_OVERFLOW and SB_PANIC fallback
            with mock.patch.object(_native_accel, "_fn_alloc", side_effect=lambda *a: _native_accel.SB_OVERFLOW):
                res, err = al._solve_grid(
                    [Fraction(22, 10), Fraction(20, 10)], [10, 10], [100, 100], [200, 200],
                    350, 100, None, None, time.monotonic() + 30.0,
                )
                self.assertIsNone(err)
                self.assertIsNotNone(res)
            with mock.patch.object(_native_accel, "_fn_alloc", side_effect=lambda *a: _native_accel.SB_PANIC):
                res, err = al._solve_grid(
                    [Fraction(22, 10), Fraction(20, 10)], [10, 10], [100, 100], [200, 200],
                    350, 100, None, None, time.monotonic() + 30.0,
                )
                self.assertIsNone(err)
                self.assertIsNotNone(res)
            st = _native_accel.status()
            self.assertEqual(st["fallbacks"]["alloc_solve_grid"], 2)
            self.assertEqual(st["panics"], 2)

            # Test remaining 5 kernels on SB_PANIC -> transparent Python fallback + counter increment
            ev_fb = Event("fb", "soccer", "L", "A", "B", T0)
            ev_fb.add_quote("h2h", "home", Quote("FortunaSK", 3.3, updated=BASE_NOW))
            ev_fb.add_quote("h2h", "home", Quote("NikeSK", 3.1, updated=BASE_NOW))
            ev_fb.add_quote("h2h", "draw", Quote("TipsportSK", 3.4, updated=BASE_NOW))
            ev_fb.add_quote("h2h", "draw", Quote("Bet365", 3.2, updated=BASE_NOW))
            ev_fb.add_quote("h2h", "away", Quote("Pinnacle", 3.5, updated=BASE_NOW))
            ev_fb.add_quote("totals_1.5", "over", Quote("FortunaSK", 2.2, updated=BASE_NOW))
            ev_fb.add_quote("totals_2.5", "under", Quote("TipsportSK", 2.2, updated=BASE_NOW))
            ev_fb.add_quote("range", "2:2", Quote("NikeSK", 4.5, updated=BASE_NOW))
            ev_fb.add_quote("totals_1.5", "under", Quote("FortunaSK", 4.5, updated=BASE_NOW))
            ev_fb.add_quote("totals_2.5", "over", Quote("Pinnacle", 4.5, updated=BASE_NOW))
            ev_fb_snap = _event_to_snapshot(ev_fb)

            top_fb = Surebet(ev_fb, "h2h", 10.0, 100.0, [
                Leg("home", "FortunaSK", 3.3, 33.33),
                Leg("draw", "TipsportSK", 3.4, 33.33),
                Leg("away", "Pinnacle", 3.5, 33.34),
            ])
            with mock.patch.object(_native_accel, "_fn_alt", side_effect=lambda *a: _native_accel.SB_PANIC):
                self.assertIsNotNone(arbitrage.alternative(top_fb, 100.0, now=BASE_NOW))
            with mock.patch.object(_native_accel, "_fn_line_best", side_effect=lambda *a: _native_accel.SB_PANIC):
                fresh = arbitrage._fresh_view(ev_fb, None, BASE_NOW, None, None)
                filt = arbitrage._filt_view(fresh, set())
                self.assertIsNotNone(
                    arbitrage._line_best(ev_fb, arbitrage._line_dim("totals_1.5"), ["totals_1.5", "totals_2.5"],
                                         filt, 100.0, 0.0, math.inf, 0, arbitrage.book_family)
                )
            with mock.patch.object(_native_accel, "_fn_axis_chain", side_effect=lambda *a: _native_accel.SB_PANIC):
                self.assertTrue(arbitrage.find_surebets([ev_fb], 100.0, 0.0, math.inf, now=BASE_NOW))
            with mock.patch.object(_native_accel, "_fn_market_batch", side_effect=lambda *a: _native_accel.SB_PANIC):
                self.assertTrue(arbitrage.find_surebets([ev_fb], 100.0, 0.0, math.inf, now=BASE_NOW))
            with mock.patch.object(_native_accel, "_fn_sig_batch", side_effect=lambda *a: _native_accel.SB_PANIC):
                m_fb = ArbMemo()
                sigs = m_fb.signatures([ev_fb_snap], BASE_NOW, None)
                self.assertEqual(sigs, [signature(ev_fb_snap, BASE_NOW, None)])

            st = _native_accel.status()
            for k in ("find_alternative", "line_best", "axis_chain", "market_batch", "sig_batch"):
                self.assertGreaterEqual(st["fallbacks"][k], 1, f"missing fallback counter for {k}")
            self.assertGreaterEqual(st["panics"], 7)

            # 5. Subprocess real env startup parity (SUREBET_NATIVE_ACCEL=off vs on)
            probe = (
                "from surebet import _native_accel, arbitrage; "
                "p, s = arbitrage.calc_stakes([2.2, 2.73], 100.0, 1.0); "
                "st = _native_accel.status(); "
                "print(st['enabled'], st['mode'], st['total_calls'], round(p, 6), [float(x) for x in s])"
            )
            env_off = {**os.environ, "SUREBET_NATIVE_ACCEL": "off", "PYTHONDONTWRITEBYTECODE": "1"}
            env_on = {**os.environ, "SUREBET_NATIVE_ACCEL": "on", "PYTHONDONTWRITEBYTECODE": "1"}
            out_off = subprocess.check_output(
                [sys.executable, "-B", "-c", probe], cwd=str(REPO_ROOT), env=env_off, text=True
            ).strip()
            out_on = subprocess.check_output(
                [sys.executable, "-B", "-c", probe], cwd=str(REPO_ROOT), env=env_on, text=True
            ).strip()
            self.assertTrue(out_off.startswith("False off 0 "), out_off)
            self.assertTrue(out_on.startswith("True on 1 "), out_on)
            self.assertEqual(out_off.split(" ", 3)[3], out_on.split(" ", 3)[3])
        finally:
            _native_accel.set_override("on")
            _native_accel.reset_stats()

    def test_cat6b_soak_100k_iterations_zero_leak(self) -> None:
        """100,000-iteration continuous soak across ALL 7 native kernels verifying bounded RSS & 0 panics."""
        self.assertTrue(_native_accel.set_override("on"))
        _native_accel.reset_stats()

        # Pre-built inputs for all 7 native kernels
        # 1. alloc_solve_grid
        a_num, a_den, a_stp = [22, 20], [10, 10], [10, 10]
        a_mn, a_mx = [100, 100], [400, 400]
        # 2. calc_stakes (positive 3-way arb: 1/2.8 + 1/3.2 + 1/3.6 < 1.0)
        cs_prices = [2.80, 3.20, 3.60]
        # 3. find_alternative
        alt_offs = [0, 3, 6]
        alt_pr = [2.30, 2.15, 2.05, 2.25, 2.10, 2.01]
        alt_fam = [1, 2, 3, 2, 3, 1]
        alt_top = [0, 0]
        # 4. line_best
        lb_lo = array.array("i", [2, 3, 4])
        lb_hi = array.array("i", [1, 2, 3])
        lb_tu = array.array("d", [2.30, 2.15, 2.80])
        lb_td = array.array("d", [2.90, 2.20, 2.25])
        lb_uo = array.array("I", [0, 2, 4, 6])
        lb_up = array.array("d", [2.30, 2.05, 2.15, 1.95, 2.80, 2.50])
        lb_uf = array.array("I", [1, 2, 1, 2, 1, 2])
        lb_do = array.array("I", [0, 2, 4, 6])
        lb_dp = array.array("d", [2.90, 2.60, 2.20, 2.00, 2.25, 2.10])
        lb_df = array.array("I", [2, 1, 2, 1, 2, 1])
        # 5. axis_chain
        ax_lo = [0, 2, 3]
        ax_hi = [1, 2, _native_accel.SB_POS_INF]
        ax_pr = [3.4, 3.5, 3.6]
        ax_fam = [1, 2, 3]
        ax_oid = [1, 2, 3]
        # 6. market_batch
        mb_mo = array.array("I", [0, 2, 5])
        mb_oq = array.array("I", [0, 2, 4, 6, 8, 10])
        mb_pr = array.array("d", [2.20, 2.05, 2.15, 1.95, 3.30, 3.10, 3.40, 3.00, 3.50, 3.20])
        mb_fam = array.array("I", [1, 2, 2, 1, 1, 2, 2, 3, 3, 1])
        # 7. sig_batch
        sg_mo = array.array("I", [0, 2])
        sg_mid = array.array("Q", [1])
        sg_oq = array.array("I", [0, 2, 4])
        sg_oid = array.array("I", [1, 2])
        sg_bid = array.array("I", [1, 2, 1, 2])
        sg_pr = array.array("d", [2.20, 2.05, 2.15, 1.95])
        sg_tok = array.array("Q", [1, 2, 1, 2])

        def _step(it: int) -> None:
            k = it % 7
            if k == 0:
                rc, stakes, z, _, _ = _native_accel.alloc_solve_grid(
                    2, a_num, a_den, a_stp, a_mn, a_mx, 600, 100, 0, 0, 0, None, 100000, 0, 0, 0, 0
                )
                assert rc == _native_accel.SB_OK and stakes is not None and z > 0
            elif k == 1:
                res = _native_accel.calc_stakes_native(cs_prices, 100.0, 1.0)
                assert res is not None and res[0] > 0
            elif k == 2:
                rc, idxs, prof, _ = _native_accel.find_alternative_native(
                    2, alt_offs, alt_pr, alt_fam, alt_top, 0, 100.0, 0.0, 0.0, math.inf
                )
                assert rc == _native_accel.SB_OK and idxs is not None and prof > 0
            elif k == 3:
                rc, hit = _native_accel.line_best_native(
                    lb_lo, lb_hi, lb_tu, lb_td,
                    lb_uo, lb_up, lb_uf, None,
                    lb_do, lb_dp, lb_df, None,
                    100.0, 0.0, 0.0, math.inf,
                )
                assert rc == _native_accel.SB_OK and hit is not None
            elif k == 4:
                rc, hit = _native_accel.axis_chain_native_small(
                    3, ax_lo, ax_hi, ax_pr, ax_fam, ax_oid,
                    max_legs=4, is_count=True, mixed=True, compute_stakes=True,
                    total_stake=100.0, round_to=0.0, min_profit=0.0, max_profit=math.inf,
                )
                assert rc == _native_accel.SB_OK and hit is not None
            elif k == 5:
                rc, hits = _native_accel.market_batch_native(
                    BASE_NOW, None, 100.0, 0.0, 0.0, math.inf,
                    mb_mo, None, mb_oq, mb_pr, None, None, None, None, mb_fam, None, None,
                )
                assert rc == _native_accel.SB_OK and hits is not None and len(hits) == 2
            else:
                res = _native_accel.sig_batch_native(
                    BASE_NOW, None, sg_mo, sg_mid, sg_oq, sg_oid, sg_bid, sg_pr,
                    None, None, None, None, sg_tok,
                )
                assert res is not None and len(res[0]) == 16

        # Warmup to stabilize CPython/malloc arenas before baseline RSS measurement
        for w in range(2100):
            _step(w)
        gc.collect()
        _native_accel.reset_stats()

        rss_start = _rss_mib()
        t0 = time.monotonic()
        rss_mid = rss_start
        total_iters = 100_000
        for it in range(total_iters):
            _step(it)
            if it == 49_999:
                gc.collect()
                rss_mid = _rss_mib()
        gc.collect()
        rss_end = _rss_mib()
        elapsed = time.monotonic() - t0

        st = _native_accel.status()
        SOAK_METRICS.update({
            "iterations": total_iters,
            "elapsed_sec": round(elapsed, 3),
            "rss_start_mib": round(rss_start, 2),
            "rss_mid_mib": round(rss_mid, 2),
            "rss_end_mib": round(rss_end, 2),
            "rss_delta_mib": round(rss_end - rss_start, 2),
            "panics": st["panics"],
            "total_calls": st["total_calls"],
        })

        self.assertEqual(st["panics"], 0, f"Unexpected panics during soak: {st}")
        self.assertEqual(st["total_fallbacks"], 0, f"Unexpected fallbacks during soak: {st}")
        self.assertEqual(st["total_calls"], total_iters)
        for k, cnt in st["calls"].items():
            self.assertGreaterEqual(cnt, 14_000, f"Kernel {k} under-exercised in soak: {cnt}")
        # Zero-leak assertion: RSS growth over 100,000 native calls must stay tightly bounded
        self.assertLess(
            rss_end - rss_start,
            16.0,
            f"Possible memory leak in 100k soak: start={rss_start:.2f} MiB mid={rss_mid:.2f} MiB end={rss_end:.2f} MiB",
        )

    def test_cat6c_build_native_rust_tests_and_asan(self) -> None:
        """Verify ./tools/build_native.sh --test and --asan succeed cleanly."""
        script = REPO_ROOT / "tools" / "build_native.sh"
        self.assertTrue(script.is_file(), f"Missing {script}")
        if shutil.which("rustc") is None:
            self.skipTest("rustc not installed on host")

        res_test = subprocess.run(
            [str(script), "--test"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(
            res_test.returncode,
            0,
            f"build_native.sh --test failed:\nSTDOUT:\n{res_test.stdout}\nSTDERR:\n{res_test.stderr}",
        )
        self.assertIn("test result: ok.", res_test.stdout)

        if shutil.which("cc") is None:
            self.skipTest("C11 compiler (cc) not installed on host")

        res_asan = subprocess.run(
            [str(script), "--asan"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=180,
        )
        self.assertEqual(
            res_asan.returncode,
            0,
            f"build_native.sh --asan failed:\nSTDOUT:\n{res_asan.stdout}\nSTDERR:\n{res_asan.stderr}",
        )
        self.assertIn("ffi_asan_harness: ALL CHECKS PASSED", res_asan.stdout)


    # ------------------------------------------------------------------
    # Category 7: Lean BUG-01..03 adversarial vectors + R17 compact-row SnapshotMarkets parity
    # ------------------------------------------------------------------

    def test_cat7_lean_vectors_and_r17_compact_rows(self) -> None:
        """Lean (BUG-01/02/03) cliffs and R17 `lab-neon` compact 5-tuple rows, `join_many`, nested
        joins, swapped members, `_SnapRef` resolution and stale-draw semantics: native `on` must be
        bit-identical to the pure-Python `off` reference (which is the Lean-verified spec)."""
        self.assertTrue(_native_accel.is_enabled())
        cases = 0

        # --- 7A: BUG-01 calc_stakes cliffs with exact Fraction(str(.)) sign oracle ---
        cliff_vectors = [
            ([13.5, 1.08], 1.89, 0), ([13.5, 1.08], 1.89, 1.0), ([2.25, 1.80], 3.69, 0),
            ([2.0002, 2.0002], 100.01, 0), ([2.0002, 2.0002], 100.01, 0.01), ([111.0, 2.22, 1.85], 1.11, 0),
            ([1.02, 51.0], 3.57, 0), ([1.05, 21.0], 1.89, 0), ([1.3, 4.333333333333333], 26.0, 0),
            ([2.5, 3.3333333333333335], 50.0, 1.0), ([2.5, 2.3333333333333335], 30.0, 1.0),
            ([1e308, 2.0], 100.0, 0), ([1.0000000000000002, 2.0], 1e12, 0),
            ([399_999_999_999_999.94, 133_333_333_333_333.3], 100.0, 0),
            ([7.000000000000001, 3.5000000000000004, 1.7500000000000002], 7.0, 0),
            ([10**20 + 1, 2], 100.0, 0), ([2, (1 << 53) + 1], 100.0, 0), ([3, 3, 3], 100, 1),
        ]
        rng = random.Random(SEED + 7)
        for _ in range(3000):
            n = rng.choice((2, 2, 3, 3, 4))
            prices = [round(rng.uniform(1.01, 15.0), rng.choice((2, 3, 4))) for _ in range(n)]
            cliff_vectors.append((prices, round(rng.uniform(0.05, 5000.0), 2), rng.choice((0, 0, 1.0, 0.5, 0.1, 5.0))))

        def _calc(prices, total, rt):
            try:
                return arbitrage.calc_stakes(list(prices), total, rt), None
            except (ValueError, OverflowError) as exc:
                return None, type(exc)

        for prices, total, rt in cliff_vectors:
            with _native_enabled(True):
                r_on, e_on = _calc(prices, total, rt)
            with _native_enabled(False):
                r_off, e_off = _calc(prices, total, rt)
            self.assertEqual(e_on, e_off, (prices, total, rt))
            cases += 1
            if r_off is None:
                continue
            (p_on, s_on), (p_off, s_off) = r_on, r_off
            self.assertTrue(_f64_bit_equal(p_on, p_off), (prices, total, rt, p_on, p_off))
            self.assertEqual(s_on, s_off, (prices, total, rt))
            f_st = [Fraction(str(s)) for s in s_off]
            f_net = min(s * Fraction(str(p)) for s, p in zip(f_st, prices)) - sum(f_st)
            self.assertEqual((p_on > 0) - (p_on < 0), (f_net > 0) - (f_net < 0), (prices, total, rt, p_on, f_net))
            if f_net == 0:
                self.assertEqual(_f64_bits(p_on), 0, f"break-even must be +0.0: {prices} {total} {rt}")

        with _native_enabled(True):
            self.assertEqual(arbitrage.calc_stakes([2.5, 3.3333333333333335], 50.0, 1.0)[1], [29.0, 21.0])
            self.assertLess(arbitrage.calc_stakes([1.3, 4.333333333333333], 26.0)[0], 0.0)
            _native_accel.reset_stats()
            arbitrage.calc_stakes([10**20 + 1, 2], 100.0)
            self.assertEqual(_native_accel.status()["calls"]["calc_stakes"], 0, "int > 2^53 must stay in Python")

        # --- shared builders ---
        def q(book, price, *, upd=BASE_NOW, exp=BASE_NOW + 600.0):
            return Quote(book, price, link=f"https://{book}/l", updated=upd, ref=f"fx-{book}", expires=exp,
                         trace=f"{book}|m|o", continuity=(f"st-{book}", 1, 1))

        def ev_of(eid, sport, markets):
            e = Event(eid, sport, "L", f"H{eid}", f"A{eid}", T0)
            for m, outs in markets.items():
                for o, qs in outs.items():
                    for qq in qs:
                        e.add_quote(m, o, qq)
            return e

        def both(fn):
            with _native_enabled(True):
                a = fn()
            with _native_enabled(False):
                b = fn()
            return a, b

        # --- 7B: alternative forward break-even (must be None) and reverse cliff (must be found) ---
        fwd = ev_of("alt-fwd", "tennis", {"h2h": {"home": [q("FortunaSK", 14.0), q("NikeSK", 13.5)],
                                                   "away": [q("TiposSK", 1.08)]}})
        top = Surebet(fwd, "h2h", 0.0, 1.89, [
            Leg("home", "FortunaSK", 14.0, 0.13, quote=fwd.markets["h2h"]["home"][0]),
            Leg("away", "TiposSK", 1.08, 1.76, quote=fwd.markets["h2h"]["away"][0])])
        a_on, a_off = both(lambda: arbitrage.alternative(top, 1.89, now=BASE_NOW))
        self.assertIsNone(a_off)
        self.assertEqual(_surebet_tuple(a_on), _surebet_tuple(a_off))
        rev = ev_of("alt-rev", "soccer", {"h2h": {
            "home": [q("FortunaSK", 7.5), q("NikeSK", 7.000000000000001)],
            "draw": [q("TiposSK", 3.5000000000000004)], "away": [q("Stake", 1.7500000000000002)]}})
        top3 = Surebet(rev, "h2h", 1.0, 7.0, [
            Leg("home", "FortunaSK", 7.5, 1.0, quote=rev.markets["h2h"]["home"][0]),
            Leg("draw", "TiposSK", 3.5000000000000004, 2.0, quote=rev.markets["h2h"]["draw"][0]),
            Leg("away", "Stake", 1.7500000000000002, 4.0, quote=rev.markets["h2h"]["away"][0])])
        a_on, a_off = both(lambda: arbitrage.alternative(top3, 7.0, now=BASE_NOW))
        self.assertEqual(_surebet_tuple(a_on), _surebet_tuple(a_off))
        cases += 2

        # --- 7C: find_surebets break-even rejection (dict + SnapshotMarkets) ---
        be = ev_of("be", "tennis", {"h2h": {"home": [q("FortunaSK", 2.25)], "away": [q("NikeSK", 1.80)]}})
        for e in (be, _event_to_snapshot(be), _event_to_snapshot(be, swap_second=True)):
            r_on, r_off = both(lambda: arbitrage.find_surebets([e], 3.69, 1e-15, now=BASE_NOW))
            self.assertEqual(r_off, [])
            self.assertEqual(_surebets_list(r_on), _surebets_list(r_off))
            cases += 1

        # --- 7D: find_split BUG-03 round_to pre-filter vectors ---
        for prices, total, rt, main_min in (([1.88, 6.64, 4.48], 1.0, 0.1, 7.64), ([1.73, 7.51, 5.23], 4.13, 0.1, 10.38),
                                            ([4.13, 6.16, 1.69], 100.0, 1.0, 0.355)):
            e = ev_of(f"fs-{main_min}", "soccer", {"h2h": {o: [q(b, p)] for o, b, p in zip(
                ("home", "draw", "away"), ("FortunaSK", "NikeSK", "TiposSK"), prices)}})
            for ee in (e, _event_to_snapshot(e)):
                (m_on, n_on), (m_off, n_off) = both(
                    lambda: arbitrage.find_split([ee], total, main_min, -5.0, round_to=rt, now=BASE_NOW))
                self.assertEqual(_surebets_list(m_on), _surebets_list(m_off), (prices, total, rt, main_min))
                self.assertEqual(_surebets_list(n_on), _surebets_list(n_off))
                cases += 1

        # --- 7E: R17 compact 5-tuple rows + join_many + nested + swapped + stale draws (differential fuzz) ---
        from .markets import swapped_key, swapped_outcome
        markets_by_sport = {
            "soccer": {"h2h": ("home", "draw", "away"), "dc": ("1X", "X2", "12"), "dnb": ("home", "away"),
                       "totals_1.5": ("over", "under"), "totals_2.5": ("over", "under"), "totals_3.5": ("over", "under"),
                       "ah_-0.5": ("home", "away"), "ah_+0.5": ("home", "away"), "btts": ("yes", "no"),
                       "h2h_regtime": ("home", "draw", "away")},
            "icehockey": {"h2h": ("home", "away"), "dc": ("1X", "X2", "12"), "h2h_regtime": ("home", "draw", "away"),
                          "totals_4.5": ("over", "under"), "totals_5.5": ("over", "under")},
            "handball": {"h2h": ("home", "draw", "away"), "totals_50.5": ("over", "under"),
                         "totals_51.5": ("over", "under"), "ah_-1.5": ("home", "away")},
            "tennis": {"h2h": ("home", "away"), "totals_22.5": ("over", "under"), "ah_-2.5": ("home", "away")},
        }
        books = ("FortunaSK", "NikeSK", "TiposSK", "SYNOTtip", "Stake", "TipsportSK")

        def compact_member(book, idx, sport, swap, stale_p):
            data: dict[str, list] = {}
            exps = [BASE_NOW + 600.0, BASE_NOW - 5.0]
            upds = [BASE_NOW - 2.0, BASE_NOW - 400.0, math.nan]
            for m, outs in markets_by_sport[sport].items():
                if rng.random() < 0.2:
                    continue
                k = len(outs)
                margin = rng.uniform(-0.07, 0.06)
                probs = [rng.uniform(0.2, 1.0) for _ in range(k)]
                s = sum(probs)
                rows = []
                for o, pr in zip(outs, probs):
                    if rng.random() < 0.05:
                        continue
                    price = round(1.0 / (pr / s * (1.0 + margin)), rng.choice((2, 3)))
                    if rng.random() < 0.02:
                        price = rng.choice((1.0, 0.5, math.inf, math.nan))
                    slot = 0 if rng.random() > stale_p else rng.choice((1, 2, 3, 4))
                    rows.append((o, price, slot, f"m{idx}{m}", f"s{idx}{o}"))
                if swap:
                    m2 = swapped_key(m)
                    rows = [(swapped_outcome(m, r[0]), *r[1:]) for r in rows]
                else:
                    m2 = m
                data[m2] = rows
            slot_exp = (exps[0], exps[0], exps[0], exps[1], exps[0])
            slot_upd = (upds[0], upds[1], upds[2], upds[0], upds[0])
            token = (f"st-{book}", rng.randint(0, 3), idx)
            meta = (book, f"https://{book}/fx{idx}", f"fx{idx}", "prematch", token)
            return SnapshotMarkets.native(data, BASE_NOW + 900.0, (book, "prematch", f"fx{idx}", token, idx),
                                          slot_exp, slot_upd, meta=meta)

        def legacy_member(book, idx, sport, swap, stale_p):
            cm = compact_member(book, idx, sport, swap, stale_p)
            data = {m: [(r[0], book, r[1], f"https://{book}/l", r[2], f"fx{idx}", f"{book}|{r[3]}|{r[4]}",
                         cm._meta[4]) for r in rows] for m, rows in cm._data.items()}
            return SnapshotMarkets.native(data, BASE_NOW + 900.0, cm.revision[1], cm._slot_expiries, cm._slot_updates)

        n_events = 0
        for it in range(260):
            sport = rng.choice(tuple(markets_by_sport))
            chosen = rng.sample(books, rng.randint(2, 5))
            stale_p = rng.choice((0.0, 0.1, 0.4, 0.9))
            members = []
            for j, b in enumerate(chosen):
                maker = compact_member if rng.random() < 0.8 else legacy_member
                swap = j > 0 and rng.random() < 0.25
                members.append((maker(b, it * 10 + j, sport, swap, stale_p), swap))
            base = members[0][0]
            style = rng.choice(("join", "join_many", "nested"))
            if style == "join":
                mk = base
                for sn, sw in members[1:]:
                    mk = mk.join(sn, sw)
            elif style == "join_many":
                mk = base.join_many(members[1:])
            else:
                mid = len(members) // 2 or 1
                left = base.join_many(members[1:mid]) if mid > 1 else base
                right = members[mid][0].join_many(members[mid + 1:]) if mid + 1 < len(members) else members[mid][0]
                mk = left.join(right, members[mid][1])
            e = Event(f"cr{it}", sport, "L", f"H{it}", f"A{it}", T0, markets=mk, members=[f"m{it}"])
            n_events += 1
            for max_age in (None, 30.0):
                for rt in (0, 1.0):
                    r_on, r_off = both(lambda: arbitrage.find_surebets([e], 100.0, -3.0, max_age_sec=max_age,
                                                                       round_to=rt, now=BASE_NOW))
                    self.assertEqual(_surebets_list(r_on), _surebets_list(r_off), (it, style, max_age, rt))
                    for sb in r_on:
                        _verify_leg_quote_identity(e, sb)
                    cases += 1
                    for sb in r_off[:3]:
                        a_on, a_off = both(lambda: arbitrage.alternative(sb, 100.0, max_age, rt, now=BASE_NOW,
                                                                         min_profit=-3.0))
                        self.assertEqual(_surebet_tuple(a_on), _surebet_tuple(a_off), (it, sb.market))
                        if a_on is not None:
                            _verify_leg_quote_identity(e, a_on)
                        cases += 1
                (m_on, n_on), (m_off, n_off) = both(lambda: arbitrage.find_split(
                    [e], 100.0, 1.0, -3.0, max_age_sec=max_age, round_to=1.0, now=BASE_NOW))
                self.assertEqual(_surebets_list(m_on), _surebets_list(m_off), (it, style, max_age))
                self.assertEqual(_surebets_list(n_on), _surebets_list(n_off), (it, style, max_age))
                cases += 1

        # ArbMemo (native signatures + batched market units) over compact groups, cold + warm + mutation
        evs = []
        for it in range(40):
            sport = rng.choice(tuple(markets_by_sport))
            chosen = rng.sample(books, 3)
            mems = [(compact_member(b, 5000 + it * 10 + j, sport, j == 2 and it % 3 == 0, 0.1), j == 2 and it % 3 == 0)
                    for j, b in enumerate(chosen)]
            evs.append(Event(f"memo{it}", sport, "L", f"H{it}", f"A{it}", T0,
                             markets=mems[0][0].join_many(mems[1:]), members=[f"mm{it}"]))
        for flag in (True, False):
            with _native_enabled(flag):
                memo = ArbMemo()
                for rnd in range(3):
                    cur = evs if rnd < 2 else [
                        Event(e.id, e.sport, e.league, e.home, e.away, e.start, members=list(e.members),
                              markets=e.markets._parts[0][0].join_many(e.markets._parts[1:][::-1]))
                        if i % 4 == 0 else e for i, e in enumerate(evs)]
                    sigs = memo.signatures(cur, BASE_NOW, 30.0)
                    got = memo.find_surebets(cur, 100.0, -3.0, max_age_sec=30.0, now=BASE_NOW, sigs=sigs)
                    ref = arbitrage.find_surebets(cur, 100.0, -3.0, max_age_sec=30.0, now=BASE_NOW)
                    self.assertEqual(_surebets_list(got), _surebets_list(ref), (flag, rnd))
                    memo.sweep()
                    cases += 1
                self.assertEqual(memo.failures, 0)
                self.assertEqual(memo.mismatches, 0)

        # --- 7F: R17 stale-draw semantics (outcome present in _raw_fresh only with a fresh quote) ---
        def cm(book, idx, data, slots_exp, slots_upd, token=None, swap=False):
            if swap:
                data = {swapped_key(m): [(swapped_outcome(m, r[0]), *r[1:]) for r in rows] for m, rows in data.items()}
            tok = token if token is not None else (f"st-{book}", 0, idx)
            return SnapshotMarkets.native(data, BASE_NOW + 900.0, (book, "prematch", f"fx{idx}", tok, idx),
                                          slots_exp, slots_upd, meta=(book, f"u{idx}", f"fx{idx}", "prematch", tok))
        ok_exp, dead_exp = BASE_NOW + 600.0, BASE_NOW - 1.0
        for sport, market, extra in (("handball", "h2h", {}), ("tennis", "h2h", {}), ("basketball", "h2h", {}),
                                     ("icehockey", "h2h", {"dc": [("1X", 1.30, 0, "d", "a"), ("X2", 2.90, 0, "d", "b"),
                                                                  ("12", 1.20, 0, "d", "c")]})):
            for draw_slot, max_age in ((1, None), (2, 30.0), (3, 30.0), (0, None)):
                a_rows = {market: [("home", 2.30, 0, "m", "h"), ("draw", 7.5, draw_slot, "m", "d"), ("away", 1.80, 0, "m", "a")]}
                b_rows = {market: [("home", 2.00, 0, "m", "h"), ("draw", 8.0, draw_slot, "m", "d"), ("away", 2.05, 0, "m", "a")],
                          **extra}
                exps = (ok_exp, dead_exp, ok_exp, ok_exp)
                upds = (BASE_NOW - 1.0, BASE_NOW - 1.0, BASE_NOW - 500.0, math.nan)
                for swap in (False, True):
                    mk = cm("FortunaSK", 1, a_rows, exps, upds).join(cm("NikeSK", 2, b_rows, exps, upds, swap=swap), swap)
                    e = Event(f"sd-{sport}-{draw_slot}-{swap}", sport, "L", "H", "A", T0, markets=mk, members=["sd"])
                    r_on, r_off = both(lambda: arbitrage.find_surebets([e], 100.0, -50.0, max_age_sec=max_age, now=BASE_NOW))
                    self.assertEqual(_surebets_list(r_on), _surebets_list(r_off), (sport, draw_slot, max_age, swap))
                    self.assertTrue(r_off, (sport, draw_slot, max_age, swap))
                    for flag in (True, False):
                        with _native_enabled(flag):
                            memo = ArbMemo()
                            sigs = memo.signatures([e], BASE_NOW, max_age)
                            got = memo.find_surebets([e], 100.0, -50.0, max_age_sec=max_age, now=BASE_NOW, sigs=sigs)
                        self.assertEqual(_surebets_list(got), _surebets_list(r_off), (sport, draw_slot, flag))
                    cases += 3

        # --- 7F2: stale-draw + inv_cut cliff: 3-way raw ceiling must still gate before the 2-way search ---
        q3 = arbitrage._quick_profit([2.30, 8.0, 2.05])
        for mp in (q3 - 1e-9, q3 + 1e-9, q3 + 5e-4, -4.542079, -100.0, -99.0, -98.99):
            for swap in (False, True):
                ra = {"h2h": [("home", 2.30, 0, "m", "h"), ("away", 1.95, 0, "m", "a")]}
                rb = {"h2h": [("home", 2.10, 0, "m", "h"), ("draw", 8.0, 1, "m", "d"), ("away", 2.05, 0, "m", "a")]}
                exps = (ok_exp, dead_exp)
                upds = (BASE_NOW - 1.0, BASE_NOW - 1.0)
                mk = cm("FortunaSK", 21, ra, exps, upds).join(cm("NikeSK", 22, rb, exps, upds, swap=swap), swap)
                e = Event(f"cliff-{mp}-{swap}", "handball", "L", "H", "A", T0, markets=mk, members=["cl"])
                for rt in (0, 1.0):
                    r_on, r_off = both(lambda: arbitrage.find_surebets([e], 100.0, mp, round_to=rt, now=BASE_NOW))
                    self.assertEqual(_surebets_list(r_on), _surebets_list(r_off), (mp, swap, rt))
                    cases += 1

        # --- 7G: native digest diff-skip never reuses a stale digest (token-only and price changes) ---
        base_rows = {"h2h": [("home", 2.1, 0, "m", "h"), ("away", 2.0, 0, "m", "a")],
                     "totals_2.5": [("over", 1.9, 0, "t", "o"), ("under", 2.05, 0, "t", "u")]}
        exps1, upds1 = (BASE_NOW + 600.0,), (BASE_NOW - 1.0,)
        a1 = cm("FortunaSK", 11, base_rows, exps1, upds1)
        b1 = cm("NikeSK", 12, base_rows, exps1, upds1)
        variants = [
            cm("NikeSK", 13, base_rows, exps1, upds1, token=("st-NikeSK", 7, 13)),          # token-only change
            cm("NikeSK", 14, {**base_rows, "h2h": [("home", 2.2, 0, "m", "h"), ("away", 2.0, 0, "m", "a")]},
               exps1, upds1),                                                                 # one price change
            cm("SYNOTtip", 15, base_rows, exps1, upds1),                                      # book-only change
        ]
        with _native_enabled(True):
            for v in variants:
                memo = ArbMemo()
                e1 = Event("dig", "tennis", "L", "H", "A", T0, markets=a1.join(b1, False), members=["dg"])
                memo.signatures([e1], BASE_NOW, None)
                e2 = Event("dig", "tennis", "L", "H", "A", T0, markets=a1.join(v, False), members=["dg"])
                warm = memo.signatures([e2], BASE_NOW, None)[0]
                cold = incremental._native_sig_map(e2.markets, BASE_NOW, None)
                self.assertIsNotNone(cold)
                self.assertIs(type(warm), incremental._NativeSigMap)
                self.assertTrue(dict.__eq__(warm, cold[0]), f"stale digest reused for variant {v._meta}")
                self.assertEqual(warm, incremental.signature(e2, BASE_NOW, None))
                cases += 1

        # --- 7H: R19 in-place ArbMemo.sweep(), all_fresh_upd digest bijection, and axis_chain bounds ---
        with _native_enabled(True):
            # Exact digest equality between all_fresh_upd fast path and mixed-age path on unchanged market
            r_all_fresh = {"h2h": [("home", 2.15, 0, "m", "h"), ("away", 1.95, 0, "m", "a")],
                           "totals_2.5": [("over", 1.9, 0, "t", "o"), ("under", 2.05, 0, "t", "u")]}
            r_mixed_age = {"h2h": [("home", 2.15, 0, "m", "h"), ("away", 1.95, 0, "m", "a")],
                           "totals_2.5": [("over", 1.9, 1, "t", "o"), ("under", 2.05, 1, "t", "u")]}
            tok_f = ("st-FortunaSK", 1, 31)
            tok_n = ("st-NikeSK", 1, 32)
            s_af = cm("FortunaSK", 31, r_all_fresh, (BASE_NOW + 600.0,), (BASE_NOW - 2.0,), token=tok_f)
            s_af2 = cm("NikeSK", 32, r_all_fresh, (BASE_NOW + 600.0,), (BASE_NOW - 2.0,), token=tok_n)
            s_mx = cm("FortunaSK", 31, r_mixed_age, (BASE_NOW + 600.0, BASE_NOW + 600.0),
                      (BASE_NOW - 2.0, BASE_NOW - 500.0), token=tok_f)
            s_mx2 = cm("NikeSK", 32, r_all_fresh, (BASE_NOW + 600.0,), (BASE_NOW - 2.0,), token=tok_n)
            e_af = Event("af", "tennis", "L", "H", "A", T0, markets=s_af.join(s_af2, False), members=["af1", "af2"])
            e_mx = Event("mx", "tennis", "L", "H", "A", T0, markets=s_mx.join(s_mx2, False), members=["mx1", "mx2"])
            sig_af = incremental._native_sig_map(e_af.markets, BASE_NOW, 30.0)
            sig_mx = incremental._native_sig_map(e_mx.markets, BASE_NOW, 30.0)
            self.assertIsNotNone(sig_af)
            self.assertIsNotNone(sig_mx)
            self.assertEqual(sig_af[0]["h2h"], sig_mx[0]["h2h"])
            self.assertNotEqual(sig_af[0]["totals_2.5"], sig_mx[0]["totals_2.5"])
            self.assertEqual(sig_af[0], incremental.signature(e_af, BASE_NOW, 30.0))
            self.assertEqual(sig_mx[0], incremental.signature(e_mx, BASE_NOW, 30.0))
            cases += 2

            # In-place ArbMemo.sweep() keeps dict identity under <75% churn and shrinks below 25% of peak
            smemo = ArbMemo()
            evs_sw = [
                Event(f"sw-{i}", "tennis", "L", f"H{i}", f"A{i}", T0,
                      markets=cm("FortunaSK", 100 + i, r_all_fresh, (BASE_NOW + 600.0,), (BASE_NOW - 1.0,))
                      .join(cm("NikeSK", 200 + i, r_all_fresh, (BASE_NOW + 600.0,), (BASE_NOW - 1.0,)), False),
                      members=[f"f{i}", f"n{i}"])
                for i in range(10)
            ]
            smemo.find_surebets(evs_sw, 100.0, 0.5, max_age_sec=30.0, now=BASE_NOW)
            smemo.sweep()
            id_memo, id_sigs, id_ug, id_uv = id(smemo.memo), id(smemo.sigs), id(smemo._unit_gen), id(smemo._unit_val)
            # 10% churn (9/10 stay live) -> strictly in-place deletion, zero dict reallocation
            smemo.find_surebets(evs_sw[:9], 100.0, 0.5, max_age_sec=30.0, now=BASE_NOW)
            smemo.sweep()
            self.assertEqual((id(smemo.memo), id(smemo.sigs), id(smemo._unit_gen), id(smemo._unit_val)),
                             (id_memo, id_sigs, id_ug, id_uv))
            self.assertEqual(len(smemo.sigs), 9)
            self.assertEqual(smemo.size, sum(len(e[1]) for e in smemo.memo.values()) + len(smemo._unit_val))
            # >75% drop (1/10 live < 10 // 4 = 2) -> shrinks/rebuilds dict tables cleanly
            smemo.find_surebets(evs_sw[:1], 100.0, 0.5, max_age_sec=30.0, now=BASE_NOW)
            smemo.sweep()
            self.assertNotEqual(id(smemo.sigs), id_sigs)
            self.assertEqual(len(smemo.sigs), 1)
            self.assertEqual(smemo.size, sum(len(e[1]) for e in smemo.memo.values()) + len(smemo._unit_val))
            # Empty scan -> clears all tables and resets size to 0
            smemo.find_surebets([], 100.0, 0.5, max_age_sec=30.0, now=BASE_NOW)
            smemo.sweep()
            self.assertEqual((len(smemo.memo), len(smemo.sigs), len(smemo._unit_val), smemo.size), (0, 0, 0, 0))
            cases += 4

            # axis_chain_native_small & axis_chain_native bounds/type guards and family_ids=None parity
            for bad_n in (-1, True, False, _native_accel._U32_MAX + 1):
                rc_bn, hit_bn = _native_accel.axis_chain_native_small(
                    bad_n, [0, 1], [1, 2], [2.0, 2.0], None, [1, 2],
                    max_legs=4, is_count=True, mixed=False, compute_stakes=False,
                )
                self.assertEqual(rc_bn, _native_accel.SB_INVALID_ARG, bad_n)
                self.assertIsNone(hit_bn)
            rc_bad, hit_bad = _native_accel.axis_chain_native_small(
                3, [0, 1], [1, 2, 3], [2.0, 2.0, 2.0], None, [1, 2, 3],
                max_legs=4, is_count=True, mixed=False, compute_stakes=False,
            )
            self.assertEqual(rc_bad, _native_accel.SB_INVALID_ARG)
            self.assertIsNone(hit_bad)
            rc_an_none, hit_an_none = _native_accel.axis_chain_native(
                array.array("i", [0, 3]),
                array.array("i", [2, _native_accel.SB_POS_INF]),
                array.array("d", [2.1, 2.2]),
                None,
                array.array("I", [1, 2]),
                max_legs=4, is_count=True, mixed=False, compute_stakes=False,
            )
            self.assertEqual(rc_an_none, _native_accel.SB_INVALID_ARG)
            self.assertIsNone(hit_an_none)
            rc_an_short, hit_an_short = _native_accel.axis_chain_native(
                array.array("i", [0, 3]),
                array.array("i", [2, _native_accel.SB_POS_INF]),
                array.array("d", [2.1, 2.2]),
                array.array("I", [1]),
                array.array("I", [1, 2]),
                max_legs=4, is_count=True, mixed=False, compute_stakes=False,
            )
            self.assertEqual(rc_an_short, _native_accel.SB_INVALID_ARG)
            self.assertIsNone(hit_an_short)
            rc_none, hit_none = _native_accel.axis_chain_native_small(
                2, [0, 3], [2, _native_accel.SB_POS_INF], [2.1, 2.2], None, [1, 2],
                max_legs=4, is_count=True, mixed=False, compute_stakes=False,
            )
            rc_ones, hit_ones = _native_accel.axis_chain_native_small(
                2, [0, 3], [2, _native_accel.SB_POS_INF], [2.1, 2.2], [1, 1], [1, 2],
                max_legs=4, is_count=True, mixed=False, compute_stakes=False,
            )
            self.assertEqual((rc_none, hit_none), (rc_ones, hit_ones))
            cases += 8

        st = _native_accel.status()
        self.assertEqual(st["panics"], 0)
        self.assertGreater(n_events, 200)
        _record_category("cat7_lean_r17_compact", cases)

    # ------------------------------------------------------------------
    # Category 8: Hardening P0-1, P0-2, P0-3, P1-1, P1-2, P2-2
    # ------------------------------------------------------------------

    def test_cat8_hardening_p0_p1_p2(self) -> None:
        """Verify all AG-REVIEW hardening fixes (P0-1..P2-2) with zero regressions."""
        self.assertTrue(_native_accel.set_override("on"))
        cases = 0

        def _both(fn):
            with _native_enabled(True):
                a = fn()
            with _native_enabled(False):
                b = fn()
            return a, b

        # --- P0-1: _static_needed never diverges from required_outcomes across all families,
        #           including monkeypatched oddeven families & OT-sport sport-aware combo_outcomes ---
        sample_markets = (
            "h2h", "1h_h2h", "2h_h2h", "h2h_regtime", "q1_h2h", "p1_h2h", "set1_h2h",
            "dnb", "dc", "btts", "1h_btts", "rt_btts",
            "totals_0.5", "totals_2.5", "totals_2.0", "totals_2.25", "1h_totals_1.5",
            "home_totals_1.5", "away_totals_1.5", "pts_totals_141.5", "sets_totals_3.5",
            "ah_-0.5", "ah_+0.5", "ah_0.0", "ah_-0.25", "rt_ah_-1.5",
            "eh_-1.0", "eh_0.0", "eh_+1.0", "eh_-1.5",
            "range", "margin", "rt_margin", "pts_margin",
            "x:h2h&totals_2.5", "x:1h_h2h&h2h", "x:totals_2.5&btts", "x:h2h&totals_0.5",
            "x:2h_h2h&2h_btts", "unknown_future_mkt",
        )
        for sport in ("soccer", "icehockey", "basketball", "tennis", "handball", "volleyball", "tabletennis"):
            for m in sample_markets:
                mode, needed = arbitrage._static_needed(sport, m)
                if m == "dnb":
                    self.assertEqual((mode, needed), (0, None), (sport, m))
                elif sport == "soccer" and m in ("h2h", "1h_h2h"):
                    self.assertEqual((mode, needed), (1, ("home", "draw", "away")), (sport, m))
                else:
                    mk = arbitrage.parse(m)
                    if mk.family == "h2h" and mk.period not in arbitrage._LEVEL:
                        self.assertEqual((mode, needed), (2, None), (sport, m))
                        self.assertEqual(arbitrage.required_outcomes(m, {}, sport=sport), ("home", "away"))
                        self.assertEqual(arbitrage.required_outcomes(m, {"draw": []}, sport=sport), ("home", "draw", "away"))
                    else:
                        ref = arbitrage.required_outcomes(m, {}, sport=sport)
                        if ref is None:
                            self.assertEqual((mode, needed), (0, None), (sport, m))
                        else:
                            self.assertEqual((mode, needed), (1, ref), (sport, m))
                cases += 1

        # Monkeypatched AG-MARKETS oddeven families (without manual cache_clear!)
        orig_ro = arbitrage.required_outcomes
        oddeven_keys = ("oddeven", "1h_oddeven", "corners_oddeven", "pts_oddeven")

        def _ro_with_oddeven(market: str, outcomes, sport: str | None = None):
            if market in oddeven_keys:
                return ("odd", "even")
            return orig_ro(market, outcomes, sport=sport)

        with mock.patch.object(arbitrage, "required_outcomes", side_effect=_ro_with_oddeven):
            for om in oddeven_keys:
                self.assertEqual(arbitrage._static_needed("soccer", om), (1, ("odd", "even")))
                ev_oe = Event(f"oe_{om}", "soccer", "L", "Home", "Away", T0)
                ev_oe.add_quote(om, "odd", Quote("FortunaSK", 2.25, updated=BASE_NOW))
                ev_oe.add_quote(om, "even", Quote("NikeSK", 2.25, updated=BASE_NOW))
                for e_cur in (ev_oe, _event_to_snapshot(ev_oe)):
                    r_on, r_off = _both(lambda: arbitrage.find_surebets([e_cur], 100.0, 1.0, now=BASE_NOW))
                    self.assertEqual(len(r_off), 1, (om, r_off))
                    self.assertEqual(r_off[0].market, om)
                    self.assertEqual(_surebets_list(r_on), _surebets_list(r_off), om)
                    cases += 1

        # Monkeypatched sport-aware combo_outcomes (OT-sport icehockey x:h2h&totals_0.5)
        seen_combo_sports: list[tuple[str, str | None]] = []
        orig_co = arbitrage.combo_outcomes

        def _sport_aware_combo(key: str, sport: str | None = None):
            seen_combo_sports.append((key, sport))
            if key == "x:h2h&totals_0.5" and sport == "icehockey":
                return ("home+over", "away+over")
            return orig_co(key)

        with mock.patch.object(arbitrage, "combo_outcomes", side_effect=_sport_aware_combo):
            self.assertEqual(
                arbitrage._static_needed("icehockey", "x:h2h&totals_0.5"),
                (1, ("home+over", "away+over")),
            )
            self.assertIn(("x:h2h&totals_0.5", "icehockey"), seen_combo_sports)
            self.assertEqual(
                arbitrage._static_needed("soccer", "x:h2h&totals_0.5"),
                (1, orig_co("x:h2h&totals_0.5")),
            )
            ev_ot = Event("ot_combo", "icehockey", "NHL", "A", "B", T0)
            ev_ot.add_quote("x:h2h&totals_0.5", "home+over", Quote("FortunaSK", 2.20, updated=BASE_NOW))
            ev_ot.add_quote("x:h2h&totals_0.5", "away+over", Quote("NikeSK", 2.20, updated=BASE_NOW))
            for e_cur in (ev_ot, _event_to_snapshot(ev_ot)):
                r_on, r_off = _both(lambda: arbitrage.find_surebets([e_cur], 100.0, 1.0, now=BASE_NOW))
                self.assertEqual(len(r_off), 1)
                self.assertEqual(r_off[0].market, "x:h2h&totals_0.5")
                self.assertEqual(_surebets_list(r_on), _surebets_list(r_off))
                cases += 1

        # Legacy 2-arg monkeypatched required_outcomes (no sport param) still works cleanly
        def _legacy_ro(market: str, outcomes):
            if market == "oddeven":
                return ("odd", "even")
            return None

        with mock.patch.object(arbitrage, "required_outcomes", side_effect=_legacy_ro):
            self.assertEqual(arbitrage._static_needed("soccer", "oddeven"), (1, ("odd", "even")))
        with mock.patch.object(arbitrage, "required_outcomes", new=_legacy_ro):
            self.assertEqual(arbitrage._static_needed("soccer", "oddeven"), (1, ("odd", "even")))
        cases += 2

        # --- P0-2: _axis_chain_excluded shared helper, DC self-pair veto & soccer dnb~dc dedup ---
        # 1. Icehockey DC self-pair (1X + X2 overlap on draw) must be rejected in BOTH on and off
        ev_dc = Event("dc_self", "icehockey", "NHL", "A", "B", T0)
        ev_dc.add_quote("dc", "1X", Quote("FortunaSK", 2.40, updated=BASE_NOW))
        ev_dc.add_quote("dc", "X2", Quote("NikeSK", 2.40, updated=BASE_NOW))
        self.assertTrue(arbitrage._axis_chain_excluded(ev_dc, ("margin", "regtime", "", ""), {"dc"}, {"dc"}, 2))
        for e_cur in (ev_dc, _event_to_snapshot(ev_dc), _event_to_snapshot(ev_dc, swap_second=True)):
            r_on, r_off = _both(lambda: arbitrage.find_surebets([e_cur], 100.0, 0.5, now=BASE_NOW))
            self.assertEqual(r_off, [], "DC self-pair must not emit a surebet")
            self.assertEqual(_surebets_list(r_on), _surebets_list(r_off))
            cases += 1

        # 2. Soccer dnb + dc must emit ONLY dnb_home from _cross_dnb (never duplicate dnb=home~dc=X2)
        ev_dnb_dc = Event("soc_dnb_dc", "soccer", "Liga", "A", "B", T0)
        ev_dnb_dc.add_quote("dnb", "home", Quote("FortunaSK", 2.25, updated=BASE_NOW))
        ev_dnb_dc.add_quote("dc", "X2", Quote("NikeSK", 2.20, updated=BASE_NOW))
        self.assertTrue(
            arbitrage._axis_chain_excluded(ev_dnb_dc, ("margin", "match", "", ""), {"dnb", "dc"}, {"dnb", "dc"}, 2)
        )
        for e_cur in (ev_dnb_dc, _event_to_snapshot(ev_dnb_dc), _event_to_snapshot(ev_dnb_dc, swap_second=True)):
            r_on, r_off = _both(lambda: arbitrage.find_surebets([e_cur], 100.0, 0.5, now=BASE_NOW))
            self.assertEqual([sb.market for sb in r_off], ["dnb_home"])
            self.assertEqual(_surebets_list(r_on), _surebets_list(r_off))
            # Even when directly invoked through _axis_best on a synthetic soccer dnb+dc axis,
            # BOTH native on & off must exclude it identically via _axis_chain_excluded!
            fresh = arbitrage._fresh_view(e_cur, None, BASE_NOW, None, None)
            filt = arbitrage._filt_view(fresh, set())
            raw_dnb_dc = [
                ("dnb", "home", (1, math.inf), 2.25),
                ("dc", "X2", (-math.inf, 0), 2.20),
            ]
            ax_on, ax_off = _both(
                lambda: arbitrage._axis_best(
                    e_cur, ("margin", "match", "", ""), raw_dnb_dc, filt,
                    100.0, 0.5, math.inf, 0, arbitrage.book_family,
                )
            )
            self.assertIsNone(ax_off)
            self.assertIsNone(ax_on)
            cases += 2

        # 2b. Soccer half-period 1h_dnb~1h_dc and 2h_dnb~2h_dc MUST NOT be dropped (dim[1] != "match"),
        #     while full-match dnb~dc and all dc~dc self-pairs remain excluded (ON == OFF parity).
        orig_axis_dim = arbitrage.axis_dim

        def _ag_markets_axis_dim(sport: str, market: str):
            # Matches AG-MARKETS axis_dim semantics (enables soccer dc on margin axis)
            # to verify end-to-end find_surebets parity for 1h/2h dnb~dc, full-match dnb~dc, and dc~dc.
            if sport == "soccer":
                mk = arbitrage.parse(market)
                if mk.family == "dc":
                    return ("margin", mk.period, "", mk.side)
            return orig_axis_dim(sport, market)

        for prefix, period in (("1h", "half1"), ("2h", "half2")):
            dnb_m, dc_m = f"{prefix}_dnb", f"{prefix}_dc"
            dim_h = ("margin", period, "", "")
            ev_hd = Event(f"soc_{prefix}_dnb_dc", "soccer", "Liga", "A", "B", T0)
            ev_hd.add_quote(dnb_m, "home", Quote("FortunaSK", 2.30, updated=BASE_NOW))
            ev_hd.add_quote(dc_m, "X2", Quote("NikeSK", 2.30, updated=BASE_NOW))
            self.assertFalse(
                arbitrage._axis_chain_excluded(ev_hd, dim_h, {dnb_m, dc_m}, {"dnb", "dc"}, 2)
            )
            self.assertTrue(
                arbitrage._axis_chain_excluded(ev_hd, dim_h, {dc_m}, {"dc"}, 2)
            )
            expected_mkt = f"{dnb_m}=home~{dc_m}=X2"
            for e_cur in (ev_hd, _event_to_snapshot(ev_hd), _event_to_snapshot(ev_hd, swap_second=True)):
                # Direct _axis_best parity (works independently of axis_dim)
                fresh = arbitrage._fresh_view(e_cur, None, BASE_NOW, None, None)
                filt = arbitrage._filt_view(fresh, set())
                raw_hd = [
                    (dnb_m, "home", (1, math.inf), 2.30),
                    (dc_m, "X2", (-math.inf, 0), 2.30),
                ]
                ax_calls_before = _native_accel.status()["calls"]["axis_chain"]
                ax_on, ax_off = _both(
                    lambda: arbitrage._axis_best(
                        e_cur, dim_h, raw_hd, filt,
                        100.0, 0.5, math.inf, 0, arbitrage.book_family,
                    )
                )
                self.assertGreater(_native_accel.status()["calls"]["axis_chain"], ax_calls_before)
                self.assertIsNotNone(ax_off, (prefix, type(e_cur.markets)))
                self.assertEqual(ax_off.market, expected_mkt)
                self.assertEqual(ax_off.profit_pct, 15.0)
                self.assertEqual(_surebet_tuple(ax_on), _surebet_tuple(ax_off))
                _verify_leg_quote_identity(e_cur, ax_on)
                # End-to-end find_surebets parity under AG-MARKETS axis_dim
                with mock.patch.object(arbitrage, "axis_dim", side_effect=_ag_markets_axis_dim):
                    r_on, r_off = _both(lambda: arbitrage.find_surebets([e_cur], 100.0, 0.5, now=BASE_NOW))
                self.assertEqual([sb.market for sb in r_off], [expected_mkt])
                self.assertEqual(r_off[0].profit_pct, 15.0)
                self.assertEqual(_surebets_list(r_on), _surebets_list(r_off))
                _verify_leg_quote_identity(e_cur, r_on[0])
                cases += 2

            # Half-period DC self-pair (1h_dc=1X + 1h_dc=X2, 2h_dc=1X + 2h_dc=X2) must STILL be excluded
            ev_hdc_self = Event(f"soc_{prefix}_dc_self", "soccer", "Liga", "A", "B", T0)
            ev_hdc_self.add_quote(dc_m, "1X", Quote("FortunaSK", 2.40, updated=BASE_NOW))
            ev_hdc_self.add_quote(dc_m, "X2", Quote("NikeSK", 2.40, updated=BASE_NOW))
            for e_cur in (ev_hdc_self, _event_to_snapshot(ev_hdc_self)):
                with mock.patch.object(arbitrage, "axis_dim", side_effect=_ag_markets_axis_dim):
                    r_on, r_off = _both(lambda: arbitrage.find_surebets([e_cur], 100.0, 0.5, now=BASE_NOW))
                self.assertEqual(r_off, [], f"{prefix}_dc self-pair must be excluded")
                self.assertEqual(_surebets_list(r_on), _surebets_list(r_off))
                cases += 1

        # Full-match soccer dnb~dc & dc~dc remain excluded in find_surebets even when axis_dim exposes soccer dc
        ev_soc_dc_self = Event("soc_dc_self", "soccer", "Liga", "A", "B", T0)
        ev_soc_dc_self.add_quote("dc", "1X", Quote("FortunaSK", 2.40, updated=BASE_NOW))
        ev_soc_dc_self.add_quote("dc", "X2", Quote("NikeSK", 2.40, updated=BASE_NOW))
        with mock.patch.object(arbitrage, "axis_dim", side_effect=_ag_markets_axis_dim):
            for e_cur in (ev_dnb_dc, _event_to_snapshot(ev_dnb_dc)):
                r_on, r_off = _both(lambda: arbitrage.find_surebets([e_cur], 100.0, 0.5, now=BASE_NOW))
                self.assertEqual([sb.market for sb in r_off], ["dnb_home"])
                self.assertEqual(_surebets_list(r_on), _surebets_list(r_off))
                cases += 1
            for e_cur in (ev_soc_dc_self, _event_to_snapshot(ev_soc_dc_self)):
                r_on, r_off = _both(lambda: arbitrage.find_surebets([e_cur], 100.0, 0.5, now=BASE_NOW))
                self.assertEqual(r_off, [])
                self.assertEqual(_surebets_list(r_on), _surebets_list(r_off))
                cases += 1

        # 3. Legitimate icehockey mixed axis involving dc still matches identically on vs off
        ev_ice_ok = Event("ice_dc_mix", "icehockey", "NHL", "A", "B", T0)
        ev_ice_ok.add_quote("dc", "X2", Quote("FortunaSK", 2.60, updated=BASE_NOW))
        ev_ice_ok.add_quote("rt_margin", "1:1", Quote("NikeSK", 4.60, updated=BASE_NOW))
        ev_ice_ok.add_quote("rt_ah_-1.5", "home", Quote("NikeSK", 3.90, updated=BASE_NOW))
        for e_cur in (ev_ice_ok, _event_to_snapshot(ev_ice_ok)):
            r_on, r_off = _both(lambda: arbitrage.find_surebets([e_cur], 100.0, 0.5, now=BASE_NOW))
            self.assertEqual([sb.market for sb in r_off], ["rt_ah_-1.5=home~rt_margin=1:1~dc=X2"])
            self.assertEqual(_surebets_list(r_on), _surebets_list(r_off))
            cases += 1

        # --- P0-3: Source SHA-256 fingerprint validation & stale/missing/malformed rejection ---
        self.assertTrue(_native_accel.set_override("on"))
        real_lib_path = _native_accel.status()["lib_path"]
        real_fp = _native_accel.status()["source_fingerprint"]
        expected_fp = _native_accel._expected_source_fingerprint()
        self.assertIsNotNone(real_lib_path)
        self.assertIsNotNone(expected_fp)
        self.assertEqual(real_fp, expected_fp)
        self.assertEqual(len(real_fp), 64)
        real_bind = _native_accel._bind_symbols
        orig_warned = set(_native_accel._LOAD_WARNED_KEYS)
        try:
            # Stale/mismatched 64-hex fingerprint -> fail closed with warning in BOTH auto and on
            for mode_name in ("auto", "on"):
                _native_accel._LOAD_WARNED_KEYS.clear()
                stale_fp = ("0" * 64) if expected_fp != ("0" * 64) else ("f" * 64)

                def _stale_bind(lib, _fp=stale_fp.encode("ascii")):
                    syms = list(real_bind(lib))
                    syms[10] = lambda: _fp
                    return tuple(syms)

                with mock.patch.object(_native_accel, "_bind_symbols", side_effect=_stale_bind):
                    with self.assertLogs("surebet._native_accel", level="WARNING") as cm:
                        ok = _native_accel.set_override(mode_name, real_lib_path)
                self.assertFalse(ok)
                self.assertFalse(_native_accel.is_enabled())
                self.assertIn("fingerprint", (_native_accel.status()["error"] or "").lower())
                self.assertTrue(any("fingerprint" in m.lower() for m in cm.output), cm.output)
                # Transparent fallback to pure Python still works
                p, s = arbitrage.calc_stakes([2.2, 2.73], 100.0)
                self.assertEqual(s, [55.38, 44.62])
                self.assertEqual(round(p, 2), 21.81)
                cases += 1

            # Empty / malformed fingerprint & missing symbol -> fail closed with warning
            for bad_fp in (b"", b"not-a-valid-hex", None):
                _native_accel._LOAD_WARNED_KEYS.clear()

                def _bad_fp_bind(lib, _fp=bad_fp):
                    syms = list(real_bind(lib))
                    syms[10] = lambda: _fp
                    return tuple(syms)

                with mock.patch.object(_native_accel, "_bind_symbols", side_effect=_bad_fp_bind):
                    with self.assertLogs("surebet._native_accel", level="WARNING") as cm:
                        ok = _native_accel.set_override("auto", real_lib_path)
                self.assertFalse(ok)
                self.assertFalse(_native_accel.is_enabled())
                self.assertTrue(any("fingerprint" in m.lower() for m in cm.output), cm.output)
                cases += 1

            _native_accel._LOAD_WARNED_KEYS.clear()
            with mock.patch.object(
                _native_accel, "_bind_symbols",
                side_effect=AttributeError("symbol 'surebet_source_fingerprint' not found"),
            ):
                with self.assertLogs("surebet._native_accel", level="WARNING") as cm:
                    ok = _native_accel.set_override("auto", real_lib_path)
            self.assertFalse(ok)
            self.assertFalse(_native_accel.is_enabled())
            self.assertIn("surebet_source_fingerprint", _native_accel.status()["error"] or "")
            self.assertTrue(any("surebet_source_fingerprint" in m for m in cm.output), cm.output)
            cases += 1

            # --- P2-a: Missing native/ source dir fails closed (rejects .so/.dylib with warning)
            #           and _expected_source_fingerprint() recurses native/src/**/*.rs ---
            import hashlib as _hashlib

            with tempfile.TemporaryDirectory() as tmp_src_dir:
                tmp_root = Path(tmp_src_dir)
                pkg_dir = tmp_root / "surebet"
                pkg_dir.mkdir()
                fake_mod_file = str(pkg_dir / "_native_accel.py")
                # Also drop a valid copy in pkg_dir to verify default candidate path fails closed too
                pkg_lib = pkg_dir / Path(real_lib_path).name
                shutil.copy2(real_lib_path, pkg_lib)
                os.chmod(pkg_lib, 0o755)

                with mock.patch.object(_native_accel, "__file__", fake_mod_file):
                    self.assertIsNone(_native_accel._expected_source_fingerprint())
                    for mode_name in ("auto", "on"):
                        for lib_arg in (real_lib_path, None):
                            _native_accel._LOAD_WARNED_KEYS.clear()
                            with mock.patch.dict(os.environ, {"SUREBET_NATIVE_LIB": ""}):
                                with mock.patch.object(
                                    ctypes, "CDLL", side_effect=AssertionError("CDLL must not be called")
                                ):
                                    with self.assertLogs("surebet._native_accel", level="WARNING") as cm:
                                        ok = _native_accel.set_override(mode_name, lib_arg)
                            self.assertFalse(ok, (mode_name, lib_arg))
                            self.assertFalse(_native_accel.is_enabled(), (mode_name, lib_arg))
                            err_msg = (_native_accel.status()["error"] or "").lower()
                            self.assertIn("fingerprint", err_msg)
                            self.assertIn("native/", err_msg)
                            self.assertTrue(
                                any("fingerprint" in m.lower() and "native/" in m.lower() for m in cm.output),
                                cm.output,
                            )
                            # Pure Python fallback remains exact
                            p, s = arbitrage.calc_stakes([2.2, 2.73], 100.0)
                            self.assertEqual(s, [55.38, 44.62])
                            self.assertEqual(round(p, 2), 21.81)
                            cases += 1

                    # Recursive native/src/**/*.rs hashing in sorted POSIX relative path order
                    (tmp_root / "native" / "include").mkdir(parents=True)
                    (tmp_root / "native" / "src" / "sub").mkdir(parents=True)
                    hdr_p = tmp_root / "native" / "include" / "surebet_native.h"
                    lib_p = tmp_root / "native" / "src" / "lib.rs"
                    sub_p = tmp_root / "native" / "src" / "sub" / "nested.rs"
                    hdr_p.write_bytes(b"/* header */\n")
                    lib_p.write_bytes(b"pub mod sub;\n")
                    sub_p.write_bytes(b"pub fn v() -> u32 { 1 }\n")

                    fp_nested_1 = _native_accel._expected_source_fingerprint()
                    self.assertIsNotNone(fp_nested_1)
                    # Verify byte-exact manifest match with sorted relative POSIX paths
                    exp_h = _hashlib.sha256()
                    for rel, fp_path in (
                        ("native/include/surebet_native.h", hdr_p),
                        ("native/src/lib.rs", lib_p),
                        ("native/src/sub/nested.rs", sub_p),
                    ):
                        fh = _hashlib.sha256(fp_path.read_bytes()).hexdigest()
                        exp_h.update(f"{fh}  {rel}\n".encode("ascii"))
                    self.assertEqual(fp_nested_1, exp_h.hexdigest())

                    # Mutating nested .rs file MUST change the fingerprint
                    sub_p.write_bytes(b"pub fn v() -> u32 { 2 }\n")
                    fp_nested_2 = _native_accel._expected_source_fingerprint()
                    self.assertIsNotNone(fp_nested_2)
                    self.assertNotEqual(fp_nested_2, fp_nested_1)
                    cases += 2

            # --- P1-2: Strict filesystem safety gate (symlink, 0o664, 0o666, directory, non-regular, untrusted uid) ---
            with tempfile.TemporaryDirectory() as tmpdir:
                tmp = Path(tmpdir)
                safe_lib = tmp / Path(real_lib_path).name
                shutil.copy2(real_lib_path, safe_lib)
                os.chmod(safe_lib, 0o755)

                # Safe copy loads cleanly via SUREBET_NATIVE_LIB
                with mock.patch.dict(os.environ, {"SUREBET_NATIVE_LIB": str(safe_lib), "SUREBET_NATIVE_ACCEL": "on"}):
                    self.assertTrue(_native_accel.reload_from_env())
                    self.assertTrue(_native_accel.is_enabled())
                cases += 1

                # Symlink to safe library -> MUST be refused without calling ctypes.CDLL
                sym_lib = tmp / ("sym_" + safe_lib.name)
                os.symlink(safe_lib, sym_lib)

                # Group-writable (0o664) & world-writable (0o666) copies
                gw_lib = tmp / ("gw_" + safe_lib.name)
                shutil.copy2(safe_lib, gw_lib)
                os.chmod(gw_lib, 0o664)

                ww_lib = tmp / ("ww_" + safe_lib.name)
                shutil.copy2(safe_lib, ww_lib)
                os.chmod(ww_lib, 0o666)

                unsafe_targets: list[tuple[str, Path, str]] = [
                    ("symlink", sym_lib, "symlink"),
                    ("group_writable", gw_lib, "writable"),
                    ("world_writable", ww_lib, "writable"),
                    ("directory", tmp, "non-regular"),
                ]
                if hasattr(os, "mkfifo"):
                    fifo_path = tmp / "fake.dylib"
                    os.mkfifo(fifo_path, 0o600)
                    unsafe_targets.append(("fifo", fifo_path, "non-regular"))

                for label, bad_path, expected_substr in unsafe_targets:
                    for mode_name in ("auto", "on"):
                        _native_accel._LOAD_WARNED_KEYS.clear()
                        with mock.patch.object(ctypes, "CDLL", side_effect=AssertionError("CDLL must not be called")):
                            with mock.patch.dict(
                                os.environ,
                                {"SUREBET_NATIVE_LIB": str(bad_path), "SUREBET_NATIVE_ACCEL": mode_name},
                            ):
                                with self.assertLogs("surebet._native_accel", level="WARNING") as cm:
                                    ok = _native_accel.reload_from_env()
                        self.assertFalse(ok, (label, mode_name))
                        self.assertFalse(_native_accel.is_enabled(), (label, mode_name))
                        self.assertIn(expected_substr, (_native_accel.status()["error"] or "").lower(), label)
                        self.assertTrue(any(expected_substr in m.lower() for m in cm.output), (label, cm.output))
                        cases += 1

                # Untrusted owner UID -> refused without calling ctypes.CDLL
                if os.name == "posix":
                    _native_accel._LOAD_WARNED_KEYS.clear()
                    real_st = os.lstat(safe_lib)
                    fake_st = os.stat_result((
                        real_st.st_mode, real_st.st_ino, real_st.st_dev, real_st.st_nlink,
                        os.getuid() + 12345, real_st.st_gid, real_st.st_size,
                        real_st.st_atime, real_st.st_mtime, real_st.st_ctime,
                    ))
                    with mock.patch.object(os, "lstat", return_value=fake_st):
                        with mock.patch.object(ctypes, "CDLL", side_effect=AssertionError("CDLL must not be called")):
                            with self.assertLogs("surebet._native_accel", level="WARNING") as cm:
                                ok = _native_accel.set_override("auto", str(safe_lib))
                    self.assertFalse(ok)
                    self.assertFalse(_native_accel.is_enabled())
                    self.assertIn("owner", (_native_accel.status()["error"] or "").lower())
                    self.assertTrue(any("owner" in m.lower() for m in cm.output), cm.output)
                    cases += 1
        finally:
            _native_accel._LOAD_WARNED_KEYS.clear()
            _native_accel._LOAD_WARNED_KEYS.update(orig_warned)
            self.assertTrue(_native_accel.set_override("on"))

        # --- P1-1: High-churn bounded intern tables + TLS _Scratch shrink after spikes ---
        saved_m = dict(_native_accel._MARKET_IDS)
        saved_o = dict(_native_accel._OUTCOME_IDS)
        saved_b = dict(_native_accel._BOOK_IDS)
        saved_caps = (
            _native_accel._MAX_MARKET_IDS,
            _native_accel._MAX_OUTCOME_IDS,
            _native_accel._MAX_BOOK_IDS,
        )
        try:
            _native_accel._MARKET_IDS.clear()
            _native_accel._OUTCOME_IDS.clear()
            _native_accel._BOOK_IDS.clear()
            _native_accel._MAX_MARKET_IDS = 128
            _native_accel._MAX_OUTCOME_IDS = 64
            _native_accel._MAX_BOOK_IDS = 32

            # 10,000 churned unique markets -> strictly capped dict, bit-63 disjoint u64, deterministic, 0 OverflowError
            seq_mids: set[int] = set()
            ovf_mids: list[int] = []
            for i in range(10_000):
                mk = f"churn_mkt_{i}"
                mid = _native_accel.intern_market(mk)
                self.assertGreater(mid, 0)
                self.assertLess(mid, 1 << 64)
                if i < 128:
                    self.assertEqual(mid & (1 << 63), 0)
                    seq_mids.add(mid)
                else:
                    self.assertNotEqual(mid & (1 << 63), 0)
                    ovf_mids.append(mid)
            self.assertEqual(len(_native_accel._MARKET_IDS), 128)
            self.assertEqual(len(seq_mids), 128)
            self.assertEqual(len(set(ovf_mids)), len(ovf_mids))
            self.assertTrue(seq_mids.isdisjoint(ovf_mids))
            # Deterministic stability for overflow markets
            self.assertEqual(_native_accel.intern_market("churn_mkt_9999"), ovf_mids[-1])
            # ArbMemo native sig_batch still handles overflow markets natively with exact parity!
            s_ovf1 = _make_snapshot_single(
                {"churn_mkt_9999": [("home", "FortunaSK", 2.15, None, 0, "f1", "t1", ("f", 1, 1)),
                                    ("away", "FortunaSK", 1.90, None, 0, "f1", "t2", ("f", 1, 1))]},
            )
            s_ovf2 = _make_snapshot_single(
                {"churn_mkt_9999": [("home", "NikeSK", 1.92, None, 0, "f2", "t3", ("n", 1, 1)),
                                    ("away", "NikeSK", 2.18, None, 0, "f2", "t4", ("n", 1, 1))]},
            )
            ev_ovf_m = Event("ovf_m", "tennis", "L", "A", "B", T0, markets=s_ovf1.join(s_ovf2, False), members=["a", "b"])
            memo_ovf = ArbMemo()
            sigs_ovf = memo_ovf.signatures([ev_ovf_m], BASE_NOW, 30.0)
            self.assertIsNotNone(sigs_ovf)
            self.assertIsInstance(sigs_ovf[0], _NativeSigMap)
            self.assertEqual(sigs_ovf[0], signature(ev_ovf_m, BASE_NOW, 30.0))
            self.assertEqual(memo_ovf.failures, 0)
            cases += 1

            # Outcomes capped at 64 -> next uncached outcome raises OverflowError -> ArbMemo falls back to Python tuples!
            idx_o = 0
            while len(_native_accel._OUTCOME_IDS) < 64:
                oid = _native_accel.intern_outcome(f"churn_out_{idx_o}")
                self.assertEqual(oid, len(_native_accel._OUTCOME_IDS))
                idx_o += 1
            self.assertEqual(len(_native_accel._OUTCOME_IDS), 64)
            with self.assertRaises(OverflowError):
                _native_accel.intern_outcome("churn_out_overflow")
            self.assertEqual(len(_native_accel._OUTCOME_IDS), 64)

            s_oo1 = _make_snapshot_single(
                {"h2h": [("churn_out_overflow", "FortunaSK", 2.15, None, 0, "f1", "t1", ("f", 1, 1))]},
            )
            s_oo2 = _make_snapshot_single(
                {"h2h": [("churn_out_overflow", "NikeSK", 2.05, None, 0, "f2", "t2", ("n", 1, 1))]},
            )
            ev_ovf_o = Event("ovf_o", "tennis", "L", "A", "B", T0, markets=s_oo1.join(s_oo2, False), members=["a", "b"])
            sigs_oo = memo_ovf.signatures([ev_ovf_o], BASE_NOW, 30.0)
            self.assertIsNotNone(sigs_oo)
            self.assertEqual(sigs_oo[0], signature(ev_ovf_o, BASE_NOW, 30.0))
            self.assertEqual(memo_ovf.failures, 0)

            # _axis_best_native uses per-call oid_map and still executes natively even when _OUTCOME_IDS is full!
            ev_ax_full = Event("ax_full", "soccer", "L", "A", "B", T0)
            ev_ax_full.add_quote("totals_1.5", "under", Quote("FortunaSK", 3.6, updated=BASE_NOW))
            ev_ax_full.add_quote("range", "2:2", Quote("NikeSK", 3.8, updated=BASE_NOW))
            ev_ax_full.add_quote("totals_2.5", "over", Quote("FortunaSK", 2.4, updated=BASE_NOW))
            ax_calls_before = _native_accel.status()["calls"]["axis_chain"]
            r_on, r_off = _both(lambda: arbitrage.find_surebets([ev_ax_full], 100.0, 0.5, now=BASE_NOW))
            self.assertGreater(_native_accel.status()["calls"]["axis_chain"], ax_calls_before)
            self.assertEqual(_surebets_list(r_on), _surebets_list(r_off))
            self.assertEqual(len(_native_accel._OUTCOME_IDS), 64)
            cases += 2

            # Books capped at 32 -> 33rd raises OverflowError -> ArbMemo cleanly falls back!
            for i in range(32):
                if f"ChurnB_{i}" not in _native_accel._BOOK_IDS and len(_native_accel._BOOK_IDS) < 32:
                    _native_accel.intern_book(f"ChurnB_{i}")
            self.assertEqual(len(_native_accel._BOOK_IDS), 32)
            with self.assertRaises(OverflowError):
                _native_accel.intern_book("ChurnB_overflow_book")
            self.assertEqual(len(_native_accel._BOOK_IDS), 32)
            cases += 1
        finally:
            _native_accel._MARKET_IDS.clear()
            _native_accel._MARKET_IDS.update(saved_m)
            _native_accel._OUTCOME_IDS.clear()
            _native_accel._OUTCOME_IDS.update(saved_o)
            _native_accel._BOOK_IDS.clear()
            _native_accel._BOOK_IDS.update(saved_b)
            (_native_accel._MAX_MARKET_IDS,
             _native_accel._MAX_OUTCOME_IDS,
             _native_accel._MAX_BOOK_IDS) = saved_caps

        # TLS _Scratch buffer shrinking after spikes across sig_batch, market_batch, axis_chain_small
        sc = _native_accel._scratch()
        # 1. sig_batch spike (> 16384 markets)
        n_sig_spike = 17_000
        sp_mo = array.array("I", range(n_sig_spike + 1))
        sp_mid = array.array("Q", range(1, n_sig_spike + 1))
        sp_oq = array.array("I", range(n_sig_spike + 1))
        sp_oid = array.array("I", [1] * n_sig_spike)
        sp_bid = array.array("I", [1] * n_sig_spike)
        sp_pr = array.array("d", [2.0] * n_sig_spike)
        sig_res = _native_accel.sig_batch_native(
            BASE_NOW, None, sp_mo, sp_mid, sp_oq, sp_oid, sp_bid, sp_pr,
            None, None, None, None, None,
        )
        self.assertIsNotNone(sig_res)
        self.assertEqual(len(sig_res[0]), n_sig_spike * _native_accel.SB_SIG_DIGEST_BYTES)
        self.assertEqual(sc.sig_digests_cap, _native_accel._SIG_DIGESTS_DEFAULT_CAP)

        # 2. market_batch spike (> 1024 winning hits)
        n_mb_spike = 1_100
        mb_mo = array.array("I", (2 * i for i in range(n_mb_spike + 1)))
        mb_oq = array.array("I", range(2 * n_mb_spike + 1))
        mb_pr = array.array("d", [2.2] * (2 * n_mb_spike))
        mb_fam = array.array("I", [1, 2] * n_mb_spike)
        rc_mb, hits_mb = _native_accel.market_batch_native(
            BASE_NOW, None, 100.0, 0.0, 1.0, math.inf,
            mb_mo, None, mb_oq, mb_pr, None, None, None, None, mb_fam, None, None,
        )
        self.assertEqual(rc_mb, _native_accel.SB_OK)
        self.assertIsNotNone(hits_mb)
        self.assertEqual(len(hits_mb), n_mb_spike)
        self.assertEqual(sc.mb_hits_cap, _native_accel._MB_HITS_DEFAULT_CAP)

        # 3. axis_chain_native_small spike (> 1024 items, both family_ids=None and explicit)
        n_ax_spike = 1_200
        ax_lo = [0] + [i for i in range(1, n_ax_spike)]
        ax_hi = [0] + [_native_accel.SB_POS_INF if i == n_ax_spike - 1 else i for i in range(1, n_ax_spike)]
        ax_pr = [2.2] * n_ax_spike
        ax_oid = list(range(1, n_ax_spike + 1))
        rc_ax1, _ = _native_accel.axis_chain_native_small(
            n_ax_spike, ax_lo, ax_hi, ax_pr, None, ax_oid,
            max_legs=4, is_count=True, mixed=False, compute_stakes=False,
        )
        self.assertIn(rc_ax1, (_native_accel.SB_OK, _native_accel.SB_NONE))
        self.assertEqual(len(sc.ax_ones_fam), _native_accel._AX_DEFAULT_CAP)
        self.assertEqual(len(sc.ax_lo_arr), 0)
        rc_ax2, _ = _native_accel.axis_chain_native_small(
            n_ax_spike, ax_lo, ax_hi, ax_pr, [1 + (i % 2) for i in range(n_ax_spike)], ax_oid,
            max_legs=4, is_count=True, mixed=True, compute_stakes=False,
        )
        self.assertIn(rc_ax2, (_native_accel.SB_OK, _native_accel.SB_NONE))
        self.assertEqual(len(sc.ax_fam_arr), 0)
        cases += 3

        # --- P2-2: bool timestamp (updated=True / updated=False) rejected identically in on and off ---
        for bad_ts in (True, False):
            # now=1.0, max_age_sec=30.0: 1.0 - True == 0.0 <= 30.0 would FALSELY pass if bool weren't rejected!
            self.assertFalse(arbitrage._dated(Quote("FortunaSK", 2.2, updated=bad_ts)))
            self.assertEqual(
                arbitrage._fresh([Quote("FortunaSK", 2.2, updated=bad_ts)], 30.0, 1.0),
                [],
            )
            ev_bt = Event(f"bt_{bad_ts}", "soccer", "Liga", "A", "B", T0)
            # Market batch (btts)
            ev_bt.add_quote("btts", "yes", Quote("FortunaSK", 2.30, updated=bad_ts))
            ev_bt.add_quote("btts", "no", Quote("NikeSK", 2.30, updated=1.0))
            # Line pairs (totals_1.5 ~ totals_2.5)
            ev_bt.add_quote("totals_1.5", "over", Quote("FortunaSK", 2.30, updated=bad_ts))
            ev_bt.add_quote("totals_2.5", "under", Quote("NikeSK", 2.30, updated=1.0))
            # Axis cover (totals_1.5 under + range 2:3 + totals_3.5 over)
            ev_bt.add_quote("totals_1.5", "under", Quote("FortunaSK", 3.60, updated=bad_ts))
            ev_bt.add_quote("range", "2:3", Quote("NikeSK", 3.80, updated=1.0))
            ev_bt.add_quote("totals_3.5", "over", Quote("Pinnacle", 2.40, updated=1.0))
            # Cross DNB
            ev_bt.add_quote("dnb", "home", Quote("FortunaSK", 2.30, updated=bad_ts))
            ev_bt.add_quote("dc", "X2", Quote("NikeSK", 2.30, updated=1.0))
            # Flipped books check: NikeSK has updated=bad_ts, so it must NOT vote as flipped
            ev_bt.add_quote("h2h", "home", Quote("FortunaSK", 1.30, updated=1.0))
            ev_bt.add_quote("h2h", "away", Quote("FortunaSK", 3.60, updated=1.0))
            ev_bt.add_quote("h2h", "home", Quote("NikeSK", 3.80, updated=bad_ts))
            ev_bt.add_quote("h2h", "away", Quote("NikeSK", 1.30, updated=bad_ts))

            f_on, f_off = _both(
                lambda: arbitrage.flipped_books(ev_bt, arbitrage._fresh_view(ev_bt, 30.0, 1.0, None, None))
            )
            self.assertEqual(f_off, set())
            self.assertEqual(f_on, f_off)
            r_on, r_off = _both(lambda: arbitrage.find_surebets([ev_bt], 100.0, 0.5, max_age_sec=30.0, now=1.0))
            self.assertEqual(r_off, [], (bad_ts, r_off))
            self.assertEqual(_surebets_list(r_on), _surebets_list(r_off), bad_ts)
            cases += 1

        self.assertEqual(_native_accel.status()["panics"], 0)
        _record_category("cat8_hardening_p0_p1_p2", cases)


def _print_summary() -> None:
    total = sum(CATEGORY_COUNTS.values())
    print("\n=== Native Accelerator Differential Parity Summary ===")
    for k, v in CATEGORY_COUNTS.items():
        print(f"  {k}: {v:,} cases (0 divergences)")
    print(f"  TOTAL differential fuzz cases: {total:,} | divergences: {DIVERGENCE_COUNT}")
    if SOAK_METRICS:
        print(
            f"  100k soak: {SOAK_METRICS['iterations']:,} iters in {SOAK_METRICS['elapsed_sec']}s | "
            f"RSS start={SOAK_METRICS['rss_start_mib']:.2f} MiB, "
            f"mid={SOAK_METRICS['rss_mid_mib']:.2f} MiB, "
            f"end={SOAK_METRICS['rss_end_mib']:.2f} MiB "
            f"(delta={SOAK_METRICS['rss_delta_mib']:+.2f} MiB) | panics={SOAK_METRICS['panics']}"
        )


def run() -> None:
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestNativeParitySuite)
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    if not result.wasSuccessful():
        raise AssertionError(
            f"test_native_parity failed: failures={len(result.failures)} errors={len(result.errors)}"
        )
    total = sum(CATEGORY_COUNTS.values())
    assert total >= 50_000, f"Expected >= 50,000 differential fuzz cases, got {total}"
    print("tests_native_parity: OK")


if __name__ == "__main__":
    run()
