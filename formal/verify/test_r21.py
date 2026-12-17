"""Fast regressions for the R21 arithmetic and pure scan kernels (no network or broker)."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, Inexact, localcontext
from fractions import Fraction
from itertools import product
import math
import random
import unittest

from formal.verify.verify_r21_invariants import verify_daily_model, verify_gate, verify_pairs
from formal.verify.verify_r21_parity import cases, check_one, invalid_inputs
from surebet import arbitrage
from surebet.execution.pilot_engine import solve_whole_euro_pilot_stakes as solve
from surebet.incremental import ArbMemo, _native_signatures, signature
from surebet.inspector import allocation
from surebet.inspector.redesign.bettracker_store import BetError
from surebet.inspector.tests_allocation import _acc, _row
from surebet.models import Event, Quote, SnapshotMarkets
from tools.benchmarks.bench_r21_search import NOW, corpus, output_digest

START = datetime.fromtimestamp(NOW + 3600, tz=timezone.utc)


class MathTests(unittest.TestCase):
    def test_equal_floor_net_prefers_less_total(self):
        # Ordinary two-decimal prices, with both caps left at their default.
        self.assertEqual(solve("3.08", "1.60"), (500, 900, 40, Decimal("2.8571")))
        for price_type in (str, Decimal, Fraction):
            first, second = map(price_type, ("4.999999999", "1.999999999"))
            self.assertEqual(solve(first, second, leg2_max_eur=3), (100, 200, 99, Decimal("33.0000")))
            self.assertEqual(solve(first, second, max_stake_eur=12), (300, 700, 399, Decimal("39.9000")))

    def test_inclusive_account_prices_do_not_depend_on_decimal_context(self):
        accounts = [_acc(0, odds_min="2.01", odds_max="2.01")]
        tests = (("2.009999999999999999999999999999", "odds_min"),
                 ("2.01", None), ("2.010000000000000000000000000001", "odds_max"))
        for precision, (price, field) in product((5, 28, 60), tests):
            with self.subTest(precision=precision, price=price), localcontext() as ctx:
                ctx.prec = precision
                ctx.traps[Inexact] = True
                bounds, reasons, _ = allocation._account_bounds(accounts, [Fraction(price)], 1)
                if field is None:
                    self.assertIsNotNone(bounds)
                    self.assertFalse(reasons)
                else:
                    self.assertIsNone(bounds)
                    self.assertEqual(reasons[0]["code"], "odds_range")
                    self.assertEqual(reasons[0]["field"], field)
                    self.assertEqual(reasons[0]["remaining"], price)

    def test_grid_cliffs_and_partial_limits(self):
        for case in cases(300, 42):
            check_one(case)
        self.assertEqual(verify_pairs(300, 42)["pairs"], 300)
        self.assertIsNone(solve("2.0001", "2.0001", max_stake_eur=25))
        self.assertIsNone(solve("2.000000001", "2.000000001"))
        self.assertEqual(solve("2.01", "2.01", max_stake_eur=2)[:3], (100, 100, 1))

    def test_deadline_and_step_precedence(self):
        def grid(deadline=None, steps=None, proof=None):
            return allocation._solve_grid([Fraction(2)] * 2, [1, 1], [1, 1], [2000, 2000], 2000,
                                          0, None, None, deadline, steps, proof)

        self.assertEqual(grid(), (None, None))  # >1,024 popped values; no deadline
        self.assertEqual(grid(-1), (None, "search_limit"))
        self.assertEqual(grid(-1, None, -1), (None, "expired"))
        shared = [1023]
        self.assertEqual(grid(-1, shared, -1), (None, "search_limit"))
        self.assertEqual(shared, [-1])  # every pop counts, even equal payouts

    def test_bad_prices_and_non_partitions(self):
        self.assertEqual(invalid_inputs(), 22)
        accounts = [_acc(i, step=100, preferred=100) for i in range(2)]
        for p in (math.inf, -math.inf, math.nan, 0, -1, 1, None, False, True):
            with self.subTest(p=p):
                with self.assertRaises(ValueError):
                    arbitrage.calc_stakes([p, 2.2], 15, 1.0)
                bad = _row((p, 2.2))
                self.assertEqual(allocation.allocate(bad, accounts, 1500, 0)["variants"], [])
                with self.assertRaises(BetError):
                    allocation.verify_fixed(bad, [700, 700], 0)
        for label in (None, "", "home"):
            bad = _row((2.2, 2.2), ("home", label))
            self.assertEqual(allocation.allocate(bad, accounts, 1500, 0)["variants"], [])
            with self.assertRaises(BetError):
                allocation.verify_fixed(bad, [700, 700], 0)
        bad = _row((2.2, 2.2))
        del bad["legs"][1]["outcome"]
        self.assertEqual(allocation.allocate(bad, accounts, 1500, 0)["variants"], [])
        with self.assertRaises(BetError):
            allocation.verify_fixed(bad, [700, 700], 0)

    def test_invalid_order_is_a_domain_error(self):
        row = _row((2.2, 2.2))
        accounts = [_acc(i, step=100, preferred=100) for i in range(2)]
        for order in ([None, 1], [0, "1"], [False, True], [0., 1.], [1, 1], "01", (), [0, 1, 2]):
            with self.subTest(order=order):
                result = allocation.allocate(row, accounts, 1500, 0, order=order)
                self.assertFalse(result["variants"])
                self.assertEqual(result["reasons"][0]["code"], "invalid_order")
                with self.assertRaises(BetError) as caught:
                    allocation.verify_fixed(row, [700, 700], 0, order=order)
                self.assertEqual(caught.exception.extra["reasons"][0]["code"], "invalid_order")
        for order in ((0, 1), [1, 0]):
            fixed = allocation.verify_fixed(row, [700, 700], 0, order=order)
            self.assertEqual(fixed["sequence"], list(order))

    def test_gate_and_daily_model(self):
        self.assertEqual(verify_gate()["incompatible"], 844)
        self.assertEqual(verify_daily_model(), 1024)


class ScanTests(unittest.TestCase):
    def test_flip_agrees_with_independent_rescan(self):
        # Repeated books, unpaired sides, invalid prices and exact 1.5x ties.
        rng = random.Random(210219)
        pool = (1.2, 1.8, 2, 3, 5.0, False, math.nan, math.inf, 0, None)
        for _ in range(500):
            ev = Event("event", "soccer", "league", "a", "b", START)
            rows = {side: [Quote(rng.choice("ABCDEF"), rng.choice(pool))
                           for _ in range(rng.randint(0, 20))] for side in ("home", "away")}
            ev.markets["h2h"] = rows
            home, away = set(), set()
            for b in "ABCDEF":
                h, a = (max((q.price for q in rows[s] if q.bookmaker == b
                             and type(q.price) in (int, float) and 1 < q.price < math.inf), default=0)
                        for s in ("home", "away"))
                if h and a:
                    if a >= 1.5 * h:
                        home.add(b)
                    elif h >= 1.5 * a:
                        away.add(b)
            expected = (home | away if len(home) == len(away) else min((home, away), key=len))
            self.assertEqual(arbitrage.flipped_books(ev), expected)

    def test_boolean_time_does_not_reuse_a_dated_quote(self):
        for now in (10.0, NOW):
            engine = ArbMemo()
            ev = Event("event", "soccer", "league", "a", "b", START)
            ev.add_quote("btts", "no", Quote("A", 2.2, updated=now))
            for ts in (1, True, False, 1, math.nan, now, True):
                ev.markets["btts"]["yes"] = [Quote("B", 2.2, updated=ts)]
                args = dict(now=now, max_age_sec=30)
                expected = arbitrage.classify_opportunities([ev], **args)
                actual = arbitrage.classify_opportunities([ev], engine=engine, **args)
                self.assertEqual(actual, expected)
                engine.sweep()
            self.assertEqual(engine.failures, 0)

    def test_snapshot_slot_validity_does_not_cross_sources_or_scans(self):
        # Two sources sharing slot numbers, opposite sides, one invalid price,
        # exact expiry, forward/backward time and differentiated fresh ages.
        def source(book, old):
            data = {"h2h": [("home", 2.17, 0, "m", "h"), ("away", 0.0, 0, "m", "a")],
                    "btts": [("yes", 2.13, 0, "b", "y"), ("no", 2.07, 1, "b", "n")]}
            return SnapshotMarkets.native(data, NOW + 100, (book, "1"), (NOW + 15, NOW + 30),
                                          (NOW - old, NOW - 1), meta=(book, None, "1", "lab", (book, 1, 1)))

        for swapped, age in product((False, True), (None, 15, 30, 300)):
            mk = source("A", 30).join(source("B", 1), swapped)
            ev = Event("test", "soccer", "league", "home", "away", START, mk)
            for dt in (0, 15, 15.001, 30, 30.001, -1):
                expected = signature(ev, NOW + dt, age)
                self.assertEqual(_native_signatures(mk, NOW + dt, age), expected)
                self.assertEqual(_native_signatures(mk, NOW + dt, age, {"btts"}, {"h2h": expected["h2h"]}),
                                 expected)

    def test_memo_dependencies_survive_hits_and_follow_evictions(self):
        events, _, _ = corpus(64, 210219, "snapshot")
        engine = ArbMemo()
        for batch in (events, events, events[:58], events[:5], events[:5], events[12:27], [], events):
            args = dict(now=NOW, max_age_sec=30., total_stake=25., min_profit=1., round_to=1.)
            expected = arbitrage.find_surebets(batch, **args)
            actual = engine.find_surebets(batch, **args)
            self.assertEqual(output_digest((expected, [], {})), output_digest((actual, [], {})))
            engine.sweep()
            self.assertEqual(engine.size, sum(len(e[1]) for e in engine.memo.values()) + len(engine._unit_val))
            self.assertEqual(engine.failures, 0)
            if not batch:
                self.assertFalse(engine.memo)
                self.assertFalse(engine._unit_val)

    def test_benchmark_oracle(self):
        outputs = []
        for mode in ("snapshot", "mutable"):
            events, n, digest = corpus(48, 210219, mode)
            self.assertGreater(n, 3000)
            engine = ArbMemo()
            args = dict(now=NOW, max_age_sec=30.0, total_stake=25.0, min_profit=1.0, round_to=1.0)
            for memo in (None, engine, engine):
                ops = arbitrage.classify_opportunities(events, engine=memo, **args)
                self.assertTrue(ops.confirmed or ops.provisional)
                outputs.append((n, digest, output_digest((ops.confirmed, ops.provisional, dict(ops.invalid)))))
                if memo:
                    memo.sweep()
            self.assertEqual(engine.failures, 0)
            self.assertGreater(engine.hits, 0)
        self.assertEqual(len(set(outputs)), 1)


if __name__ == "__main__":
    unittest.main()
