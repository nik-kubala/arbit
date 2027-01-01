"""Synthetic L7 boundaries: every amount is an integer count of cents."""
from dataclasses import asdict, replace
from decimal import Decimal
import unittest

from . import calculator as calc, live_policy as live


PAIR = ("leg1", "leg2")
ZERO = {"leg1": 0, "leg2": 0}


class LiveCosts(unittest.TestCase):
    def test_journal_and_gate_use_the_same_cent_and_fresh_price(self):
        from .state_machine import _execution_net
        from .pilot_engine import PilotGate
        from .tests_pilot_engine import T0, _make_opp
        from .tests_live_settlement import lab_rules, lab_opp
        terms = dict(outcomes=list(PAIR), fees=dict(leg1=1, leg2=1))
        snap = dict(event={"net_terms": terms}, pilot_min_roi_bp=100)
        opp = lab_opp(_make_opp())
        with lab_rules():
            for price, expected in (("2.039", 2), ("2.029", None)):
                quote = replace(opp, legs=tuple(replace(l, price=Decimal(price)) for l in opp.legs))
                gate = PilotGate.evaluate(quote, now_ts=T0, allow_unverified_pilot=False,
                                          max_stake_eur=2, live_bp=100, net_terms=terms)
                self.assertEqual(gate.allowed, expected is not None, gate.blocks)
                self.assertEqual(gate.worst_net_cents, expected)
                self.assertEqual(_execution_net(snap, 100, "2.04", 100, price), expected)
        del terms["fees"]["leg2"]
        self.assertIsNone(_execution_net(snap, 100, "2.04", 100, "2.04"))

    def test_strict_positive_exact_floor(self):
        self.assertFalse(live.eligible(0, 200, 0))
        self.assertFalse(live.eligible(True, 100, 100))
        self.assertFalse(live.eligible(2, 200, True))
        self.assertTrue(live.eligible(2, 200, 100))
        self.assertFalse(live.eligible(2, 201, 100))

    def test_legacy_search_rejects_above_live_cap(self):
        self.assertIsNone(live.allocation("2.20", "2.20", 46, 100))

    def test_accounting_roundtrip_rejects_inconsistent_or_unversioned_claims(self):
        row = calc.net_outcome("leg1", 202, 0, 1, 200)
        self.assertEqual(asdict(row), dict(schema="net_outcome/v1", outcome="leg1",
                                           credited_cents=202, refund_cents=0,
                                           fee_cents=1, total_stake_cents=200, net_cents=1))
        self.assertEqual(calc.NetOutcome.from_wire(asdict(row)), row)
        for change in ({"schema": "net_outcome/v2"}, {"net_cents": 2}, {"fee_cents": True},
                       {"credited_cents": 202.0}, {"refund_cents": -1}, {"extra": 0}):
            with self.assertRaisesRegex(calc.NetVeto, "schema_invalid"):
                calc.NetOutcome.from_wire({**asdict(row), **change})
        with self.assertRaisesRegex(calc.NetVeto, "schema_invalid"):
            calc.NetOutcome.from_wire({k: v for k, v in asdict(row).items() if k != "schema"})
        with self.assertRaisesRegex(calc.NetVeto, "schema_invalid"):
            replace(row, total_stake_cents=100)
        self.assertEqual(calc.net_outcome("refund_leg1", 0, 100, 1, 200).net_cents, -101)

    def test_missing_or_unproven_terms_veto_before_and_after_fill(self):
        for outcomes, fees, code in (
            (None, ZERO, "outcome_unknown"), (("leg1",), ZERO, "outcome_unknown"),
            (PAIR + ("other",), ZERO, "outcome_unknown"),
            (PAIR + ("leg2",), ZERO, "schema_invalid"),
            (PAIR, None, "fees_unknown"), (PAIR, {"leg1": 0}, "fees_unknown"),
            (PAIR, {**ZERO, "leg1": None}, "fees_unknown"),
            (PAIR, {**ZERO, "leg1": False}, "schema_invalid"),
            (PAIR, {**ZERO, "leg2": -1}, "schema_invalid"),
            (PAIR, {**ZERO, "other": 1}, "schema_invalid"),
            (PAIR, {**ZERO, "leg2": 1}, "net_roi_below_floor"),
            (PAIR, {**ZERO, "leg1": 2}, "net_nonpositive"),
        ):
            with self.subTest(code=code):
                with self.assertRaises(calc.NetVeto) as exc:
                    live.net_allocation("2.02", "2.02", 2, 100, outcomes=outcomes, fees=fees)
                self.assertEqual(exc.exception.reason_code, code)
                with self.assertRaisesRegex(calc.NetVeto, code):
                    live.net_fixed_hedge_cents(100, "2.02", "2.02", calc.CapSpec(total_cap_cents=200),
                                               100, outcomes=outcomes, fees=fees)

    def test_all_permitted_results_and_fixed_vector(self):
        for extra, net in (("draw", -200), ("refund_leg1", -100),
                           ("refund_leg2", -100), ("refund_both", 0)):
            terms = dict(outcomes=PAIR + (extra,), fees={**ZERO, extra: 0})
            rows = calc.completed_outcomes(100, "2.20", 100, "2.20", **terms)
            self.assertEqual(rows[-1].net_cents, net)
            with self.assertRaisesRegex(calc.NetVeto, "net_nonpositive"):
                live.check_net(100, "2.20", 100, "2.20", 100, **terms)
            with self.assertRaisesRegex(calc.NetVeto, "net_nonpositive"):
                live.net_allocation("2.20", "2.20", 2, 100, **terms)
        for bad in (2.03, "203e-2", "2.03 ", True, None, "1.00"):
            with self.assertRaisesRegex(calc.NetVeto, "schema_invalid"):
                live.check_net(100, bad, 100, "2.03", 100, outcomes=PAIR, fees=ZERO)

    def test_cent_floor_fees_and_rank_both_orders(self):
        for a, b, charged in (("2.039999", "2.10", "leg1"), ("2.10", "2.039999", "leg2")):
            terms = dict(outcomes=PAIR, fees={**ZERO, charged: 1})
            self.assertEqual(live.net_allocation(a, b, 2, 100, **terms),
                             (100, 100, 2, Decimal("1.0000")))
            worst = live.check_net(100, a, 100, b, 100, **terms)
            self.assertEqual((worst.outcome, worst.credited_cents, worst.net_cents), (charged, 203, 2))
            with self.assertRaisesRegex(calc.NetVeto, "net_roi_below_floor"):
                live.net_allocation(a, b, 2, 101, **terms)
        # Equal ROI: prefer more net, and respect asymmetric leg limits.
        self.assertEqual(live.net_allocation("2.02", "2.02", 45, 100, outcomes=PAIR, fees=ZERO)[:3],
                         (2200, 2200, 44))
        self.assertEqual(live.net_allocation("2.02", "2.02", 45, 100, 3, 5,
                                             outcomes=PAIR, fees=ZERO)[:3], (300, 300, 6))

    def test_nonuniform_costs_require_entire_grid_and_stable_tie(self):
        def fees(first, second):
            # Only (1,3) and (3,1) batched at this tariff; exact tie goes to smaller first.
            return ZERO if {first, second} == {100, 300} else dict(leg1=2000, leg2=2000)

        terms = dict(outcomes=PAIR, fees=fees)
        self.assertEqual(live.net_allocation("4.10", "4.10", 4, 100, **terms)[:3], (100, 300, 10))
        self.assertEqual(live.net_allocation("4.10", "4.10", 4, 100, min_left=2, **terms)[:3],
                         (300, 100, 10))
        with self.assertRaisesRegex(calc.NetVeto, "fees_unknown"):
            live.net_allocation("4.10", "4.10", 4, 100, outcomes=PAIR,
                                fees=lambda i, j: None if (i, j) == (300, 100) else ZERO)

    def test_reprice_only_unplaced_leg_at_accepted_price_and_fresh_caps(self):
        cap = calc.CapSpec(leg_cap_euros=4, total_cap_cents=600)
        terms = dict(outcomes=PAIR, fees=ZERO)
        self.assertEqual(live.net_fixed_hedge_cents(200, "3.04", "1.69", cap, 140, **terms), 300)
        self.assertEqual(live.net_fixed_hedge_cents(300, "1.69", "3.04", cap, 140, **terms), 200)
        for odds, second, limit, fees in (
            ("2.53", "1.69", cap, ZERO), ("3.04", "1.68", cap, ZERO),
            ("3.04", "1.69", cap, {**ZERO, "leg2": 1}),
            ("3.04", "1.69", replace(cap, total_cap_cents=499), ZERO),
            ("3.04", "1.69", replace(cap, leg_cap_euros=2), ZERO),
        ):
            with self.assertRaises(calc.NetVeto):
                live.net_fixed_hedge_cents(200, odds, second, limit, 140, outcomes=PAIR, fees=fees)
        for first in (0, 199, True, 200.0):
            with self.assertRaises(calc.NetVeto):
                live.net_fixed_hedge_cents(first, "3.04", "1.69", cap, 140, **terms)
