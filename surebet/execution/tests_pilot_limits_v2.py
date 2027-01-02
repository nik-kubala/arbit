"""Offline only: the repeatable pilot's limits, automatic grants, page balances and recovery."""
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from ..inspector.redesign.bettracker_schema import migrate
from ..inspector.redesign.bettracker_store import Ledger
from ..inspector.tests_bettracker_history import _cmd
from ..inspector.tests_bettracker_v2 import configure
from . import live_policy as live, pilot_engine, pilot_settlement, tests_broker_financial
from .adapter import PrepareStatus
from .journal import ExecutionJournal, JournalIntegrityError
from .pilot_contracts import (PILOT_POLICY_LEGACY, PILOT_POLICY_V2, PILOT_V2_LIMITS, PilotAttemptStatus,
                              PilotConflictError, PilotPageBalance, PilotPreconditionError, PilotPrepareResult,
                              PilotUnavailableError, PilotValidationError)
from .pilot_exec_bridge import UnixSocketExecAuditStore
from .pilot_ledger import (PilotArbComplete, PilotLedgerBridge, PilotLedgerError, PilotLegFill,
                           PilotStornoConfirmed, PilotUncertainRecord)
from .pilot_micro import MicroGrant, PilotGrant, PilotTariff, check_pilot_enable_tx
from .pilot_store import _FINANCE_V1, PilotStore
from .tests_live_settlement import lab_plan, lab_semantics, reviewed
from .tests_pilot_engine import T0 as ENGINE_T0, _make_opp
from .tests_pilot_exit import A, broker
from .tests_pilot_warm_parallel import _seed_logged_in_sessions
from .tests_ticket_status_bridge import _fixture_statuses

PAIR = ("FortunaSK", "NikeSK")
LIVE = {"PHASE_B_LIVE_EXECUTION": "1"}
T0 = datetime(2026, 12, 16, 11, tzinfo=ZoneInfo("Europe/Bratislava")).timestamp()
MARKET = "totals_2.5"


def plan_v2(stakes=(1200, 1100), prices=("21/10", "23/10"), **changes):
    legacy = lab_plan(_make_opp().legs, stakes)
    legs = [{**{k: v for k, v in leg.items() if k not in ("period", "unit", "line")}, "native_role": leg["outcome"],
             "native_orientation": "same", "semantics": dict(lab_semantics(), parts=[]),
             "event_start_at": T0 + 2 * 86400, "price": price}
            for leg, price in zip(legacy["legs"], prices)]
    return {**legacy, **dict(schema="pilot_plan/v2", identity_score=75, identity_verified=True,
                             identity_status="verified", identity_valid_until=None, settlement="verified",
                             settlement_completed="verified", settlement_status="compatible", legs=legs), **changes}


def evidence(now=T0, **changes):
    return {**dict(schema="pilot_costs/v2", revision="a" * 40, pair=list(PAIR), market_id=MARKET,
                   outcomes=["leg1", "leg2"], costs=[[0] * 24, [0] * 24], source="lab-review",
                   observed_at=now - 1, expires_at=now + 90), **changes}


class Lab(unittest.TestCase):
    def setUp(self):
        self.now = T0
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = self.root / "pilot.db"
        self.store = self.open()
        migrate(None, self.root / "ledger.db", now=self.us() - 1)
        self.ledger = self.enterContext(Ledger(self.root / "ledger.db", now=self.us))
        self.accounts = tuple(configure(self.ledger, key, self.us() - 1) for key in ("fortuna", "nike"))
        self.bridge = PilotLedgerBridge(self.ledger)
        self.journal = self.enterContext(ExecutionJournal(self.root / "journal.db"))
        self.enterContext(reviewed(self.plan()))
        self.store.update_config({"pilot_policy": PILOT_POLICY_V2})

    def open(self):
        return self.enterContext(PilotStore(self.path, clock=lambda: self.now, env=LIVE))

    def us(self):
        return int(self.now * 1_000_000)

    def plan(self, *args, **changes):
        return plan_v2(*args, **changes)

    def pages(self, amounts=(10_000, 10_000), at=None):
        return tuple(PilotPageBalance(b, a, self.now if at is None else at) for b, a in zip(PAIR, amounts))

    def arm(self, store=None):
        store = store or self.store
        _seed_logged_in_sessions(store, self.now)
        with self.bridge.submission_snapshot() as db:
            return store.update_config({"mode": "live"}, env=LIVE,
                                       check_finance=lambda: check_pilot_enable_tx(self.bridge, db, store))

    def grant(self, aid="attempt1", stakes=(1200, 1100), prices=("21/10", "23/10"), **changes):
        args = dict(mode="LIVE", attempt_id=aid, opportunity_id="opp-" + aid, plan=self.plan(stakes, prices),
                    tariff=PilotTariff.from_wire(evidence(self.now)), policy=self.store.live_policy(), now=self.now)
        args.update(changes)
        return PilotGrant.authorize(**args)

    def admission(self, grant, **changes):
        event = dict(canonical_id=grant.attempt_id, sport="soccer", home="Home " + grant.attempt_id,
                     away="Away", start=T0 + 7200,
                     legs=[dict(bookmaker=b, fixture=grant.attempt_id, outcome=o, semantics=dict(
                         lab_semantics(), live_axis="score:total")) for b, o in zip(PAIR, ("over", "under"))])
        args = dict(attempt_id=grant.attempt_id, execution_id="pilot-" + grant.attempt_id, mode="LIVE",
                    started_at=self.now,
                    match_name="A - B", sport="soccer", market="totals_2.5", unverified_pilot_override=False,
                    require_mode_armed=True, pair=PAIR, position=event, expected_policy=self.store.live_policy(),
                    decision=("opp-" + grant.attempt_id, None, [
                        dict(bookmaker=b, planned_cents=c) for b, c in zip(PAIR, grant.stakes_cents)]))
        return {**args, **changes}

    def reserve(self, grant, balances=None, store=None, **changes):
        return grant.reserve(self.bridge, store or self.store, balances or self.pages(),
                             self.admission(grant, **changes), self.journal)

    def check(self, grant, phase, balances=None, claimed=False):
        with self.bridge.submission_snapshot() as db, self.store._sync_transaction(guard=True):
            grant.check_tx(self.bridge, db, self.store, balances or self.pages(), self.store.live_policy(),
                           phase, claimed=claimed)

    def claim(self, grant, phase, balances=None, **changes):
        args = dict(attempt_id=grant.attempt_id, opportunity_id="opp-" + grant.attempt_id, phase=phase,
                    intent_id=f"pilot-{grant.attempt_id}:{phase}", cents=grant.stakes_cents[phase == "LEG2"],
                    submitted_at=self.now)
        args.update(changes)
        with self.bridge.submission_snapshot() as db:
            self.store.claim_submit(**args, grant=grant, check_finance=lambda: grant.check_tx(
                self.bridge, db, self.store, balances or self.pages(), self.store.live_policy(), phase))

    def fill(self, grant, leg):
        return PilotLegFill(audit_attempt_id=grant.attempt_id, bookmaker=PAIR[leg - 1],
                            ticket_id=f"{grant.attempt_id}-{leg}", stake_cents=grant.stakes_cents[leg - 1],
                            odds=("2.1", "2.3")[leg - 1], accepted_us=self.us(), home="A", away="B",
                            outcome=("over", "under")[leg - 1])

    def accept(self, grant, leg, first=None):
        phase = f"LEG{leg}"
        self.now += 1
        if leg == 1:
            first = self.bridge.record_leg1_placed(self.fill(grant, 1))
        else:
            self.bridge.record_arb_complete(PilotArbComplete(
                grant.attempt_id, first.op_id, first.ticket_id, f"{grant.attempt_id}-1", grant.stakes_cents[0],
                "2.1", self.fill(grant, 2), 1))
        self.store.observe_submit(grant.attempt_id, phase, grant.stakes_cents[leg - 1])
        self.store.resolve_submit(grant.attempt_id, phase, "ACCEPTED")
        return first

    def finish(self, grant, status, **changes):
        args = dict(status=status, execution_state=status.value, finished_at=self.now, counts_toward_daily_cap=False)
        self.store.finalize_attempt(grant.attempt_id, **{**args, **changes})

    def hedge(self, aid, stakes=(200, 200)):
        grant = self.grant(aid, stakes, ("21/10", "21/10"))
        self.reserve(grant)
        self.claim(grant, "LEG1")
        first = self.accept(grant, 1)
        self.claim(grant, "LEG2")
        self.accept(grant, 2, first)
        self.finish(grant, PilotAttemptStatus.HEDGED)
        return grant

    def refuse(self, code, call, *args, **kwargs):
        with self.assertRaises((PilotConflictError, PilotLedgerError, PilotPreconditionError)) as denied:
            call(*args, **kwargs)
        self.assertEqual(denied.exception.code, code)


class Limits(Lab):
    def test_exact_ceilings(self):
        self.assertEqual((PILOT_V2_LIMITS.total_cents, PILOT_V2_LIMITS.leg_cents, PILOT_V2_LIMITS.daily_tickets,
                          PILOT_V2_LIMITS.attempt_loss_cents, PILOT_V2_LIMITS.daily_loss_cents,
                          PILOT_V2_LIMITS.min_roi_bp), (2500, 2400, 3, 2500, 100_000, 100))
        for stakes in ((2400, 100), (100, 2400), (1300, 1200), (100, 100)):
            live.check_pilot_stakes(stakes, (0, 0))
        for stakes, costs, code in (((2500, 100), (0, 0), "stake_limit"), ((1300, 1300), (0, 0), "stake_limit"),
                                    ((2400, 200), (0, 0), "stake_limit"), ((150, 100), (0, 0), "stake_limit"),
                                    ((0, 100), (0, 0), "stake_limit"), ((True, 100), (0, 0), "stake_limit"),
                                    ((100.0, 100), (0, 0), "stake_limit"), ((100,), (0, 0), "stake_limit"),
                                    ((1300, 1200), (0, 1), "attempt_loss_limit"), ((100, 100), (None, 0), "fees_unknown"),
                                    ((100, 100), (-1, 0), "fees_unknown")):
            with self.subTest(stakes=stakes, costs=costs), self.assertRaises(live.NetVeto) as veto:
                live.check_pilot_stakes(stakes, costs)
            self.assertEqual(veto.exception.reason_code, code)

    def test_policy_only_narrows(self):
        policy = live.default_policy()
        self.assertEqual(live.pilot_limits(policy, PAIR), PILOT_V2_LIMITS)
        for row in policy["books"].values():
            row.update(daily=100, max_eur=45)
        self.assertEqual(live.pilot_limits(policy, PAIR), PILOT_V2_LIMITS)
        policy["min_roi_bp"] = 250
        policy["books"][PAIR[1]].update(daily=1, max_eur=10)
        self.assertEqual(live.pilot_limits(policy, PAIR),
                         replace(PILOT_V2_LIMITS, total_cents=1000, leg_cents=900, daily_tickets=1, min_roi_bp=250))

    def test_sizing_uses_exact_costs_and_never_exceeds_the_attempt_loss(self):
        tariff = PilotTariff.from_wire(evidence())
        first, second, net, _ = tariff.allocate("2.10", "2.30", live.default_policy())
        self.assertLessEqual(first + second, 2500)
        self.assertEqual(net, min(first * 210, second * 230) // 100 - first - second)
        costly = PilotTariff.from_wire(evidence(costs=[[1] * 24, [1] * 24]))
        first, second, _, _ = costly.allocate("2.10", "2.10", live.default_policy())
        self.assertLessEqual(first + second + 2, 2500)
        with self.assertRaises(live.NetVeto):
            tariff.allocate("2.01", "2.01", live.default_policy())

    def test_roi_floor_is_net_and_exact(self):
        # 1000+1000 at 2.02 yields exactly 1 %. One more cent of cost falls below it.
        self.assertEqual(self.grant(stakes=(1000, 1000), prices=("101/50", "101/50")).costs, (0, 0))
        costs = [[0] * 24, [0] * 9 + [1] + [0] * 14]
        self.refuse("net_roi_below_floor", self.grant, stakes=(1000, 1000), prices=("101/50", "101/50"),
                    tariff=PilotTariff.from_wire(evidence(costs=costs)))


class Evidence(Lab):
    def test_unknown_or_incomplete_costs_never_become_zero(self):
        for changes in (dict(costs=None), dict(costs=[[0] * 24]), dict(costs=[[0] * 23, [0] * 24]),
                        dict(costs=[[None] + [0] * 23, [0] * 24]), dict(costs=[[0] * 24, [0.0] * 24]),
                        dict(costs=[[False] * 24, [0] * 24]), dict(costs=[[-1] + [0] * 23, [0] * 24])):
            with self.subTest(changes=str(changes)[:40]):
                self.refuse("fees_unknown", PilotTariff.from_wire, evidence(**changes))
        for changes in (dict(schema="pilot_costs/v1"), dict(extra=1), dict(revision="main"), dict(source=""),
                        dict(pair=["FortunaSK"]), dict(expires_at=T0 - 2), dict(observed_at=True)):
            with self.subTest(changes=changes):
                self.refuse("schema_invalid", PilotTariff.from_wire, evidence(**changes))
        self.refuse("outcome_unknown", PilotTariff.from_wire, evidence(outcomes=["leg1"]))

    def test_broker_reply_must_be_complete_and_for_this_market(self):
        for reply in (None, {}, {"ok": True}, {"ok": False, "evidence": evidence()},
                      {"ok": 1, "evidence": evidence()}, {"ok": True, "evidence": evidence(), "note": ""}):
            with self.subTest(reply=str(reply)[:40]):
                self.refuse("fees_unknown", PilotTariff.read, Mock(call=Mock(return_value=reply)), PAIR, MARKET)
        self.refuse("fees_unknown", PilotTariff.read, Mock(call=Mock(side_effect=OSError)), PAIR, MARKET)
        reply = Mock(call=Mock(return_value={"ok": True, "evidence": evidence()}))
        self.refuse("approval_mismatch", PilotTariff.read, reply, PAIR[::-1], MARKET)
        self.assertEqual(PilotTariff.read(reply, PAIR, MARKET).wire, evidence())

    def test_grant_binds_one_exact_live_plan(self):
        grant = self.grant()
        self.assertEqual((grant.stakes_cents, grant.pair, grant.plan), ((1200, 1100), PAIR, self.plan()))
        self.assertLessEqual(grant.expires_at - grant.issued_at, 120)
        self.assertNotIn("1200", repr(grant))
        self.refuse("rehearsal_not_authorized", self.grant, mode="DRY_RUN")
        self.refuse("stake_limit", self.grant, stakes=(1300, 1300))
        self.refuse("fees_unknown", self.grant, tariff=evidence())
        self.refuse("missing_opportunity_id", self.grant, opportunity_id=" ")
        for price in (2.1, Decimal("2.1"), None, "", "0", "2,10", "1/0", "+2", " 2.1", "2.1\n", "1e1", "nan"):
            self.refuse("schema_invalid", self.grant, prices=(price, "23/10"))
        for price in ("1", "1/2", "99/100", "2.10", "210/100"):
            self.refuse("schema_invalid", self.grant, prices=(price, "23/10"))
        self.refuse("approval_expired", self.grant, tariff=PilotTariff.from_wire(evidence(T0 + 50)))
        self.refuse("schema_invalid", self.grant, plan=None)
        for change in (lambda p: p.update(market_id="h2h"), lambda p: p["legs"].reverse(),
                       lambda p: p.pop("settlement_proof"), lambda p: p["settlement_risk_codes"].append("other"),
                       lambda p: p.update(schema="pilot_plan/v3"), lambda p: p.pop("schema"), lambda p: p.update(note=1),
                       lambda p: p["legs"].append(p["legs"][0]), lambda p: p["legs"][0].update(period="match"),
                       lambda p: p["legs"][0].pop("native_role"), lambda p: p["legs"][1].update(semantics=None),
                       lambda p: p["legs"][1].update(event_start_at=None), lambda p: p.update(identity_valid_until="x")):
            plan = self.plan()
            change(plan)
            with self.subTest(line=change.__code__.co_firstlineno), self.assertRaises(PilotConflictError):
                self.grant(plan=plan)

    def test_broker_must_attest_to_the_selected_version(self):
        client = Mock()
        audit = UnixSocketExecAuditStore(client)
        for plan, expected, other in ((self.plan(), "pilot_authorization/v2", "financial_approval/v1"),
                                      (lab_plan(_make_opp().legs), "financial_approval/v1", "pilot_authorization/v2")):
            for wrong in (other, None):
                client.call.return_value = dict(ok=True, attempt_id=A, dry_run=False, preflight=wrong)
                with self.assertRaises(PilotUnavailableError):
                    audit.start_attempt(attempt_id=A, dry_run=False, pair=PAIR, pilot_plan=plan)
            client.call.return_value = dict(ok=True, attempt_id=A, dry_run=False, preflight=expected)
            self.assertEqual(audit.start_attempt(attempt_id=A, dry_run=False, pair=PAIR, pilot_plan=plan).attempt_id, A)

    def test_kickoff_and_identity_end_the_authorization(self):
        for change in (lambda p: p.update(identity_valid_until=T0 + 30),
                       lambda p: p["legs"][1].update(event_start_at=T0 + 30)):
            plan = self.plan()
            change(plan)
            if plan["legs"][1]["event_start_at"] == T0 + 30:
                self.refuse("settlement_unverified", self.grant, plan=plan)
                plan["legs"][0]["event_start_at"] = T0 + 45
            self.assertEqual(self.grant(plan=plan).expires_at, T0 + 30)
            self.refuse("approval_expired", self.grant, plan=plan, now=T0 + 30)

    def test_market_id_is_the_canonical_market_of_the_plan(self):
        cross = "totals_2.5~totals_3.5"
        tariff = PilotTariff.from_wire(evidence(market_id=cross))
        self.refuse("approval_mismatch", self.grant, tariff=tariff)
        with patch.object(pilot_settlement, "risks", return_value=()):
            self.assertEqual(self.grant(plan=self.plan(market_id=cross), tariff=tariff).plan["market_id"], cross)
            self.refuse("approval_mismatch", self.grant, plan=self.plan(market_id=cross))
            self.refuse("approval_mismatch", self.grant,
                        tariff=PilotTariff.from_wire(evidence(market_id="soccer:match:goals:totals_2.5")))

    def test_legacy_mandate_never_accepts_a_versioned_plan(self):
        legacy = lab_plan(_make_opp().legs)
        row = dict(ok=True, attempt_id="attempt1", costs=[0, 0], outcomes=["leg1", "leg2"], plan=legacy, approval=dict(
            pair=list(PAIR), selection_ids=[leg["selection_id"] for leg in legacy["legs"]], stakes_cents=[100, 100],
            market_id="soccer:match:goals:totals_2.5"))
        def read(plan):
            return MicroGrant.read(Mock(call=Mock(side_effect=lambda *a, **k: deepcopy(dict(row, plan=plan)))))
        # Even a validator that accepts everything cannot let a v2 plan through.
        with patch.object(pilot_settlement, "risks", return_value=()):
            self.assertEqual(read(legacy).plan, legacy)
            for plan in (self.plan((100, 100)), dict(legacy, schema="pilot_plan/v2"), dict(legacy, schema=None), None):
                self.refuse("approval_invalid", read, plan)

    def test_edited_grant_is_refused(self):
        limits = self.grant().approval["limits"]
        for key, value in (("expires_at", T0 + 9999), ("limits", dict(limits, total_cents=9999)),
                           ("limits", dict(limits, min_roi_bp=1)), ("policy", PILOT_POLICY_LEGACY),
                           ("plan", self.plan(prices=("3/2", "3/2"))), ("plan", self.plan((1300, 1300)))):
            forged = PilotGrant(json.dumps(dict(self.grant().approval, **{key: value}), sort_keys=True,
                                           separators=(",", ":")))
            with self.subTest(key=key), self.assertRaises(PilotConflictError):
                forged.verify()

    def test_reread_accepts_only_newer_identical_costs(self):
        grant = self.grant()
        def client(**changes):
            return Mock(call=Mock(return_value={"ok": True, "evidence": evidence(**changes)}))
        grant.current(client(observed_at=T0, expires_at=T0 + 100))
        for changes in (dict(costs=[[0] * 24, [1] * 24]), dict(revision="b" * 40), dict(observed_at=T0 - 5),
                        dict(outcomes=["leg1", "leg2", "draw"])):
            self.refuse("approval_mismatch", grant.current, client(**changes))

    def test_page_balance_is_exact_fresh_and_never_printed(self):
        page = PilotPageBalance(PAIR[0], 1234, T0)
        self.assertNotIn("1234", repr(page))
        self.assertTrue(page.covers(PAIR[0], 1234, T0 + 60))
        for args in ((PAIR[0], 1235, T0), (PAIR[1], 1, T0), (PAIR[0], 1, T0 + 61), (PAIR[0], 1, T0 - 1)):
            self.assertFalse(page.covers(*args))
        wire = dict(bookmaker=PAIR[0], balance_minor=1234, observed_at=T0, currency="EUR")
        self.assertEqual(PilotPageBalance.from_wire(wire), page)
        for bad in (None, {}, dict(wire, balance_minor=None), dict(wire, balance_minor=12.0), dict(wire, currency=None),
                    dict(wire, balance_minor=True), dict(wire, source="bt"), dict(wire, bookmaker="Stake")):
            self.assertIsNone(PilotPageBalance.from_wire(bad))
        prepared = PilotPrepareResult(PrepareStatus.READY, PAIR[0], T0, Decimal("2.1"), page_balance=page)
        self.assertNotIn("1234", repr(prepared))
        with self.assertRaises(TypeError):
            PilotPrepareResult(PrepareStatus.READY, PAIR[1], T0, Decimal("2.1"), page_balance=page)


class Selection(Lab):
    def test_enable_rolls_back_if_approved_pair_disappears_or_is_not_reported(self):
        policy = self.store.live_policy()
        policy["books"]["Tipos"]["enabled"] = True
        self.store.set_live_policy(policy)
        _seed_logged_in_sessions(self.store, self.now)
        self.store.update_session_state("Tipos", dict(status="logged_in", healthy=True,
                                                      logged_in=True, checked_at=self.now))
        for pair in (None, (), PAIR):
            stopped = set()

            def authorize_pair():
                stopped.add("NikeSK")
                return pair

            with self.subTest(pair=pair), self.assertRaises(PilotPreconditionError):
                self.store.update_config({"mode": "live"}, check_finance=authorize_pair,
                                         access_check=stopped.__contains__)
            self.assertFalse(self.store.get_config().live_enabled)

    def test_enable_requires_one_common_broker_policy_session_and_ledger_pair(self):
        _seed_logged_in_sessions(self.store, self.now)
        client = Mock()
        engine = pilot_engine.PilotEngine(self.store, self.journal, UnixSocketExecAuditStore(client),
                                          exec_client=client, ledger_bridge=self.bridge, env=LIVE,
                                          clock=lambda: self.now)
        self.enterContext(patch.object(engine, "_trigger_warm_sync_async"))
        health = dict(ok=True, halted=False, exec_broker_live_allowed=True, pilot_live_pairs=[list(PAIR)])
        for change in (dict(pilot_live_pairs=[]), dict(pilot_live_pairs=[["FortunaSK", "Tipos"]]),
                       dict(halted=True), dict(ok=False), dict(exec_broker_live_allowed=False),
                       dict(pilot_live_pairs=[list(PAIR), ["NikeSK"]])):
            client.health.return_value = dict(health, **change)
            with self.subTest(change=change), self.assertRaises(PilotPreconditionError):
                engine.update_config({"mode": "live"})
            self.assertFalse(self.store.get_config().live_enabled)
        policy = self.store.live_policy()
        policy["books"]["Tipos"]["enabled"] = True  # no login or active account
        self.store.set_live_policy(policy)
        client.health.return_value = health
        keeper = Mock()
        engine.session_keeper = keeper
        keeper.access_stopped.side_effect = lambda b: b == "NikeSK"
        with self.assertRaises(PilotPreconditionError):
            engine.update_config({"mode": "live"})
        keeper.access_stopped.side_effect = lambda b: b == "Tipos"
        self.assertTrue(engine.update_config({"mode": "live"})["live_enabled"])
        self.assertFalse(engine.ledger_blockers())
        self.assertTrue(engine.ledger_blockers(pair=("FortunaSK", "Tipos")))

    def test_stopped_unrelated_account_does_not_veto_the_verified_pair_or_lift_staleness(self):
        policy = self.store.live_policy()
        policy["books"]["Tipos"]["enabled"] = True
        self.store.set_live_policy(policy)
        _seed_logged_in_sessions(self.store, self.now)
        stopped = lambda b: b == "Tipos"
        self.assertTrue(self.store.build_status(access_check=stopped)["can_enable_live"])
        self.now += self.store.max_session_age_sec + 1
        stale = self.store.build_status(access_check=stopped)
        self.assertFalse(stale["can_enable_live"])
        self.assertIn("session_NikeSK_stale", stale["enable_live_blockers"])

    def test_v2_cannot_inherit_or_request_overnight_dry_bypass(self):
        self.store.update_config({"pilot_policy": PILOT_POLICY_LEGACY, "active_hours_enabled": False})
        status = self.store.update_config({"pilot_policy": PILOT_POLICY_V2, "mode": "dry_run"}, env={})
        self.assertTrue(status["active_hours"]["enabled"])
        with self.assertRaises(PilotValidationError):
            self.store.update_config({"active_hours_enabled": False})
        stakes = [dict(bookmaker=b, planned_cents=100) for b in PAIR]
        self.refuse("outside_active_hours", self.store.reserve_attempt,
                    attempt_id="dry_night", execution_id="night", mode="DRY_RUN", started_at=T0 - 5 * 3600,
                    match_name="", sport="soccer", market="h2h", unverified_pilot_override=False,
                    pair=PAIR, decision=("opp", None, stakes), enforce_active_hours=False)

    def test_version_is_durable_and_never_arms(self):
        status = self.store.build_status()
        self.assertEqual((status["pilot_policy"], status["live_enabled"]), (PILOT_POLICY_V2, False))
        self.assertEqual(status["pilot_policy_limits"]["total_cents"], 2500)
        self.assertEqual(self.open().pilot_policy, PILOT_POLICY_V2)
        for patch_ in ({"mode": "live"}, {"live_enabled": True}):
            with self.assertRaises(PilotValidationError):
                self.store.update_config({"pilot_policy": PILOT_POLICY_V2, **patch_})
        with self.assertRaises(PilotValidationError):
            self.store.update_config({"pilot_policy": "pilot_policy/v3"})
        self.arm()
        self.refuse("live_armed", self.store.update_config, {"pilot_policy": PILOT_POLICY_LEGACY})
        self.assertFalse(self.open().get_config().live_enabled)

    def test_new_store_defaults_to_legacy(self):
        with PilotStore(self.root / "new.db") as fresh:
            self.assertEqual(fresh.pilot_policy, PILOT_POLICY_LEGACY)
            self.assertIsNone(fresh.build_status()["pilot_policy_limits"])
            self.assertEqual(fresh.stake_cap_eur("DRY_RUN", PAIR), 15)

    def test_rehearsal_uses_the_v2_ceiling_and_never_gets_a_reservation(self):
        self.store.update_config({"max_stake_eur": 2})
        self.store.update_config({"mode": "dry_run"}, env={})
        self.assertEqual(self.store.stake_cap_eur("DRY_RUN", PAIR), 25)
        def rehearse(aid, stakes):
            self.store.reserve_attempt(attempt_id=aid, execution_id=aid, mode="DRY_RUN", started_at=T0, match_name="",
                sport="soccer", market="h2h", unverified_pilot_override=False, require_mode_armed=True, pair=PAIR,
                decision=stakes and ("opp", None, [dict(bookmaker=b, planned_cents=c) for b, c in zip(PAIR, stakes)]))
        for stakes in (None, (1300, 1300), (2500, 100), (None, 100)):
            self.refuse("stake_limit", rehearse, "dry", stakes)
        rehearse("dry", (1300, 1200))
        db = self.store._conn
        self.assertFalse(db.execute("SELECT 1 FROM pilot_finance_v2_reservations").fetchone())
        with self.assertRaisesRegex(sqlite3.IntegrityError, "rehearsal"):
            db.execute("INSERT INTO pilot_finance_v2_reservations VALUES('dry',?,100,100,0,1,2,?,?,'{}')",
                       ("a" * 64, "b" * 64, PILOT_POLICY_V2))
        self.assertFalse(db.execute("SELECT 1 FROM pilot_submit_intents").fetchone())

    def test_snapshot_version_is_checked_inside_each_transaction(self):
        stakes = [dict(bookmaker=b, planned_cents=100) for b in PAIR]
        args = dict(attempt_id="dry", execution_id="dry", mode="DRY_RUN", started_at=T0, match_name="", sport="soccer",
                    market="h2h", unverified_pilot_override=False, pair=PAIR, decision=("opp", None, stakes))
        self.refuse("pilot_policy_changed", self.store.update_config, {"mode": "dry_run"}, env={},
                    expected_pilot_policy=PILOT_POLICY_LEGACY)
        self.assertFalse(self.store.get_config().dry_run)
        self.refuse("pilot_policy_changed", self.store.reserve_attempt, **args, expected_pilot_policy=PILOT_POLICY_LEGACY)
        self.assertIsNone(self.store.get_config().active_attempt_id)
        self.store.reserve_attempt(**args, expected_pilot_policy=PILOT_POLICY_V2)

    def test_live_admission_and_arming_bind_the_version(self):
        grant = self.grant()
        _seed_logged_in_sessions(self.store, self.now)
        for expected in (PILOT_POLICY_LEGACY, PILOT_POLICY_V2):
            with self.bridge.submission_snapshot() as db:
                call = dict(env=LIVE, expected_pilot_policy=expected,
                            check_finance=lambda: check_pilot_enable_tx(self.bridge, db, self.store))
                if expected == PILOT_POLICY_LEGACY:
                    self.refuse("pilot_policy_changed", self.store.update_config, {"mode": "live"}, **call)
                    self.assertFalse(self.store.get_config().live_enabled)
                else:
                    self.assertTrue(self.store.update_config({"mode": "live"}, **call)["live_enabled"])
        self.refuse("pilot_policy_changed", self.reserve, grant, expected_pilot_policy=PILOT_POLICY_LEGACY)
        self.assertIsNone(self.store.pilot_reservation("attempt1"))
        self.reserve(grant, expected_pilot_policy=PILOT_POLICY_V2)

    def test_v2_rehearsal_follows_the_live_leg_order(self):
        legs = _make_opp(now_ts=T0).legs
        reverse = tuple(replace(leg, storno_verified=leg.bookmaker == PAIR[1]) for leg in legs)
        pair = tuple(leg.bookmaker for leg in pilot_engine.plan_live_legs(reverse, now_ts=T0))
        self.assertEqual(pair, PAIR[::-1])

        def rehearse(pair):
            self.store.reserve_attempt(attempt_id="dry", execution_id="dry", mode="DRY_RUN", started_at=T0, match_name="",
                sport="soccer", market="h2h", unverified_pilot_override=False, pair=pair,
                decision=("opp", None, [dict(bookmaker=b, planned_cents=100) for b in pair]))
        for bad in (("Synottip", "FortunaSK"), ("FortunaSK", "Stake"), ("Stake", "FortunaSK"), ("NikeSK", "NikeSK")):
            with self.assertRaises(PilotValidationError):
                rehearse(bad)
        self.store.update_config({"pilot_policy": PILOT_POLICY_LEGACY})
        with self.assertRaises(PilotValidationError):
            rehearse(pair)
        self.store.update_config({"pilot_policy": PILOT_POLICY_V2})
        rehearse(pair)
        row = self.store._conn.execute("SELECT leg1_bookmaker,leg2_bookmaker FROM pilot_attempts").fetchone()
        self.assertEqual(tuple(row), pair)

    def test_arming_requires_the_finance_check_and_a_usable_pair(self):
        _seed_logged_in_sessions(self.store, self.now)
        self.refuse("precondition_failed", self.store.update_config, {"mode": "live"}, env=LIVE)
        self.assertTrue(self.arm()["live_enabled"])
        self.store.update_config({"mode": "off"})
        with self.ledger.locked(write=True) as db:
            db.execute("UPDATE accounts SET status='paused' WHERE id=?", (self.accounts[1],))
        with self.assertRaises(PilotConflictError):
            self.arm()
        self.assertFalse(self.store.get_config().live_enabled)

    def test_legacy_and_v2_paths_never_mix(self):
        self.arm()
        self.refuse("approval_required", self.store.reserve_attempt, **{
            **self.admission(self.grant())})
        self.hedge("attempt1")
        self.store.update_config({"mode": "off"})
        self.store.update_config({"pilot_policy": PILOT_POLICY_LEGACY})
        self.assertIn("one_shot_consumed", self.store.build_status()["enable_live_blockers"])


class Attempts(Lab):
    def setUp(self):
        super().setUp()
        self.arm()

    def test_next_attempt_follows_a_proven_end_without_rearming(self):
        first = self.hedge("attempt1")
        self.assertTrue(self.store.get_config().live_enabled)
        self.assertEqual(self.store.pilot_reservation("attempt1").binding, first.binding)
        self.now += 5
        self.hedge("attempt2")
        self.assertEqual(self.store.build_status()["pilot_tickets_today"], dict.fromkeys(PAIR, 2))
        self.assertEqual(self.bridge.financial_risk(), (0, 800))

    def test_only_one_attempt_at_a_time_and_a_replay_grants_nothing(self):
        grant = self.grant()
        receipt = self.reserve(grant)
        self.assertEqual((receipt.stakes_cents, receipt.binding), ((1200, 1100), grant.binding))
        for other in (grant, self.grant("attempt2")):
            self.refuse("execution_in_progress", self.reserve, other)
        self.assertEqual(self.store.pilot_reservation("attempt1"), receipt)
        count = self.store._conn.execute("SELECT count(*) FROM pilot_finance_v2_reservations").fetchone()[0]
        self.assertEqual(count, 1)

    def test_admitted_stakes_must_equal_the_grant(self):
        grant = self.grant()
        for stakes in ((1100, 1200), (1200, None), (1200,), (1200, 1100, 100)):
            legs = [dict(bookmaker=b, planned_cents=c) for b, c in zip((*PAIR, PAIR[0]), stakes)]
            self.refuse("approval_mismatch", self.reserve, grant, decision=("opp-attempt1", None, legs))
        self.assertIsNone(self.store.pilot_reservation("attempt1"))

    def test_rejected_attempts_do_not_use_the_daily_tickets(self):
        for i in range(4):
            grant = self.grant(f"refused{i}", (200, 200), ("21/10", "21/10"))
            self.reserve(grant)
            self.claim(grant, "LEG1")
            self.store.resolve_submit(grant.attempt_id, "LEG1", "REJECTED")
            self.finish(grant, PilotAttemptStatus.ABORTED)
            self.now += 1
        self.assertTrue(self.store.get_config().live_enabled)
        self.assertEqual(self.store.build_status()["pilot_tickets_today"], {})
        # The same opportunity can still never be submitted twice.
        again = self.grant("refused9", (200, 200), ("21/10", "21/10"), opportunity_id="opp-refused0")
        admission = self.admission(again)
        admission["decision"] = ("opp-refused0", *admission["decision"][1:])
        self.refuse("duplicate_submit", again.reserve, self.bridge, self.store, self.pages(), admission, self.journal)

    def test_three_tickets_per_book_and_bratislava_day(self):
        for i in range(3):
            self.hedge(f"attempt{i}")
            self.now += 1
        self.refuse("daily_limit_reached:FortunaSK", self.reserve, self.grant("attempt3"))
        self.now = datetime(2026, 12, 17, 9, tzinfo=ZoneInfo("Europe/Bratislava")).timestamp()
        _seed_logged_in_sessions(self.store, self.now)
        self.hedge("attempt3")
        self.assertEqual(self.store.build_status()["pilot_tickets_today"], dict.fromkeys(PAIR, 1))

    def test_daily_count_follows_dst_days(self):
        tz = ZoneInfo("Europe/Bratislava")
        insert = "INSERT INTO pilot_submit_intents VALUES(?,'LEG1',?,?,?,100,?,100,'ACCEPTED')"
        for first, last in (((3, 28), (3, 29)), ((10, 31), (11, 1))):
            start, end = (datetime(2027, *day, tzinfo=tz).timestamp() for day in (first, last))
            self.store._conn.execute("PRAGMA foreign_keys=OFF")
            for at in (start, end - 1, end):
                self.store._conn.execute(insert, (f"{at}", f"{at}".zfill(64), f"{at}", PAIR[0], at))
            self.assertEqual(self.store._ticket_counts(start), {PAIR[0]: 2})
            self.assertEqual(self.store._ticket_counts(end), {PAIR[0]: 1})

    def test_uncertain_ticket_counts_and_stops_everything(self):
        grant = self.grant()
        self.reserve(grant)
        self.claim(grant, "LEG1")
        self.bridge.record_submit_uncertain(PilotUncertainRecord("attempt1", PAIR[0], "LEG1", 1200, self.us(), "timeout"))
        self.store.resolve_submit("attempt1", "LEG1", "AMBIGUOUS_SUBMIT")
        self.finish(grant, PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED)
        self.assertTrue(self.store.get_config().halted)
        self.assertEqual(self.store.build_status()["pilot_tickets_today"], {PAIR[0]: 1})
        self.store.update_config({"acknowledge_halt": True})
        blockers = self.store.build_status()["enable_live_blockers"]
        self.assertTrue({"exposure_unknown", "previous_attempt_unresolved"} <= set(blockers))
        with self.assertRaises((PilotConflictError, PilotLedgerError, PilotPreconditionError)):
            self.arm()

    def test_unproven_end_halts_and_blocks_the_next(self):
        for resolve in (False, True):
            with self.subTest(resolve=resolve):
                if resolve:
                    self.doCleanups()
                    self.setUp()
                grant = self.grant()
                self.reserve(grant)
                self.claim(grant, "LEG1")
                if resolve:
                    self.accept(grant, 1)
                self.finish(grant, PilotAttemptStatus.ABORTED)
                self.assertTrue(self.store.get_config().halted)
                self.store.update_config({"acknowledge_halt": True})
                self.assertIn("previous_attempt_unresolved", self.store.build_status()["enable_live_blockers"])

    def test_storno_needs_its_credit_before_the_next_attempt(self):
        grant = self.grant(tariff=PilotTariff.from_wire(evidence(costs=[[3] * 24, [2] * 24])))
        self.reserve(grant)
        self.claim(grant, "LEG1")
        first = self.accept(grant, 1)
        self.finish(grant, PilotAttemptStatus.STORNO_CONFIRMED)
        self.refuse("exposure_unknown", self.reserve, self.grant("attempt2"))
        self.now += 1
        self.bridge.record_leg1_storno_confirmed(PilotStornoConfirmed(
            "attempt1", first.op_id, first.ticket_id, "attempt1-1", PAIR[0], 1200, self.us(), self.us(), "cancel", "credit"))
        self.assertEqual(self.bridge.one_shot_risk(self.store), (0, 0))
        self.reserve(self.grant("attempt2"))

    def test_limits_recheck_at_claim_and_press(self):
        grant = self.grant()
        self.reserve(grant)
        for changes in (dict(cents=1100), dict(cents=1200.0), dict(opportunity_id="other"), dict(intent_id="other")):
            with self.subTest(changes=changes), self.assertRaises(PilotConflictError):
                self.claim(grant, "LEG1", **changes)
        with self.assertRaises(PilotConflictError):
            self.store.claim_submit("attempt1", "opp-attempt1", "LEG1", "pilot-attempt1:LEG1", 1200, self.now)
        with self.assertRaises(PilotConflictError):
            self.claim(grant, "LEG2")
        self.claim(grant, "LEG1")
        self.check(grant, "LEG1", claimed=True)
        first = self.accept(grant, 1)
        self.claim(grant, "LEG2")
        self.check(grant, "LEG2", claimed=True)
        self.accept(grant, 2, first)
        self.finish(grant, PilotAttemptStatus.HEDGED)

    def test_expiry_and_policy_change_veto_the_second_leg(self):
        grant = self.grant()
        self.reserve(grant)
        self.claim(grant, "LEG1")
        self.accept(grant, 1)
        with patch.object(self, "now", grant.expires_at):
            self.refuse("approval_mismatch", self.claim, grant, "LEG2")
        policy = self.store.live_policy()
        policy["books"][PAIR[1]]["daily"] = 1
        with patch.object(self.store, "live_policy", return_value=policy):
            self.refuse("approval_mismatch", self.claim, grant, "LEG2")
        self.assertEqual(self.store.pending_submits(), [])

    def test_daily_loss_includes_exposure_and_costs(self):
        for booked, code in ((97_700, None), (97_701, "daily_loss_limit")):
            with patch.object(PilotLedgerBridge, "_financial_risk_tx", staticmethod(lambda *a, **k: (booked, 0))):
                if code:
                    self.refuse(code, self.reserve, self.grant())
                else:
                    self.reserve(self.grant())
                    self.finish(self.grant(), PilotAttemptStatus.ABORTED)

    def _open_with_costs(self):
        grant = self.grant(tariff=PilotTariff.from_wire(evidence(costs=[[3] * 24, [2] * 24])))
        self.reserve(grant)
        self.claim(grant, "LEG1")
        self.check(grant, "LEG1", claimed=True)
        first = self.accept(grant, 1)
        self.claim(grant, "LEG2")
        self.check(grant, "LEG2", claimed=True)
        self.accept(grant, 2, first)
        self.finish(grant, PilotAttemptStatus.HEDGED)
        return first

    def _loss(self, amount, ref):
        ticket = self.bridge.record_leg1_placed(PilotLegFill(
            audit_attempt_id=ref, bookmaker=PAIR[0], ticket_id=ref, stake_cents=amount,
            odds="2.1", accepted_us=self.us(), home="C", away="D"))
        self.bridge.reconcile_ticket("LOSS", ticket_id=ticket.ticket_id, at_us=self.us(), evidence_ref=ref)

    def test_open_ticket_costs_survive_until_credit_and_cross_midnight(self):
        first = self._open_with_costs()
        self.assertEqual(self.bridge.one_shot_risk(self.store), (0, 2305))
        ids = dict(op=first.op_id, ticket=first.ticket_id)
        def proof(ref):
            return dict(type="account_history", at_us=self.us(), reference=ref)
        part = _cmd(self.ledger, "decision", dict(result="void", cost_minor=500,
                    decided_us=self.us(), evidence=proof("partial")), **ids)
        self.assertEqual(self.bridge.one_shot_risk(self.store), (0, 2305))
        _cmd(self.ledger, "credit", dict(decision_seq=part["detail"]["seq"], cost_minor=500,
             gross_minor=500, fee_minor=1, credited_us=self.us(), evidence=proof("partial-credit")), **ids)
        self.assertEqual(self.bridge.one_shot_risk(self.store), (1, 1804))
        self.now += 86400
        self.assertEqual(self.bridge.one_shot_risk(self.store), (0, 1804))
        _cmd(self.ledger, "decision", dict(result="lost", cost_minor=700,
             decided_us=self.us(), evidence=proof("remaining")), **ids)
        self.assertEqual(self.bridge.one_shot_risk(self.store), (700, 1102))

    def test_previous_hedge_costs_veto_reservation_above_daily_cap(self):
        self._open_with_costs()
        self._loss(95_400, "old")
        self.refuse("daily_loss_limit", self.reserve, self.grant("attempt2"))
        self.assertIsNone(self.store.pilot_reservation("attempt2"))

    def test_current_reservation_costs_are_charged_once_and_release_on_refusal(self):
        def risk():
            with self.bridge.submission_snapshot() as db, self.store._sync_transaction(guard=True):
                return self.bridge._one_shot_risk_tx(db, self.store, self.us(), page_balances=True).amounts()

        self._loss(97_695, "old")
        grant = self.grant(tariff=PilotTariff.from_wire(evidence(costs=[[3] * 24, [2] * 24])))
        self.reserve(grant)
        self.assertEqual(risk(), (97_695, 2305))
        self.claim(grant, "LEG1")
        self.check(grant, "LEG1", claimed=True)
        self.store.resolve_submit(grant.attempt_id, "LEG1", "REJECTED")
        self.finish(grant, PilotAttemptStatus.ABORTED)
        self.assertEqual(risk(), (97_695, 0))

    def test_new_loss_while_preparing_blocks_intent_including_earlier_costs(self):
        self._open_with_costs()
        grant = self.grant("attempt2")
        self.reserve(grant)
        self._loss(95_396, "late")
        self.refuse("daily_loss_limit", self.claim, grant, "LEG1")
        self.assertFalse(self.store.pending_submits())

    def test_previous_costs_at_exact_cap_and_one_cent_over_before_press(self):
        self._open_with_costs()
        self._loss(95_395, "old")
        grant = self.grant("attempt2")
        self.reserve(grant)
        self.claim(grant, "LEG1")
        self.check(grant, "LEG1", claimed=True)
        self._loss(1, "late")
        self.refuse("daily_loss_limit", self.check, grant, "LEG1", claimed=True)

    def test_page_cash_replaces_the_statement_but_never_the_booking(self):
        with self.ledger.locked() as db:
            cash = db.execute("SELECT SUM(cash) FROM entries WHERE account=?", (self.accounts[0],)).fetchone()[0]
        # The book differs from the page and its statement is days old or disputed.
        _cmd(self.ledger, "reconcile", dict(account=self.accounts[0], statement_minor=cash + 77, observed_us=self.us(),
             evidence=dict(type="account_statement", reference="other", at_us=self.us()), reason="differs"))
        self.assertTrue(self.bridge.live_blockers(PAIR))
        self.assertEqual(self.bridge.live_blockers(PAIR, require_reconciled=False), [])
        with self.assertRaises(PilotLedgerError):
            self.bridge.financial_risk()
        for balances in ((10_000, 10_000), (None, None), self.pages((1199, 10_000)), self.pages((10_000, 1099)),
                         self.pages(at=self.now - 61), self.pages(at=self.now + 1), self.pages()[::-1]):
            self.refuse("availability_unknown", self.reserve, self.grant(), balances)
        grant = self.grant()
        self.reserve(grant, self.pages((1200, 1100)))
        self.claim(grant, "LEG1", self.pages((1200, 1100)))
        first = self.accept(grant, 1)
        # The first stake is gone. Only the second leg still needs its cash.
        self.claim(grant, "LEG2", self.pages((0, 1100)))
        self.accept(grant, 2, first)
        with self.ledger.locked() as db:
            self.assertEqual(db.execute("SELECT SUM(open_cost) FROM entries").fetchone()[0], 2300)

    def test_ticket_review_still_blocks(self):
        grant = self.hedge("attempt1")
        with self.ledger.locked(write=True) as db:
            db.execute("INSERT INTO reviews(id,op,ticket,account,reason,opened_seq) "
                       "SELECT 'dispute',op,id,account,'dispute',(SELECT MIN(seq) FROM events) FROM tickets LIMIT 1")
        self.assertIsNotNone(grant)
        self.refuse("account_unverified", self.reserve, self.grant("attempt2"))

    def test_broker_reads_the_same_grant_and_exact_claims(self):
        grant = self.grant()
        def load(aid="attempt1", now=None):
            return PilotGrant.load(self.path, aid, self.now if now is None else now)
        self.refuse("approval_invalid", load)
        self.reserve(grant)
        self.assertEqual(load(), grant)
        intent = "pilot-attempt1:LEG1"
        self.assertFalse(grant.claim_current(self.path, "LEG1", intent, self.now))
        self.claim(grant, "LEG1")
        self.assertTrue(grant.claim_current(self.path, "LEG1", intent, self.now))
        self.assertFalse(grant.claim_current(self.path, "LEG1", "other", self.now))
        self.assertFalse(grant.claim_current(self.path, "LEG2", "pilot-attempt1:LEG2", self.now))
        self.assertFalse(grant.claim_current(self.path, "LEG1", intent, grant.expires_at))
        self.accept(grant, 1)
        self.claim(grant, "LEG2")
        self.assertTrue(load().claim_current(self.path, "LEG2", "pilot-attempt1:LEG2", self.now))
        self.store.latch_halt(code="operator_emergency_stop", reason="stop")
        self.assertFalse(grant.claim_current(self.path, "LEG2", "pilot-attempt1:LEG2", self.now))
        self.refuse("approval_invalid", load)

    def test_interrupted_reservation_leaves_no_slot(self):
        with patch.object(self.store, "_append_event_tx", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.reserve(self.grant())
        self.assertIsNone(self.store.get_config().active_attempt_id)
        self.assertFalse(self.journal.connection.execute("SELECT 1 FROM admission_witnesses").fetchone())
        self.reserve(self.grant())


class Recovery(Lab):
    def setUp(self):
        super().setUp()
        self.arm()

    def crash(self):
        self.store.recover_crashed_in_flight()
        self.assertFalse(self.store.get_config().live_enabled)
        self.store.update_config({"acknowledge_halt": True})
        self.assertIn("crash_barrier_open", self.store.build_status()["enable_live_blockers"])
        barrier = self.store.crash_barriers()[-1]
        return barrier.generation

    def test_crash_before_plan_needs_its_witness_and_then_allows_the_next(self):
        self.hedge("attempt0")
        self.reserve(self.grant())
        generation = self.crash()
        with self.assertRaises((PilotConflictError, PilotLedgerError, PilotPreconditionError)):
            self.arm()
        with ExecutionJournal(self.root / "other.db") as empty:
            self.refuse("crash_barrier_open", self.bridge.resolve_pre_dispatch_crash, self.store, empty, generation)
        self.assertIsNotNone(self.bridge.resolve_pre_dispatch_crash(self.store, self.journal, generation).resolved_at)
        self.assertFalse(self.store.get_config().live_enabled)
        self.arm()
        self.now += 1
        self.hedge("attempt2")

    def test_crash_after_the_claim_stays_closed_without_proof(self):
        grant = self.grant()
        self.reserve(grant)
        self.claim(grant, "LEG1")
        generation = self.crash()
        for resolve in (self.bridge.resolve_pre_dispatch_crash, self.bridge.resolve_dispatch_crash):
            with self.assertRaises((PilotConflictError, PilotLedgerError)):
                resolve(self.store, self.journal, generation)
        self.assertEqual(self.store.pending_submits()[0]["approved_cents"], 1200)
        self.assertEqual(self.store.pending_submits()[0]["binding"], grant.binding)


class DispatchRecovery(unittest.TestCase):
    """Death after the last receipt, above the one-shot 1 + 1 EUR."""

    def lab(self):
        lab = tests_broker_financial.BrokerFinancial()
        self.addCleanup(lab.doCleanups)
        lab.setUp()
        return lab

    def test_collection_stop_drains_only_the_accepted_attempt(self):
        from ..server import phase_b_guard

        for after in ("start_attempt", "prepare_parallel", "submit_leg"):
            with self.subTest(after=after), _fixture_statuses():
                lab = self.lab()
                run = Path(self.enterContext(tempfile.TemporaryDirectory()))
                active = run / "active"
                active.symlink_to(run, target_is_directory=True)
                os.link(active, run / "admitted", follow_symlinks=False)
                original = broker.ExecBrokerHandler.handle
                stopped, denied = [], []

                def handle(h, req):
                    out = original(h, req)
                    if req["op"] == after and out.get("ok") and not stopped:
                        stopped.append(h)
                        active.unlink()
                        lab.clear = False
                        lab.mem = 7 * 1024**2
                        h._stopping = lambda: True
                        h.drain_active()
                        for foreign in (dict(op="start_attempt", attempt_id=A),
                                        dict(op="prepare_parallel", attempt_id="foreign"),
                                        dict(op="pilot_costs", pair=list(PAIR), market_id="foreign")):
                            denied.append(original(h, foreign).get("error"))
                        with patch.object(h, "_emergency", return_value=True):
                            denied.append(original(h, dict(op="finish_attempt", attempt_id=A)).get("error"))
                    return out

                with patch.object(broker.ExecBrokerHandler, "handle", handle), \
                        patch.multiple(phase_b_guard, RUN=run, ACTIVE=active):
                    result, journal, _ = lab._socket_attempt("collector_offline", arm_with_engine=True,
                                                             pilot_costs=evidence(ENGINE_T0))
                self.assertEqual(len(stopped), 1)
                self.assertEqual(denied, ["guard_stopped"] * 4)
                self.assertEqual(result.status, PilotAttemptStatus.HEDGED, result.status)
                self.assertEqual(lab.presses, list(PAIR))
                self.assertEqual(lab.reached.count("drain_proof"), 0 if after == "submit_leg" else 2)
                self.assertIsNone(stopped[0]._active_attempt_id)
                self.assertFalse(lab.store.pending_submits())
                journal.verify_execution_integrity(result.execution_id)

    def test_dry_without_live_authority_or_costs_prepares_both_but_never_presses(self):
        lab = self.lab()
        result, _, adapters = lab._socket_attempt(pilot_costs={}, rehearsal=True, prices=("1.06", "25.44"))
        self.assertEqual(result.status, PilotAttemptStatus.DRY_RUN_COMPLETE, result)
        self.assertEqual([adapters[b].prepare_calls[0]["stake_eur"] for b in PAIR], [24, 1])
        self.assertFalse(lab.presses)
        self.assertFalse(lab.rereads)
        self.assertFalse(lab.store.pending_submits())
        self.assertIsNone(lab.store.pilot_reservation(A))

    def test_collector_outage_cannot_grant_a_drain_without_the_original_guard(self):
        from ..server import phase_b_guard

        for case in ("still_running", "never_bound", "replaced", "emergency"):
            with self.subTest(case=case), _fixture_statuses():
                lab = self.lab()
                run = Path(self.enterContext(tempfile.TemporaryDirectory()))
                active = run / "active"
                if case != "never_bound":
                    active.symlink_to(run, target_is_directory=True)
                    os.link(active, run / "admitted", follow_symlinks=False)
                original = broker.ExecBrokerHandler.handle
                stopped = []

                def handle(h, req):
                    out = original(h, req)
                    if req["op"] == "prepare_parallel" and out.get("ok"):
                        stopped.append(True)
                        lab.clear = False
                        if case == "replaced":
                            active.unlink()
                            active.symlink_to(run, target_is_directory=True)
                        elif case == "emergency":
                            active.unlink()
                            (run / "surebet-phase-b-exec-stop.pending-test").touch()
                    return out

                with patch.object(broker.ExecBrokerHandler, "handle", handle), \
                        patch.multiple(phase_b_guard, RUN=run, ACTIVE=active):
                    result, journal, _ = lab._socket_attempt("collector_offline", arm_with_engine=True,
                                                             pilot_costs=evidence(ENGINE_T0))
                self.assertEqual(stopped, [True])
                self.assertNotIn("drain_proof", lab.reached)
                self.assertFalse(lab.presses)
                self.assertTrue(result.halt_triggered)
                journal.verify_execution_integrity(result.execution_id)

    def test_any_hedge_price_change_cancels_the_first_ticket_once_before_second_intent(self):
        for price in ("2.14", "2.16"):
            with self.subTest(second=price), _fixture_statuses():
                lab = self.lab()

                def change(_, adapters):
                    adapters[PAIR[1]].recheck_odds = Decimal(price)

                result, journal, adapters = lab._socket_attempt(
                    arm_with_engine=True, pilot_costs=evidence(ENGINE_T0), instrument=change)
                self.assertEqual(lab.presses, [PAIR[0]])
                self.assertEqual(lab.rereads, lab.presses)
                self.assertEqual(len(adapters[PAIR[0]].cancel_calls), 1)
                self.assertEqual(result.status, PilotAttemptStatus.STORNO_CONFIRMED)
                self.assertNotIn("LEG2_PRE_SUBMIT_INTENT",
                                 [e.command_kind for e in journal.list_entries(result.execution_id)])
                journal.verify_execution_integrity(result.execution_id)

    def test_new_ticket_reread_is_required_before_each_confirmation(self):
        for fault in (None, "no_reread_capability", "reread_mismatch1", "reread_mismatch2",
                      "reread_replay1", "reread_fails2", "lost_reread_wire"):
            with self.subTest(fault=fault), _fixture_statuses():
                lab = self.lab()
                original = broker.ExecBrokerHandler.handle

                def handle(h, req):
                    out = original(h, req)
                    if req["op"] == "submit_leg" and fault == "lost_reread_wire":
                        out.get("result", {}).pop("history_reread", None)
                    return out

                with patch.object(broker.ExecBrokerHandler, "handle", handle):
                    result, journal, _ = lab._socket_attempt(fault, arm_with_engine=True,
                                                             pilot_costs=evidence(ENGINE_T0))
                if fault == "no_reread_capability":
                    self.assertFalse(lab.presses)
                    self.assertFalse(lab.rereads)
                    continue
                count = 2 if not fault or fault.endswith("2") else 1
                self.assertEqual(lab.presses, list(PAIR[:count]))
                self.assertEqual(lab.rereads, lab.presses)
                self.assertFalse(lab.queries)
                if fault:
                    self.assertTrue(result.halt_triggered)
                    self.assertTrue(lab.store.get_config().halted)
                    self.assertFalse(lab.store.get_config().live_enabled)
                else:
                    self.assertEqual(result.status, PilotAttemptStatus.HEDGED)
                journal.verify_execution_integrity(result.execution_id)

    def test_broker_rejects_an_oversized_or_relabelled_dry_plan(self):
        lab = self.lab()
        handler = lab.handler()
        for plan in (plan_v2((2400, 200)), plan_v2((100, 2500)), plan_v2(identity_score=59)):
            reply = handler.handle(dict(op="start_attempt", attempt_id=A, dry_run=True, pilot_plan=plan))
            self.assertFalse(reply["ok"])
            self.assertIsNone(handler._active_attempt_id)

    def crash(self, fault):
        lab = self.lab()
        class Cut(BaseException):
            pass

        def prepare(_, adapters):
            lab.store.finalize_attempt = Mock(side_effect=Cut)
            policy = lab.store.live_policy()
            for book in PAIR:
                policy["books"][book]["max_eur"] = 10
            lab.store.set_live_policy(policy)

        with _fixture_statuses():
            with self.assertRaises(Cut):
                result = lab._socket_attempt(fault, instrument=prepare, arm_with_engine=True,
                                             pilot_costs=evidence(ENGINE_T0))
                self.fail(result[0])
            self.stakes = PilotGrant.load(lab.source.pilot_path, A, lab.now).stakes_cents
            lab.engine.recover_on_startup()
        return lab

    def test_each_proven_end_reopens_the_pilot_without_a_lifetime_quota(self):
        for fault, outcomes in ((None, ["ACCEPTED", "ACCEPTED"]), ("reject1", ["REJECTED"]),
                                ("reject2", ["ACCEPTED", "REJECTED"]), ("dispatch_stop", ["ACCEPTED"])):
            with self.subTest(fault=fault):
                lab = self.crash(fault)
                store, bridge, journal = lab.store, lab.bridge, lab.engine.journal
                self.assertEqual(self.stakes, (500, 500))
                claims = store._conn.execute("SELECT cents,outcome FROM pilot_submit_intents ORDER BY phase").fetchall()
                self.assertEqual([tuple(c) for c in claims], list(zip(self.stakes, outcomes)))
                barrier, = store.crash_barriers()
                store.update_config({"acknowledge_halt": True})
                self.assertTrue({"crash_barrier_open", "previous_attempt_unresolved"}
                                & set(store.build_status()["enable_live_blockers"]))
                with self.assertRaises(PilotConflictError):
                    bridge.resolve_dispatch_crash(store, journal, barrier.generation + 1)
                if fault in ("reject2", "dispatch_stop"):
                    # The operation may stay open, but never without the exact refund of this stake.
                    db = journal.connection
                    runtime, = db.execute("SELECT runtime_json FROM executions").fetchone()
                    for key in ("ledger_refund_confirmation", "cancellation_proof"):
                        db.execute("UPDATE executions SET runtime_json=json_set(?,?,NULL)", (runtime, "$." + key))
                        with self.assertRaises((PilotConflictError, JournalIntegrityError)):
                            bridge.resolve_dispatch_crash(store, journal, barrier.generation)
                    db.execute("UPDATE executions SET runtime_json=?", (runtime,))
                with _fixture_statuses():
                    closed = bridge.resolve_dispatch_crash(store, journal, barrier.generation)
                    self.assertEqual(bridge.resolve_dispatch_crash(store, journal, barrier.generation), closed)
                self.assertIsNotNone(closed.resolved_at)
                blockers = store.build_status()["enable_live_blockers"]
                self.assertFalse({"one_shot_consumed", "crash_barrier_open", "previous_attempt_unresolved"} & set(blockers))
                self.assertFalse(store.get_config().live_enabled)
                # A proven hedge stays open and keeps its exposure; every other end leaves none.
                self.assertEqual(bridge.financial_risk(), (0, sum(self.stakes) if fault is None else 0))


class Migration(Lab):
    def test_previous_release_upgrades_and_lost_evidence_is_detected(self):
        self.arm()
        self.hedge("attempt1")
        self.store.close()
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute("DROP TABLE pilot_finance_v2_reservations")
            names = {n for n, in db.execute("SELECT name FROM sqlite_schema WHERE name GLOB 'pilot_finance_*'")}
            self.assertEqual(names, set(_FINANCE_V1))
        with self.assertRaises(PilotUnavailableError):
            with PilotStore(self.path):
                pass
        legacy = self.root / "legacy.db"
        with PilotStore(legacy) as store:
            store._conn.execute("DROP TABLE pilot_finance_v2_reservations")
            store._conn.execute("ALTER TABLE pilot_config DROP COLUMN pilot_policy")
        with PilotStore(legacy) as store:
            self.assertEqual(store.pilot_policy, PILOT_POLICY_LEGACY)
            self.assertTrue(store._conn.execute("SELECT 1 FROM sqlite_schema WHERE "
                                                "name='pilot_finance_v2_reservations'").fetchone())

    def test_reservation_is_immutable(self):
        self.arm()
        self.reserve(self.grant())
        for sql in ("UPDATE pilot_finance_v2_reservations SET leg1_cents=100", "DELETE FROM pilot_finance_v2_reservations"):
            with self.assertRaises(sqlite3.IntegrityError):
                self.store._conn.execute(sql)


if __name__ == "__main__":
    unittest.main()
