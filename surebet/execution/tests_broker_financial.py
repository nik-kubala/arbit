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
        self.mem = 9 * 1024 * 1024
        self.routes = {"fortuna", "nike"}
        self.clear = True
        self.revision = "a" * 40
        self.worst = 200
        self.fees = (0, 0)
        self.outcomes = ("leg1", "leg2")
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
            costs=lambda mandate: (self.outcomes, self.fees),
            pilot_path=None,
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

    def _socket_attempt(self, fault=None, *, interrupt=None, root=None, instrument=None, admission_delay=0,
                        arm_with_engine=False, pilot_costs=None, rehearsal=False, prices=("2.10", "2.15"),
                        candidate=None):
        from . import tests_pilot_warm_parallel as warm
        from .tests_pilot_engine import T0, _test_ledger
        from .adapters import submit_trace
        from .adapters.base import AdapterSubmitStatus

        self.local()
        self.enterContext(patch.object(submit_trace, "APPROVED_STORNO_RESERVE_S",
                                       {"reserve": None, "reserve_zero": 0, "reserve_bool": True}.get(fault, 2)))
        self.now = T0
        entry = T0 - admission_delay
        opp = warm._warm_request(entry)
        opp = replace(opp, legs=(replace(opp.legs[0], ticket_storno_deadline_at=T0+12), opp.legs[1]),
                      identity_valid_until=T0+14)
        self.plan = lab_plan(opp.legs)
        self.owner = self.approval = replace(self.owner, issued_at=T0-5, expires_at=T0+30,
            selection_ids=("fortuna-sel-1", "nike-sel-1"))
        if fault == "fees_missing":
            self.fees = None
        if fault == "fee":
            self.fees = (1, 0)
        if fault == "refund":
            self.outcomes += ("refund_leg1",)
        if root is None:
            root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source.pilot_path = root / "state"
        if pilot_costs is not None:
            import json
            from .pilot_contracts import PILOT_POLICY_V2
            opp = replace(opp, legs=tuple(replace(leg, price=Decimal(price), confirmed_at=None,
                                                 observed_at=entry - 200) for leg, price in zip(opp.legs, prices)))
            opp = replace(opp, identity_verified=False, identity_status="diagnostic",
                          settlement_proof=None, settlement_status="unknown", settlement="unknown",
                          settlement_completed=None, extra=dict(opp.extra, pilot_policy=PILOT_POLICY_V2,
                                                               identity_score=60))
            costs = root / "pilot-costs.json"
            costs.write_text(json.dumps(dict(schema="pilot_cost_table/v2", entries=[pilot_costs])))
            costs.chmod(0o600)
            self.enterContext(patch.multiple(broker.financial_preflight, PILOT_COSTS_FILE=costs,
                                             OWNER_UID=os.getuid(), _guard_clear=lambda: self.clear))
            self.enterContext(patch.object(broker, "_local_authority", return_value=None))
            self.enterContext(patch("surebet.execution.pilot_engine.generate_attempt_id", return_value=A))

        lab = self
        self.contracts = []
        self.presses = []
        self.rereads = []
        self.reached = []
        self.queries = []

        class Observed(warm._FakeWarmAdapter):
            history_reread_verified = fault != "no_reread_capability"

            def reread_accepted_ticket(self, request, **_):
                from .readers.accepted_ticket_reread import verify_accepted_ticket_reread
                lab.rereads.append(self.bookmaker)
                index = len(lab.rereads)
                row = dict(self.archived, proof_ref=f"independent-history-{index}", observed_at=lab.now)
                if fault == f"reread_mismatch{index}":
                    row["ticket_id"] = "other"
                if fault == f"reread_replay{index}":
                    row = self.archived
                if fault == f"reread_fails{index}":
                    raise OSError
                return verify_accepted_ticket_reread(request, history_receipts=[row], received_at=lab.now)

            def observed(self, result):
                native = "fortuna-fix-1" if self.bookmaker == "FortunaSK" else "nike-fix-1"
                self._last_owned_prepared = replace(result, _leg_identity=SimpleNamespace(event_id=native),
                    storno_deadline_at=None if fault == "no_prepare" else T0+10)
                if fault == "no_fresh_time" and self.bookmaker == "NikeSK" and lab.presses:
                    self._last_owned_prepared = replace(self._last_owned_prepared, prepared_at=None)
                return self._last_owned_prepared

            def submit_leg(self, *args, **kw):
                trace = self._submit_trace
                lab.contracts.append(trace.contract)
                first = self.bookmaker == "FortunaSK"
                if first == bool(fault and fault.startswith("first_")):
                    delay = fault.removeprefix("first_") if fault else None
                    before = trace.before_press
                    def delayed():
                        lab.reached.append("before_press")
                        if delay == "stop":
                            lab.clear = False
                        elif delay == "fees":
                            lab.fees = (0, 1)
                        elif delay == "claim":
                            lab.source.pilot_path = root / "missing"
                        elif delay == "generation":
                            import sqlite3
                            from contextlib import closing
                            with closing(sqlite3.connect(root / "state", isolation_level=None)) as db:
                                db.execute("INSERT INTO pilot_finance_v1_crashes(reservation_id,opened_at) "
                                           "VALUES(?,?)", (A, T0))
                        elif delay == "backwards":
                            lab.now -= 1
                        elif delay == "edge":
                            lab.now = T0 + (8 if first else 5)
                        elif delay == "rpc_delay":
                            # The local monotonic budget was consumed while UTC was frozen.
                            with patch.object(submit_trace, "time", SimpleNamespace(
                                    time=lambda: lab.now, monotonic=lambda: trace.authorized_until)):
                                return before()
                        return before()
                    trace.before_press = delayed
                sub = super().submit_leg(*args, **kw)
                lab.presses.append(self.bookmaker)
                index = len(lab.presses)
                if fault in (f"over{index}", f"history_over{index}", f"history_low_over{index}", f"history_skew_over{index}"):
                    sub = replace(sub, accepted_stake_cents=101,
                                  provider_receipts=[dict(sub.provider_receipts[0], accepted_cents=101)])
                if fault in (f"reject{index}", f"history_reject{index}", f"history_accept{index}",
                             f"history_offline{index}", f"history_over{index}", f"history_low_over{index}",
                             f"history_skew_over{index}"):
                    row = sub.provider_receipts[0].copy()
                    if "low_over" in fault:
                        row.update(accepted_odds="1.50")
                    if "skew_over" in fault:
                        row.update(accepted_at=T0-0.25)
                    if "reject" in fault:
                        row.update(status="rejected", ticket_id=None, accepted_cents=None, accepted_odds=None,
                                   accepted_at=None, storno_activated=None, ticket_storno_deadline_at=None)
                    pending = fault.startswith("history")
                    self.history = row
                    return replace(sub, status=AdapterSubmitStatus.UNCERTAIN if pending else AdapterSubmitStatus.REJECTED,
                                   provider_receipts=() if pending else [row], ticket_id=sub.ticket_id if pending else None,
                                   accepted_stake_cents=None, accepted_odds=None, accepted_at=None,
                                   storno_deadline_at=None, storno_activated=None, storno_window_seconds=None)
                if self.bookmaker == "NikeSK":
                    self.archived = sub.provider_receipts[0].copy()
                    return sub
                row = dict(schema="provider_receipt/v1", bookmaker="FortunaSK", leg=1, fixture="fortuna-fix-1",
                           market_id="fortuna-mkt-1", selection_id="fortuna-sel-1", outcome="over",
                           intent_id=f"pilot-{A}:LEG1", status="accepted", proof_ref="lab-confirmation",
                           provider_at=T0, observed_at=T0, ticket_id="TKT-FortunaSK-001",
                           accepted_cents=sub.accepted_stake_cents, accepted_odds="2.10", accepted_at=T0,
                           storno_activated=True, ticket_storno_deadline_at=T0+7)
                self.archived = row.copy()
                if fault and fault.startswith("history") and not fault.endswith("2"):
                    self.history = row
                    return replace(sub, status=AdapterSubmitStatus.UNCERTAIN, provider_receipts=(),
                                   ticket_id=None if fault == "history_missing" else sub.ticket_id,
                                   accepted_stake_cents=None, accepted_odds=None, accepted_at=None,
                                   storno_deadline_at=None, storno_activated=None, storno_window_seconds=None)
                if fault == "foreign":
                    row.update(intent_id="other")
                if fault == "local":
                    row.pop("accepted_at")
                if fault == "skew":
                    row.update(accepted_at=T0-2.5)
                    sub = replace(sub, accepted_at=T0-2.5)
                if fault == "double":
                    trace.mark("submit_press", at=T0)
                    trace.mark("click_delivered")
                if fault == "missing_intent":
                    row.pop("intent_id")
                    sub = replace(sub, intent_id=None)
                if fault == "hidden_evidence":
                    sub = replace(sub, metadata={"provider_receipts": [row, row]})
                if fault == "rejection_fill":
                    row.update(status="rejected")
                    sub = replace(sub, status=AdapterSubmitStatus.REJECTED, ticket_id=None,
                                  accepted_stake_cents=None, accepted_odds=None, accepted_at=None,
                                  storno_deadline_at=None)
                if fault == "delivery":
                    trace.events[:] = [e for e in trace.events if e["kind"] != "click_delivered"]
                rows = [row, row] if fault == "dual" else [row]
                if fault == "echo":
                    rows = [dict(lab.plan["legs"][0])]
                rejected = fault == "rejection_fill"
                return replace(sub, provider_receipts=rows, storno_window_seconds=None,
                               storno_activated=None if rejected else True,
                               storno_deadline_at=None if rejected else T0+7)

            def query_ticket_status(self, ticket_id, **kwargs):
                from .adapter import TicketStatus
                from .adapters.base import TicketQueryResult
                from .state_machine import ProviderOutcomeProof
                lab.queries.append(ticket_id)
                data = self.history.copy()
                if fault == "history_foreign":
                    data.update(intent_id="foreign")
                if fault == "history_other_ticket":
                    data.update(ticket_id="other-ticket")
                if fault == "history_expired":
                    lab.now = T0 + 8
                if fault == "history_generic":
                    proof = ProviderOutcomeProof("FortunaSK", "generic", T0, ticket_id=ticket_id)
                else:
                    from .adapters.provider_receipts import ProviderReceipt, provider_proof
                    proof = provider_proof(ProviderReceipt(**data))
                if data["status"] == "rejected":
                    return TicketQueryResult(TicketStatus.REJECTED, self.bookmaker, None, T0, provider_proof=proof)
                return TicketQueryResult(TicketStatus.CONFIRMED, self.bookmaker, data["ticket_id"], T0,
                                         accepted_stake_cents=101 if fault == "history_amount" else data["accepted_cents"],
                                          accepted_odds=Decimal(data["accepted_odds"]),
                                          accepted_at=data["accepted_at"], provider_proof=proof)

            def prepare_leg(self, *args, **kwargs):
                return self.observed(super().prepare_leg(*args, **kwargs))

            def recheck_prepared_leg(self, *args, **kwargs):
                return self.observed(super().recheck_prepared_leg(*args, **kwargs))

        adapters = {book: Observed(book, live_odds=odds) for book, odds in zip(self.pair, prices)}
        if fault == "unknown":
            adapters[self.pair[1]].balance_minor = None
        launch = warm.TestPilotWarmParallelAndWaterfall()._make_slot_launcher(root, adapters)
        pool = broker._WarmBrowserPoolManager(profiles_dir=root, proxy_config="", slot_launcher=launch, warm_stagger_sec=0)
        pool.check_host_guard = Mock(return_value=(True, "", ""))
        env = {"PHASE_B_LIVE_EXECUTION": "0" if rehearsal else "1"}
        if pilot_costs is not None:
            env[broker.financial_preflight.PILOT_DB_ENV] = str(self.source.pilot_path.resolve())
        h = broker.ExecBrokerHandler(browser_manager=pool, lock_file="", audit_dir=root / "audit", env=env)
        if pilot_costs is not None:
            # The simulated pair is provisioned. The actual slot is checked again after preparation.
            h._pilot_pair_ready = lambda pair: tuple(pair) == tuple(self.pair)
            h._pilot_route_clear = lambda book, browser: book in self.pair
        self.addCleanup(h.cleanup_all)
        store = self.enterContext(warm.PilotStore(root / "state", env=env, clock=lambda: T0))
        journal = self.enterContext(warm.ExecutionJournal(root / "journal"))
        warm._seed_logged_in_sessions(store, entry)
        policy = store.live_policy()
        for book in self.pair:
            policy["books"][book]["max_eur"] = 2
        store.set_live_policy(policy)
        if pilot_costs is not None:
            store.update_config({"pilot_policy": PILOT_POLICY_V2})
        if rehearsal:
            store.update_config({"mode": "dry_run"})
        elif not arm_with_engine and fault not in ("enable_missing", "enable_ok", "enable_offline"):
            store.update_config({"mode": "live"}, now_ts=T0, env=env)
        ledger, bridge = _test_ledger(root, lambda: self.now)
        self.addCleanup(ledger.close)
        original = bridge.exposure_cents
        def exposure(*args, **kwargs):
            result = original(*args, **kwargs)
            if (fault == "sql" and len(self.contracts) == 2) or (fault == "first_sql" and len(self.contracts) == 1):
                self.reached.append("sql")
                self.now = T0 + (8 if fault == "first_sql" else 5)
            return result
        bridge.exposure_cents = exposure
        sock = self.enterContext(warm._ExecBrokerThread(root / "broker.sock", h))
        client = warm.UnixSocketExecClient(sock)
        client.warm_sync(True, reason="mode_live", blocking=True)
        engine = warm.PilotEngine(store, journal, warm.UnixSocketExecAuditStore(client),
                                  exec_client=client, ledger_bridge=bridge, clock=lambda: self.now, env=env)
        self.store, self.bridge, self.engine = store, bridge, engine
        if instrument:
            instrument(self, adapters)
        if arm_with_engine:
            with patch.object(engine, "_trigger_warm_sync_async"):
                self.assertTrue(engine.update_config({"mode": "live"}, now_ts=entry)["live_enabled"])
        if fault in ("enable_missing", "enable_ok", "enable_offline"):
            if fault == "enable_missing":
                store.update_session_state(self.pair[1], replace(store.get_session(self.pair[1]),
                                                                 balance_minor=None), now_ts=T0)
            if fault == "enable_offline":
                self.clear = False
            with patch.object(engine, "_trigger_warm_sync_async"):
                return engine.update_config({"mode": "live"}, now_ts=T0)
        self.journal_path = root / "journal"
        if interrupt:
            class Cut(BaseException):
                pass
            write = journal.record_transition
            def interrupted(*args, **kwargs):
                if kwargs["command_kind"] == interrupt:
                    raise Cut
                return write(*args, **kwargs)
            with patch.object(journal, "record_transition", side_effect=interrupted), self.assertRaises(Cut):
                engine.execute_opportunity(opp, now_ts=T0, dispatch_claim=lambda _: True)
            journal.close()
            return
        self.uncertain = []
        if fault in ("history_offline1", "history_offline2"):
            record = bridge.record_submit_uncertain
            def remember(payload):
                result = record(payload)
                self.uncertain.append((payload["phase"], payload["observed_ticket_id"]))
                return result
            bridge.record_submit_uncertain = remember
            call = client.call
            def disconnect(payload, **kwargs):
                if payload["op"] == "query_ticket_status":
                    self.reached.append("offline")
                    with patch.object(client, "socket_path", str(root / "absent.sock")):
                        return call(payload, **kwargs)
                return call(payload, **kwargs)
            client.call = disconnect

        def claim(_, *, guard_drain=False):
            if fault == "collector_offline":
                # Only this booked attempt may use the retained evidence after collection stops.
                if guard_drain:
                    self.reached.append("drain_proof")
                    return not self.clear and store.get_config().active_attempt_id == A
                return self.clear
            if fault == "withdraw_before_rpc":
                return not journal.list_intents(f"pilot-{A}")
            if fault == "withdraw_after_fill" and self.presses:
                return False
            if fault == "publication_error" and self.presses:
                raise RuntimeError("publication unavailable")
            return True

        def stopped():
            return (fault == "dispatch_stop" and bool(self.presses)
                    or fault == "stop_at_proof" and len(self.contracts) == 2)

        kwargs = {"dispatch_stopped": stopped} if fault in ("dispatch_stop", "stop_at_proof") else {}
        if candidate is not None:
            from .pilot_exec_bridge import PilotArbDispatcher
            row, seq, current = candidate
            dispatcher = PilotArbDispatcher(engine, clock=lambda: self.now)
            self.addCleanup(dispatcher.stop)
            dispatcher.notify_opportunities([row], snapshot_seq=seq, is_current=current)
            result = dispatcher.process_batch([row], now_ts=entry, snapshot_seq=seq, is_current=current)
        else:
            result = engine.execute_opportunity(opp, now_ts=entry, dispatch_claim=claim, **kwargs)
        self.pending = store.pending_submits()
        return result, journal, adapters

    def test_micro_enable_requires_known_cash_and_authority(self):
        from .pilot_contracts import PilotPreconditionError
        self.assertTrue(self._socket_attempt("enable_ok")["live_enabled"])
        for fault in ("enable_missing", "enable_offline"):
            with self.subTest(fault=fault), self.assertRaises(PilotPreconditionError):
                self._socket_attempt(fault)
            self.assertFalse(self.store.get_config().live_enabled)

    def test_only_bound_complete_refusal_closes_post_dispatch_generation(self):
        from .pilot_contracts import PilotConflictError
        from .tests_pilot_engine import T0
        class Cut(BaseException):
            pass
        def stop(lab, adapters):
            lab.store.finalize_attempt = Mock(side_effect=Cut)
        with self.assertRaises(Cut):
            self._socket_attempt("reject1", instrument=stop)
        self.engine.recover_on_startup()
        barrier, = self.store.crash_barriers()
        self.store.update_config({"acknowledge_halt": True})
        self.assertIn("crash_barrier_open", self.store.build_status()["enable_live_blockers"])
        def resolve(generation):
            return self.bridge.resolve_dispatch_crash(self.store, self.engine.journal, generation)
        with self.assertRaises(PilotConflictError):
            resolve(barrier.generation + 1)
        db = self.store._conn
        db.execute("UPDATE pilot_submit_intents SET intent_id='foreign'")
        with self.assertRaises(PilotConflictError):
            resolve(barrier.generation)
        db.execute("UPDATE pilot_submit_intents SET intent_id=?", (f"pilot-{A}:LEG1",))
        self.assertEqual(resolve(barrier.generation).resolved_at, T0)
        self.assertEqual(resolve(barrier.generation).resolved_at, T0)
        self.assertFalse(self.store.get_config().live_enabled)
        self.assertEqual(self.bridge.one_shot_risk(self.store), (0, 0))
        self.assertIn("one_shot_consumed", self.store.build_status()["enable_live_blockers"])

    def test_advancing_clock_keeps_plan_after_the_reservation(self):
        from .tests_ticket_status_bridge import _fixture_statuses
        class Cut(BaseException):
            pass
        def stop(lab, adapters):
            lab.store.finalize_attempt = Mock(side_effect=Cut)
        for fault in ("reject1", "reject2", None):
            with self.subTest(fault=fault), _fixture_statuses():
                with self.assertRaises(Cut):
                    self._socket_attempt(fault, admission_delay=0.25, instrument=stop)
                self.engine.recover_on_startup()
                barrier, = self.store.crash_barriers()
                plan = self.engine.journal.list_entries("pilot-" + A)[0]
                reserved, = self.store._conn.execute("SELECT reserved_at FROM pilot_finance_v1_reservations").fetchone()
                self.assertGreaterEqual(plan.recorded_at, reserved)
                if fault == "reject1":
                    self.assertIsNotNone(self.bridge.resolve_dispatch_crash(
                        self.store, self.engine.journal, barrier.generation).resolved_at)

    def test_second_grant_veto_before_intent_allows_storno_late_veto_never_books_a_nonpress(self):
        from .pilot_micro import MicroGrant
        from .pilot_contracts import PilotConflictError
        from .tests_ticket_status_bridge import _fixture_statuses
        current = MicroGrant.current
        def refuse(grant, client):
            if self.presses and (not late or len(self.engine.journal.list_intents("pilot-" + A)) == 2):
                raise PilotConflictError("approval_revoked")
            return current(grant, client)
        for late in (False, True):
            with self.subTest(late=late), _fixture_statuses(), patch.object(MicroGrant, "current", refuse):
                result, journal, _ = self._socket_attempt()
                self.assertEqual(self.presses, self.pair[:1])
                self.assertEqual(result.storno_confirmed, not late)
                self.assertEqual(result.halt_triggered, late)
                self.assertEqual(self.store.pending_submits(), [])
                self.assertEqual(self.store._conn.execute("SELECT count(*) FROM pilot_submit_intents").fetchone()[0], 1)
                with self.bridge.ledger.locked() as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM tickets").fetchone()[0], 1)
                journal.verify_execution_integrity(result.execution_id)

    def test_micro_consumes_once_and_switches_off_even_on_refusal(self):
        for fault in (None, "reject1", "reject2"):
            with self.subTest(fault=fault):
                result, journal, _ = self._socket_attempt(fault)
                self.assertEqual(result.attempt_id, A)
                self.assertEqual(self.presses, self.pair[:1] if fault == "reject1" else self.pair)
                self.assertFalse(self.store.get_config().live_enabled)
                self.assertIn("one_shot_consumed", self.store.build_status()["enable_live_blockers"])
                self.assertEqual(self.store._conn.execute(
                    "SELECT count(*) FROM pilot_finance_v1_reservations").fetchone()[0], 1)
                if fault is None:
                    self.assertEqual(self.bridge.one_shot_risk(self.store), (0, 200))
                    self.assertEqual(result.guaranteed_net_cents, 10)
                    self.assertIn("net_terms", journal.get_execution(result.execution_id).snapshot["event"])

    def test_micro_history_records_only_observed_fill_and_refund(self):
        from .tests_ticket_status_bridge import _fixture_statuses
        from .tests_pilot_engine import T0
        with _fixture_statuses():
            result, _, _ = self._socket_attempt("reject2")
        self.assertTrue(result.storno_confirmed)
        row, = self.store.history()["rows"]
        first, second = row["legs"]
        self.assertEqual(row["result"], "STORNO_CONFIRMED")
        self.assertEqual((first["direction"], second["direction"]), ("over", "under"))
        self.assertEqual((first["pressed_at"], second["pressed_at"]), (T0, T0))
        self.assertEqual((first["cancelled_at"], first["credit_at"]), (T0, T0))
        self.assertEqual(first["observed_cents"], 100)
        self.assertIsNone(second["observed_cents"])
        self.assertFalse({"diagnostic", "selection", "timeline", "ticket_id", "proof_ref"} &
                         (first.keys() | second.keys()))

    def test_micro_veto_before_reservation_and_at_each_press(self):
        for fault in ("unknown", "fee", "fees_missing", "refund", "first_fees", "fees", "first_claim", "claim"):
            with self.subTest(fault=fault):
                result, _, _ = self._socket_attempt(fault)
                self.assertEqual(self.presses, self.pair[:1] if fault in ("fees", "claim") else [])
                if fault in ("unknown", "fee", "fees_missing", "refund"):
                    self.assertFalse(result.attempt_id)
                else:
                    self.assertTrue(result.halt_triggered)
                self.assertFalse(self.store.get_config().live_enabled)

    def test_new_crash_after_socket_proof_vetoes_both_presses(self):
        for fault in ("first_generation", "generation"):
            with self.subTest(fault=fault):
                result, _, _ = self._socket_attempt(fault)
                self.assertEqual(self.presses, [] if fault.startswith("first") else self.pair[:1])
                self.assertTrue(result.halt_triggered)
                self.assertFalse(self.store.get_config().live_enabled)
                self.assertIn("crash_barrier_open", self.store.build_status()["enable_live_blockers"])

    def test_storno_crash_stays_open_until_credit_and_closure_match(self):
        from .tests_ticket_status_bridge import _fixture_statuses
        from ..inspector.tests_bettracker_history import _cmd
        from .pilot_contracts import PilotConflictError
        class Cut(BaseException):
            pass
        def stop(lab, adapters):
            lab.store.finalize_attempt = Mock(side_effect=Cut)
        with _fixture_statuses():
            with self.assertRaises(Cut):
                self._socket_attempt("reject2", instrument=stop)
            self.engine.recover_on_startup()
            barrier, = self.store.crash_barriers()
            args = self.store, self.engine.journal, barrier.generation
            with self.assertRaises(PilotConflictError):
                self.bridge.resolve_dispatch_crash(*args)
            with self.bridge.ledger.locked() as db:
                op = db.execute("SELECT id FROM operations").fetchone()[0]
            _cmd(self.bridge.ledger, "close", {}, op=op)
            self.assertIsNotNone(self.bridge.resolve_dispatch_crash(*args).resolved_at)
            self.assertEqual(self.bridge.one_shot_risk(self.store), (0, 0))

    def test_reservation_before_plan_needs_the_original_journal_and_no_claim(self):
        from .journal import ExecutionJournal
        from .pilot_contracts import PilotConflictError
        class Cut(BaseException):
            pass

        def stop(lab, adapters):
            lab.engine.journal.create_execution = Mock(side_effect=Cut)

        with self.assertRaises(Cut):
            self._socket_attempt(instrument=stop)
        self.engine.recover_on_startup()
        store, journal = self.store, self.engine.journal
        barrier, = store.crash_barriers()
        self.assertFalse(self.presses)
        self.assertFalse(journal.connection.execute("SELECT 1 FROM executions").fetchone())
        resolve = self.bridge.resolve_pre_dispatch_crash
        with ExecutionJournal(":memory:") as other, self.assertRaises(PilotConflictError):
            resolve(store, other, barrier.generation)
        for field in ("witness_id", "ledger_event", "first_book", "second_book", "binding"):
            with self.subTest(field=field), ExecutionJournal(":memory:") as other:
                journal.connection.backup(other.connection)
                other.connection.execute("DROP TRIGGER admission_witnesses_no_update")
                other.connection.execute(f"UPDATE admission_witnesses SET {field}=?", ("a" * 64,))
                with self.assertRaises(PilotConflictError):
                    resolve(store, other, barrier.generation)
        db = store._conn
        db.execute("INSERT INTO pilot_submit_intents VALUES(?, 'LEG1', ?, ?, ?, 100, 1, NULL, 'REJECTED')",
                   (A, 'a'*64, 'pilot-' + A + ':LEG1', self.pair[0]))
        with self.assertRaises(PilotConflictError):
            resolve(store, journal, barrier.generation)
        db.execute("DELETE FROM pilot_submit_intents WHERE attempt_id=?", (A,))
        self.assertEqual(store.crash_barriers(), (barrier,))
        self.assertTrue(store.get_config().halted)
        closed = resolve(store, journal, barrier.generation)
        self.assertIsNotNone(closed.resolved_at)
        self.assertEqual(resolve(store, journal, barrier.generation), closed)
        self.assertTrue(store.get_config().halted)
        self.assertFalse(store.get_config().live_enabled)
        self.assertIn("one_shot_consumed", store.build_status()["enable_live_blockers"])
        self.assertFalse(journal.connection.execute("SELECT 1 FROM executions").fetchone())
        self.assertEqual(self.bridge.one_shot_risk(store), (0, 200))

    def test_legacy_reservation_cannot_close_using_a_migrated_empty_journal(self):
        from .journal import ExecutionJournal
        from .pilot_contracts import PilotConflictError

        def stop(lab, adapters):
            lab.engine.journal.create_execution = Mock(side_effect=KeyboardInterrupt)

        with self.assertRaises(KeyboardInterrupt):
            self._socket_attempt(instrument=stop)
        self.engine.recover_on_startup()
        barrier, = self.store.crash_barriers()
        db = self.store._conn
        db.execute("DROP TRIGGER pilot_config_events_no_update")
        db.execute("UPDATE pilot_config_events SET details_json='{}' WHERE event_type='one_shot_consumed'")
        old = self.journal_path.with_name("old")
        with ExecutionJournal(old) as journal:
            journal.connection.execute("DROP TABLE admission_witnesses")
        with ExecutionJournal(old) as migrated:
            self.assertFalse(migrated.connection.execute("SELECT 1 FROM admission_witnesses").fetchone())
            for candidate in (migrated, self.engine.journal):
                with self.assertRaises(PilotConflictError):
                    self.bridge.resolve_pre_dispatch_crash(self.store, candidate, barrier.generation)
        self.assertEqual(self.store.crash_barriers(), (barrier,))

    def test_redacted_attempt_id_cannot_be_reserved(self):
        from .pilot_contracts import PilotConflictError

        args = {}

        def check(lab, adapters):
            self.original_reserve = lab.bridge.reserve_one_shot

            def altered(store, **kw):
                args.update(kw)
                raise KeyboardInterrupt

            self.enterContext(patch.object(lab.bridge, "reserve_one_shot", side_effect=altered))

        with self.assertRaises(KeyboardInterrupt):
            self._socket_attempt(instrument=check)
        # A word prefix passes the generic identifier filter; the pilot audit
        # still redacts the hex suffix, so it cannot identify a claim later.
        aid = "try_" + "a" * 64
        eid = "pilot-" + aid
        args.update(attempt_id=aid, execution_id=eid, grant=replace(args["grant"], attempt_id=aid),
                    admission=dict(args["admission"], attempt_id=aid, execution_id=eid))
        with self.assertRaises(PilotConflictError) as error:
            self.original_reserve(self.store, **args)
        self.assertEqual(error.exception.code, "approval_mismatch")
        self.assertFalse(self.presses)
        self.assertFalse(self.engine.journal.connection.execute("SELECT 1 FROM admission_witnesses").fetchone())
        self.assertFalse(self.store._conn.execute("SELECT 1 FROM pilot_finance_v1_reservations").fetchone())

    def test_abort_needs_witness_and_consistent_submit_audit(self):
        from .journal import ExecutionJournal
        from .state_machine import ExecutionStateMachine
        from .pilot_contracts import PilotConflictError
        from .tests_pilot_engine import T0

        class Cut(BaseException):
            pass

        def stop(lab, adapters):
            lab.engine.journal.record_transition = Mock(side_effect=Cut)

        with self.assertRaises(Cut):
            self._socket_attempt(instrument=stop)
        self.engine.recover_on_startup()
        store, journal = self.store, self.engine.journal
        del journal.record_transition
        ExecutionStateMachine(journal, "pilot-" + A).abort("operator-stop", T0)
        barrier, = store.crash_barriers()
        resolve = self.bridge.resolve_pre_dispatch_crash
        with self.subTest(case="wrong journal"), ExecutionJournal(":memory:") as other:
            journal.connection.backup(other.connection)
            other.connection.execute("DROP TRIGGER admission_witnesses_no_delete")
            other.connection.execute("DELETE FROM admission_witnesses")
            with self.assertRaises(PilotConflictError):
                resolve(store, other, barrier.generation)
        with self.subTest(case="audit"):
            store._append_event_tx("submit_claimed", T0, {"attempt_id": A, "phase": "LEG1"})
            with self.assertRaises(PilotConflictError):
                resolve(store, journal, barrier.generation)
        self.assertEqual(store.crash_barriers(), (barrier,))

    def test_refused_leg1_crash_with_extra_submit_audit_stays_open(self):
        from .pilot_contracts import PilotConflictError

        class Cut(BaseException):
            pass

        def stop(lab, adapters):
            lab.store.finalize_attempt = Mock(side_effect=Cut)

        with self.assertRaises(Cut):
            self._socket_attempt("reject1", instrument=stop)
        self.engine.recover_on_startup()
        barrier, = self.store.crash_barriers()
        self.store._append_event_tx("submit_claimed", barrier.opened_at, {"attempt_id": A, "phase": "LEG2"})
        with self.assertRaises(PilotConflictError):
            self.bridge.resolve_dispatch_crash(self.store, self.engine.journal, barrier.generation)
        self.assertEqual(self.store.crash_barriers(), (barrier,))

    def test_submit_audit_without_claim_blocks_both_crash_closures(self):
        from .tests_ticket_status_bridge import _fixture_statuses
        from ..inspector.tests_bettracker_history import _cmd
        from .pilot_contracts import PilotConflictError

        class Cut(BaseException):
            pass

        for before_plan in (True, False):
            def stop(lab, adapters):
                if before_plan:
                    lab.engine.journal.create_execution = Mock(side_effect=Cut)
                else:
                    lab.store.finalize_attempt = Mock(side_effect=Cut)

            with self.subTest(before_plan=before_plan), _fixture_statuses():
                with self.assertRaises(Cut):
                    self._socket_attempt("dispatch_stop", instrument=stop)
                self.engine.recover_on_startup()
                store, journal = self.store, self.engine.journal
                barrier, = store.crash_barriers()
                resolve = self.bridge.resolve_pre_dispatch_crash
                if not before_plan:
                    with self.bridge.ledger.locked() as db:
                        op = db.execute("SELECT id FROM operations").fetchone()[0]
                    _cmd(self.bridge.ledger, "close", {}, op=op)
                    resolve = self.bridge.resolve_dispatch_crash
                store._append_event_tx("submit_claimed", barrier.opened_at,
                                       {"attempt_id": A, "phase": "LEG1" if before_plan else "LEG2"})
                with self.assertRaises(PilotConflictError):
                    resolve(store, journal, barrier.generation)
                self.assertEqual(store.crash_barriers(), (barrier,))
                self.assertTrue(store.get_config().halted)
                self.assertFalse(store.get_config().live_enabled)

    def test_no_second_intent_requires_positive_veto_and_complete_storno(self):
        from .tests_ticket_status_bridge import _fixture_statuses
        from ..inspector.tests_bettracker_history import _cmd
        from .pilot_contracts import PilotConflictError
        from .journal import JournalIntegrityError
        class Cut(BaseException):
            pass

        def stop(lab, adapters):
            lab.store.finalize_attempt = Mock(side_effect=Cut)

        with _fixture_statuses():
            with self.assertRaises(Cut):
                self._socket_attempt("dispatch_stop", instrument=stop)
            self.engine.recover_on_startup()
            store, journal = self.store, self.engine.journal
            barrier, = store.crash_barriers()
            resolve = self.bridge.resolve_dispatch_crash
            args = store, journal, barrier.generation
            self.assertEqual(self.presses, self.pair[:1])
            self.assertEqual({i.phase for i in journal.list_intents("pilot-" + A)}, {"LEG1", "STORNO"})
            with self.assertRaises(PilotConflictError):
                resolve(*args)
            with self.bridge.ledger.locked() as db:
                op = db.execute("SELECT id FROM operations").fetchone()[0]
            _cmd(self.bridge.ledger, "close", {}, op=op)
            db = journal.connection
            runtime, = db.execute("SELECT runtime_json FROM executions").fetchone()
            for key, value in (("leg2_submitted_at", 1), ("leg2_reject_reasons", None),
                               ("ledger_refund_confirmation", None),
                               ("cancellation_proof", None)):
                with self.subTest(key=key):
                    db.execute("UPDATE executions SET runtime_json=json_set(?, ?, ?)", (runtime, "$." + key, value))
                    with self.assertRaises((PilotConflictError, JournalIntegrityError)):
                        resolve(*args)
                    db.execute("UPDATE executions SET runtime_json=?", (runtime,))
            db.execute("UPDATE intents SET intent_id='foreign' WHERE phase='STORNO'")
            with self.assertRaises(PilotConflictError):
                resolve(*args)
            db.execute("UPDATE intents SET intent_id=? WHERE phase='STORNO'", ("pilot-" + A + ":STORNO",))
            self.assertEqual(store.crash_barriers(), (barrier,))
            self.assertTrue(store.get_config().halted)
            closed = resolve(*args)
            self.assertIsNotNone(closed.resolved_at)
            self.assertEqual(resolve(*args), closed)
            self.assertEqual(self.bridge.one_shot_risk(store), (0, 0))
            self.assertTrue(store.get_config().halted)
            self.assertFalse(store.get_config().live_enabled)

    def test_crash_after_prepare_or_recalc_veto_needs_the_exact_storno_edge(self):
        from .state_machine import ExecutionStateMachine
        from .tests_ticket_status_bridge import _fixture_statuses
        from ..inspector.tests_bettracker_history import _cmd
        from .pilot_contracts import PilotConflictError

        def stop(lab, adapters):
            lab.store.finalize_attempt = Mock(side_effect=KeyboardInterrupt)

        for method, kind in (("enter_leg2_recalc", "LEG2_PREPARE_FAIL"),
                             ("evaluate_and_begin_leg2_submit", "LEG2_RECALC_REJECT")):
            original = getattr(ExecutionStateMachine, method)

            def exhausted(sm, *args, **kwargs):
                kwargs["daily_turnover_remaining_cents"] = 0
                return original(sm, *args, **kwargs)

            with self.subTest(method=method), _fixture_statuses(), patch.object(ExecutionStateMachine, method, exhausted):
                with self.assertRaises(KeyboardInterrupt):
                    self._socket_attempt(instrument=stop)
                self.engine.recover_on_startup()
                barrier, = self.store.crash_barriers()
                journal = self.engine.journal
                entries = journal.list_entries("pilot-" + A)
                self.assertEqual(entries[-3].command_kind, kind)
                with self.bridge.ledger.locked() as db:
                    op = db.execute("SELECT id FROM operations").fetchone()[0]
                _cmd(self.bridge.ledger, "close", {}, op=op)
                resolve = self.bridge.resolve_dispatch_crash
                args = self.store, journal, barrier.generation
                row = self.store._conn.execute("SELECT * FROM pilot_attempts").fetchone()
                rec = journal.get_execution("pilot-" + A)
                cancel, = (i for i in journal.list_intents("pilot-" + A) if i.phase == "STORNO")
                for bad in ([*entries[:-3], replace(entries[-3], command_kind="other"), *entries[-2:]],
                            [*entries[:-2], entries[0], *entries[-2:]]):
                    with self.assertRaises(PilotConflictError):
                        self.bridge._verify_veto_storno_tx(row, rec, bad, cancel)
                self.assertIsNotNone(resolve(*args).resolved_at)
                self.assertEqual(self.presses, self.pair[:1])

    def test_micro_overfill_keeps_exact_debit_and_halt_after_ack(self):
        from .pilot_ledger import PilotLedgerError
        for fault in ("over1", "over2", "history_over1", "history_over2", "history_low_over1", "history_low_over2"):
            i = int(fault[-1])
            with self.subTest(fault=fault):
                result, journal, _ = self._socket_attempt(fault)
                self.assertEqual(self.presses, self.pair[:i])
                self.assertTrue(result.halt_triggered)
                self.assertFalse(result.storno_triggered)
                incident, = self.store.overfill_incidents()
                self.assertEqual((incident.leg, incident.accepted_cents), (i, 101))
                with self.bridge.ledger.locked() as db:
                    self.assertEqual(sorted(r[0] for r in db.execute("SELECT accepted_minor FROM tickets")),
                                     [100] * (i-1) + [101])
                    self.assertEqual(db.execute("SELECT sum(open_cost) FROM entries").fetchone()[0], 100*i+1)
                entry = journal.list_entries(result.execution_id)[-1]
                self.assertEqual(entry.payload["proof"]["accepted_cents"], 101)
                self.assertEqual(entry.payload["outcome"], "external_overfill")
                if "low_over" in fault:
                    self.assertEqual(entry.payload["proof"]["accepted_odds"], "1.50")
                # The unresolved manual review itself must veto any capacity claim.
                with self.assertRaises(PilotLedgerError) as err:
                    self.bridge.one_shot_risk(self.store)
                self.assertEqual(err.exception.code, "account_unverified")
                self.store.update_config({"acknowledge_halt": True})
                self.assertIn("external_overfill", self.store.build_status()["enable_live_blockers"])
                self.assertFalse(self.store.get_config().live_enabled)
                journal.verify_execution_integrity(result.execution_id)

    def test_pre_press_acceptance_is_not_bound_overfill_evidence(self):
        for index in (1, 2):
            with self.subTest(leg=index):
                result, journal, _ = self._socket_attempt(f"history_skew_over{index}")
                self.assertTrue(result.halt_triggered)
                self.assertFalse(self.store.get_config().live_enabled)
                self.assertEqual(self.presses, self.pair[:index])
                self.assertEqual(journal.list_entries(result.execution_id)[-1].payload["outcome"], "manual")
                self.assertFalse(self.store.overfill_incidents())
                with self.bridge.ledger.locked() as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM tickets WHERE accepted_minor IS NOT NULL"
                                               ).fetchone()[0], index-1)
                journal.verify_execution_integrity(result.execution_id)

    def test_disabled_session_check_never_supplies_a_micro_balance(self):
        def disable(lab, adapters):
            lab.engine.check_session_before_live = False
        result, _, _ = self._socket_attempt(instrument=disable)
        self.assertIn("availability_unknown", result.blocks)
        self.assertFalse(self.presses)
        self.assertFalse(self.store.get_config().live_enabled)

    def test_fresh_hedge_does_not_depend_on_the_already_filled_scanner_price(self):
        for fault in ("withdraw_after_fill", "publication_error"):
            with self.subTest(fault=fault):
                result, journal, _ = self._socket_attempt(fault)
                self.assertEqual(self.presses, self.pair)
                self.assertEqual(result.status.value, "HEDGED")
                journal.verify_execution_integrity(result.execution_id)

    def test_dispatch_stop_between_legs_routes_to_storno_before_intent(self):
        result, journal, _ = self._socket_attempt("dispatch_stop")
        self.assertEqual(self.presses, ["FortunaSK"])
        kinds = [e.command_kind for e in journal.list_entries(result.execution_id)]
        self.assertNotIn("LEG2_PRE_SUBMIT_INTENT", kinds)
        self.assertIn("LEG2_PREPARE_FAIL", kinds)
        self.assertTrue(result.storno_triggered)
        journal.verify_execution_integrity(result.execution_id)

    def test_late_veto_never_invents_provider_refusal(self):
        for phase, fault in enumerate(("withdraw_before_rpc", "stop_at_proof"), 1):
            with self.subTest(fault=fault):
                result, journal, _ = self._socket_attempt(fault)
                self.assertEqual(self.presses, self.pair[:phase-1])
                self.assertTrue(result.halt_triggered)
                self.assertFalse(result.storno_triggered)
                kinds = [e.command_kind for e in journal.list_entries(result.execution_id)]
                self.assertIn(f"LEG{phase}_UNCERTAIN", kinds)
                self.assertNotIn(f"LEG{phase}_REJECT", kinds)
                journal.verify_execution_integrity(result.execution_id)
                if phase == 2:
                    self.assertEqual(result.reason, "pre_press_refused:press_stopped")

    def test_history_socket_lost_records_unresolved_ticket_for_each_leg(self):
        for i in (1, 2):
            with self.subTest(leg=i):
                result, journal, _ = self._socket_attempt(f"history_offline{i}")
                self.assertEqual(self.presses, self.pair[:i])
                self.assertEqual(self.reached.count("offline"), 1)
                self.assertTrue(result.halt_triggered)
                self.assertFalse(result.storno_triggered)
                self.assertEqual(self.uncertain, [(f"LEG{i}", f"TKT-{self.pair[i-1]}-001")])
                self.assertFalse(self.pending)
                journal.verify_execution_integrity(result.execution_id)

    def test_micro_plan_through_warm_socket_and_both_intents(self):
        from . import tests_pilot_warm_parallel as warm
        from .tests_pilot_engine import T0
        result, journal, adapters = self._socket_attempt()
        self.assertEqual(result.status, warm.PilotAttemptStatus.HEDGED, result.reason)
        self.assertEqual(journal.get_execution(result.execution_id).snapshot["event"]["pilot_plan"], self.plan)
        self.assertEqual([len(a.submit_calls) for a in adapters.values()], [1, 1])
        journal.verify_execution_integrity(result.execution_id)
        self.assertTrue(all(self.contracts), "both physical presses must use v1")
        first, second = self.contracts
        self.assertEqual((first.press_deadline_at, second.d1_at, second.d2_at), (T0+8, T0+7, T0+5))
        proofs = [e.payload["provider_proof"] for e in journal.list_entries(result.execution_id)
                  if "provider_proof" in e.payload]
        self.assertEqual([p["schema"] for p in proofs], ["leg1_receipt/v1", "submission_proof/v1"])
        self.assertEqual((proofs[0]["accepted_cents"], proofs[0]["accepted_odds"]), (100, "2.10"))

    def test_socket_requires_current_verified_window_before_first_press(self):
        from .storno import STORNO_MATRIX
        rule = STORNO_MATRIX["FortunaSK"]
        for seconds in (None, 0, True):
            with self.subTest(seconds=seconds), patch.dict(
                    STORNO_MATRIX, {"FortunaSK": replace(rule, window_seconds=seconds)}):
                result, journal, _ = self._socket_attempt()
                self.assertEqual(self.presses, [])
                journal.verify_execution_integrity(result.execution_id)

    def test_socket_veto_is_at_the_press(self):
        for fault in ("sql", "backwards", "stop", "edge", "rpc_delay", "first_sql", "first_backwards",
                      "first_stop", "first_edge", "first_rpc_delay", "reserve", "reserve_zero",
                      "reserve_bool", "no_prepare", "no_fresh_time"):
            with self.subTest(fault=fault):
                result, journal, _ = self._socket_attempt(fault)
                blocked_first = fault.startswith(("first_", "reserve")) or fault == "no_prepare"
                self.assertEqual(self.presses, [] if blocked_first else ["FortunaSK"])
                if fault.startswith("first_") or not blocked_first and fault != "no_fresh_time":
                    self.assertIn("sql" if fault.endswith("sql") else "before_press", self.reached)
                journal.verify_execution_integrity(result.execution_id)

    def test_socket_history_requires_durable_press_and_original_ticket_after_restart(self):
        from .journal import ExecutionJournal, recover_execution
        from .tests_pilot_engine import T0
        for fault in ("history", "history_missing", "history_generic", "history_foreign",
                      "history_amount", "history_expired", "history_other_ticket"):
            with self.subTest(fault=fault):
                result, journal, _ = self._socket_attempt(fault)
                self.assertEqual(self.presses, ["FortunaSK"])
                self.assertTrue(result.halt_triggered)
                self.assertEqual(self.queries, [] if fault == "history_missing" else ["TKT-FortunaSK-001"])
                with ExecutionJournal(self.journal_path) as reopened:
                    recover_execution(reopened, result.execution_id, now_ts=T0+3)
                    reopened.verify_execution_integrity(result.execution_id)
                    runtime = reopened.get_execution(result.execution_id).runtime
                    if fault == "history":
                        self.assertEqual(runtime["leg1_storno_deadline_at"], T0+7)
                        self.assertEqual(runtime["leg1_protection_source"], "ticket")
                        evidence = reopened.list_entries(result.execution_id)[-1].payload
                        self.assertEqual(evidence["proof"]["schema"], "leg1_receipt/v1")
                        self.assertEqual(evidence["proof"]["accepted_cents"], 100)
                    else:
                        self.assertIsNone(runtime.get("leg1_protection_source"))

    def test_socket_ambiguous_evidence_stops_after_one_press(self):
        for fault in ("foreign", "dual", "echo", "local", "rejection_fill", "delivery", "double",
                      "missing_intent", "skew", "hidden_evidence"):
            with self.subTest(fault=fault):
                result, journal, _ = self._socket_attempt(fault)
                self.assertEqual(self.presses, ["FortunaSK"])
                self.assertTrue(result.halt_triggered)
                self.assertFalse(result.storno_triggered)
                self.assertFalse(self.queries)
                self.assertFalse(journal.get_execution(result.execution_id).runtime.get("leg1_storno_deadline_at"))

    def test_explicit_rejections_and_bound_history_on_both_legs(self):
        for i in (1, 2):
            for kind in ("reject", "history_reject", "history_accept"):
                with self.subTest(leg=i, kind=kind):
                    result, journal, _ = self._socket_attempt(f"{kind}{i}")
                    self.assertEqual(self.presses, self.pair[:i])
                    self.assertEqual(len(self.queries), int(kind.startswith("history")))
                    journal.verify_execution_integrity(result.execution_id)
                    command = f"LEG{i}_REJECT" if kind == "reject" else f"RECONCILE_LEG{i}"
                    payload, = [e.payload for e in journal.list_entries(result.execution_id)
                                if e.command_kind == command]
                    proof = payload["provider_proof" if kind == "reject" else "proof"]
                    self.assertEqual(proof["leg"], i)
                    self.assertEqual(proof["status"], "accepted" if kind == "history_accept" else "rejected")
                    if kind.startswith("history"):
                        self.assertTrue(result.halt_triggered)
                        self.assertFalse(result.storno_triggered)

    def test_interruption_after_delivery_before_journal_does_not_invent_press_or_retry(self):
        from .journal import ExecutionJournal, recover_execution, ExecutionError
        from .state_machine import ExecutionStateMachine
        from .adapters.provider_receipts import ProviderReceipt, provider_proof
        from .tests_pilot_engine import T0
        for i in (1, 2):
            with self.subTest(leg=i):
                self._socket_attempt(interrupt=f"LEG{i}_CONFIRM")
                execution = f"pilot-{A}"
                with ExecutionJournal(self.journal_path) as reopened:
                    rec = recover_execution(reopened, execution, now_ts=T0+1)
                    self.assertEqual(rec.state.value, f"LEG{i}_UNCERTAIN")
                    self.assertTrue(rec.recovered_from_inflight)
                    self.assertFalse(recover_execution(reopened, execution, now_ts=T0+2).recovered_from_inflight)
                    original = rec.record.snapshot["ordered_legs"][i-1]
                    proof = provider_proof(ProviderReceipt(
                        **{k: original[k] for k in ("bookmaker", "fixture", "market_id", "selection_id", "outcome")},
                        leg=i, intent_id=f"{execution}:LEG{i}", proof_ref="synthetic", status="rejected",
                        provider_at=T0+1, observed_at=T0+1, ticket_id=None, accepted_cents=None,
                        accepted_odds=None, accepted_at=None, storno_activated=None, ticket_storno_deadline_at=None))
                    sm = ExecutionStateMachine(reopened, execution)
                    reconcile = sm.reconcile_leg1 if i == 1 else sm.reconcile_leg2
                    with self.assertRaises(ExecutionError):
                        reconcile("unproven", T0+2, outcome="rejected", proof=proof)
                    self.assertEqual(self.presses, self.pair[:i])
                    self.assertFalse(self.queries)

    def test_interruption_after_pending_commit_requires_same_history_and_is_idempotent(self):
        from .journal import ExecutionJournal, recover_execution, ExecutionError, JournalIntegrityError
        from .state_machine import ExecutionStateMachine
        from .adapters.provider_receipts import ProviderReceipt, provider_proof
        from .tests_pilot_engine import T0
        self._socket_attempt("history", interrupt="RECONCILE_LEG1")
        execution = f"pilot-{A}"
        with ExecutionJournal(self.journal_path) as reopened:
            rec = recover_execution(reopened, execution, now_ts=T0+1)
            self.assertEqual(rec.state.value, "LEG1_UNCERTAIN")
            sm = ExecutionStateMachine(reopened, execution)
            proof = provider_proof(ProviderReceipt(
                bookmaker="FortunaSK", leg=1, fixture="fortuna-fix-1", market_id="fortuna-mkt-1",
                selection_id="fortuna-sel-1", outcome="over", intent_id=f"{execution}:LEG1",
                status="accepted", proof_ref="synthetic", provider_at=T0, observed_at=T0+1,
                ticket_id="TKT-FortunaSK-001", accepted_cents=100, accepted_odds="2.10", accepted_at=T0,
                storno_activated=True, ticket_storno_deadline_at=T0+30))
            terms = dict(outcome="confirmed", accepted_cents=100, accepted_odds="2.10", accepted_at=T0)
            with self.assertRaises(ExecutionError):
                sm.reconcile_leg1("lookup", T0+2, proof=replace(proof, ticket_id="other"), ticket_id="other", **terms)
            for now, replay in ((T0+2, False), (T0+60, True)):
                change = sm.reconcile_leg1("lookup", now, proof=proof, ticket_id=proof.ticket_id, **terms)
                self.assertEqual(change.replayed, replay)
                self.assertEqual(sm.runtime["leg1_storno_deadline_at"], T0+10)
                reopened.verify_execution_integrity(execution)
            self.assertEqual(self.presses, ["FortunaSK"])
            reopened._conn.execute("UPDATE executions SET runtime_json=json_set(runtime_json,"
                                   "'$.leg1_storno_deadline_at',?)", (T0+30,))
            with self.assertRaises(JournalIntegrityError):
                recover_execution(reopened, execution, now_ts=T0+11)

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
        from .adapters.submit_trace import PressDeadline
        from dataclasses import asdict
        self.enterContext(patch("surebet.execution.adapters.submit_trace.APPROVED_STORNO_RESERVE_S", 2))
        # Unit test of the other local vetoes; the socket tests use real SQLite claims.
        self.enterContext(patch("surebet.execution.pilot_micro.claim_current", return_value=True))
        self.local()
        for index in (0, 1):
            for fault in ("none", "revoked", "time", "regressed", "stop", "halt", "route",
                          "metrics", "old", "swapped", "stale", "wrong_prepared",
                          "other_prepared", "other_changed", "legacy_field", "shutdown", "no_intent", "no_command",
                          "foreign_intent", "extended_deadline"):
                with self.subTest(leg=index + 1, fault=fault), patch.multiple(
                        self, now=110., mem=self.mem, routes=set(self.routes), clear=True, owner=self.owner):
                    h = self.handler()
                    self.assertTrue(h.handle(self.req)["ok"])
                    h._first_accepted = bool(index)
                    h._first_limit = 125.
                    book = self.pair[index]
                    leg = self.plan["legs"][index]
                    preps = {l["bookmaker"]: SimpleNamespace(
                        ready=True, bookmaker=l["bookmaker"], market_id=l["market_id"],
                        selection_id=l["selection_id"], observed_odds=Decimal("2.10"), stake_eur=1, storno_deadline_at=125.,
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
                    p = dict(leg=f"LEG{index+1}", intent_id=f"pilot-{A}:LEG{index+1}", command_id="cmd", stake_eur=1, expected_odds="2.10",
                             press_deadline=asdict(PressDeadline(index+1, 125. if index else None,
                                 118. if index else None, 118., 110.)),
                             **{k: leg[k] for k in ("fixture", "market_id", "selection_id", "outcome")})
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
                    if fault == "foreign_intent":
                        p["intent_id"] = "foreign"
                    if fault == "extended_deadline":
                        if index:
                            p["press_deadline"]["d1_at"] = 126.
                        else:
                            p["press_deadline"]["press_deadline_at"] = 126.
                    if fault == "no_command":
                        p["command_id"] = ""
                    if fault == "stale":
                        self.owner = replace(self.owner, revoked=True)
                    h.handle(req)
                    self.assertEqual(presses, [book] if fault == "none" else [])
                    if fault in ("stale", "old", "wrong_prepared", "swapped", "other_prepared", "legacy_field"):
                        self.assertFalse(adapter.submit_leg.called)
