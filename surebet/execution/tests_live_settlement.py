"""Offline evidence covering the publication, durable PLAN and both pilot intents."""
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
import json
import unittest
from unittest.mock import Mock, patch

from . import settlement_gate
from .journal import ExecutionJournal, ExecutionState
from .pilot_engine import PilotEngine, PilotGate
from .pilot_exec_bridge import _dispatch_identity, arb_opp_to_pilot_opportunity
from .policy import ExecutionPolicy, LegQuote
from .state_machine import ExecutionStateMachine
from .tests_settlement_gate import _wire


def lab_semantics():
    from ..ingestion.contract import Semantics
    from ..inspector.arb import _sem_dict
    return _sem_dict(Semantics("totals", 2, unit="goals", line=2.5))


def lab_plan(legs, stakes=(100, 100)):
    proof = dict(_wire(), pair=[leg.bookmaker for leg in legs], sides=[leg.outcome for leg in legs])
    return {
        "sport": "soccer", "competition": "Lab Cup", "market_id": "totals_2.5",
        "settlement_proof": proof, "settlement_risk_codes": [],
        "settlement_tiers": {"completed": "verified", "postponement": "verified"},
        "legs": [
            dict(bookmaker=leg.bookmaker, fixture=leg.fixture, market_id=leg.market_id,
                 selection_id=leg.selection_id, outcome=leg.outcome, stake_cents=stake,
                 type_id=typ, rules_version=version, period="match", unit="goals", line="2.5")
            for leg, stake, typ, version in zip(legs, stakes, ("total-a", "total-b"), ("a-v1", "b-v2"))
        ],
    }


@contextmanager
def reviewed(plan):
    """Only substitute external rules; leave the policy and evidence checks in place."""
    ref = settlement_gate.SettlementProof.from_wire(plan["settlement_proof"])
    with patch.object(settlement_gate, "_APPROVED", (ref,)), \
            patch("surebet.settlement_tiers.pilot_totals_risks", return_value=()):
        yield


def lab_opp(opp, order=None):
    """Supply the lab market's native records, preserving deliberate fault inputs."""
    from .pilot_contracts import pilot_pair
    if len(opp.legs) != 2 or (opp.sport, opp.market) != ("soccer", "totals_2.5"):
        return opp
    order = order or pilot_pair([l.bookmaker for l in opp.legs], dry_run=False)
    if not order:
        return opp
    by_book = {l.bookmaker: l for l in opp.legs}
    plan = lab_plan([by_book[b] for b in order])
    fields = {l["bookmaker"]: l for l in plan["legs"]}
    legs = tuple(replace(l, sport=l.sport or "soccer", league=l.league or "Lab Cup",
                         native_role=l.outcome if l.native_role is None else l.native_role,
                         type_id=l.type_id or fields[l.bookmaker]["type_id"],
                         rules_version=fields[l.bookmaker]["rules_version"],
                         semantics=l.semantics if l.semantics is not None else lab_semantics())
                 for l in opp.legs)
    return replace(opp, legs=legs, competition="Lab Cup", settlement_proof=plan["settlement_proof"],
                   settlement_risk_codes=[], settlement_tiers=(
                       opp.settlement_tiers if opp.settlement_tiers is not None else plan["settlement_tiers"]))


def lab_rules(pair=("FortunaSK", "NikeSK"), sides=("over", "under")):
    return reviewed({"settlement_proof": dict(_wire(), pair=list(pair), sides=list(sides))})


class SimulatedEngine(PilotEngine):
    """Model the broker boundary for legacy mock transports, never real adapters."""
    def _micro_grant(self):
        return None

    def _broker_bound(self, first, second):
        return True

    def execute_opportunity(self, opportunity, **kwargs):
        from .pilot_contracts import PilotSubmitRequest, pilot_pair
        order = pilot_pair([l.bookmaker for l in opportunity.legs], dry_run=False)
        # Old mock adapters require a local guard marker. The real engine
        # neither creates it nor sends it over the broker socket.
        with lab_rules(order or ("FortunaSK", "NikeSK")), patch(
                "surebet.execution.pilot_engine.PilotSubmitRequest",
                lambda **kw: PilotSubmitRequest(**{"armed_token": "simulation", **kw})):
            return super().execute_opportunity(opportunity, **kwargs)


def lab_row(row):
    from .tests_pilot_engine import _make_opp
    plan = lab_plan(_make_opp().legs)
    row.update(settlement_proof=plan["settlement_proof"], settlement_risk_codes=[],
               settlement_tiers=plan["settlement_tiers"])
    row["event"].update(sport="soccer", league="Lab Cup")
    for leg, fields in zip(row["legs"], plan["legs"]):
        leg.update(type_id=fields["type_id"], rules_version=fields["rules_version"],
                   sport="soccer", native_competition="Lab Cup", native_role=leg["outcome"],
                   semantics=lab_semantics())
    for proof in row["revalidation"]["legs"]:
        proof["native_role"] = proof["outcome"]
        proof.pop("semantics", None)  # Actual selection confirmations carry the role, not the market.
    return row


class Publication(unittest.TestCase):
    def setUp(self):
        from .tests_r38_dispatch import published, NOW
        self.now = NOW
        self.row = lab_row(published())
        self.enterContext(reviewed(self.row))

    def gate(self, row, dry=False):
        opp = arb_opp_to_pilot_opportunity(row, now_ts=self.now, live_mode=not dry)
        self.assertIsNotNone(opp)
        return PilotGate.evaluate(opp, now_ts=self.now, allow_unverified_pilot=False,
                                  dry_run=dry, max_stake_eur=2, live_bp=None if dry else 100)

    def test_partial_or_mixed_evidence_cannot_enter_either_live_path(self):
        self.assertTrue(self.gate(self.row).allowed)
        for field in ("settlement_proof", "settlement_risk_codes", "settlement_tiers"):
            row = deepcopy(self.row)
            row.pop(field)
            with self.subTest(field=field):
                self.assertFalse(self.gate(row).allowed)
                if field != "settlement_tiers":  # DRY still requires its original completed tier.
                    self.assertTrue(self.gate(row, dry=True).allowed)
        for field in ("risk_codes", "exception_status", "schema", "rules_versions"):
            row = deepcopy(self.row)
            row["settlement_proof"].pop(field)
            with self.subTest(field=field):
                self.assertFalse(self.gate(row).allowed)

    def test_published_snapshot_is_detached_and_revoked_by_rules_change(self):
        before = _dispatch_identity(self.row)
        opp = arb_opp_to_pilot_opportunity(self.row, now_ts=self.now, live_mode=True)
        self.row["settlement_proof"]["exception_status"]["correction"] = "different"
        self.assertNotEqual(before, _dispatch_identity(self.row))
        self.assertEqual(opp.settlement_proof["exception_status"]["correction"], "verified")
        self.assertFalse(self.gate(self.row).allowed)

    def test_native_regulation_totals_survive_reordering_and_json_as_canonical_v1(self):
        from ..ingestion.contract import Semantics
        from ..inspector.arb import _sem_dict
        from .pilot_settlement import build_plan, risks
        for reverse in (False, True):
            row = deepcopy(self.row)
            for entry in row["legs"]:
                entry["semantics"] = _sem_dict(Semantics("totals", 2, unit="goals", line=2.5))
            if reverse:
                row["legs"].reverse()
                row = json.loads(json.dumps(row))
            with self.subTest(reverse=reverse):
                self.assertTrue(self.gate(row).allowed)
                opp = arb_opp_to_pilot_opportunity(row, now_ts=self.now, live_mode=True)
                legs = sorted(opp.legs, key=lambda leg: leg.bookmaker)
                plan = build_plan(opp, legs, (100, 100))
                self.assertEqual([leg["line"] for leg in plan["legs"]], ["2.5", "2.5"])
                self.assertEqual([leg["outcome"] for leg in plan["legs"]], ["over", "under"])
                self.assertEqual(risks(plan, quotes=legs), ())

    def test_native_role_must_agree_even_if_revalidation_repeats_the_error(self):
        from .pilot_settlement import publication_scope
        for i in (0, 1):
            for role in (None, "", self.row["legs"][1-i]["outcome"]):
                row = deepcopy(self.row)
                leg = row["legs"][i]
                proof = next(p for p in row["revalidation"]["legs"] if p["bookmaker"] == leg["bookmaker"])
                for entry in (leg, proof):
                    if role is None:
                        entry.pop("native_role", None)
                    else:
                        entry["native_role"] = role
                with self.subTest(leg=i, role=role):
                    self.assertFalse(self.gate(row).allowed)
                    self.assertNotEqual(publication_scope(row), publication_scope(self.row))
                    self.assertNotEqual(_dispatch_identity(row), _dispatch_identity(self.row))

    def test_conflict_in_revalidation_alone_revokes_a_queued_claim(self):
        for i in (0, 1):
            for change in (dict(native_role=None), dict(settlement_warning="unverified"),
                           dict(semantics=dict(lab_semantics(), way=3))):
                row = deepcopy(self.row)
                row["revalidation"]["legs"][i].update(change)
                with self.subTest(leg=i, fields=tuple(change)):
                    self.assertFalse(self.gate(row).allowed)
                    self.assertNotEqual(_dispatch_identity(row), _dispatch_identity(self.row))

    def test_leg_conflicts_and_incomplete_semantics_revoke_either_selection(self):
        from .pilot_settlement import publication_scope
        for i in (0, 1):
            for field, value in (
                ("settlement_postponement", "different"), ("settlement_warning", "unverified"),
                ("settlement_completed", "different"), ("settlement_verified", False),
                ("settlement_warning_reason", "unknown"), ("postponement_tier", "unverified"),
                ("settlement_status", "incompatible"), ("settlement_risk_codes", ["unknown"]),
            ):
                row = deepcopy(self.row)
                row["legs"][i][field] = value
                with self.subTest(leg=i, field=field):
                    self.assertFalse(self.gate(row).allowed)
                    self.assertNotEqual(publication_scope(row), publication_scope(self.row))
                    self.assertNotEqual(_dispatch_identity(row), _dispatch_identity(self.row))
            for field, value in (
                ("way", 3), ("way", 2.0), ("parts", [{"family": "winner", "way": 3}]),
                ("parts", None), ("side", "home"), ("scope", "overtime"), ("scope", "na"),
                ("ot", True), ("line", 2.5000000000000004), ("line", 2.4999999999999996),
                ("line", "2.50"), ("line", True), ("spread", 3.5), ("postponement", "different"),
            ):
                row = deepcopy(self.row)
                row["legs"][i]["semantics"][field] = value
                with self.subTest(leg=i, field=field, value=value):
                    self.assertFalse(self.gate(row).allowed)
                    self.assertNotEqual(publication_scope(row), publication_scope(self.row))
            for field in ("family", "way", "line", "scope", "unit", "period", "side", "parts"):
                row = deepcopy(self.row)
                row["legs"][i]["semantics"].pop(field, None)
                with self.subTest(leg=i, missing=field):
                    self.assertFalse(self.gate(row).allowed)

    def test_fresh_quote_cannot_change_native_scope_at_either_barrier(self):
        from .pilot_settlement import build_plan, risks
        opp = arb_opp_to_pilot_opportunity(self.row, now_ts=self.now, live_mode=True)
        plan = build_plan(opp, opp.legs, (100, 100))
        self.assertEqual(risks(plan, quotes=opp.legs), ())
        for i in (0, 1):
            for change in (dict(way=3), dict(parts=[{}]), dict(scope="overtime"),
                           dict(line=2.5000000000000004), dict(ot=True)):
                quotes = list(opp.legs)
                quotes[i] = replace(quotes[i], semantics={**quotes[i].semantics, **change})
                with self.subTest(leg=i, change=change):
                    self.assertIn("settlement_scope_mismatch", risks(plan, quotes=quotes))

    def test_lane_publishes_an_independent_copy_of_proof_and_scope(self):
        from ..inspector.tests import _Clock
        from ..inspector.tests_proof_gates import _row, _lane_with
        clock = _Clock()
        row = _row(clock)
        row["settlement_proof"] = _wire()
        row["legs"][0]["semantics"] = {"period": "match"}
        lane = _lane_with(clock, row, None)
        view, = lane.view(True, history_ctx={}, pilot_only=True)
        row["settlement_proof"]["risk_codes"].append("settlement_risk_unknown")
        row["legs"][0]["semantics"]["period"] = "1h"
        self.assertEqual(view["settlement_proof"]["risk_codes"], [])
        self.assertEqual(view["legs"][0]["semantics"]["period"], "match")

    def test_detector_publication_keeps_an_explicit_proof_and_never_completes_an_old_one(self):
        from datetime import datetime, timezone
        from ..inspector.arb import ArbSearch
        from ..models import Event, Leg, Surebet
        event = Event("e", "soccer", "Lab Cup", "Home", "Away", datetime.fromtimestamp(self.now+60, timezone.utc))
        sb = Surebet(event, "totals_2.5", 1., 2., [
            Leg("over", "FortunaSK", 2.10, 1.), Leg("under", "NikeSK", 2.10, 1.)])
        arb = ArbSearch(Mock(), clock=lambda: self.now)
        def publish():
            return arb._record(sb, False, 30, self.now, {}, {}, False)
        self.assertIn("settlement_proof_missing", publish()["settlement_risk_codes"])
        sb.settlement_proof = deepcopy(self.row["settlement_proof"])
        self.assertIn("settlement_proof_missing", publish()["settlement_risk_codes"])
        sb.settlement_risk_codes = ["settlement_line_mismatch"]
        row = publish()
        sb.settlement_proof["exception_status"].clear()
        self.assertEqual(row["settlement_proof"], self.row["settlement_proof"])
        self.assertIn("settlement_line_mismatch", row["settlement_risk_codes"])

    def test_actual_scope_and_conflicting_publication_signals_win(self):
        for alter in (
            lambda r: r["legs"][0].update(type_id="other"),
            lambda r: r["legs"][1].update(rules_version="old"),
            lambda r: r["legs"][0]["semantics"].update(period="1h"),
            lambda r: r["legs"][1]["semantics"].update(line="2.50"),
            lambda r: r["legs"][1]["semantics"].update(unit="points"),
            lambda r: r["legs"][1]["semantics"].update(ot=True),
            lambda r: r["legs"][1]["semantics"].update(scope="overtime"),
            lambda r: r["legs"][0].update(league="Other Cup"),
            lambda r: r["event"].update(market="1h_totals_2.5"),
            lambda r: r["event"].update(rules_versions=["different", "old"]),
            lambda r: r.update(market_id="other"),
            lambda r: r.update(sides=["under", "over"]),
            lambda r: r.update(pair=["NikeSK", "FortunaSK"]),
            lambda r: r["legs"][0].update(exception_status={}),
            lambda r: r.update(risk_codes=["unresolved"]),
            lambda r: r["legs"][0].update(native_competition="Other Cup"),
            lambda r: r.update(settlement_completed="different"),
            lambda r: r["event"].update(settlement_postponement="different"),
            lambda r: r.update(settlement_warning="unresolved"),
            lambda r: r["settlement_risk_codes"].append("opaque"),
            lambda r: r["settlement_proof"].update(schema="settlement_proof/v2"),
            lambda r: r["settlement_proof"]["sides"].reverse(),
        ):
            row = deepcopy(self.row)
            alter(row)
            with self.subTest(line=alter.__code__.co_firstlineno):
                result = self.gate(row)
                self.assertFalse(result.allowed)
                self.assertNotIn("opaque", repr(result.blocks))


class Transport(unittest.TestCase):
    def test_no_direct_or_mixed_client_authority(self):
        from .pilot_exec_bridge import UnixSocketBookmakerAdapter, UnixSocketExecAuditStore
        engine = PilotEngine.__new__(PilotEngine)
        client = engine._exec_client = Mock()
        engine.audit_store = UnixSocketExecAuditStore(client)
        a = UnixSocketBookmakerAdapter("FortunaSK", client)
        b = UnixSocketBookmakerAdapter("NikeSK", client)
        self.assertTrue(engine._broker_bound(a, b))
        self.assertFalse(engine._broker_bound(a, object()))
        self.assertFalse(engine._broker_bound(a, UnixSocketBookmakerAdapter("NikeSK", Mock())))
        engine.audit_store = UnixSocketExecAuditStore(Mock())
        self.assertFalse(engine._broker_bound(a, b))

    def test_old_broker_or_partial_submit_never_authorizes(self):
        from .pilot_contracts import LegRole, PilotSubmitRequest, PilotError
        from .pilot_exec_bridge import UnixSocketBookmakerAdapter, UnixSocketExecAuditStore
        from .tests_pilot_engine import T0, _make_opp
        from .pilot_audit import generate_attempt_id
        client = Mock()
        aid = generate_attempt_id(T0)
        plan = lab_plan(_make_opp().legs)
        leg = plan["legs"][0]
        self.enterContext(lab_rules())
        store = UnixSocketExecAuditStore(client)
        client.call.return_value = dict(ok=True, attempt_id=aid, dry_run=False)
        with self.assertRaises(PilotError):
            store.start_attempt(attempt_id=aid, started_at=T0, dry_run=False, pilot_plan=plan)
        client.call.reset_mock()
        a = UnixSocketBookmakerAdapter("FortunaSK", client)
        req = PilotSubmitRequest(aid, "execution", "intent", "cmd", LegRole.LEG1, "FortunaSK", 100, "2.10", T0,
                                 **{k: leg[k] for k in ("fixture", "selection_id", "market_id", "outcome")})
        a.browser_proof = lambda _: True
        from .adapters.submit_trace import PressDeadline
        a.press_deadline = PressDeadline(1, None, None, T0+1, T0)
        for bad in (None, {}, dict(plan, settlement_risk_codes=None)):
            a.pilot_plan = bad
            with self.assertRaises(PilotError):
                a.submit_leg(req, dry_run=False)
            client.call.assert_not_called()
        a.pilot_plan = plan
        for change in (dict(stake_cents=200), dict(armed_token=True), dict(intent_id="")):
            with self.subTest(field=tuple(change)):
                with self.assertRaises(PilotError):
                    a.submit_leg(replace(req, **change), dry_run=False)
                client.call.assert_not_called()
        client.call.return_value = {"ok": True, "result": {}}
        a.submit_leg(req, dry_run=False)
        self.assertNotIn("armed_token", client.call.call_args.args[0]["request"])


class DurablePlan(unittest.TestCase):
    def setUp(self):
        self.now = 1797418800.
        self.legs = tuple(LegQuote(book, "2.10", side, fixture="f", market_id="m", selection_id=side,
                                   confirmed_at=self.now - 1, event_start_at=self.now + 3600, semantics=lab_semantics())
                          for book, side in (("FortunaSK", "over"), ("NikeSK", "under")))
        self.plan = lab_plan(self.legs)
        self.enterContext(reviewed(self.plan))

    def machine(self, event):
        journal = self.enterContext(ExecutionJournal(":memory:"))
        return ExecutionStateMachine.plan(
            journal, "plan", "pair", legs=self.legs, event=event, now_ts=self.now,
            policy=ExecutionPolicy(active_hours_start=None, active_hours_end=None),
            pilot_stakes_cents=(100, 100), pilot_min_roi_bp=100)

    def test_legacy_or_partial_plan_never_authorizes_a_new_pilot_intent(self):
        for event in (None, {}, {"pilot_plan": None}, {"pilot_plan": dict(self.plan, settlement_proof=None)},
                      {"pilot_plan": dict(self.plan, settlement_risk_codes=None)}):
            with self.subTest(keys=tuple(event or ())):
                sm = self.machine(event)
                self.assertFalse(sm.begin_leg1_submit("begin", self.now).external_submit_allowed)
                self.assertFalse(sm.journal.list_intents("pair"))

    def test_legacy_sizing_and_cross_version_event_never_downgrade(self):
        for event, floor in ((None, None), ({"settlement_proof": self.plan["settlement_proof"]}, None),
                              ({"pilot_plan": self.plan, "settlement_risk_codes": ["conflict"]}, 100),
                              ({"pilot_plan": self.plan, "sport": "soccer", "line": "3.5"}, 100),
                             ({"pilot_plan": self.plan, "sport": "other"}, 100)):
            with self.subTest(keys=tuple(event or ())):
                sm = ExecutionStateMachine.plan(self.enterContext(ExecutionJournal(":memory:")), "plan", "pair",
                    legs=self.legs, event=event, now_ts=self.now,
                    policy=ExecutionPolicy(active_hours_start=None, active_hours_end=None),
                    pilot_stakes_cents=(100, 100), pilot_min_roi_bp=floor)
                self.assertFalse(sm.begin_leg1_submit("begin", self.now).external_submit_allowed)

    def test_both_checks_use_durable_evidence_and_preserve_protection(self):
        for fault in ("none", "first", "second", "snapshot", "payload", "wrong_selection"):
            with self.subTest(fault=fault):
                plan = deepcopy(self.plan)
                if fault == "wrong_selection":
                    plan["legs"][1]["selection_id"] = "different"
                sm = self.machine({"pilot_plan": plan, "sport": "soccer"})
                self.assertEqual(sm.snapshot["event"].get("pilot_plan"), plan)
                self.assertEqual(sm.journal.list_entries("pair")[0].payload["event"]["pilot_plan"], plan)
                with patch.object(settlement_gate, "_APPROVED", () if fault == "first" else settlement_gate._APPROVED):
                    out = sm.begin_leg1_submit("begin", self.now)
                if fault in ("first", "wrong_selection"):
                    self.assertFalse(out.external_submit_allowed)
                    continue
                self.assertTrue(out.external_submit_allowed, out.details)
                sm.confirm_leg1("fill", self.now + 1, ticket_id="t", accepted_cents=100,
                                accepted_odds="2.10", accepted_at=self.now + 1, storno_activated=True)
                quote = replace(sm.leg2, confirmed_at=self.now + 2)
                sm.enter_leg2_recalc("calc", self.now + 2, leg2_quote=quote)
                if fault == "snapshot":
                    snap = deepcopy(sm.snapshot)
                    snap["event"].pop("pilot_plan")
                    sm.journal.connection.execute("UPDATE executions SET snapshot_json=?", (json.dumps(snap),))
                if fault == "payload":
                    sm.journal.connection.execute("DROP TRIGGER journal_entries_no_update")
                    sm.journal.connection.execute("UPDATE journal_entries SET payload_json='{}' WHERE command_kind='PLAN'")
                with patch.object(settlement_gate, "_APPROVED", () if fault == "second" else settlement_gate._APPROVED):
                    out = sm.evaluate_and_begin_leg2_submit("hedge", self.now + 3, leg2_quote=quote)
                self.assertEqual(out.external_submit_allowed, fault == "none", out.details)
                if fault != "none":
                    self.assertEqual(sm.state, ExecutionState.LEG2_REJECTED_STORNO_NEEDED)
                    self.assertTrue(sm.begin_storno("cancel", self.now + 4).external_submit_allowed)
