"""Offline R38: full-snapshot ordering, exact observations, no booking or broker."""
from contextlib import closing
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from .pilot_contracts import PILOT_DRY_PAIRS
from .pilot_exec_bridge import PilotArbDispatcher, arb_opp_to_pilot_opportunity
from .tests_pilot_engine import _setup_live_engine
from .pilot_store import PilotStore
from .tests_r38_receipts import dispatch_row, synthetic_pair
from .tests_r27f_telegram_parity import _StubEngine

NOW = 1797418800.0


def candidate(key="a", profit=3.0):
    row = dispatch_row(NOW)
    row.update(key=key, profit=profit, publication_verified=True)
    return row


def published():
    from .tests_live_settlement import lab_row
    return lab_row(dict(candidate(), actionable=True, actionable_until=NOW + 5))


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.engine = _StubEngine()
        self.disp = PilotArbDispatcher(self.engine, clock=lambda: NOW)
        self.addCleanup(self.disp.stop)

    def reasons(self):
        return {s["opportunity_key"]: s["reason_code"] for s in self.engine.skips}

    def test_empty_snapshot_cancels_pending_and_late_older_snapshot(self):
        self.disp.notify_opportunities([candidate()], snapshot_seq=1)
        self.disp.notify_opportunities([], snapshot_seq=3)
        self.disp.notify_opportunities([candidate("older")], snapshot_seq=2)
        self.assertFalse(self.disp._has_work)
        self.assertFalse(self.disp._pending)
        self.disp.notify_opportunities([candidate("b")], snapshot_seq=4)
        self.disp.notify_opportunities([], snapshot_seq=2)
        self.disp.notify_opportunities([candidate("older")], snapshot_seq=4)
        self.assertEqual([o["key"] for o in self.disp._pending], ["b"])
        self.disp.stop()
        self.assertFalse(self.disp._pending)

    def test_probe_race_empty_snapshot_revokes_claim_before_entry(self):
        entered, resume, skipped = threading.Event(), threading.Event(), threading.Event()
        def probe():
            entered.set()
            resume.wait(3)
        self.engine.broker_dispatch_block_reason = probe
        record = self.engine.record_skip
        def on_skip(**kw):
            record(**kw)
            skipped.set()
        self.engine.record_skip = on_skip
        self.disp.start()
        try:
            self.disp.notify_opportunities([candidate()], snapshot_seq=1)
            self.assertTrue(entered.wait(2))
            self.disp.notify_opportunities([], snapshot_seq=2)
        finally:
            resume.set()
        self.assertTrue(skipped.wait(2))
        self.assertFalse(self.engine.executed)
        self.assertEqual(self.reasons(), {"a": "snapshot_superseded"})

    def test_ticks_preserve_claim_but_withdraw_readd_and_rotation_revoke(self):
        for race in ("tick", "withdraw", "generation", "episode"):
            eng = _StubEngine()
            disp = PilotArbDispatcher(eng, clock=lambda: NOW)
            a = candidate()
            disp.notify_opportunities([a], snapshot_seq=1)
            def probe():
                b = candidate()
                if race == "withdraw":
                    disp.notify_opportunities([], snapshot_seq=2)
                elif race == "generation":
                    b["revalidation"]["generation"] += 1
                elif race == "episode":
                    b["active_since"] += 1
                    b["revalidation"]["episode_since"] += 1
                disp.notify_opportunities([b], snapshot_seq=3)
            eng.broker_dispatch_block_reason = probe
            disp.process_batch([a], now_ts=NOW, snapshot_seq=1, is_current=lambda _: True)
            self.assertEqual(len(eng.executed), int(race == "tick"), race)
            disp.stop()

    def test_receipts_survive_restart_burst_and_recent_ring_eviction(self):
        path = self.enterContext(tempfile.TemporaryDirectory()) + "/receipts.sqlite3"
        for run in (1, 2):
            with PilotStore(path, env={"PHASE_B_LIVE_EXECUTION": "0"}) as store:
                engine = _StubEngine()
                engine.record_skip = store.record_skip
                disp = PilotArbDispatcher(engine, clock=lambda: NOW)
                missing = dict(candidate("no-stamp"), revalidation={})
                for n in range(25):
                    disp.notify_opportunities([missing])
                self.assertFalse(disp._has_work)
                if run == 1:
                    disp.notify_opportunities([candidate("a")])
                    disp.notify_opportunities([candidate("b")])
                    disp.notify_opportunities([])
                    disp.notify_opportunities([candidate("c")])
                    engine.mode = "halted"
                    disp.process_batch([candidate("halt")])
                    engine.mode = "off"
                    disp.process_batch([candidate("off")])
                disp.stop()
                if run == 2:
                    self.assertEqual(sum(r["reason_code"] == "selection_proof_missing"
                                         for r in store.get_recent_skips()), 1)
                    for n in range(55):
                        store.record_skip(opportunity_key=str(n), match_name="", skipped_at=NOW+1)
        with closing(sqlite3.connect(path)) as con:
            counts = dict(con.execute("SELECT reason_code,count(*) FROM pilot_skip_receipts GROUP BY reason_code"))
            self.assertEqual(counts["selection_proof_missing"], 1)
            self.assertEqual(counts["snapshot_superseded"], 2)
            for reason in ("dispatcher_stopped", "pilot_halted", "pilot_mode_off"):
                self.assertEqual(counts[reason], 1)
            self.assertEqual(con.execute("SELECT count(*) FROM pilot_skips").fetchone()[0], 50)

    def test_batch_wide_veto_accounts_for_every_episode(self):
        self.engine.broker_dispatch_block_reason = lambda: "cpu_psi_guard"
        batch = [candidate("a"), candidate("b")]
        for _ in range(10):
            self.disp.process_batch(batch)
        self.assertFalse(self.engine.executed)
        self.assertEqual(self.reasons(), {"a": "cpu_psi_guard", "b": "cpu_psi_guard"})
        self.assertEqual(len(self.engine.skips), 2)
        self.disp.process_batch([dict(batch[0], active_since=NOW)])
        self.assertEqual(len(self.engine.skips), 3)

    def test_busy_and_cooldown_explain_losers_without_broker_work(self):
        self.disp.process_batch([candidate("second"), candidate("first", 5)], now_ts=NOW)
        self.assertEqual(self.engine.executed, [("first", NOW)])
        self.assertEqual(self.reasons(), {"second": "single_flight_busy"})
        self.engine.broker_dispatch_block_reason = Mock(return_value=None)
        third = candidate("third")
        third["event"]["home"] = "Other"
        self.disp.process_batch([candidate("second"), third])
        self.engine.broker_dispatch_block_reason.assert_not_called()
        self.assertEqual(self.reasons(), {"second": "dry_run_match_cooldown", "third": "cooldown_active"})
        self.assertEqual(len(self.engine.executed), 1)

    def test_pending_or_invalidated_does_not_consume_attempt(self):
        batch = [dict(candidate(s), revalidation={"status": s}, publication_verified=False)
                 for s in ("refreshing", "invalidated")]
        self.disp.process_batch(batch)
        self.assertFalse(self.engine.executed)
        self.assertEqual(self.reasons(), {"refreshing": "revalidation_pending", "invalidated": "revalidation_invalidated"})
        self.disp.process_batch([candidate("refreshing")], now_ts=NOW)
        self.assertEqual(self.engine.executed, [("refreshing", NOW)])

    def _history_store(self):
        path = self.enterContext(tempfile.TemporaryDirectory()) + "/pilot.sqlite3"
        self.engine.store = self.enterContext(PilotStore(
            path, clock=lambda: NOW, env={"PHASE_B_LIVE_EXECUTION": "0"}))
        return self.engine.store

    def test_revalidation_retention_preserves_active_episode_and_attempt(self):
        from .tests_pilot_safety import _reserve
        store = self._history_store()
        _reserve(store, "active", "DRY_RUN")
        before = store.get_attempt("active")
        store.decision("a", NOW, "AUTO", "DETECTED", "", NOW, "", "h2h", [])
        job = dict(opp_key="a", episode_since=NOW, status="refreshing")
        with patch("surebet.execution.pilot_store._REVALIDATION_PRUNE_INTERVAL", 2), \
                patch("surebet.execution.pilot_store._REVALIDATION_LIMIT", 2):
            for gen, age in enumerate((31 * 86400, 0, 20, 10)):
                store.record_revalidation(dict(job, requested_at=NOW - age, generation=gen))
                if gen == 1:
                    self.assertEqual(store._conn.execute("SELECT count(*) FROM pilot_revalidations").fetchone()[0], 1)
        detected, = store.history(status="DETECTED", include_revalidations=True)["rows"]
        self.assertEqual([j["generation"] for j in detected["revalidations"]], [1, 3])
        self.assertEqual(store.get_attempt("active"), before)
        self.assertIsNotNone(before)
        self.assertEqual(store._conn.execute("PRAGMA index_info(pilot_revalidations_requested)").fetchone()[2],
                         "requested_at")

    def test_revalidation_aliases_and_legless_failures_require_exact_admission(self):
        store = self._history_store()
        job = dict(opp_key="a", episode_since=NOW, requested_at=NOW)
        record = self.disp.record_revalidation
        record(dict(job, generation=1, status="refreshing"))
        record(dict(job, generation=1, status="confirmed", legs=[{"bookmaker": "Fortuna"}, {"bookmaker": "Nike"}]))
        for gen, legs in enumerate((None, []), 2):
            record(dict(job, generation=gen, status="refreshing"))
            record(dict(job, generation=gen, status="failed", legs=legs))
            record(dict(job, generation=gen+10, status="failed", legs=legs))
        record(dict(job, generation=1, status="failed", legs=None))
        record(dict(job, generation=4, status="failed", legs=[{"bookmaker": "Bet365"}, {"bookmaker": "DOXXbet"}]))
        record(dict(job, generation=5, status="failed", legs=[None, {}]))
        self.assertEqual([tuple(r) for r in store._conn.execute(
            "SELECT generation,status FROM pilot_revalidations ORDER BY generation")],
            [(1, "confirmed"), (2, "failed"), (3, "failed")])
        self.assertEqual(store.history()["errors"], 0)

    def test_ended_queue_bounded_and_warm_sync_runs_during_continuous_endings(self):
        limit = self.disp._ended.maxlen
        for n in range(limit + 1):
            self.disp.enqueue_ended(dict(key=str(n), legs=None))
        self.assertEqual(len(self.disp._ended), limit)
        self.assertEqual(self.disp._ended[0]["key"], "1")
        self.engine.sync_warm_pool = Mock()
        ticks = iter((15., 20., 30.))
        def replenish(ended):
            self.assertTrue(ended)
            self.assertEqual(self.disp._ended.maxlen, limit)
            if ended[-1]["key"] == "last":
                self.disp._stop = True
            else:
                self.disp.enqueue_ended(dict(key="last" if ended[-1]["key"] == "next" else "next"))
        with patch.object(self.disp, "_record_ended", replenish), \
                patch("surebet.execution.pilot_exec_bridge.time.monotonic", side_effect=ticks):
            self.disp._worker_loop()
        self.assertEqual(self.engine.sync_warm_pool.call_count, 2)
        self.engine.sync_warm_pool.assert_called_with(blocking=False)

    def test_completed_dry_run_refresh_withdraws_work_without_an_auto_skip(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        store = self.enterContext(PilotStore(root + "/pilot.sqlite3", env={"PHASE_B_LIVE_EXECUTION": "0"}))
        self.engine.store = store
        row = candidate()
        result = self.disp.process_batch([row], now_ts=NOW)
        self.assertEqual(result.status.value, "DRY_RUN_COMPLETE")
        for i in range(17):
            self.disp.process_batch([row], now_ts=NOW + 1)
        self.disp.notify_opportunities([row])
        refresh = dict(row, revalidation=dict(status="refreshing", generation=2,
                                              episode_since=row["active_since"], requested_at=NOW))
        for i in range(13):
            self.disp.notify_opportunities([refresh])
        self.assertFalse(self.disp._has_work)
        self.assertFalse(self.disp._pending)
        self.assertEqual(len(self.engine.executed), 1)
        self.assertEqual(store.history(reason="revalidation_pending")["rows"], [])
        self.assertNotIn("revalidation_pending", self.reasons().values())
        self.assertEqual(store.history(reason="dry_run_opp_cooldown")["rows"][0]["repeats"], 17)
        self.assertEqual(store.history(reason="snapshot_superseded")["rows"][0]["repeats"], 1)
        detected, = store.history(status="DETECTED", include_revalidations=True)["rows"]
        refresh_info, = detected["revalidations"]
        self.assertEqual((refresh_info["generation"], refresh_info["status"]), (2, "refreshing"))
        self.disp.notify_opportunities([dict(row, revalidation={"status": "invalidated"})], snapshot_seq=1)
        self.assertEqual(store.history(status="DETECTED")["rows"][0]["repeats"], 14)
        self.assertEqual(store.history(reason="revalidation_invalidated")["rows"], [])

    def test_terminal_history_flushes_without_next_scan_or_execution(self):
        stored = threading.Event()
        decisions = []
        def capture(*args):
            decisions.append(args[2:6])
            stored.set()
        self.engine.store.decision = capture
        self.disp.start()
        self.disp.enqueue_ended(dict(candidate(), state="invalid", invalid_at=NOW, end_cause="price_changed"))
        self.assertTrue(stored.wait(2))
        self.disp.stop()
        self.assertEqual(decisions, [("AUTO", "ENDED", "price_changed", NOW)])
        self.assertFalse(self.engine.executed)

    def test_terminal_class_and_order_keep_original_confirmation(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        store = self.engine.store = self.enterContext(PilotStore(root + "/pilot.db"))
        for n, (cause, state) in enumerate((("price_changed", "ENDED"), ("censored_close", "CENSORED"),
                                             ("stream_unavailable", "INTERRUPTED"))):
            row = candidate(str(n))
            for i, leg in enumerate(row["legs"]):
                leg.update(confirmed_at=NOW-3+i, outcome=("over", "under")[i], extra="private-marker")
            self.disp.enqueue_ended(dict(row, invalid_at=NOW, end_cause=cause))
            self.disp._record_ended(self.disp._ended)
            self.disp._ended.clear()
            record, = store.history(status=state)["rows"]
            self.assertEqual([x["confirmed_at"] for x in record["legs"]], [NOW-3, NOW-2])
            self.assertEqual([x["direction"] for x in record["legs"]], ["over", "under"])
            self.assertNotIn("private-marker", str(record))

    def test_repeated_detections_keep_latest_real_observation(self):
        store = self.engine.store = self._history_store()
        row = candidate()
        for at in (NOW-4, NOW-2, NOW-3):
            for leg in row["legs"]:
                leg.update(confirmed_at=at)
            self.disp._decision(row, "AUTO", "DETECTED", "", at)
        saved, = store.history()["rows"]
        self.assertEqual((saved["first_at"], saved["last_at"], saved["repeats"]), (NOW-4, NOW-2, 3))
        self.assertEqual([x["confirmed_at"] for x in saved["legs"]], [NOW-2, NOW-2])
        row["legs"][0].update(confirmed_at=None)
        row["legs"][1].update(confirmed_at=NOW-1)
        self.disp._decision(row, "AUTO", "DETECTED", "", NOW)
        saved, = store.history()["rows"]
        self.assertEqual([x["confirmed_at"] for x in saved["legs"]], [NOW-2, NOW-1])
        row["legs"][0].update(price=3.25)
        self.disp._decision(row, "AUTO", "DETECTED", "", NOW+1)
        changed, original = store.history()["rows"]
        self.assertEqual((changed["repeats"], original["repeats"]), (1, 4))
        self.assertEqual(changed["episode_id"], original["episode_id"])
        self.assertIsNone(changed["legs"][0]["confirmed_at"])

    def test_skip_counts_and_price_loss_taxonomy(self):
        store = self._history_store()
        row = candidate()
        for confirmed in (NOW-2, NOW-1):
            row["legs"][0]["confirmed_at"] = confirmed
            self.disp._decision(row, "AUTO", "SKIP", "inactive", NOW)
        skip, = store.history()["rows"]
        self.assertEqual(skip["repeats"], 2)
        for cause in ("below_threshold", "price_moved_unprofitable"):
            self.disp.enqueue_ended(dict(row, invalid_at=NOW, end_cause=cause))
        self.disp._record_ended(self.disp._ended)
        self.disp._ended.clear()
        self.assertEqual(len(store.history(status="ENDED")["rows"]), 2)

    def test_live_cannot_use_unpublished_or_disabled_books(self):
        self.engine.mode = "live"
        for field in ("publication_verified", "actionable_until", "actionable", "revalidation"):
            for val in (False, None, "absent", NOW):
                raw = published()
                if val == "absent":
                    raw.pop(field)
                elif field != "revalidation":
                    raw[field] = val
                else:
                    continue
                self.disp.process_batch([raw], is_current=lambda k: True)
        self.disp.process_batch([published()])  # no authority to claim the episode
        raw = published()
        raw["revalidation"].pop("pilot")
        self.disp.process_batch([raw], is_current=lambda k: True)
        other = candidate("dry")
        other["legs"][0].update(bookmaker="Synottip")
        self.disp.process_batch([other])
        self.assertFalse(self.engine.executed)
        self.assertEqual(self.reasons(), {"a": "publication_unverified", "dry": "book_disabled"})

    def test_dry_probe_cannot_switch_into_live(self):
        self.engine.broker_dispatch_block_reason = lambda: setattr(self.engine, "mode", "live")
        self.disp.process_batch([candidate()])
        self.assertFalse(self.engine.executed)
        self.assertEqual(self.reasons(), {"a": "mode_changed"})

    def test_engine_pins_mode_and_rechecks_after_blocked_live_preflight(self):
        clock = [NOW]
        root = self.enterContext(tempfile.TemporaryDirectory())
        engine, store, journal, _, _, ledger = _setup_live_engine(root, now_ref=clock)
        self.addCleanup(ledger.close)
        self.addCleanup(store.close)
        self.addCleanup(journal.close)
        reserve = self.enterContext(patch.object(store, "reserve_attempt", side_effect=AssertionError("reserved")))
        opp = arb_opp_to_pilot_opportunity(published(), now_ts=NOW)
        changed = engine.execute_opportunity(opp, now_ts=NOW, expected_mode="dry_run")
        self.assertEqual(changed.blocks, ("mode_changed",))
        for mode, reason in (("halted", "pilot_halted"), ("off", "pilot_mode_off")):
            with patch.object(engine, "get_status", return_value={"mode": mode, "live_enabled": False}):
                denied = engine.execute_opportunity(opp, now_ts=NOW, expected_mode="dry_run")
                self.assertEqual(denied.blocks, (reason,))
                self.assertFalse(denied.allowed)
                reserve.assert_not_called()
        for race in ("expired", "withdrawn", "stop"):
            with self.subTest(race=race):
                clock[0] = NOW
                disp = PilotArbDispatcher(engine, clock=lambda: clock[0], skip_dedup_sec=0)
                entered, release = threading.Event(), threading.Event()
                def preflight(now, pair):
                    entered.set()
                    release.wait(3)
                    return True, None, None, "", {}
                engine._preflight_live_sessions = preflight
                with patch.object(engine, "record_skip") as record:
                    worker = threading.Thread(target=disp.process_batch, args=([published()],),
                                              kwargs=dict(snapshot_seq=0, is_current=lambda k: True))
                    worker.start()
                    try:
                        self.assertTrue(entered.wait(2))
                        if race == "expired":
                            clock[0] += 5
                        elif race == "withdrawn":
                            disp.notify_opportunities([], snapshot_seq=1)
                        else:
                            disp.stop()
                    finally:
                        release.set()
                        worker.join(3)
                    self.assertFalse(worker.is_alive())
                    self.assertEqual(record.call_args.kwargs["reason_code"], "snapshot_superseded")
                    reserve.assert_not_called()

    def test_explicit_replay_time_is_used_after_preflight(self):
        clock = [NOW]
        root = self.enterContext(tempfile.TemporaryDirectory())
        engine, store, journal, _, _, ledger = _setup_live_engine(root, now_ref=clock)
        self.addCleanup(ledger.close)
        self.addCleanup(store.close)
        self.addCleanup(journal.close)
        disp = PilotArbDispatcher(engine, clock=lambda: clock[0])
        def advance(now, pair):
            clock[0] += 60
            return True, None, None, "", {}
        engine._preflight_live_sessions = advance
        with patch.object(store, "reserve_attempt", side_effect=RuntimeError("offline boundary")) as reserve:
            with self.assertRaisesRegex(RuntimeError, "offline boundary"):
                disp.process_batch([published()], now_ts=NOW, is_current=lambda _: True)
            self.assertEqual(reserve.call_args.kwargs["started_at"], NOW)

    def test_live_sort_by_whole_euro_roi_not_display_profit(self):
        from .tests_pilot_warm_parallel import _make_arb_opp
        self.engine.mode = 'live'
        def row(key, odd, advertised):
            raw = _make_arb_opp(NOW, fortuna_odds=odd, nike_odds=odd)
            return dict(synthetic_pair(raw, NOW-1), key=key, profit=advertised,
                        publication_verified=True, actionable=True, actionable_until=NOW+5)
        self.disp.process_batch([row('lower',2.04,12), row('higher',2.08,1)],
                                now_ts=NOW, is_current=lambda k: True)
        self.assertEqual(self.engine.executed, [('higher',NOW)])

    def test_live_dispatch_uses_net_terms_before_ranking(self):
        from types import SimpleNamespace
        self.engine.mode = "live"
        self.engine._micro_grant = lambda: SimpleNamespace(
            terms={"outcomes": ["leg1", "leg2"], "fees": None})
        self.disp.process_batch([published()], now_ts=NOW, is_current=lambda _: True)
        self.assertFalse(self.engine.executed)
        self.assertIn("fees_unknown", self.reasons().values())

    def test_reserved_live_defer_no_global_cooldown(self):
        self.engine.mode = "live"
        self.engine.execute_opportunity = Mock(return_value=Mock(allowed=False, attempt_id="reserved",
                                                                  blocks=("cpu_psi_guard",), reason="guard"))
        for t in (NOW, NOW + 1):
            self.disp.process_batch([published()], now_ts=t, is_current=lambda k: True)
        self.assertEqual(self.engine.execute_opportunity.call_count, 2)
        self.assertNotIn("cooldown_active", self.reasons().values())

    def test_no_proof_withdraws_without_waking_or_executing_either_mode(self):
        for mode in ("dry_run", "live"):
            self.engine.mode = mode
            for status in (None, {}, {"status": "detected"},
                           {"status": "detected", "reason": "selection_timestamp_missing"}):
                raw = dict(published(), revalidation=status)
                self.disp.notify_opportunities([published()])
                self.assertTrue(self.disp._has_work)
                self.disp.notify_opportunities([raw])
                self.assertIn("selection_proof_missing", [s["reason_code"] for s in self.engine.skips])
                self.assertFalse(self.disp._has_work or self.disp._pending)
                self.disp.process_batch([raw], is_current=lambda _: True)
                with self.assertRaisesRegex(ValueError, "selection_proof_missing"):
                    self.disp.trigger_dry_run_for_opportunity(raw, allow_when_off=True)
            for marker in (None, False, "absent", 1):
                raw = published()
                leg = raw["legs"][1]
                if marker == "absent":
                    del leg["selection_stamped"]
                else:
                    leg["selection_stamped"] = marker
                self.disp.notify_opportunities([raw])
                self.assertFalse(self.disp._has_work or self.disp._pending)
                self.disp.process_batch([raw], is_current=lambda _: True)
                self.assertFalse(self.engine.executed)
            for key, val in (("pilot_confirmed_at", True), ("selection_confirmed_at", NOW - 4),
                             ("native_role", "other"), ("source", "other"), ("outcome", "other"),
                             ("price", 1.01), ("selection_id", "sibling")):
                raw = published()
                raw["revalidation"]["legs"][0][key] = val
                self.disp.process_batch([raw], is_current=lambda _: True)
                self.assertTrue(all(leg.confirmed_at is None for leg in
                                    arb_opp_to_pilot_opportunity(raw, now_ts=NOW).legs))
            self.assertFalse(self.engine.executed)

    def test_quote_age_uses_exact_refreshed_observation_not_detection(self):
        raw = candidate()
        rv = {"status": "confirmed", "pilot": True, "quotes_fresh": True, "episode_since": raw["active_since"], "legs": []}
        raw["revalidation"] = rv
        for leg in raw["legs"]:
            leg.update(source="prematch", observed_at=NOW - 7.49, confirmed_at=NOW - 0.1, quote_updated_at=NOW - 0.1)
            rv["legs"].append(dict(leg, fixture_id=leg["fixture"], status="refreshed",
                                   selection_confirmed_at=NOW - 0.1, pilot_confirmed_at=NOW - 0.1))
        def converted():
            return arb_opp_to_pilot_opportunity(raw, now_ts=NOW).legs
        self.assertAlmostEqual(max(NOW - leg.observed_at for leg in converted()), 0.1, places=5)
        for attr, value in (("price", 1.01), ("selection_id", "wrong"), ("source", "other"), ("outcome", "wrong")):
            with self.subTest(attr=attr):
                orig = rv["legs"][0][attr]
                rv["legs"][0][attr] = value
                self.assertEqual(converted()[0].observed_at, NOW - 7.49)
                rv["legs"][0][attr] = orig
        rv["status"] = "refreshing"
        raw["legs"][0]["confirmed_at"] = None
        self.assertIsNone(converted()[0].confirmed_at)
        self.assertEqual(converted()[0].observed_at, NOW - 7.49)

    def test_all_15_dry_pairs_obey_access_stop_without_upgrading_proof(self):
        for first, second in PILOT_DRY_PAIRS:
            with self.subTest(pair=(first, second)):
                eng = _StubEngine()
                disp = PilotArbDispatcher(eng, clock=lambda: NOW)
                raw = dict(candidate(), publication_verified=False, identity_verified=False,
                           settlement="unverified", klass="provisional", identity_provisional=True)
                for leg, book in zip(raw["legs"], (first, second)):
                    url = {"Tipos": "https://tipkurz.etipos.sk/zapas/123",
                           "TipsportSK": "https://www.tipsport.sk/kurzy/zapas/123"}.get(book, leg["hud_event_url"])
                    leg.update(bookmaker=book, fixture="123", hud_event_url=url)
                disp.process_batch([synthetic_pair(raw, NOW - 1)], now_ts=NOW)
                if "MonacoBetSK" in (first, second):
                    self.assertEqual(eng.executed, [])
                    self.assertEqual([s["reason_code"] for s in eng.skips], ["access_stop"])
                else:
                    self.assertEqual(eng.executed, [("a", NOW)])
                self.assertIs(arb_opp_to_pilot_opportunity(raw, now_ts=NOW).identity_verified, False)

    def test_skip_write_failure_not_deduped_as_success(self):
        self.engine.broker_dispatch_block_reason = lambda: "cpu_psi_guard"
        self.engine.record_skip = Mock(side_effect=[OSError("sensitive"), {}])
        with self.assertLogs("surebet.pilot_exec_bridge", level="WARNING") as logs:
            self.disp.process_batch([candidate()])
        self.assertNotIn("sensitive", str(logs.output))
        self.disp.process_batch([candidate()])
        self.assertEqual(self.engine.record_skip.call_count, 2)
