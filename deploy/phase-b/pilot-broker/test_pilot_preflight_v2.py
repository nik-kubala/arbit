"""Offline: automatic broker authorization of pilot_policy/v2, with no browser, network or real store.

The durable grant is a stand-in here; its SQLite checks belong to surebet.execution.pilot_micro.
"""
from copy import deepcopy
from dataclasses import asdict, dataclass
from decimal import Decimal
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from surebet.execution import live_policy, pilot_contracts, pilot_micro, pilot_settlement  # noqa: E402
from surebet.execution.adapters import submit_trace  # noqa: E402
from surebet.execution.adapters.base import PilotArmGuard  # noqa: E402
from surebet.execution.tests_pilot_exit import A, broker  # noqa: E402

fp = broker.financial_preflight
PAIR = ["FortunaSK", "NikeSK"]
MARKET = "totals_2.5"
B = A[:-1] + "b"


@dataclass(frozen=True)
class Tariff:
    wire: dict

    @classmethod
    def from_wire(cls, wire):
        if wire["schema"] != "pilot_costs/v2" or any(len(leg) != 24 for leg in wire["costs"]):
            raise ValueError
        return cls(wire)


@dataclass(frozen=True)
class Grant:
    attempt_id: str
    plan: dict
    tariff: Tariff
    expires_at: float
    approval: dict

    def check_net(self, first, second):
        stakes = [leg["stake_cents"] for leg in self.plan["legs"]]
        costs = sum(row[s // 100 - 1] for row, s in zip(self.tariff.wire["costs"], stakes))
        outcomes = self.tariff.wire["outcomes"]
        return live_policy.check_net(stakes[0], first, stakes[1], second, 100,
                                     outcomes=outcomes, fees=dict.fromkeys(outcomes, costs))

    def claim_current(self, path, phase, intent, now):
        return self.approval["claims"](phase, intent)


def evidence(**changes):
    return dict(dict(schema="pilot_costs/v2", revision="a" * 40, pair=PAIR, market_id=MARKET,
                     outcomes=["leg1", "leg2"], costs=[[0] * 24, [0] * 24], source="reviewed",
                     observed_at=50, expires_at=500), **changes)


def plan():
    return dict(schema="pilot_plan/v2", sport="soccer", market_id=MARKET, settlement_proof=None,
                identity_score=60, identity_valid_until=300, legs=[
                    dict(bookmaker=book, fixture=f"fix-{i}", market_id=f"mkt-{i}", selection_id=f"sel-{i}",
                         outcome=side, native_role=side, native_orientation="same",
                         stake_cents=stake, price=price, event_start_at=1000)
                    for i, (book, side, stake, price) in enumerate(
                        zip(PAIR, ("over", "under"), (1200, 1100), ("21/10", "11/5")), 1)])


class PilotV2(unittest.TestCase):
    def setUp(self):
        self.now = 110.
        self.plan = plan()
        self.request = dict(op="start_attempt", attempt_id=A, dry_run=False, pair=PAIR, pilot_plan=deepcopy(self.plan))
        self.risks, self.load_error, self.claim = (), None, True
        self.claims = []
        self.guard, self.psi, self.ram = True, Decimal("10"), 9437184
        self.revision, self.mode, self.changed_at = "r1", "proxy", 0
        self.row = evidence()
        self.grant_row = evidence()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root.chmod(0o700)
        self.write_costs(self.row)
        self.enterContext(patch.object(pilot_micro, "PilotGrant", SimpleNamespace(load=self.load), create=True))
        if not hasattr(pilot_micro, "PilotTariff"):
            self.enterContext(patch.object(pilot_micro, "PilotTariff", Tariff, create=True))
        self.enterContext(patch.multiple(
            pilot_settlement, create=True, is_v2=lambda p: p.get("schema") == "pilot_plan/v2",
            risks=lambda p, **k: self.risks))
        self.enterContext(patch.multiple(
            fp, PILOT_COSTS_FILE=self.root / "pilot-costs.json", OWNER_UID=os.getuid(),
            _guard_clear=lambda: self.guard, _metrics=lambda: (self.ram, self.psi)))
        self.enterContext(patch.object(broker, "storno_reserve", lambda pilot_v2=False: 5 if pilot_v2 else 1 / 0))
        self.enterContext(patch("time.time", lambda: self.now))

    def write_costs(self, *rows, raw=None):
        path = self.root / "pilot-costs.json"
        path.unlink(missing_ok=True)
        path.write_text(raw or json.dumps(dict(schema="pilot_cost_table/v2", entries=rows)))
        path.chmod(0o600)

    def load(self, path, attempt_id, now):
        self.assertEqual(path, "/offline/pilot.sqlite3")
        if self.load_error:
            raise self.load_error
        return Grant(attempt_id, deepcopy(self.plan), Tariff(self.grant_row), 200.,
                     dict(claims=self.claimed))

    def claimed(self, phase, intent):
        self.claims.append((phase, intent))
        return self.claim

    def handler(self, *, real_adapters=False, **env):
        pool = Mock()
        pool.check_host_guard.return_value = (True, "", "")
        pool.has_unconfirmed_close.return_value = False
        pool.has_unconfirmed_close = False
        pool.eligible_warm_bookmakers.return_value = ()
        pool._slots = {b: SimpleNamespace(adapter=1, relay_cm=1, warmed_at=121.) for b in PAIR}
        h = broker.ExecBrokerHandler(browser_manager=pool, lock_file="", env=dict(
            {"PHASE_B_LIVE_EXECUTION": "1", fp.PILOT_DB_ENV: "/offline/pilot.sqlite3"}, **env))
        if not real_adapters:
            h._pilot_pair_ready = lambda pair: list(pair) == PAIR
        h._audit_store = Mock()
        h._audit_store.start_attempt.return_value.attempt_dir = "offline"
        h._slot_tab_count = lambda _: 1
        h._routes = SimpleNamespace(
            _snapshot=lambda: (self.revision, (1, self.changed_at * 10**9), {b: {"mode": self.mode} for b in PAIR}, {}),
            revision=lambda books: "r1")
        return h

    def started(self):
        h = self.handler()
        out = h.handle(self.request)
        self.assertTrue(out["ok"], out)
        return h

    def prep(self, i, **changes):
        leg = self.plan["legs"][i]
        health = broker_health(leg["bookmaker"], self.now)
        return SimpleNamespace(**dict(dict(
            ready=True, status="READY", bookmaker=leg["bookmaker"], market_id=leg["market_id"],
            selection_id=leg["selection_id"], stake_eur=leg["stake_cents"] // 100, selection_open=True,
            observed_odds=Decimal(("2.10", "2.20")[i]), observed_at=self.now, storno_deadline_at=150.,
            session_health=health, match_url="", _leg_identity=SimpleNamespace(event_id=leg["fixture"])), **changes))

    def publish(self, h, prep, began=100.):
        h._prepare_began[prep.bookmaker] = began
        adapter = SimpleNamespace(receipt_binding_verified=True, history_reread_verified=True,
                                  supervised_storno_evidence=lambda _: True)
        return h._publish_prepare(prep.bookmaker, h._active_audit_session, prep, "warm", 0, adapter=adapter)["result"]

    def test_reservation_alone_authorizes_each_new_plan(self):
        h = self.handler()
        for attempt in (A, B):
            out = h.handle(dict(self.request, attempt_id=attempt))
            self.assertEqual((out["ok"], out["preflight"]), (True, "pilot_authorization/v2"))
            self.assertEqual(h.handle({"op": "financial_projection"})["ok"], False)
            self.assertTrue(h.handle(dict(op="finish_attempt", attempt_id=attempt))["ok"])
            self.assertIsNone(h._financial)

    def test_extended_pair_can_only_cancel_the_first_fill_once(self):
        with patch.object(sys.modules[__name__], "PAIR", ["Tipos", "Synottip"]):
            self.plan = plan()
            self.request.update(pair=PAIR, pilot_plan=deepcopy(self.plan))
            self.grant_row = evidence()
            self.write_costs(self.grant_row)
            h = self.started()
            h._first_accepted, h._first_limit = True, 130.
            h._cancel_target = ("confirmed", 1200, 109.)
            req = dict(op="cancel_leg_online", attempt_id=A, bookmaker="Tipos", dry_run=False, request=dict(
                ticket_id="confirmed", expected_stake_cents=1200, expected_refund_cents=1200,
                accepted_at=109., requested_at=110., event_start_at=1000., ticket_storno_deadline_at=130.))
            calls = []

            def cancel(ticket, **_):
                calls.append(ticket)
                raise TimeoutError

            h._acquire_bookmaker = lambda *a, **k: (SimpleNamespace(cancel_leg_online=cancel), None, "warm", 0)
            for change in (dict(bookmaker="Synottip"), dict(attempt_id=None),
                           dict(request=dict(req["request"], ticket_id="other")),
                           dict(request=dict(req["request"], ticket_storno_deadline_at=131.))):
                self.assertFalse(h.handle(dict(req, **change))["ok"])
            self.assertEqual(calls, [])
            self.assertFalse(h.handle(req)["ok"])
            self.assertFalse(h.handle(req)["ok"])
            self.assertEqual(calls, ["confirmed"])

    def test_pilot_master_is_the_local_deployment_switch_without_a_micro_mandate(self):
        h = self.handler(PHASE_B_REQUIRE_HW_SENTINEL="0")
        self.assertTrue(h.handle({"op": "health"})["exec_broker_live_allowed"])
        self.assertTrue(h.handle(self.request)["ok"])
        for change in ({"PHASE_B_KILL_SWITCH": "1"}, {"PHASE_B_KILL_SWITCH": "unknown"},
                       {"PHASE_B_EXECUTION_MODE": "dry-run"}, {"PHASE_B_LIVE_EXECUTION": " 1 "},
                       {"PHASE_B_MIN_MEM_AVAILABLE_GIB": "8"}, {"PHASE_B_MIN_MEM_AVAILABLE_GIB": "10"}):
            with self.subTest(change=change):
                disabled = self.handler(**change)
                self.assertFalse(disabled.handle({"op": "health"})["exec_broker_live_allowed"])
                self.assertFalse(disabled.handle(self.request)["ok"])
        h._env["PHASE_B_KILL_SWITCH"] = "1"
        self.assertIsNotNone(h._financial_check())

    def test_health_cannot_advertise_live_with_missing_reader_or_costs(self):
        h = self.handler()
        h._pilot_path = "unix:" + str(self.root / "missing.sock")
        self.assertFalse(h.handle({"op": "health"})["exec_broker_live_allowed"])
        h = self.handler()
        for rows in ((), (self.row, self.row), (evidence(expires_at=self.now),)):
            self.write_costs(*rows)
            with self.subTest(count=len(rows)):
                self.assertFalse(h.handle({"op": "health"})["exec_broker_live_allowed"])
        fp.PILOT_COSTS_FILE.unlink()
        self.assertFalse(h.handle({"op": "health"})["exec_broker_live_allowed"])

    def test_unverified_production_adapters_cannot_advertise_quote_or_start_live(self):
        h = self.handler(real_adapters=True)
        health = h.handle({"op": "health"})
        costs = h.handle(dict(op="pilot_costs", pair=PAIR, market_id=MARKET))
        admission = h.handle(self.request)
        self.assertEqual((health["exec_broker_live_allowed"], costs["ok"], admission["ok"]),
                         (False, False, False))
        self.assertIsNone(h._active_attempt_id)

    def test_extended_live_slots_require_real_capabilities_and_preserve_prepared_owner(self):
        from surebet.execution import adapters, state_machine
        from surebet.execution.adapters.base import BaseBrowserExecutionAdapter

        class Verified(BaseBrowserExecutionAdapter):
            receipt_binding_verified = history_reread_verified = True

            def __init__(self, driver, **kw):
                self._driver = driver

            def _read_accepted_ticket_history_receipts(self, request):
                raise AssertionError("no provider access")

        pair = ["Tipos", "Synottip"]
        classes = {b: type(b, (Verified,), dict(BOOKMAKER=b)) for b in (*pair, "Stake")}
        with patch.object(sys.modules[__name__], "PAIR", pair), \
                patch.dict(adapters.ACTIVE_ADAPTER_CLASSES, classes, clear=True), \
                patch.object(state_machine, "_FINAL_CREDIT_STATUSES", frozenset(
                    (b, "ledger_credit", "credited") for b in classes)):
            self.plan, self.grant_row = plan(), evidence()
            self.write_costs(self.grant_row)
            h = self.handler(real_adapters=True)
            self.assertFalse(h._pilot_pair_ready(pair[::-1]))
            self.assertFalse(h._pilot_pair_ready(["Tipos", "Stake"]))
            self.assertEqual(h.handle({"op": "health"})["pilot_live_pairs"], [pair])
            with patch.object(classes["Synottip"], "history_reread_verified", False):
                self.assertFalse(h.handle(dict(self.request, pair=pair, pilot_plan=self.plan))["ok"])
            self.assertTrue(h.handle(dict(self.request, pair=pair, pilot_plan=self.plan))["ok"])
            pool = broker._WarmBrowserPoolManager(profiles_dir=self.root, proxy_config="", warm_stagger_sec=0,
                slot_launcher=lambda book, **kw: dict(adapter=SimpleNamespace(), driver=SimpleNamespace(),
                                                       alive_fn=lambda: True, close_fn=lambda: None))
            self.addCleanup(pool.close_browser)
            pool.check_host_guard = lambda **kw: (True, "", "")
            h._browsers = pool
            for book in pair:
                first, driver, _, _ = h._acquire_bookmaker(book)
                self.assertIs(type(first), classes[book])
                self.assertIs(first._driver, driver)
                first._last_owned_prepared = object()
                again, _, _, _ = h._acquire_bookmaker(book, pilot_guard=PilotArmGuard.disarmed())
                self.assertIs(again, first)
                self.assertIs(again._last_owned_prepared, first._last_owned_prepared)

    def test_live_requires_verified_history_on_both_legs_and_final_refund_on_first(self):
        from surebet.execution import adapters, state_machine
        from surebet.execution.adapters.base import BaseBrowserExecutionAdapter

        class Verified(BaseBrowserExecutionAdapter):
            receipt_binding_verified = history_reread_verified = True

            def _read_accepted_ticket_history_receipts(self, request):
                raise AssertionError("health cannot contact a bookmaker")

        first, second = [type(b, (Verified,), dict(BOOKMAKER=b)) for b in PAIR]
        classes = dict(zip(PAIR, (first, second)))
        h = self.handler(real_adapters=True)
        with patch.dict(adapters.ACTIVE_ADAPTER_CLASSES, classes, clear=True), patch.object(
                state_machine, "_FINAL_CREDIT_STATUSES", frozenset({(PAIR[0], "ledger_credit", "credited")})):
            self.write_costs(self.row, evidence(pair=PAIR[::-1]))
            health = h.handle({"op": "health"})
            self.assertEqual(health.get("pilot_live_pairs"), [PAIR])
            self.assertTrue(health["exec_broker_live_allowed"])
            for cls, attr, value in ((first, "receipt_binding_verified", 1),
                                     (second, "history_reread_verified", False),
                                     (second, "_read_accepted_ticket_history_receipts",
                                      BaseBrowserExecutionAdapter._read_accepted_ticket_history_receipts),
                                     (first, "cancel_leg_online", None), (first, "BOOKMAKER", PAIR[1]),
                                     (state_machine, "_FINAL_CREDIT_STATUSES", frozenset())):
                with self.subTest(attr=attr), patch.object(cls, attr, value):
                    self.assertFalse(h.handle({"op": "health"})["exec_broker_live_allowed"])
                    self.assertFalse(h.handle(self.request)["ok"])
            with patch.object(broker, "account_access_stopped", side_effect=lambda b: b == PAIR[1]):
                self.assertFalse(h.handle({"op": "health"})["exec_broker_live_allowed"])
            self.write_costs(evidence(pair=PAIR[::-1]))
            self.assertFalse(h.handle({"op": "health"})["exec_broker_live_allowed"])

    def test_exact_pilot_admission_boundary_without_host_defaults(self):
        self.psi = Decimal("34.999")
        self.started()
        self.ram -= 1
        self.assertEqual(self.handler().handle(self.request)["error"], "ram_insufficient")
        self.ram += 1
        self.psi = Decimal("35")
        self.assertEqual(self.handler().handle(self.request)["error"], "metrics_unavailable")

    def test_switches_and_missing_store_keep_live_closed(self):
        self.assertEqual(self.handler(PHASE_B_LIVE_EXECUTION="0").handle(self.request)["error"],
                         "live_locked_by_exec_broker_env")
        for path in ("", "relative.sqlite3"):
            self.assertFalse(self.handler(**{fp.PILOT_DB_ENV: path}).handle(self.request)["ok"])
        h = self.handler()
        h._halted = True
        self.assertEqual(h.handle(self.request)["error"], "pilot_halted")
        # An existing one-shot mandate is never replaced by the automatic one.
        with patch.object(broker, "_local_authority", return_value=SimpleNamespace()):
            h = self.handler()
        self.assertIsNone(h._pilot_path)
        self.assertFalse(h.handle(self.request)["ok"])

    def test_every_missing_or_changed_prerequisite_refuses_start(self):
        conflict = pilot_contracts.PilotConflictError
        for code, change in (
                ("pilot_store_unavailable", dict(load_error=PermissionError())),
                ("settlement_unverified", dict(load_error=conflict("settlement_unverified"))),
                ("approval_invalid", dict(load_error=conflict("private detail"))),
                ("settlement_unverified", dict(risks=("settlement_scope_mismatch",))),
                ("approval_mismatch", dict(grant_row=evidence(costs=[[1] * 24, [0] * 24]))),
                ("account_route_missing", dict(mode="direct")),
                ("account_route_missing", dict(revision="r2")),
                ("metrics_unavailable", dict(psi=Decimal(35))),
                ("metrics_unavailable", dict(psi=None)),
                ("ram_insufficient", dict(ram=9437183)),
                ("approval_invalid", dict(guard=False))):
            with self.subTest(change=change), patch.multiple(self, **change):
                h = self.handler()
                self.assertEqual(h.handle(self.request)["error"], code)
                self.assertIsNone(h._active_attempt_id)
        self.write_costs(evidence(expires_at=110))
        self.assertEqual(self.handler().handle(self.request)["error"], "fees_unknown")
        self.write_costs(self.row)
        for code, change in (("identity_score_low", dict(identity_score=59.9)),
                             ("identity_score_low", dict(identity_score=None)),
                             ("identity_score_low", dict(identity_score=True)),
                             ("approval_expired", dict(identity_valid_until=110)),
                             ("approval_expired", dict(identity_valid_until="300")),
                             ("approval_expired", dict(legs=[dict(leg, event_start_at=110) for leg in plan()["legs"]])),
                             ("settlement_unverified", dict(schema="other"))):
            with self.subTest(change=change):
                self.plan = dict(plan(), **change)
                request = dict(self.request, pilot_plan=deepcopy(self.plan))
                self.assertEqual(self.handler().handle(request)["error"], code)

    def test_missing_identity_limit_leaves_the_grant_and_kickoff_in_force(self):
        self.plan["identity_valid_until"] = None
        self.request["pilot_plan"] = deepcopy(self.plan)
        h = self.started()
        self.assertEqual(h._financial.approval_expires_at, 200.)

    def test_broker_cannot_use_older_cost_evidence_than_the_reservation(self):
        for change in (dict(observed_at=49), dict(expires_at=499)):
            with self.subTest(change=change):
                self.write_costs(self.row)
                h = self.started()
                self.write_costs(evidence(**change))
                self.assertEqual(h._financial_check(), "approval_mismatch")
        self.write_costs(evidence(observed_at=51, expires_at=501))
        self.assertIsNone(self.started()._financial_check())

    def test_stop_during_a_check_or_start_is_never_missed(self):
        def lose_guard():
            self.guard = False
            return self.ram, self.psi
        h = self.started()
        with patch.object(fp, "_metrics", lose_guard):
            self.assertEqual(h._financial_check(), "approval_invalid")
        self.guard = True
        h = self.handler()
        conflict = h._start_conflict

        def halt(attempt_id):
            out = conflict(attempt_id)
            h._halted = h._financial_stopped = True
            return out
        h._start_conflict = halt
        self.assertEqual(h.handle(self.request)["error"], "pilot_halted")
        self.assertTrue(h._financial_stopped)

    def test_rpc_must_repeat_the_reserved_plan_exactly(self):
        for change in (lambda p: p["legs"].reverse(), lambda p: p.update(identity_score=99),
                       lambda p: p["legs"][0].update(stake_cents=1200.0),
                       lambda p: p["legs"][1].update(selection_id="other"), lambda p: p.pop("settlement_proof")):
            request = deepcopy(self.request)
            change(request["pilot_plan"])
            with self.subTest(line=change.__code__.co_firstlineno):
                self.assertEqual(self.handler().handle(request)["error"], "approval_mismatch")
        for extra in ({"approval": True}, {"pilot_path": "/tmp/x"}):
            self.assertEqual(self.handler().handle(dict(self.request, **extra))["error"], "schema_invalid")

    def test_one_shot_gate_never_accepts_a_versioned_plan(self):
        mandate = fp.LocalMandate(A, "a" * 40, fp.FinancialApproval(
            "lab", "a" * 40, ("fortuna", "nike"), MARKET, ("sel-1", "sel-2"), (100, 100), 200, 200,
            100, 120, False, "0" * 64), self.plan, 200, b"x")
        gate = fp.BrokerPreflight(SimpleNamespace(read=lambda: mandate, verified_route=None), lambda: True)
        with self.assertRaisesRegex(fp.PreflightDenied, "approval_mismatch"):
            gate.check()

    def test_halt_closes_the_running_attempt_even_after_a_later_unlock(self):
        h = self.started()
        h._halted = h._financial_stopped = True
        h._halted = False
        self.assertEqual(h._financial_check(), "approval_invalid")
        h.handle(dict(op="finish_attempt", attempt_id=A))
        self.assertTrue(h.handle(dict(self.request, attempt_id=B))["ok"])

    def test_refusal_is_permanent_for_the_attempt(self):
        h = self.started()
        h._env["PHASE_B_KILL_SWITCH"] = "1"
        self.assertEqual(h._financial_check(), "master_not_armed")
        h._env["PHASE_B_KILL_SWITCH"] = "0"
        self.assertEqual(h._financial_check(), "approval_invalid")

    def test_preparation_binds_native_ids_amount_price_and_route(self):
        leg = self.plan["legs"][0]
        fields = dict(leg="LEG1", stake_eur=12, **{k: leg[k] for k in ("fixture", "market_id", "selection_id")})
        for change in ({}, {"stake_eur": 13}, {"fixture": "x"}, {"selection_id": None}, {"leg": "LEG2"}):
            with self.subTest(change=change):
                h = self.started()
                h._run_bookmaker_op = Mock(return_value={"ok": True})
                out = h.handle(dict(op="prepare_leg", attempt_id=A, bookmaker=PAIR[0], request=dict(fields, **change)))
                self.assertEqual((out["ok"], h._run_bookmaker_op.called), (not change, not change))
        self.assertTrue(self.publish(self.started(), self.prep(0))["ready"])
        for reason, change in (("approval_mismatch", dict(stake_eur=11)), ("approval_mismatch", dict(market_id="x")),
                               ("approval_mismatch", dict(_leg_identity=SimpleNamespace(event_id="x"))),
                               ("net_nonpositive", dict(observed_odds=Decimal("1.90")))):
            with self.subTest(change=change):
                h = self.started()
                out = self.publish(h, self.prep(0, **change))
                self.assertEqual((out["ready"], out["reason"]), (False, reason))
                self.assertFalse(h._submit_ready)
        # The running browser was launched too soon after the route changed.
        h = self.started()
        self.changed_at = 2
        self.assertEqual(self.publish(h, self.prep(0))["reason"], "account_route_missing")

    def test_improved_odds_are_not_the_authorized_price(self):
        for i in (0, 1):
            with self.subTest(leg=i + 1):
                h = self.started()
                out = self.publish(h, self.prep(i, observed_odds=Decimal("2.30")))
                self.assertFalse(out["ready"])
                self.assertFalse(h._submit_ready)

    def test_page_balance_is_only_this_preparations_own_reading(self):
        out = self.publish(self.started(), self.prep(0))
        self.assertEqual(out["page_balance"], dict(bookmaker=PAIR[0], balance_minor=4321, currency="EUR", observed_at=110.))
        self.assertIsNone(out["session_health"]["balance_minor"])
        self.assertNotIn("4321", json.dumps(dict(out, page_balance=None), default=str))
        for name, health, began in (
                ("missing", None, 100.), ("before", broker_health(PAIR[0], 99.), 100.),
                ("future", broker_health(PAIR[0], 111.), 100.), ("foreign", broker_health(PAIR[1], 110.), 100.),
                ("unread", broker_health(PAIR[0], 110., balance_minor=None), 100.),
                ("currency", broker_health(PAIR[0], 110., currency="CZK"), 100.), ("no start", self.prep(0).session_health, None)):
            with self.subTest(name):
                self.assertIsNone(self.publish(self.started(), self.prep(0, session_health=health), began)["page_balance"])
        h = self.handler()
        self.assertTrue(h.handle(dict(op="start_attempt", attempt_id=A, dry_run=True))["ok"])
        self.assertNotIn("page_balance", self.publish(h, self.prep(0)))

    def press(self, index, fault="none"):
        """Drive submit_leg up to the physical press; return pressed books, guards and the reply."""
        h = self.started()
        preps = {b: self.prep(i) for i, b in enumerate(PAIR)}
        book, leg = PAIR[index], self.plan["legs"][index]
        if index:
            h._first_accepted, h._first_limit = True, 125.
            if fault != "unknown_first":
                h._financial.first_filled(Decimal("1.50" if fault == "bad_first" else "2.10"))
        h._prepared_cache, h._submit_ready = preps.copy(), preps.copy()
        if fault == "other_odds":
            preps[PAIR[1 - index]].observed_odds = Decimal("1.50")
        adapter = Mock(_last_owned_prepared=preps[book], receipt_binding_verified=True, history_reread_verified=True)
        h._acquire_bookmaker = lambda *a, pilot_guard=None: (guards.append(pilot_guard) or adapter, None, "warm", 0)
        presses, guards = [], []

        def submit(prepared, *, pilot_guard, **_):
            guards.append(pilot_guard)
            pilot_guard.assert_armed(bookmaker=book, operation="submit_leg", stake_eur=prepared.stake_eur)
            trace = adapter._submit_trace
            if trace.authorize():
                if fault == "halt":
                    h._halted = True
                elif fault == "master":
                    h._env["PHASE_B_KILL_SWITCH"] = "1"
                elif fault in ("guard", "claim"):
                    setattr(self, fault, False)
                elif fault == "expired":
                    self.now = 200.
                elif fault == "costs":
                    self.write_costs(evidence(costs=[[0] * 24, [1] * 24]))
                elif fault == "improved":
                    prepared.observed_odds += Decimal("0.01")
                elif fault == "improved_hedge":
                    preps[PAIR[1]].observed_odds += Decimal("0.01")
                elif fault == "route":
                    h._browsers._slots[PAIR[1 - index]].relay_cm = None
                for _ in range(2):
                    if trace.before_press():
                        presses.append(book)
            raise RuntimeError("offline end")

        adapter.submit_leg.side_effect = submit
        late = 1 if fault == "reserve" else 0
        request = dict(
            leg=f"LEG{index + 1}", intent_id=f"pilot-{A}:LEG{index + 1}", command_id="cmd",
            stake_eur=leg["stake_cents"] // 100, expected_odds=str(preps[book].observed_odds),
            press_deadline=asdict(submit_trace.PressDeadline(
                index + 1, 125. if index else None, 120. + late if index else None,
                120. + late if index else 145. + late, 110.)),
            outcome=leg["outcome" if fault == "canonical_instead_of_native" else "native_role"],
            **{k: leg[k] for k in ("fixture", "market_id", "selection_id")})
        req = dict(op="submit_leg", bookmaker=book, attempt_id=A, dry_run=False, request=request,
                   _proof=lambda: True, pilot_plan=deepcopy(self.plan))
        with patch.object(broker, "receipt_window_seconds", return_value=60):
            return presses, guards, h.handle(req), h.handle(req)

    def test_exactly_one_press_per_intent_with_a_guard_for_that_stake(self):
        for index, book in enumerate(PAIR):
            with self.subTest(leg=index + 1):
                self.claims.clear()
                presses, guards, _, replay = self.press(index)
                self.assertEqual(presses, [book])
                self.assertFalse(replay["ok"])
                self.assertFalse(guards[0].is_armed)
                armed = guards[1]
                self.assertIs(type(armed), PilotArmGuard)
                self.assertEqual((armed.allowed_bookmakers, armed.max_stake_eur), ((book,), (12, 11)[index]))
                self.assertEqual(armed.expires_at, (145., 120.)[index])
                self.assertEqual(set(self.claims), {(f"LEG{index + 1}", f"pilot-{A}:LEG{index + 1}")})

    def test_submit_with_canonical_instead_of_native_side_never_reaches_press(self):
        for i in (0, 1):
            with self.subTest(leg=i + 1):
                self.plan = plan()
                self.plan["market_id"] = "h2h"
                for j, leg in enumerate(self.plan["legs"]):
                    leg.update(outcome="away" if i == j else "home", native_role="home",
                               native_orientation="swapped" if i == j else "same")
                self.request["pilot_plan"] = deepcopy(self.plan)
                self.grant_row = evidence(market_id="h2h")
                self.write_costs(self.grant_row)
                self.assertEqual(self.press(i, "canonical_instead_of_native")[0], [])
                self.assertEqual(self.press(i)[0], [PAIR[i]])

    def test_each_late_change_vetoes_the_press(self):
        for index in (0, 1):
            for fault in ("halt", "master", "guard", "claim", "expired", "costs", "route", "other_odds", "reserve",
                          "improved", *(("improved_hedge",) if not index else ()),
                          *(("unknown_first", "bad_first") if index else ())):
                # Once the first ticket is accepted, its actual price replaces the prepared one.
                if index and fault == "other_odds":
                    continue
                with self.subTest(leg=index + 1, fault=fault), patch.multiple(
                        self, now=110., guard=True, claim=True):
                    self.write_costs(self.row)
                    self.assertEqual(self.press(index, fault)[0], [])

    def test_costs_come_only_from_one_current_reviewed_entry(self):
        ask = dict(op="pilot_costs", pair=PAIR, market_id=MARKET)
        h = self.handler(PHASE_B_LIVE_EXECUTION="0")
        self.assertEqual(h.handle(ask), {"ok": True, "evidence": self.row})
        for name, write in (
                ("none", lambda: self.write_costs()), ("two", lambda: self.write_costs(self.row, self.row)),
                ("expired", lambda: self.write_costs(evidence(expires_at=110))),
                ("future", lambda: self.write_costs(evidence(observed_at=111))),
                ("short", lambda: self.write_costs(evidence(costs=[[0] * 23, [0] * 24]))),
                ("reversed", lambda: self.write_costs(evidence(pair=PAIR[::-1]))),
                ("duplicate key", lambda: self.write_costs(raw='{"schema":1,"schema":2,"entries":[]}')),
                ("writable", lambda: (self.write_costs(self.row), (self.root / "pilot-costs.json").chmod(0o666))),
                ("absent", lambda: (self.root / "pilot-costs.json").unlink())):
            with self.subTest(name):
                write()
                self.assertEqual(h.handle(ask)["error"], "fees_unknown")
        for change in ({"pair": ["SYNOTtip", "NikeSK"]}, {"pair": "FortunaSK"}, {"market_id": ""}, {"path": "/tmp/x"}):
            self.assertEqual(h.handle(dict(ask, **change))["error"], "schema_invalid")


def broker_health(book, at, **changes):
    from surebet.execution.adapters.base import SessionHealthResult, SessionHealthStatus
    return SessionHealthResult(**dict(dict(bookmaker=book, status=SessionHealthStatus.LOGGED_IN, logged_in=True,
                                           healthy=True, balance_minor=4321, checked_at=at), **changes))


class GuardProbe(unittest.TestCase):
    def test_guard_and_pending_stop(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        active = root / "surebet-phase-b-exec-guard/active"
        with patch.object(fp, "EXEC_GUARD", active):
            self.assertFalse(fp._guard_clear())
            active.mkdir(parents=True)
            self.assertTrue(fp._guard_clear())
            (root / "surebet-phase-b-exec-stop.pending.1").touch()
            self.assertFalse(fp._guard_clear())


if __name__ == "__main__":
    unittest.main()
