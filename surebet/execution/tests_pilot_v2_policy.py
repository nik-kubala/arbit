"""Offline v2 evidence, risk boundaries and both durable submission decisions."""
from copy import deepcopy
from dataclasses import asdict, replace
import json
import unittest

from ..ingestion.contract import Semantics
from ..settlement import publication_risks
from . import pilot_settlement as evidence
from .adapters.provider_receipts import ProviderReceipt, provider_proof
from .adapters.submit_trace import PressDeadline, storno_reserve
from .journal import ExecutionJournal, ExecutionState
from .policy import ExecutionPolicy, LegQuote, evaluate_pilot_policy
from .state_machine import ExecutionStateMachine
from .tests_pilot_engine import T0, _make_opp


def candidate():
    opp = _make_opp(identity_verified=False, identity_status="provisional", extra={"identity_score": 60},
                    price1="2.10", settlement="unverified", settlement_completed="unverified",
                    settlement_status="unknown", leg1_confirmed_at=T0-90, leg2_confirmed_at=T0-90)
    tiers = {"completed": "unverified", "postponement": "different"}
    return replace(opp, legs=tuple(replace(l, rules_version=None) for l in opp.legs),
                   settlement_tiers=tiers, settlement_proof=None,
                   settlement_risk_codes=publication_risks("unverified", tiers, ["retirement"]))


def build(opp):
    return evidence.build_plan(opp, opp.legs, (100, 100), pilot_v2=True)


def quotes(opp):
    return tuple(LegQuote(**{k: getattr(l, k) for k in LegQuote.__dataclass_fields__}) for l in opp.legs)


class Evidence(unittest.TestCase):
    def test_v2_only_keeps_unverified_observations_and_missing_rules(self):
        opp = candidate()
        self.assertTrue(evidence.risks(evidence.build_plan(opp, opp.legs, (100, 100))))
        plan = json.loads(json.dumps(build(opp)))
        self.assertFalse(plan["identity_verified"])
        self.assertIsNone(plan["settlement_proof"])
        self.assertEqual(plan["settlement_risk_codes"], opp.settlement_risk_codes)
        opp.settlement_risk_codes.append("settlement_side_mismatch")
        self.assertEqual(evidence.risks(plan, quotes=quotes(opp), stakes=(100, 100)), ())
        self.assertTrue(evidence.risks(build(opp)))
        self.assertEqual(evidence.risks(build(replace(opp, settlement_risk_codes=None, settlement_tiers=None))), ())
        self.assertTrue(evidence.risks(dict(plan, schema="pilot_plan/v3")))

    def test_score_is_required_even_for_verified_and_does_not_override_vetoes(self):
        for score in (None, False, "99", 59.99, 101, float("nan"), float("inf"), 10**400):
            with self.subTest(score=score):
                self.assertTrue(evidence.risks(build(_make_opp(extra={"identity_score": score}))))
        for change in (dict(identity_status="revoked"), dict(identity_status="mismatch"),
                       dict(identity_conflict=True), dict(settlement_conflict=True),
                       dict(settlement_status="incompatible"), dict(settlement_completed="different"),
                       dict(settlement_risk_codes=["unrecognized"]), dict(settlement_proof={})):
            self.assertTrue(evidence.risks(build(replace(candidate(), **change))))
        for score in (60.01, 100):
            self.assertEqual(evidence.risks(build(replace(candidate(), extra={"identity_score": score}))), ())

    def test_supplied_proof_is_checked_against_ordered_native_data(self):
        opp = _make_opp(extra={"identity_score": 75})
        self.assertEqual(evidence.risks(build(opp)), ())
        for key in ("pair", "rules_versions", "market_types", "sides"):
            proof = deepcopy(opp.settlement_proof)
            proof[key].reverse()
            self.assertTrue(evidence.risks(build(replace(opp, settlement_proof=proof))))
        for change in (dict(line="2.500001"), dict(period="half1"), dict(schema="invalid"),
                       dict(risk_codes=["settlement_scope_mismatch"])):
            self.assertTrue(evidence.risks(build(replace(opp, settlement_proof=dict(opp.settlement_proof, **change)))))

    def test_execution_order_must_reorder_only_the_bound_proof(self):
        opp = _make_opp(extra={"identity_score": 75})
        original = deepcopy(opp.settlement_proof)
        def reverse(value):
            return evidence.build_plan(value, value.legs[::-1], (200, 100), pilot_v2=True)
        plan = reverse(opp)
        self.assertEqual(evidence.risks(plan, quotes=quotes(opp)[::-1]), ())
        for key in ("pair", "rules_versions", "market_types", "sides"):
            self.assertEqual(plan["settlement_proof"][key], original[key][::-1])
        self.assertEqual(opp.settlement_proof, original)
        # A supplied proof already in execution order contradicts the actual input.
        bad = replace(opp, settlement_proof=deepcopy(plan["settlement_proof"]))
        self.assertTrue(evidence.risks(reverse(bad)))

    def test_hockey_overtime_single_and_opposite_regulation_double(self):
        from ..ingestion.contract import OVERTIME
        opp = candidate()
        for side, double in (("home", "X2"), ("away", "1X")):
            legs = tuple(replace(l, sport="icehockey", outcome=o, native_role=o, semantics=asdict(s))
                         for l, o, s in zip(opp.legs, (side, double), (
                             Semantics("winner", 2, scope=OVERTIME), Semantics("double_chance", 3))))
            row = replace(opp, legs=legs, sport="icehockey", market="crossot_" + side)
            self.assertEqual(evidence.risks(build(row), quotes=quotes(row)), ())
            self.assertEqual(evidence.risks(build(replace(row, legs=legs[::-1]))), ())
            for wrong in (replace(legs[1], outcome="12", native_role="12"),
                          replace(legs[1], semantics=dict(legs[1].semantics, scope=OVERTIME))):
                self.assertTrue(evidence.risks(build(replace(row, legs=(legs[0], wrong)))))
            self.assertTrue(evidence.risks(build(replace(row, market="cross_" + side))))
            soccer = (replace(legs[0], sport="soccer", semantics=asdict(Semantics("winner", 3))),
                      replace(legs[1], sport="soccer"))
            self.assertTrue(evidence.risks(build(replace(row, sport="soccer", legs=soccer))))

    def test_swapped_handicap_and_double_chance_keep_native_sides(self):
        from .pilot_engine import PilotGate
        opp = candidate()
        a, b = opp.legs
        for market, sides, roles, sems in (
            ("ah_-1.5", ("home", "away"), ("home", "home"),
             [Semantics("handicap", 2, unit="goals", line=x) for x in (-1.5, 1.5)]),
            ("cross_home", ("home", "X2"), ("home", "1X"),
             [Semantics("winner", 3), Semantics("double_chance", 3)]),
        ):
            legs = tuple(replace(l, outcome=o, native_role=r, semantics=asdict(s))
                         for l, o, r, s in zip((a, replace(b, home=opp.away, away=opp.home)), sides, roles, sems))
            def gate(row):
                return PilotGate.evaluate(row, now_ts=T0, dry_run=True, pilot_v2=True,
                                          allow_unverified_pilot=False, max_stake_eur=25)
            row = replace(opp, legs=legs, market=market)
            forged = replace(row, legs=(legs[0], replace(legs[1], native_role=sides[1],
                             semantics=legs[0].semantics if market.startswith("ah") else legs[1].semantics)))
            self.assertFalse(gate(forged).allowed)
            oriented = replace(row, legs=(replace(legs[0], native_orientation="same"),
                                          replace(legs[1], native_orientation="swapped")))
            self.assertTrue(gate(oriented).allowed, gate(oriented).blocks)
            self.assertEqual(evidence.risks(build(oriented), quotes=quotes(oriented)), ())
            for bad in (dict(native_role=sides[1]), dict(native_orientation="same"),
                        dict(native_orientation="unknown")):
                self.assertFalse(gate(replace(oriented, legs=(oriented.legs[0], replace(oriented.legs[1], **bad)))).allowed)

    def test_native_scope_and_complete_coverage_across_sports(self):
        opp = candidate()
        def market(sport, key, sides, sems):
            legs = tuple(replace(l, sport=sport, outcome=o, native_role=o, semantics=asdict(s))
                         for l, o, s in zip(opp.legs, sides, sems))
            return replace(opp, legs=legs, sport=sport, market=key)
        for row in (
            market("tennis", "h2h", ("home", "away"), [Semantics("winner", 2, scope="na")]*2),
            market("soccer", "btts", ("yes", "no"), [Semantics("btts", 2)]*2),
            market("soccer", "totals_2.5~totals_3.5", ("over", "under"),
                   [Semantics("totals", 2, unit="goals", line=x) for x in (2.5, 3.5)]),
            market("soccer", "dnb_home", ("home", "X2"),
                   [Semantics("draw_no_bet", 2), Semantics("double_chance", 3)]),
        ):
            with self.subTest(market=row.market):
                self.assertEqual(evidence.risks(build(row), quotes=quotes(row)), ())
                self.assertFalse(evidence.confirmation_conflict(vars(row.legs[0]), vars(row.legs[0]), pilot_v2=True))
        for row in (
            market("soccer", "h2h", ("home", "away"), [Semantics("winner", 3)]*2),
            market("soccer", "totals_3.5~totals_2.5", ("over", "under"),
                   [Semantics("totals", 2, unit="goals", line=x) for x in (3.5, 2.5)]),
            market("soccer", "btts", ("yes", "yes"), [Semantics("btts", 2)]*2),
            market("soccer", "btts", ("yes", "no"), [Semantics("btts", 2), Semantics("btts", 2, "half1")]),
        ):
            self.assertTrue(evidence.risks(build(row)))

    def test_quote_binding_includes_exact_price_native_ids_and_scope(self):
        opp = candidate()
        plan = build(opp)
        a, b = opp.legs
        for change in (dict(selection_id="other"), dict(fixture="other"), dict(market_id="other"),
                       dict(price="2.10001"), dict(event_start_at=T0+20), dict(native_role="over"),
                       dict(semantics=dict(b.semantics, way=2.0)), dict(semantics=dict(b.semantics, line=2.50000001))):
            self.assertTrue(evidence.risks(plan, quotes=(a, replace(b, **change))))
        for stakes in ((200, 100), (100., 100), (100,)):
            self.assertTrue(evidence.risks(plan, stakes=stakes))

    def test_substituted_leg_and_revoked_publication_cannot_create_a_new_plan(self):
        opp = candidate()
        a, b = opp.legs
        replaced = evidence.build_plan(opp, (a, replace(b, fixture="different")), (100, 100), pilot_v2=True)
        self.assertTrue(evidence.risks(replaced))
        for change in (dict(identity_blocked=True), dict(operator_blocked=True), dict(klass="revoked"),
                       dict(identity_status="revoked"), dict(identity_score=59), dict(is_live=True)):
            self.assertTrue(evidence.risks(build(replace(opp, event=change))))
        self.assertTrue(evidence.risks(build(replace(opp, is_live=True))))
        self.assertTrue(evidence.risks(build(replace(opp, legs=(a, replace(b, is_live=True))))))
        self.assertTrue(evidence.risks(build(replace(opp, legs=(a, replace(b, event_start_at=T0+1))))))
        for change in (dict(native_role="over"), dict(fixture="other"), dict(selection_id="other")):
            self.assertTrue(evidence.confirmation_conflict(vars(b), change, pilot_v2=True))

    def test_handicap_must_retain_exact_home_relative_sign(self):
        opp = candidate()
        sem = asdict(Semantics("handicap", 2, unit="goals", line=-1.5))
        legs = tuple(replace(l, outcome=o, native_role=o, semantics=sem) for l, o in zip(opp.legs, ("home", "away")))
        opp = replace(opp, market="ah_-1.5", legs=legs)
        self.assertEqual(evidence.risks(build(opp)), ())
        for wrong in (1.5, -1.50000000000001):
            bad = replace(legs[1], semantics=dict(sem, line=wrong))
            self.assertTrue(evidence.risks(build(replace(opp, legs=(legs[0], bad)))))

    def test_publication_identity_changes_invalidate_queued_evidence(self):
        row = dict(legs=[vars(l) for l in candidate().legs], identity_score=60, identity_verified=False)
        original = evidence.publication_scope(row)
        for change in (dict(identity_score=59), dict(identity_status="revoked"), dict(identity_verified=True),
                       dict(operator_blocked=True), dict(identity_valid_until=T0)):
            self.assertNotEqual(evidence.publication_scope(dict(row, **change)), original)

    def test_live_axis_at_policy_and_registry_ceiling(self):
        from .live_policy import semantics
        opp = candidate()
        plan = build(opp)
        current = [replace(l, semantics=semantics(opp.market, l)) for l in quotes(opp)]
        self.assertEqual(evidence.risks(plan, quotes=current), ())
        current[1].semantics["live_axis"] = "score:btts"
        self.assertTrue(evidence.risks(plan, quotes=current))
        for bookmaker in ("Stake", "Synottip", "NikeSK"):
            bad = deepcopy(plan)
            bad["legs"][0]["bookmaker"] = bookmaker
            self.assertTrue(evidence.risks(bad))


class Deadlines(unittest.TestCase):
    def test_storno_budget_and_external_deadlines_survive_removal_of_age_limits(self):
        bounds = dict(plan_at=180, preparation_at=170, start1_at=160, start2_at=165,
                      publication_at=None, price_at=None, identity_at=None, journal_max_at=100)
        with self.assertRaises(ValueError):
            PressDeadline.first(**bounds)
        with self.assertRaises(ValueError):
            storno_reserve()
        self.assertEqual(storno_reserve(pilot_v2=True), 5)
        self.assertEqual(PressDeadline.first(**bounds, pilot_v2=True).press_deadline_at, 155)
        bounds.update(ticket_storno_deadline_at=150, accepted_at=99, window_s=80, storno_activated=True,
                      reserve_s=5, confirmed2_at=100, prior_storno_at=(145,), pilot_v2=True)
        deadline = PressDeadline.second(**bounds)
        self.assertEqual((deadline.d1_at, deadline.d2_at), (145, 140))
        self.assertEqual(PressDeadline.second(**dict(bounds, identity_at=120)).press_deadline_at, 120)
        for change in (dict(confirmed2_at=98), dict(reserve_s=4), dict(storno_activated=False),
                       dict(prior_storno_at=(105,)), dict(plan_at=None), dict(price_at=0)):
            with self.assertRaises(ValueError):
                PressDeadline.second(**dict(bounds, **change))


class FinalPolicy(unittest.TestCase):
    def setUp(self):
        self.opp = candidate()
        self.policy = ExecutionPolicy(active_hours_start=None, active_hours_end=None,
                                      require_verified_postponement_settlement=True)

    def check_policy(self, now=T0, **changes):
        kwargs = dict(event={"pilot_plan": build(self.opp), "sport": self.opp.sport},
                      stakes_cents=(100, 100), identity_verified=False, roi_pct=22,
                      settlement_completed="unverified", settlement_status="unknown")
        return evaluate_pilot_policy(self.policy, quotes(self.opp), now, **{**kwargs, **changes})

    def test_age_and_missing_publication_do_not_override_prematch_or_caps(self):
        self.opp = replace(self.opp, legs=tuple(replace(l, confirmed_at=None, event_start_at=T0+1)
                                              for l in self.opp.legs))
        result = self.check_policy()
        self.assertTrue(result.allowed, result.block_codes)
        self.assertIn("settlement_postponement_different", result.warning_codes)
        self.assertIn("settlement_proof_missing", result.warning_codes)
        self.assertIn("identity_unverified", result.warning_codes)
        self.assertIn("event_already_started", self.check_policy(T0+1).block_codes)
        self.assertIn("policy_kill_switch", self.check_policy(kill_switch_active=True).block_codes)
        self.policy = replace(self.policy, per_leg_cap_cents=99)
        self.assertIn("policy_leg_limit", self.check_policy().block_codes)

    def test_forged_snapshot_mixed_evidence_and_expired_identity_block(self):
        self.opp = replace(self.opp, identity_valid_until=T0+1)
        self.assertTrue(self.check_policy().allowed)
        self.assertFalse(self.check_policy(T0+1).allowed)
        for change in (dict(identity_verified=True), dict(settlement_proof=None),
                       dict(settlement_status="incompatible"), dict(stakes_cents=(100, 200)),
                       dict(event={"pilot_plan": build(self.opp), "sport": "basketball"}),
                       dict(event={"pilot_plan": dict(build(self.opp), identity_score=59), "sport": "soccer"})):
            self.assertFalse(self.check_policy(**change).allowed)

    def test_duplicate_identity_and_selection_metadata_must_not_contradict_plan(self):
        event = {"pilot_plan": build(self.opp), "sport": self.opp.sport}
        for change in (dict(identity_score=55), dict(identity_verified=True), dict(market="btts"),
                       dict(legs=[{"bookmaker": "FortunaSK", "fixture": "other"}]),
                       dict(revalidation={"pilot": True}), dict(identity_valid_until=T0-1)):
            with self.subTest(field=tuple(change)):
                self.assertFalse(self.check_policy(event=dict(event, **change)).allowed)

    def machine(self, *, dry=False, receipts=True):
        event = {"pilot_plan": build(self.opp), "sport": self.opp.sport}
        if receipts:
            event["receipt_schema"] = "provider_receipt/v1"
        return ExecutionStateMachine.plan(
            self.enterContext(ExecutionJournal(":memory:")), "plan", "pair", legs=quotes(self.opp),
            event=event, policy=self.policy,
            now_ts=T0, pilot_stakes_cents=(100, 100), pilot_min_roi_bp=None if dry else 100,
            settlement_completed="unverified", settlement_status="unknown", identity_verified=False)

    def fill(self, *, price="2.1"):
        sm = self.machine()
        out = sm.begin_leg1_submit("begin", T0, prepared_deadline_at=T0+60)
        self.assertTrue(out.external_submit_allowed, out.details)
        self.assertFalse(sm.snapshot["identity_verified"])
        receipt = ProviderReceipt(bookmaker="FortunaSK", leg=1, fixture="fx-f-101", market_id="mkt-f-1",
                                  selection_id="sel-f-1", outcome="over", intent_id="pair:LEG1",
                                  status="accepted", proof_ref="test", provider_at=T0+1, observed_at=T0+1,
                                  ticket_id="t", accepted_cents=100, accepted_odds=price, accepted_at=T0+1,
                                  storno_activated=True, ticket_storno_deadline_at=T0+65)
        sm.confirm_leg1("fill", T0+1, ticket_id="t", accepted_cents=100,
                        accepted_odds=price, accepted_at=T0+1, storno_activated=True,
                        provider_proof=provider_proof(receipt), pressed_at=T0+.5,
                        press_deadline=PressDeadline(1, None, None, T0+55, T0),
                        ticket_storno_deadline_at=T0+65)
        return sm

    def test_dry_sizing_never_authorizes_v2_and_no_reserve_cannot_open_exposure(self):
        for dry, receipts, seconds in ((True, True, 60), (False, False, 60), (False, True, 5), (False, True, 4)):
            sm = self.machine(dry=dry, receipts=receipts)
            out = sm.begin_leg1_submit("begin", T0, prepared_deadline_at=T0+seconds)
            self.assertFalse(out.external_submit_allowed)
            self.assertFalse(sm.journal.list_intents("pair"))

    def test_any_price_change_at_recalc_or_final_barrier_requires_storno(self):
        for stage in ("fill", "recalc", "last"):
            sm = self.fill(price="2.11" if stage == "fill" else "2.10")
            quote = replace(sm.leg2, price="2.11" if stage == "recalc" else "2.10", confirmed_at=T0+2)
            sm.enter_leg2_recalc("calc", T0+2, leg2_quote=quote)
            if stage == "last":
                sm.evaluate_and_begin_leg2_submit("hedge", T0+3, leg2_quote=replace(quote, price="2.09"))
            self.assertEqual(sm.state, ExecutionState.LEG2_REJECTED_STORNO_NEEDED)
            self.assertEqual(len(sm.journal.list_intents("pair")), 1)
            self.assertTrue(sm.begin_storno("cancel", T0+4).external_submit_allowed)

    def test_hedge_requires_post_fill_observation_and_strict_earliest_reserve(self):
        for confirmed, now, allowed in ((0, 3, False), (4, 3, False), (2, 54, True), (2, 55, False)):
            with self.subTest(confirmed=confirmed, now=now):
                sm = self.fill()
                quote = replace(sm.leg2, confirmed_at=T0+confirmed)
                sm.enter_leg2_recalc("calc", T0+2, leg2_quote=quote)
                out = sm.evaluate_and_begin_leg2_submit("hedge", T0+now, leg2_quote=quote,
                                                       storno_safety_margin_sec=0)
                self.assertEqual(out.external_submit_allowed, allowed, out.details)
                if not allowed:
                    self.assertTrue(sm.begin_storno("cancel", T0+now+1).external_submit_allowed)

    def test_snapshot_modification_cannot_authorize_hedge_or_prevent_cancellation(self):
        sm = self.fill()
        quote = replace(sm.leg2, confirmed_at=T0+2)
        sm.enter_leg2_recalc("calc", T0+2, leg2_quote=quote)
        snapshot = deepcopy(sm.snapshot)
        snapshot["event"]["pilot_plan"]["identity_score"] = 100
        sm.journal.connection.execute("UPDATE executions SET snapshot_json=?", (json.dumps(snapshot),))
        out = sm.evaluate_and_begin_leg2_submit("hedge", T0+3)
        self.assertFalse(out.external_submit_allowed)
        self.assertTrue(sm.begin_storno("cancel", T0+4).external_submit_allowed)
