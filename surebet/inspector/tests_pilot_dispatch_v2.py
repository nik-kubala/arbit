"""Offline Lane A → pilot v2: the scanned candidate never grants publication."""
from __future__ import annotations

import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

from ..ingestion import contract
from ..match_store import EvidenceSnapshot
from . import arb
from .devsource import _totals
from .hub import Endpoint, Hub
from .revalidator import ArbRevalidator
from .tests import _Clock


class PilotDispatchV2(unittest.TestCase):
    def setUp(self):
        self.clock = _Clock(1_800_000_000.0)
        self.endpoint = Endpoint("offline", "synthetic")
        self.hub = Hub([self.endpoint], {}, self.clock, min_free_mb=0)
        self.addCleanup(self.hub.close)
        self.rev = ArbRevalidator(self.hub, clock=self.clock, auto_enabled=False)
        self.addCleanup(self.rev.close)
        self.search = arb.ArbSearch(self.hub, self.clock, revalidator=self.rev)
        self.search.running = self.search._hub_computing = True
        self.search.params["stake"] = 100.0
        self.search._begin_run(self.search.profiles.snapshot(), self.clock())
        self.lane = self.search.lanes["A"]
        self.evidence = self.enterContext(patch.object(
            arb, "evidence_snapshot", return_value=EvidenceSnapshot(self.clock(), True, (), frozenset())))
        self.seq = {}
        self.order, self.locked, self.snapshots = [], [], []
        self.dispatcher = self.search.pilot_dispatcher = SimpleNamespace(
            pilot_v2_enabled=self.enabled, notify_opportunities=self.notify)
        self.rev.trigger = lambda *a, **kw: self.order.append("trigger")

    def enabled(self):
        self.locked.append(self.search._lock.locked())
        return True

    def notify(self, opps, *, snapshot_seq, is_current):
        self.locked.append(self.search._lock.locked())
        self.order.append("snapshot")
        self.snapshots.append((opps, snapshot_seq, is_current))

    def push(self, i, fx=None, *, ttl=600, book=None):
        book = book or ("FortunaSK", "Tipos")[i]
        self.endpoint.listed.add((book, "prematch"))
        prev = self.seq.get(i, 0)
        batch = contract.Batch(
            book, "prematch", "test", prev + 1, contract.DELTA if prev else contract.SNAPSHOT,
            self.clock(), contract.Health(True, "ok", ttl=ttl), after=prev or None,
            fixtures=(fx,) if fx else (), removed=() if fx else (f"f{i}",))
        self.assertEqual(self.hub.push(book, batch.source, contract.to_json(batch)).status, "applied")
        self.seq[i] = prev + 1

    def scan(self, *, provisional=False, price=2.10, numeric_ids=False):
        now = self.clock()
        for i in range(2):
            market = replace(_totals(2.5, 1.8 if i else price, price if i else 1.8),
                             type_id="unknown", observed_at=now - 3, confirmed_at=now - 3)
            fid = str(50000 + i) if numeric_ids else f"f{i}"
            fx = contract.Fixture(fid, "Alfa FC - Beta United", "soccer", now, 300.0, (market,),
                                  sport="soccer", home="Alfa FC", away="Beta United", start=now + 400,
                                  url="https://www.ifortuna.sk/zapas/50000" if numeric_ids and not i else None,
                                  competition="Liga", refs={} if provisional else {"sportradar": "999"})
            if not i:
                self.fx = fx
            self.push(i, fx)
        self.search._lane_run(self.lane, self.search._input(), None, self.search.compare.run["id"])
        self.row, = self.lane.opps.values()
        self.key = self.row["key"]

    def claim(self):
        opps, _, current = self.snapshots[-1]
        return bool(opps) and current(self.key)

    def test_native_candidate_without_rules_reaches_gate_before_refresh(self):
        from ..execution.pilot_engine import PilotGate
        from ..execution.pilot_exec_bridge import arb_opp_to_pilot_opportunity
        self.scan(provisional=True, numeric_ids=True)
        (view,), _, current = self.snapshots[0]
        self.assertTrue(current(view["key"]))
        self.assertIsNone(view["settlement_proof"])
        opp = arb_opp_to_pilot_opportunity(view, now_ts=self.clock(), pilot_v2=True)
        self.assertIsNotNone(opp)
        self.assertFalse(opp.identity_verified)
        self.assertTrue(all(leg.confirmed_at is None for leg in opp.legs))
        gate = PilotGate.evaluate(opp, now_ts=self.clock(), dry_run=True, pilot_v2=True,
                                  allow_unverified_pilot=False, max_stake_eur=25)
        self.assertTrue(gate.allowed, gate.blocks)
        self.assertIn("settlement_proof_missing", gate.warnings)
        self.row["legs"][0]["sport"] = "basketball"
        self.assertFalse(current(view["key"]))

    def test_points_handicap_reaches_parallel_dry_preparation_before_revalidation(self):
        """A missing rule or stale confirmation must not lose a current Fortuna × Tipos handicap."""
        self._handicap_rehearsal(manual=False)

    def test_scanner_orientation_binds_two_native_home_picks_to_opposite_players(self):
        from ..execution.pilot_engine import PilotGate
        from ..execution.pilot_exec_bridge import arb_opp_to_pilot_opportunity
        from ..execution.tests_pilot_limits_v2 import ENGINE_T0, PAIR, evidence, tests_broker_financial
        from ..execution.tests_ticket_status_bridge import _fixture_statuses
        self.clock.t = now = ENGINE_T0
        for i, (home, away) in enumerate((("Alfa", "Beta"), ("Beta", "Alfa"))):
            prefix = ("fortuna", "nike")[i]
            picks = (contract.Selection(f"{prefix}-sel-1", home, (2.10, 2.15)[i], contract.OPEN, "home"),
                     contract.Selection(f"{prefix}-sel-2", away, 1.80, contract.OPEN, "away"))
            market = contract.Market(f"{prefix}-mkt-1", "Winner", picks, "unknown", contract.OPEN,
                                     contract.Semantics("winner", 2, scope="na"),
                                     observed_at=now - 3, confirmed_at=now - 3)
            self.push(i, contract.Fixture(f"{prefix}-fix-1", f"{home} - {away}", "tennis", now, 300.0, (market,),
                                          sport="tennis", home=home, away=away, start=now + 400,
                                          competition="Lab Cup", refs={"sportradar": "999"},
                                          url=("https://www.ifortuna.sk/zapas/50000",
                                               "https://www.nike.sk/tipovanie/zapas/50001")[i]), book=PAIR[i])
        self.search._lane_run(self.lane, self.search._input(), None, self.search.compare.run["id"])
        (view,), seq, current = self.snapshots[-1]
        self.assertTrue(current(view["key"]))
        self.assertEqual({(l["outcome"], l["native_role"]) for l in view["legs"]},
                         {("home", "home"), ("away", "home")})
        opp = arb_opp_to_pilot_opportunity(view, now_ts=now, pilot_v2=True)
        gate = PilotGate.evaluate(opp, now_ts=now, dry_run=True, pilot_v2=True,
                                  allow_unverified_pilot=False, max_stake_eur=25)
        self.assertTrue(gate.allowed, gate.blocks)
        self.assertEqual({l.native_orientation for l in opp.legs}, {"same", "swapped"})

        # Replay the same native fixtures with the opposite canonical header as well.
        mirror = dict(view, event=dict(view["event"], home="Beta", away="Alfa"),
                      legs=[dict(l, native_orientation="swapped" if l["bookmaker"] == PAIR[0] else "same",
                                 outcome="away" if l["bookmaker"] == PAIR[0] else "home") for l in view["legs"]])
        for row, swapped in ((view, 1), (mirror, 0)):
            for wrong in (False, True):
                with self.subTest(swapped=swapped, wrong=wrong), _fixture_statuses():
                    lab = tests_broker_financial.BrokerFinancial()
                    try:
                        lab.setUp()
                        def provider(_, adapters):
                            for book, adapter in adapters.items():
                                side = "away" if wrong and book == PAIR[swapped] else "home"
                                def submit(*a, send=adapter.submit_leg, ad=adapter, role=side, **kw):
                                    result = send(*a, **kw)
                                    ad.archived = dict(ad.archived, outcome=role)
                                    return replace(result, outcome=role, provider_receipts=[
                                        dict(item, outcome=role) for item in result.provider_receipts])
                                adapter.submit_leg = submit
                        result, journal, _ = lab._socket_attempt(arm_with_engine=True,
                            pilot_costs=evidence(now, market_id="h2h"), candidate=(row, seq, current), instrument=provider)
                        self.assertIsNotNone(result)
                        self.assertEqual(lab.presses, list(PAIR[:swapped+1] if wrong else PAIR))
                        self.assertEqual(result.halt_triggered, wrong)
                        if not wrong:
                            self.assertEqual(result.status.value, "HEDGED", result.reason)
                            self.assertEqual(lab.rereads, lab.presses)
                            with lab.bridge.submission_snapshot() as db:
                                sides = dict(db.execute("SELECT json_extract(native,'$.bookmaker'),"
                                                        "json_extract(native,'$.outcome') FROM tickets"))
                            self.assertEqual(sides, {PAIR[swapped]: "away", PAIR[1-swapped]: "home"})
                            proofs = [e.payload["provider_proof"]["outcome"]
                                      for e in journal.list_entries(result.execution_id)
                                      if e.command_kind in ("LEG1_CONFIRM", "LEG2_CONFIRM")]
                            self.assertEqual(proofs, ["home", "home"])
                        journal.verify_execution_integrity(result.execution_id)
                    finally:
                        lab.doCleanups()

    def test_scanned_offer_without_ticket_deadline_needs_independent_preparation(self):
        from ..execution.tests_pilot_limits_v2 import ENGINE_T0, PAIR, evidence, tests_broker_financial
        from ..execution.tests_ticket_status_bridge import _fixture_statuses
        from ..execution.pilot_exec_bridge import arb_opp_to_pilot_opportunity

        self.clock.t = now = ENGINE_T0
        for i, (book, prefix) in enumerate(zip(PAIR, ("fortuna", "nike"))):
            picks = tuple(contract.Selection(f"{prefix}-sel-{1 if i == n else 2}", label,
                                             (2.10, 2.15)[i] if n == i else 1.8, contract.OPEN, role)
                          for n, (role, label) in enumerate((("over", "Over 2.5"), ("under", "Under 2.5"))))
            market = replace(_totals(2.5, 2.10, 2.15), id=f"{prefix}-mkt-1", selections=picks,
                             type_id="unknown", observed_at=now - 3, confirmed_at=now - 3)
            self.push(i, contract.Fixture(f"{prefix}-fix-1", "Alfa - Beta", "soccer", now, 300.0, (market,),
                      sport="soccer", home="Alfa", away="Beta", start=now + 400,
                      competition="Lab Cup", refs={"sportradar": "999"},
                      url=("https://www.ifortuna.sk/zapas/50000", "https://www.nike.sk/tipovanie/zapas/50001")[i]),
                      book=book)
        self.search._lane_run(self.lane, self.search._input(), None, self.search.compare.run["id"])
        (view,), seq, current = self.snapshots[-1]
        opp = arb_opp_to_pilot_opportunity(view, now_ts=now, live_mode=True, pilot_v2=True)
        self.assertTrue(all(leg.ticket_storno_deadline_at is None for leg in opp.legs))
        for fault in (None, "no_prepare", "reject2"):
            with self.subTest(fault=fault), _fixture_statuses():
                lab = tests_broker_financial.BrokerFinancial()
                try:
                    lab.setUp()
                    if fault == "reject2":
                        from ..execution import pilot_engine
                        def delayed_response(owner, adapters):
                            send = adapters[PAIR[1]].submit_leg
                            def late(*args, **kwargs):
                                sub = send(*args, **kwargs)
                                owner.now = now + 6.5
                                return replace(sub, observed_at=owner.now, provider_receipts=[
                                    dict(r, observed_at=owner.now, provider_at=owner.now) for r in sub.provider_receipts])
                            adapters[PAIR[1]].submit_leg = late
                        with patch.object(pilot_engine, "receipt_window_seconds", side_effect=[6, 600, 600]):
                            result, journal, adapters = lab._socket_attempt(fault, arm_with_engine=True,
                                pilot_costs=evidence(now), candidate=(view, seq, current), instrument=delayed_response)
                        self.assertEqual(result.status.value, "STORNO_CONFIRMED", result.reason)
                        self.assertEqual(lab.presses, list(PAIR))
                        self.assertEqual(len(adapters[PAIR[0]].cancel_calls), 1)
                        self.assertEqual(lab.contracts[0].press_deadline_at, now + 1)
                        self.assertEqual(journal.get_execution(result.execution_id).runtime["leg1_storno_deadline_at"],
                                         now + 7)
                        journal.verify_execution_integrity(result.execution_id)
                        continue
                    result, journal, _ = lab._socket_attempt(fault, arm_with_engine=True,
                        pilot_costs=evidence(now), candidate=(view, seq, current))
                    self.assertIsNotNone(result, [s["reason_code"] for s in lab.store.get_recent_skips()])
                    if fault:
                        self.assertFalse(lab.presses)
                        self.assertNotEqual(result.status.value, "HEDGED")
                    else:
                        self.assertEqual(result.status.value, "HEDGED", result.reason)
                        self.assertEqual(lab.presses, list(PAIR))
                        self.assertEqual(lab.rereads, lab.presses)
                        first, second = lab.contracts
                        self.assertEqual((first.press_deadline_at, second.d1_at, second.d2_at),
                                         (now + 5, now + 7, now + 2))
                        journal.verify_execution_integrity(result.execution_id)
                finally:
                    lab.doCleanups()

    def test_explicit_v2_dry_run_accepts_the_same_native_handicap_without_submit(self):
        self._handicap_rehearsal(manual=True)

    def _handicap_rehearsal(self, *, manual):
        from pathlib import Path
        import tempfile
        import threading
        from ..execution import tests_pilot_warm_parallel as warm
        from ..execution.pilot_exec_bridge import PilotArbDispatcher
        from ..execution.tests_pilot_exit import broker

        now = self.clock()
        books = ("FortunaSK", "Tipos")
        for i, book in enumerate(books):
            picks = tuple(contract.Selection(str(100 + n), label, 2.10 if n == i else 1.8, contract.OPEN, role)
                          for n, (role, label) in enumerate((("home", "Alfa −9.5"), ("away", "Beta +9.5"))))
            market = contract.Market("73", "Handicap", picks, "unknown", contract.OPEN,
                                     contract.Semantics("handicap", 2, scope=contract.OVERTIME,
                                                        unit="points", line=-9.5),
                                     observed_at=now - 65, confirmed_at=now - 3)
            self.push(i, contract.Fixture(str(50000 + i), "Alfa - Beta", "basketball", now, 300.0, (market,),
                                          sport="basketball", home="Alfa", away="Beta", start=now + 400,
                                          competition="Liga", refs={"sportradar": "999"},
                                          url=None if i else "https://www.ifortuna.sk/zapas/50000"))
        self.search._lane_run(self.lane, self.search._input(), None, self.search.compare.run["id"])
        (view,), _, current = self.snapshots[0]
        self.assertEqual(view["market"], "pts_ah_-9.5")
        self.clock.t += 65
        now = self.clock()
        self.assertTrue(current(view["key"]))
        self.assertEqual(self.order, ["snapshot", "trigger"])
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env = {"PHASE_B_LIVE_EXECUTION": "0"}
        self.enterContext(patch("time.time", self.clock))
        store = self.enterContext(warm.PilotStore(root / "state", env=env, clock=self.clock))
        journal = self.enterContext(warm.ExecutionJournal(root / "journal"))
        barrier = threading.Barrier(2, timeout=2)
        adapters = {b: warm._FakeWarmAdapter(b, prep_barrier=barrier, clock=self.clock) for b in books}
        for book in books:
            store.update_session_state(book, dict(bookmaker=book, status="logged_in", logged_in=True,
                                                  healthy=True, checked_at=now), now_ts=now)
        store.update_config({"pilot_policy": "pilot_policy/v2", "mode": "dry_run"})
        launch = warm.TestPilotWarmParallelAndWaterfall()._make_slot_launcher(root, adapters)
        pool = broker._WarmBrowserPoolManager(profiles_dir=root, proxy_config="", slot_launcher=launch, warm_stagger_sec=0)
        pool.check_host_guard = lambda *, for_warm=False: (True, "", "")
        handler = broker.ExecBrokerHandler(browser_manager=pool, lock_file="", audit_dir=root / "audit", env=env)
        self.addCleanup(handler.cleanup_all)
        sock = self.enterContext(warm._ExecBrokerThread(root / "broker.sock", handler))
        client = warm.UnixSocketExecClient(sock)
        client.warm_sync(True, reason="mode_dry_run", blocking=True)
        engine = warm.PilotEngine(store, journal, warm.UnixSocketExecAuditStore(client),
                                  exec_client=client, clock=self.clock, env=env)
        dispatcher = PilotArbDispatcher(engine, clock=self.clock)
        self.addCleanup(dispatcher.stop)
        if manual:
            with self.assertRaisesRegex(ValueError, "snapshot_superseded"):
                dispatcher.trigger_dry_run_for_opportunity(view, now_ts=now)
            for bad in (dict(view, pilot_policy="legacy_micro/v1"),
                        dict(view, revalidation={"status": "invalidated"})):
                with self.assertRaises(ValueError):
                    dispatcher.trigger_dry_run_for_opportunity(bad, now_ts=now, is_current=current)
            withdrawn = dispatcher.trigger_dry_run_for_opportunity(view, now_ts=now, is_current=lambda _: False)
            self.assertIn("snapshot_superseded", withdrawn.blocks)
            result = dispatcher.trigger_dry_run_for_opportunity(view, now_ts=now, is_current=current)
        else:
            result = dispatcher.process_batch([view], now_ts=now, is_current=current)
        self.assertIsNotNone(result, [skip["reason_code"] for skip in store.get_recent_skips()])
        self.assertEqual(result.status.value, "DRY_RUN_COMPLETE", result.reason)
        self.assertEqual([len(a.prepare_calls) for a in adapters.values()], [1, 1])
        self.assertTrue(all(a.slip_empty and not a.submit_calls for a in adapters.values()))
        self.assertFalse(store.pending_submits())

    def test_initial_handoff_before_trigger_without_publication(self):
        self.scan(provisional=True)
        self.assertEqual(self.order, ["snapshot", "trigger"])
        self.assertTrue(self.locked and not any(self.locked))
        (view,), seq, current = self.snapshots[0]
        self.assertEqual(seq, 1)
        self.assertEqual(view["pilot_policy"], "pilot_policy/v2")
        self.assertEqual(view["match_confidence"], self.row["match_confidence"])
        self.assertTrue(view["identity_provisional"])
        self.assertEqual(view["settlement_status"], "unknown")
        self.assertFalse(view["publication_verified"] or view["actionable"])
        self.assertEqual(view["revalidation"]["status"], "detected")
        for leg in view["legs"]:
            self.assertEqual((leg["price"], leg["source"], leg["observed_at"]),
                             (2.10, "prematch", self.clock() - 3))
            self.assertIsNone(leg.get("confirmed_at"))
        self.assertTrue(current(self.key))
        self.assertFalse(current("other"))
        view["match_confidence"]["score"] = 0
        self.assertGreaterEqual(self.row["match_confidence"]["score"], 60)
        for ordinary in (self.row, *self.lane.view(True)):
            self.assertNotIn("pilot_policy", ordinary)
            self.assertFalse(ordinary["publication_verified"])

    def test_no_quote_age_gate_but_start_is_exclusive(self):
        self.scan(price=2.02)
        self.clock.t += 301
        self.assertTrue(self.claim())
        self.clock.t = self.fx.start - 0.01
        self.assertTrue(self.claim())
        self.clock.t = self.fx.start
        self.assertFalse(self.claim())

    def test_score_roi_and_veto_boundaries(self):
        self.scan(provisional=True, price=2.02)
        self.row["match_confidence"]["score"] = 60
        self.search._notify_pilot_dispatcher()
        self.assertTrue(self.claim())
        for change in ({"match_confidence": {"score": 59}}, {"match_confidence": {"score": True}},
                       {"profit": 0.999}, {"settlement_status": "incompatible"},
                       {"settlement": "incompatible"}, {"identity_conflict": True},
                       {"operator_blocked": True}, {"identity_blocked": True},
                       {"identity_status": "revoked"}, {"klass": "conflict"},
                       {"end_cause": "operator_incorrect_match"}, {"live": True}):
            with self.subTest(change=change), patch.dict(self.row, change):
                self.search._notify_pilot_dispatcher()
                self.assertFalse(self.claim())

    def test_refreshing_is_not_a_veto_but_invalidation_is(self):
        self.scan()
        with patch.object(self.rev, "state_for", return_value={"status": "refreshing"}):
            self.assertTrue(self.claim())
        with patch.object(self.rev, "state_for", return_value={"status": "invalidated"}):
            self.assertFalse(self.claim())

    def test_change_in_lane_or_withdrawal_revokes_old_claim(self):
        self.scan()
        _, _, original = self.snapshots[-1]
        self.assertTrue(original(self.key))
        for change in ({"source": "other"}, {"selection_id": "other"}, {"price": 2.15},
                       {"observed_at": self.clock()}, {"native_role": "other"}):
            with self.subTest(change=change), patch.dict(self.row["legs"][0], change):
                self.assertFalse(original(self.key))
        with patch.dict(self.row["match_confidence"], score=75):
            self.assertFalse(original(self.key))
        with patch.dict(self.row, state="invalid"):
            self.search._notify_pilot_dispatcher()
            self.assertEqual(self.snapshots[-1][0], [])
        self.search._notify_pilot_dispatcher()
        self.assertFalse(original(self.key))
        self.assertTrue(self.claim())
        self.search._worker_id += 1
        self.assertFalse(self.claim())

    def test_current_native_offer_and_continuity_outside_enclosing_snapshot(self):
        self.scan()
        market, = self.fx.markets
        over, under = market.selections
        with self.hub.snapshot(self.clock()):
            self.assertTrue(self.claim())
            for fx in (replace(self.fx, markets=()),
                       *(replace(self.fx, markets=(m,)) for m in (
                           replace(market, status=contract.SUSPENDED),
                           replace(market, semantics=replace(market.semantics, line=3.5)),
                           replace(market, selections=(replace(over, price=1.80), under)),
                           replace(market, selections=(replace(over, status=contract.SUSPENDED), under)),
                           replace(market, selections=(replace(over, id="other"), under))))):
                self.push(0, fx)
                self.assertFalse(self.claim())
                self.push(0, self.fx)
                self.assertTrue(self.claim())
            self.push(0)
            self.push(0, self.fx)
            self.assertFalse(self.claim())

    def test_header_changes_break_continuity_until_new_scan(self):
        for change in ({"identity_conflict": True}, {"live": True}, {"home": "Other"}):
            with self.subTest(change=change):
                self.scan()
                self.assertTrue(self.claim())
                self.push(0, replace(self.fx, **change))
                self.assertFalse(self.claim())
                self.push(0, self.fx)
                self.assertFalse(self.claim())

    def test_new_registry_veto(self):
        self.scan(provisional=True)
        self.assertTrue(self.claim())
        self.evidence.return_value = EvidenceSnapshot(self.clock(), True, (), frozenset({"FortunaSK:f0|Tipos:f1"}))
        self.assertFalse(self.claim())

    def test_guard_drain_rechecks_original_targets_and_vetoes_after_collector_silence(self):
        from ..execution.pilot_exec_bridge import PilotArbDispatcher

        self.scan(provisional=True, numeric_ids=True)
        self.push(0, self.fx, ttl=2)
        (view,), seq, current = self.snapshots[-1]
        store = SimpleNamespace(live_policy=lambda: {}, get_config=lambda: SimpleNamespace(
            pilot_policy="pilot_policy/v2"))
        engine = SimpleNamespace(store=store, get_status=lambda **_: dict(mode="live", pilot_policy="pilot_policy/v2"))
        disp = PilotArbDispatcher(engine, clock=self.clock)
        self.addCleanup(disp.stop)
        disp.notify_opportunities([view], snapshot_seq=seq, is_current=current)
        reached = []

        def execute(opp, *, dispatch_claim, **kwargs):
            reached.append(opp.opportunity_id)
            self.assertTrue(dispatch_claim(self.clock()))
            self.clock.t += 3
            self.search._lane_run(self.lane, self.search._input(), None, self.search.compare.run["id"])
            self.assertEqual(self.snapshots[-1][0], [])
            disp.notify_opportunities([], snapshot_seq=self.snapshots[-1][1])
            self.assertFalse(dispatch_claim(self.clock()))
            self.assertTrue(dispatch_claim(self.clock(), guard_drain=True))
            with patch.object(self.rev, "state_for", return_value={"status": "invalidated"}):
                self.assertFalse(dispatch_claim(self.clock(), guard_drain=True))
            with patch.dict(self.row, operator_blocked=True):
                self.assertFalse(dispatch_claim(self.clock(), guard_drain=True))
            with patch.object(arb, "evidence_snapshot", return_value=EvidenceSnapshot(
                    self.clock(), True, (), frozenset({"FortunaSK:50000|Tipos:50001"}))):
                self.assertFalse(dispatch_claim(self.clock(), guard_drain=True))
            self.push(0, replace(self.fx, markets=()))
            self.assertFalse(dispatch_claim(self.clock(), guard_drain=True))
            self.push(0, self.fx)
            self.assertFalse(dispatch_claim(self.clock(), guard_drain=True))
            return SimpleNamespace(allowed=True, mode="LIVE", attempt_id="unit", status=SimpleNamespace(value="done"))

        engine.execute_opportunity = execute
        disp.process_batch([view], snapshot_seq=seq, is_current=current)
        self.assertEqual(reached, [self.key])

    def test_guard_drain_distinguishes_producer_bye_from_revocation(self):
        self.scan()
        (view,), _, current = self.snapshots[-1]
        pair = view["legs"][0]["bookmaker"], "prematch"
        inst = SimpleNamespace(bye=False, run=1, last_seen=self.clock(), streams={pair: SimpleNamespace(run=1)})
        fleet = SimpleNamespace(instances={"lab": inst}, producers=SimpleNamespace(families=lambda: {}),
                                declared_families=lambda _: {})
        available = {pair: (None, 1)}
        with patch.object(self.hub, "fleet", fleet), patch.object(
                self.hub, "_available", side_effect=lambda *args: dict(available)):
            self.assertFalse(current(self.key, guard_drain=True))
            self.assertTrue(current(self.key))
            inst.bye = True
            for why in ("producer_bye", "producer_silent: 30s bez obálky"):
                available[pair] = (why, 1)
                self.assertFalse(current(self.key))
                self.assertTrue(current(self.key, guard_drain=True))
            for why in ("producer_removed", "bookmaker_not_allowed", "previous_run", "producer_unknown"):
                available[pair] = (why, 1)
                self.assertFalse(current(self.key, guard_drain=True))
            available[pair] = ("producer_bye", 1)
            self.push(0, replace(self.fx, live=True))
            self.assertFalse(current(self.key, guard_drain=True))

    def test_veto_during_native_read_and_unavailable_source_fail_closed(self):
        self.scan()
        self.assertTrue(self.claim())

        def revoke(*args):
            self.evidence.return_value = EvidenceSnapshot(
                self.clock(), True, (), frozenset({"FortunaSK:f0|Tipos:f1"}))
            return {}

        with patch.object(self.hub, "_available", revoke):
            self.assertFalse(self.claim())
        self.evidence.return_value = EvidenceSnapshot(self.clock(), True, (), frozenset())
        with patch.object(self.hub, "_available", side_effect=OSError), \
                self.assertLogs("surebet.inspector", "WARNING"):
            self.assertFalse(self.claim())

    def test_prior_episode_result_cannot_label_new_detection(self):
        self.scan()
        prior = {"status": "invalidated", "episode_since": self.clock() - 10}
        with patch.object(self.rev, "state_for", return_value=prior):
            self.search._notify_pilot_dispatcher()
            self.assertTrue(self.claim())
            view, = self.snapshots[-1][0]
            self.assertEqual(view["revalidation"]["status"], "detected")

    def test_policy_error_withdraws_instead_of_falling_back(self):
        self.scan()
        _, _, original = self.snapshots[-1]
        self.assertTrue(original(self.key))
        self.dispatcher.pilot_v2_enabled = lambda: 1 / 0
        with self.assertLogs("surebet.inspector", "WARNING"):
            self.search._notify_pilot_dispatcher()
            self.assertFalse(original(self.key))
        self.assertEqual(self.snapshots[-1][0], [])

    def test_legacy_dispatcher_waits_for_trigger(self):
        del self.dispatcher.pilot_v2_enabled
        self.scan()
        self.assertEqual(self.order, ["trigger", "snapshot"])
        self.assertNotIn("pilot_policy", self.snapshots[0][0][0])
        self.assertFalse(self.claim())
        self.dispatcher.pilot_v2_enabled = lambda: False
        self.search._notify_pilot_dispatcher()
        self.assertNotIn("pilot_policy", self.snapshots[-1][0][0])
        self.assertFalse(self.claim())


if __name__ == "__main__":
    unittest.main()
