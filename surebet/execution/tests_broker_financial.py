"""Broker integration: a local, revocable mandate, never RPC authorization."""
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
import hashlib
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from .tests_live_settlement import lab_plan, reviewed
from .tests_pilot_engine import _make_opp
from .tests_pilot_exit import A, broker


class BrokerFinancial(unittest.TestCase):
    def setUp(self):
        self.plan = lab_plan(_make_opp().legs)
        self.enterContext(reviewed(self.plan))
        self.pair = ["FortunaSK", "NikeSK"]
        self.req = dict(op="start_attempt", attempt_id=A, dry_run=False, pair=self.pair,
                        pilot_plan=deepcopy(self.plan))
        self.pool = Mock()
        self.pool.check_host_guard.return_value = (True, "", "")
        self.pool.has_active_slot.return_value = True
        self.pool.has_unconfirmed_close.return_value = False
        self.pool.eligible_warm_bookmakers.return_value = ()

    def handler(self, halted=False):
        h = broker.ExecBrokerHandler(browser_manager=self.pool, lock_file="", initially_halted=halted,
                                     env={"PHASE_B_LIVE_EXECUTION": "1"})
        h._audit_store = Mock()
        h._audit_store.start_attempt.return_value.attempt_dir = "offline"
        return h

    def test_declarations_or_old_rpc_cannot_authorize_on_start(self):
        for request in (self.req, {k: v for k, v in self.req.items() if k != "pilot_plan"},
                        dict(self.req, approval=True, safety_clear=True, verified_route=True)):
            with self.subTest(fields=tuple(request)):
                h = self.handler()
                self.assertFalse(h.handle(request)["ok"])
                self.assertIsNone(h._active_attempt_id)
                self.assertFalse(h.handle({"op": "health"})["exec_broker_live_allowed"])
        self.assertEqual(self.handler(True).handle(self.req)["error"], "pilot_halted")
        self.assertTrue(self.handler().handle(dict(op="start_attempt", attempt_id=A, dry_run=True))["ok"])

    def local(self):
        self.assertTrue(hasattr(broker, "financial_preflight"), "missing broker preflight")
        fp = broker.financial_preflight
        self.now = 110.
        self.mem = 12 * 1024 * 1024
        self.routes = {"fortuna", "nike"}
        self.clear = True
        self.revision = "a" * 40
        self.worst = 200
        self.entropy = os.urandom(32)
        self.owner = self.approval = fp.FinancialApproval(
            "lab", self.revision, ("fortuna", "nike"), "soccer:match:goals:totals_2.5",
            ("sel-f-1", "sel-n-2"), (100, 100), 200, 200, 100, 120, False,
            hashlib.sha256(self.entropy).hexdigest())
        self.enterContext(patch.multiple(
            fp, APPROVED_MARKETS=frozenset({(self.owner.pair, self.owner.market_id)}),
            _read_owner=lambda: self.owner, _master_clear=lambda: True,
            _metrics=lambda: (self.mem, Decimal("10"))))
        self.enterContext(patch("time.time", lambda: self.now))
        self.source = SimpleNamespace(
            read=lambda: fp.LocalMandate(A, self.revision, self.approval, self.plan, self.worst, self.entropy),
            safety_clear=lambda: self.clear,
            verified_route=lambda key: (key, "proxy", key in self.routes))
        self.enterContext(patch.object(broker, "_local_authority", return_value=self.source))

    def test_startup_is_sticky_and_checks_actual_build_limits_routes_and_metrics(self):
        self.local()
        for bad in (dict(revision="b"*40), dict(worst=201), dict(mem=None),
                    dict(mem=self.mem-1), dict(clear=False), dict(routes={"fortuna"}),
                    dict(routes={"nike"}), dict(now=120), dict(owner=replace(self.owner, revoked=True))):
            with self.subTest(field=tuple(bad)):
                with patch.multiple(self, **bad):
                    h = self.handler()
                self.assertFalse(h.handle(self.req)["ok"])
        h = self.handler(True)
        self.assertEqual(h.handle(self.req)["error"], "pilot_halted")
        self.assertTrue(self.handler().handle(self.req)["ok"])

    def test_wrong_order_amount_selection_or_partial_evidence_refused(self):
        self.local()
        for change in (
            lambda p: p.pop("settlement_risk_codes"),
            lambda p: p["settlement_proof"].pop("exception_status"),
            lambda p: p["legs"].reverse(),
            lambda p: p["legs"][0].update(stake_cents=101),
            lambda p: p["legs"][1].update(selection_id="other"),
            lambda p: p["legs"][0].update(fixture="other"),
            lambda p: p["legs"][1].update(market_id="other"),
            lambda p: p.update(market_id="1h_totals_2.5"),
        ):
            request = deepcopy(self.req)
            change(request["pilot_plan"])
            with self.subTest(line=change.__code__.co_firstlineno):
                self.assertFalse(self.handler().handle(request)["ok"])

    def test_prepare_requires_bound_native_request_and_fresh_mandate_even_when_warm(self):
        self.local()
        book = self.pair[0]
        fields = self.plan["legs"][0]
        request = dict(leg="LEG1", stake_eur=1, **{k: fields[k] for k in ("fixture", "market_id", "selection_id")})
        for change in (None, {}, {"stake_eur": True}, {"stake_eur": 2}, {"fixture": "other"},
                       {"market_id": "other"}, {"selection_id": None}, {"leg": "LEG2"},
                       {"armed_token": True}, {"outcome": "under"}, {"pilot_plan": {}}):
            with self.subTest(change=change), patch.object(self, "owner", self.owner):
                h = self.handler()
                self.assertTrue(h.handle(self.req)["ok"])
                h._run_bookmaker_op = Mock(return_value={"ok": True})
                if change is None:
                    self.owner = replace(self.owner, revoked=True)
                out = h.handle(dict(op="prepare_leg", attempt_id=A, bookmaker=book, request=dict(request, **(change or {}))))
                self.assertEqual(out["ok"], change == {})
                self.assertEqual(h._run_bookmaker_op.called, change == {})

    def test_micro_plan_through_warm_socket_and_both_intents(self):
        from . import tests_pilot_warm_parallel as warm
        from .tests_pilot_engine import T0, _test_ledger

        self.local()
        self.now = T0
        opp = warm._warm_request(T0)
        self.plan = lab_plan(opp.legs)
        self.owner = self.approval = replace(self.owner, issued_at=T0-5, expires_at=T0+30,
            selection_ids=("fortuna-sel-1", "nike-sel-1"))
        self.enterContext(patch("surebet.execution.pilot_engine.generate_attempt_id", return_value=A))
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))

        class Observed(warm._FakeWarmAdapter):
            def observed(self, result):
                native = "fortuna-fix-1" if self.bookmaker == "FortunaSK" else "nike-fix-1"
                self._last_owned_prepared = replace(result, _leg_identity=SimpleNamespace(event_id=native))
                return self._last_owned_prepared

            def prepare_leg(self, *args, **kwargs):
                return self.observed(super().prepare_leg(*args, **kwargs))

            def recheck_prepared_leg(self, *args, **kwargs):
                return self.observed(super().recheck_prepared_leg(*args, **kwargs))

        adapters = {book: Observed(book, live_odds=odds) for book, odds in zip(self.pair, ("2.10", "2.15"))}
        launch = warm.TestPilotWarmParallelAndWaterfall()._make_slot_launcher(root, adapters)
        pool = broker._WarmBrowserPoolManager(profiles_dir=root, proxy_config="", slot_launcher=launch, warm_stagger_sec=0)
        pool.check_host_guard = Mock(return_value=(True, "", ""))
        env = {"PHASE_B_LIVE_EXECUTION": "1"}
        h = broker.ExecBrokerHandler(browser_manager=pool, lock_file="", audit_dir=root / "audit", env=env)
        self.addCleanup(h.cleanup_all)
        store = self.enterContext(warm.PilotStore(root / "state", env=env, clock=lambda: T0))
        journal = self.enterContext(warm.ExecutionJournal(root / "journal"))
        warm._seed_logged_in_sessions(store, T0)
        policy = store.live_policy()
        for book in self.pair:
            policy["books"][book]["max_eur"] = 2
        store.set_live_policy(policy)
        store.update_config({"mode": "live"}, now_ts=T0, env=env)
        ledger, bridge = _test_ledger(root, lambda: T0)
        self.addCleanup(ledger.close)
        sock = self.enterContext(warm._ExecBrokerThread(root / "broker.sock", h))
        client = warm.UnixSocketExecClient(sock)
        client.warm_sync(True, reason="mode_live", blocking=True)
        engine = warm.PilotEngine(store, journal, warm.UnixSocketExecAuditStore(client),
                                  exec_client=client, ledger_bridge=bridge, clock=lambda: T0, env=env)
        result = engine.execute_opportunity(opp, now_ts=T0, dispatch_claim=lambda _: True)
        self.assertEqual(result.status, warm.PilotAttemptStatus.HEDGED, result.reason)
        self.assertEqual(journal.get_execution(result.execution_id).snapshot["event"]["pilot_plan"], self.plan)
        self.assertEqual([len(a.submit_calls) for a in adapters.values()], [1, 1])
        journal.verify_execution_integrity(result.execution_id)

    def test_during_slow_work_recheck_clock_authority_stop_and_binding(self):
        self.local()
        for fault in ("time", "revision", "stop", "owner", "metrics"):
            with self.subTest(fault=fault), patch.multiple(self, now=110., mem=self.mem,
                    clear=True, revision=self.revision, owner=self.owner):
                h = self.handler()
                self.now = 113.
                def slow():
                    if fault == "time":
                        self.now = 112.
                    elif fault == "revision":
                        self.revision = "b" * 40
                    elif fault == "stop":
                        self.clear = False
                    elif fault == "owner":
                        self.owner = replace(self.owner, revoked=True)
                    else:
                        self.mem = None
                    return True
                with patch.object(broker.financial_preflight, "_master_clear", side_effect=slow):
                    self.assertFalse(h.handle(self.req)["ok"])
                self.assertIsNone(h._active_attempt_id)

    def test_slow_audit_or_storno_probe_cannot_restore_revoked_readiness(self):
        self.local()
        for stage in ("start", "prepare"):
            with self.subTest(stage=stage), patch.object(self, "owner", self.owner):
                h = self.handler()
                def revoke(*args, **kwargs):
                    self.owner = replace(self.owner, revoked=True)
                    return h._audit_store.start_attempt.return_value
                if stage == "start":
                    h._audit_store.start_attempt.side_effect = revoke
                    self.assertFalse(h.handle(self.req)["ok"])
                    self.assertIsNone(h._active_attempt_id)
                    continue
                self.assertTrue(h.handle(self.req)["ok"])
                leg = self.plan["legs"][0]
                prep = SimpleNamespace(ready=True, status="READY", observed_at=self.now, bookmaker=self.pair[0],
                    observed_odds=Decimal("2.10"), stake_eur=1, selection_open=True, market_id=leg["market_id"],
                    selection_id=leg["selection_id"], _leg_identity=SimpleNamespace(event_id=leg["fixture"]))
                h._slot_tab_count = lambda _: 1
                adapter = SimpleNamespace(receipt_binding_verified=True, supervised_storno_evidence=revoke)
                out = h._publish_prepare(self.pair[0], h._active_audit_session, prep, "warm", 0, adapter=adapter)
                self.assertFalse(out["result"]["ready"])
                self.assertFalse(h._submit_ready)

    def test_pre_press_veto_on_both_legs_including_cached_ready(self):
        self.local()
        for index in (0, 1):
            for fault in ("none", "revoked", "time", "regressed", "stop", "halt", "route",
                          "metrics", "old", "swapped", "stale", "wrong_prepared",
                          "other_prepared", "other_changed", "legacy_field", "shutdown", "no_intent", "no_command"):
                with self.subTest(leg=index + 1, fault=fault), patch.multiple(
                        self, now=110., mem=self.mem, routes=set(self.routes), clear=True, owner=self.owner):
                    h = self.handler()
                    self.assertTrue(h.handle(self.req)["ok"])
                    h._first_accepted = bool(index)
                    book = self.pair[index]
                    leg = self.plan["legs"][index]
                    preps = {l["bookmaker"]: SimpleNamespace(
                        ready=True, bookmaker=l["bookmaker"], market_id=l["market_id"],
                        selection_id=l["selection_id"], observed_odds=Decimal("2.10"), stake_eur=1,
                        _leg_identity=SimpleNamespace(event_id=l["fixture"]))
                             for l in self.plan["legs"]}
                    prep = preps[book]
                    h._prepared_cache, h._submit_ready = preps.copy(), preps.copy()
                    adapter = Mock(_last_owned_prepared=prep, receipt_binding_verified=True)
                    h._acquire_bookmaker = lambda *a, **k: (adapter, None, "warm", 0)
                    presses = []

                    def attempt(*args, **kwargs):
                        trace = adapter._submit_trace
                        if trace.authorize():
                            if fault == "revoked":
                                self.owner = replace(self.owner, revoked=True)
                            elif fault == "time":
                                self.now = 120.
                            elif fault == "regressed":
                                self.now = 109.
                            elif fault == "stop":
                                self.clear = False
                            elif fault == "halt":
                                h._halted = True
                            elif fault == "route":
                                self.routes.remove(self.owner.pair[1-index])
                            elif fault == "metrics":
                                self.mem = None
                            elif fault == "other_changed":
                                preps[self.pair[1-index]].market_id = "other"
                            elif fault == "shutdown":
                                h._stopping = lambda: True
                            if trace.before_press():
                                presses.append(book)
                        raise RuntimeError("offline end")

                    adapter.submit_leg.side_effect = attempt
                    p = dict(leg=f"LEG{index+1}", intent_id="intent", command_id="cmd", stake_eur=1, expected_odds="2.10",
                             press_deadline=118., **{k: leg[k] for k in ("fixture", "market_id", "selection_id", "outcome")})
                    req = dict(op="submit_leg", bookmaker=book, attempt_id=A, dry_run=False,
                               request=p, _proof=lambda: True, pilot_plan=deepcopy(self.plan))
                    if fault == "old":
                        req.pop("pilot_plan")
                    if fault == "swapped":
                        p["outcome"] = self.plan["legs"][1-index]["outcome"]
                    if fault == "wrong_prepared":
                        prep._leg_identity.event_id = "other"
                    if fault == "other_prepared":
                        preps[self.pair[1-index]].selection_id = "other"
                    if fault == "legacy_field":
                        p["armed_token"] = True
                    if fault == "no_intent":
                        p.pop("intent_id")
                    if fault == "no_command":
                        p["command_id"] = ""
                    if fault == "stale":
                        self.owner = replace(self.owner, revoked=True)
                    h.handle(req)
                    self.assertEqual(presses, [book] if fault == "none" else [])
                    if fault in ("stale", "old", "wrong_prepared", "swapped", "other_prepared", "legacy_field"):
                        self.assertFalse(adapter.submit_leg.called)
