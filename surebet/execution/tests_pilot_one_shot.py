"""Offline only: isolated pilot files and synthetic journal facts."""
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from pathlib import Path
from threading import Barrier
from unittest.mock import patch
from zoneinfo import ZoneInfo

from ..inspector.redesign.bettracker_schema import migrate
from ..inspector.redesign.bettracker_store import Ledger
from ..inspector.tests_bettracker_history import _cmd
from ..inspector.tests_bettracker_v2 import configure
from .pilot_contracts import PilotAttemptStatus, PilotConflictError, PilotUnavailableError
from .pilot_ledger import (PilotArbComplete, PilotLedgerBridge, PilotLedgerError, PilotLegFill,
                           PilotUncertainRecord, deterministic_pilot_uuid4)
from .pilot_store import OverfillIncident, PilotStore, _PILOT_DDL
from .policy import bratislava_day_bounds
from .tests_r46_sync import verified_check

PAIR = ("FortunaSK", "NikeSK")
T0 = datetime(2026, 12, 16, 11, tzinfo=ZoneInfo("Europe/Bratislava")).timestamp()


def _reserve(store, aid="attempt"):
    store.reserve_attempt(attempt_id=aid, execution_id="execution-" + aid, mode="LIVE", started_at=T0,
                          match_name="A - B", sport="soccer", market="h2h", unverified_pilot_override=False)


def _claim(store, leg=1, aid="attempt"):
    # Simulate the durable pre-crash fact, without arming, dispatch or provider I/O.
    store._conn.execute("INSERT INTO pilot_submit_intents VALUES(?,?,?,?,?,?,?,NULL,NULL)",
                        (aid, f"LEG{leg}", "a" * 64, f"intent-{leg}", PAIR[leg - 1], 100, T0))


class BarrierTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = self.root / "pilot.db"
        self.store = self.enterContext(PilotStore(self.path, clock=lambda: T0))

    def test_crash_and_ack_never_free_the_financial_slot(self):
        _reserve(self.store)
        with patch.object(self.store, "_append_event_tx", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.store.recover_crashed_in_flight()
        self.assertEqual(self.store.get_config().active_attempt_id, "attempt")
        self.store.recover_crashed_in_flight()
        with PilotStore(self.path, clock=lambda: T0 + 86400) as peer:
            for _ in range(2):
                peer.update_config({"acknowledge_halt": True})
                self.assertFalse(peer.get_config().live_enabled)
                self.assertEqual(peer.recover_crashed_in_flight(), [])
                self.assertIn("crash_barrier_open", peer.build_status()["enable_live_blockers"])
                with self.assertRaisesRegex(PilotConflictError, "crash_barrier_open"):
                    _reserve(peer, "again")
            barrier, = peer.crash_barriers()
            self.assertEqual((barrier.schema, barrier.generation, barrier.reservation_id, barrier.resolved_at),
                             ("crash_barrier/v1", 1, "attempt", None))

    def test_observed_excess_survives_resolution_ack_and_restart(self):
        _reserve(self.store)
        for leg in (1, 2):
            _claim(self.store, leg)
            for amount in (101, 101, 100):
                self.store.observe_submit("attempt", f"LEG{leg}", amount)
            self.assertTrue(self.store.get_config().halted)
            self.store.resolve_submit("attempt", f"LEG{leg}", "ACCEPTED")
        self.store.finalize_attempt("attempt", status=PilotAttemptStatus.FAILED, execution_state=None,
                                    finished_at=T0, counts_toward_daily_cap=False)
        with PilotStore(self.path, clock=lambda: T0) as peer:
            peer.update_config({"acknowledge_halt": True})
            self.assertIn("external_overfill", peer.build_status()["enable_live_blockers"])
            self.assertEqual([(i.leg, i.accepted_cents) for i in peer.overfill_incidents()], [(1, 101), (2, 101)])
            self.assertEqual(peer.submit_block("next", {}, {}), "external_overfill")
            self.assertFalse(peer._conn.execute(
                "SELECT 1 FROM pilot_submit_intents WHERE outcome='ACCEPTED'").fetchone())

    def test_unknown_upper_never_becomes_a_zero(self):
        _reserve(self.store)
        _claim(self.store)
        self.store.resolve_submit("attempt", "LEG1", "AMBIGUOUS_SUBMIT")
        self.assertTrue(self.store.get_config().halted)
        self.assertIn("exposure_unknown", self.store.build_status()["enable_live_blockers"])

    def test_existing_stricter_policy_remains_binding(self):
        self.store.set_exposure_limit("GLOBAL", 0)
        self.assertTrue(self.store.exposure_block(None, None))

    def test_overfill_and_halt_are_atomic(self):
        _reserve(self.store)
        _claim(self.store)
        with patch.object(self.store, "_write_halt_tx", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.store.observe_submit("attempt", "LEG1", 101)
        self.assertIsNone(self.store.pending_submits()[0]["observed_cents"])
        self.assertEqual(self.store.overfill_incidents(), ())
        self.store.recover_crashed_in_flight()
        self.assertTrue(self.store.get_config().halted)

    def test_unknown_orphan_cannot_release_an_unidentified_slot(self):
        self.store._conn.execute("UPDATE pilot_config SET active_attempt_id='missing'")
        with self.assertRaises(PilotUnavailableError):
            self.store.recover_crashed_in_flight()
        self.assertEqual(self.store.get_config().active_attempt_id, "missing")

    def test_incident_is_not_lost_to_invalid_press_time(self):
        _reserve(self.store)
        _claim(self.store)
        with self.assertRaises(ValueError):
            self.store.observe_submit("attempt", "LEG1", 101, [{"kind": "submit_press", "at": T0 + 1}])
        self.assertTrue(self.store.get_config().halted)
        self.assertEqual(self.store.overfill_incidents()[0].accepted_cents, 101)


class OneShotTests(unittest.TestCase):
    def _fresh_files(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.now = T0
        self.path = self.root / "pilot.db"
        self.store = self.enterContext(PilotStore(self.path, clock=lambda: self.now))
        ledger_path = self.root / "ledger.db"
        migrate(None, ledger_path, now=self.us())
        self.ledger = self.enterContext(Ledger(ledger_path, now=self.us))
        self.accounts = tuple(configure(self.ledger, key, self.us()) for key in ("fortuna", "nike"))
        self.bridge = PilotLedgerBridge(self.ledger)

    def setUp(self):
        self._fresh_files()
        self.plan = dict(revision="a" * 40, pair=PAIR, market_id="soccer:full:totals:2.5",
                         selection_ids=("over", "under"), stakes_cents=(100, 100))
        self.approval = dict(self.plan, schema="financial_approval/v1", approval_id="synthetic",
                             max_loss_cents=200, daily_loss_cap_cents=200, issued_at=T0 - 1,
                             expires_at=T0 + 60, revoked=False, one_shot_token_digest="b" * 64)

    def us(self):
        return int(self.now * 1_000_000)

    def reserve(self, store=None, aid="attempt", **changes):
        with self.ledger.locked() as db:
            balances = tuple(db.execute("SELECT SUM(cash) FROM entries WHERE account=?", (account,)).fetchone()[0]
                             for account in self.accounts)
        args = dict(self.plan, approval=self.approval, attempt_id=aid, execution_id="execution-" + aid,
                    balances_cents=balances, fees_cents=(0, 0))
        args.update(changes)
        return self.bridge.reserve_one_shot(store or self.store, **args)

    def test_parallel_reservations_cannot_duplicate_or_replenish(self):
        peer = self.enterContext(PilotStore(self.path, clock=lambda: self.now))
        start = Barrier(2)

        def reserve(store):
            start.wait(timeout=5)
            try:
                return self.reserve(store)
            except PilotConflictError as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(reserve, (self.store, peer)))
        self.assertEqual(results.count("one_shot_consumed"), 1)
        receipt, = (r for r in results if not isinstance(r, str))
        self.assertEqual((receipt.schema, receipt.reservation_id), ("one_shot_reservation/v1", "attempt"))
        self.assertFalse(self.store.get_config().live_enabled)
        _claim(peer)
        peer.resolve_submit("attempt", "LEG1", "REJECTED")
        peer.finalize_attempt("attempt", status=PilotAttemptStatus.ABORTED, execution_state="ABORTED",
                              finished_at=self.now, counts_toward_daily_cap=False)
        for edits in (dict(approval_id="another"), dict(one_shot_token_digest="c" * 64),
                      dict(approval_id="another", one_shot_token_digest="c" * 64)):
            with self.assertRaisesRegex(PilotConflictError, "one_shot_consumed"):
                self.reserve(aid="again", approval=dict(self.approval, **edits))
        self.now += 86400
        with PilotStore(self.path, clock=lambda: self.now) as reopened:
            reopened.update_config({"acknowledge_halt": True})
            with self.assertRaisesRegex(PilotConflictError, "one_shot_consumed"):
                self.reserve(reopened, aid="again", approval=dict(self.approval, expires_at=self.now + 10))

    def test_binding_types_expiry_and_missing_capacity_fail_closed(self):
        for edits in (dict(schema="financial_approval/v2"), dict(extra=True), dict(revoked=0),
                      dict(revoked=True), dict(expires_at=T0), dict(issued_at=T0 + 1),
                      dict(expires_at=float("nan")), dict(max_loss_cents=True), dict(daily_loss_cap_cents=201),
                      dict(selection_ids=("under", "over")), dict(revision="c" * 40),
                      dict(pair=PAIR[::-1]), dict(stakes_cents=(101, 100)), dict(one_shot_token_digest="A" * 64)):
            with self.assertRaises(PilotConflictError):
                self.reserve(approval=dict(self.approval, **edits))
        for balances in (None, (None, None), (True, None)):
            with self.assertRaisesRegex(PilotLedgerError, "availability_unknown"):
                self.reserve(balances_cents=balances)
        for fees in ((1, 0), (0, 1), (None, 0), (False, 0)):
            with self.assertRaises(PilotConflictError):
                self.reserve(fees_cents=fees)
        self.assertIsNone(self.store.get_config().active_attempt_id)

    def test_exposure_limit_zero_prevents_consumption(self):
        self.store.set_exposure_limit("GLOBAL", 0)
        with self.assertRaisesRegex(PilotConflictError, "exposure_limit"):
            self.reserve()

    def test_equal_float_is_not_an_integer_grant(self):
        with self.assertRaisesRegex(PilotConflictError, "schema_invalid"):
            self.reserve(approval=dict(self.approval, stakes_cents=(100.0, 100)))

    def test_injected_master_veto_does_not_consume_offline_grant(self):
        with PilotStore(self.path, clock=lambda: self.now, env={"PHASE_B_LIVE_EXECUTION": "1"}) as peer:
            with self.assertRaisesRegex(PilotConflictError, "approval_invalid"):
                self.reserve(peer)
        self.assertIsNone(self.store.get_config().active_attempt_id)
        self.assertEqual(self.reserve().reservation_id, "attempt")

    def _overfill_ticket(self):
        self.reserve()
        _claim(self.store)
        self.now += 1
        fill = PilotLegFill(audit_attempt_id="attempt", bookmaker=PAIR[0], ticket_id="first", stake_cents=101,
                            odds="2.1", accepted_us=self.us(), home="A", away="B")
        return self.bridge.record_leg1_placed(fill)

    def _assert_unknown(self, store):
        with self.assertRaises(PilotLedgerError) as denied:
            self.bridge.one_shot_risk(store)
        self.assertEqual(denied.exception.code, "exposure_unknown")

    def _assert_unused(self, store):
        self.assertFalse(store.get_config().live_enabled)
        self.assertIsNone(store.get_config().active_attempt_id)
        self.assertFalse(store._conn.in_transaction)
        for table, where in (("pilot_attempts", "attempt_id='next'"),
                             ("pilot_finance_v1_reservations", "1"),
                             ("pilot_config_events", "event_type='one_shot_consumed'")):
            self.assertIsNone(store._conn.execute(f"SELECT 1 FROM {table} WHERE {where}").fetchone())

    def _deny_new_slot(self, store):
        self._assert_unknown(store)
        with self.assertRaises(PilotLedgerError) as denied:
            self.reserve(store, aid="next", approval=dict(self.approval, issued_at=self.now-1, expires_at=self.now+60))
        self.assertEqual(denied.exception.code, "exposure_unknown")
        self._assert_unused(store)

    def _finished_claim(self, store, outcome, observed):
        _reserve(store)
        _claim(store)
        if observed is not None:
            store.observe_submit("attempt", "LEG1", observed)
        store.resolve_submit("attempt", "LEG1", outcome)
        store.finalize_attempt("attempt", status=PilotAttemptStatus.ABORTED, execution_state="ABORTED",
                               finished_at=T0, counts_toward_daily_cap=True)

    def test_new_reservation_requires_all_legacy_debits_even_after_midnight(self):
        for outcome, amount in (("ACCEPTED", 100), ("PARTIAL_ACCEPT", 80), ("REJECTED", 80), ("REJECTED", None)):
            with self.subTest(outcome=outcome, observed=amount):
                path = self.root / f"{outcome}-{amount}.db"
                self.now = T0
                with PilotStore(path, clock=lambda: self.now) as store:
                    self._finished_claim(store, outcome, amount)
                self.now += 86400
                with PilotStore(path, clock=lambda: self.now) as peer:
                    if amount is None:
                        self.assertEqual(self.bridge.one_shot_risk(peer), (0, 0))
                        approval = dict(self.approval, issued_at=self.now-1, expires_at=self.now+60)
                        self.assertEqual(self.reserve(peer, aid="next", approval=approval).reservation_id, "next")
                        self.assertFalse(peer.get_config().live_enabled)
                        continue
                    self._deny_new_slot(peer)
                    peer.update_config({"acknowledge_halt": True})
                with PilotStore(path, clock=lambda: self.now) as peer:
                    self._deny_new_slot(peer)

    def test_unrelated_pair_conflict_and_orphan_do_not_grant_a_slot(self):
        for case in ("disjoint", "conflict", "orphan"):
            path = self.root / f"{case}.db"
            with self.subTest(case=case), PilotStore(path, clock=lambda: self.now) as store:
                self._finished_claim(store, "ACCEPTED", 100)
                db = store._conn
                db.execute("UPDATE pilot_attempts SET leg1_bookmaker='Tipos',leg2_bookmaker='TipsportSK'")
                db.execute("UPDATE pilot_submit_intents SET bookmaker='Tipos'")
                if case != "disjoint":
                    db.execute("UPDATE pilot_submit_intents SET bookmaker='TipsportSK',outcome='REJECTED',observed_cents=NULL")
                if case == "orphan":
                    with closing(sqlite3.connect(path, isolation_level=None)) as legacy:
                        legacy.execute("PRAGMA foreign_keys=OFF")
                        legacy.execute("UPDATE pilot_submit_intents SET attempt_id='missing'")
                self._deny_new_slot(store)

    def test_settled_smaller_debit_does_not_grant_a_slot(self):
        self._finished_claim(self.store, "ACCEPTED", 100)
        fill = PilotLegFill("attempt", PAIR[0], "first", 80, "2.1", self.us(), home="A", away="B")
        ticket = self.bridge.record_leg1_placed(fill)
        self.bridge.reconcile_ticket("REFUND", ticket_id=ticket.ticket_id, at_us=self.us(),
                                     evidence_ref="void", credit_ref="credit", gross_cents=80)
        _cmd(self.ledger, "close", {}, op=ticket.op_id)
        self.now += 86400
        for account in self.accounts:
            with self.ledger.locked() as db:
                cash, = db.execute("SELECT SUM(cash) FROM entries WHERE account=?", (account,)).fetchone()
            reply = _cmd(self.ledger, "reconcile", dict(account=account, statement_minor=cash, observed_us=self.us(),
                         evidence=dict(type="account_statement", reference="day-two", at_us=self.us()), reason="checked"))
            self.assertTrue(reply["detail"]["matched"])
        with self.ledger.locked() as db:
            self.assertFalse(db.execute("SELECT 1 FROM operations WHERE closed_us IS NULL").fetchone())
        self.assertEqual(self.bridge.financial_risk(), (0, 0))
        self._deny_new_slot(self.store)
        self.store._conn.execute("UPDATE pilot_submit_intents SET observed_cents=80,outcome='PARTIAL_ACCEPT'")
        self.assertEqual(self.bridge.one_shot_risk(self.store), (0, 0))

    def test_wrong_ledger_cannot_replace_the_original_debit(self):
        self._finished_claim(self.store, "ACCEPTED", 100)
        fill = PilotLegFill("attempt", PAIR[0], "first", 100, "2.1", self.us(), home="A", away="B")
        self.bridge.record_leg1_placed(fill)
        self.assertEqual(self.bridge.one_shot_risk(self.store), (0, 100))
        self.now += 86400
        other = self.root / "other.db"
        migrate(None, other, now=self.us())
        self.ledger = self.enterContext(Ledger(other, now=self.us))
        self.accounts = tuple(configure(self.ledger, key, self.us()) for key in ("fortuna", "nike"))
        self.bridge = PilotLedgerBridge(self.ledger)
        self._deny_new_slot(self.store)

    def test_reservation_reconciles_before_any_write_and_rolls_back_both_locks(self):
        self._finished_claim(self.store, "REJECTED", None)
        self.now += 86400
        approval = dict(self.approval, issued_at=self.now-1, expires_at=self.now+60)
        check = self.bridge._submit_debit_tx

        def verify(db, *args, **kwargs):
            self.assertTrue(db.in_transaction)
            self.assertTrue(self.store._conn.in_transaction)
            self.assertEqual(self.store._conn.total_changes, before)
            for path in (self.path, self.root / "ledger.db"):
                with closing(sqlite3.connect(path, timeout=0)) as writer:
                    with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                        writer.execute("BEGIN IMMEDIATE")
            return check(db, *args, **kwargs)

        before = self.store._conn.total_changes
        with patch.object(self.bridge, "_submit_debit_tx", side_effect=verify) as checked, \
                patch.object(self.store, "_append_event_tx", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.reserve(aid="next", approval=approval)
            self.assertEqual(checked.call_count, 2)
        self._assert_unused(self.store)
        self.assertEqual(self.reserve(aid="next", approval=approval).reservation_id, "next")

    def test_raw_one_shot_tuple_cannot_create_a_receipt(self):
        with self.assertRaises((TypeError, PilotConflictError)):
            self.store.reserve_attempt(attempt_id="next", execution_id="next", mode="LIVE", started_at=T0,
                                       match_name="", sport="", market="h2h", unverified_pilot_override=False,
                                       _one_shot=(self.approval, "a" * 64))
        self._assert_unused(self.store)

    def test_pre_intent_manual_intervention_is_not_a_verified_abort(self):
        _reserve(self.store)
        self.store.finalize_attempt("attempt", status=PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED,
                                    execution_state="MANUAL_INTERVENTION_REQUIRED", finished_at=T0,
                                    halt_triggered=True, counts_toward_daily_cap=True)
        self.assertFalse(self.store.crash_barriers())
        self._assert_unknown(self.store)
        self.store.update_config({"acknowledge_halt": True})
        with PilotStore(self.path, clock=lambda: self.now) as peer:
            self._assert_unknown(peer)
            self._assert_unused(peer)

    def _legacy_attempt(self, *, overfill):
        # A pre-v1 writer booked the first leg. Only the old intent records
        # the second leg's possible fill. No finance table or grant existed.
        path = self.root / "legacy.db"
        fill = PilotLegFill(audit_attempt_id="legacy", bookmaker=PAIR[0], ticket_id="first",
                            stake_cents=100, odds="2.1", accepted_us=self.us(), home="A", away="B")
        first = self.bridge.record_leg1_placed(fill)
        with closing(sqlite3.connect(path, isolation_level=None)) as db:
            for ddl in _PILOT_DDL:
                db.execute(ddl)
            db.execute("""INSERT INTO pilot_config(id,live_enabled,dry_run,allow_unverified_pilot,
                max_stake_eur,daily_limit,halted,updated_at) VALUES(1,0,0,0,2,3,0,?)""", (T0,))
            db.execute("""INSERT INTO pilot_attempts(attempt_id,execution_id,mode,status,started_at,
                finished_at,bratislava_date,match_name,sport,market,leg1_bookmaker,leg2_bookmaker,
                leg1_ticket_id,leg1_bt_op_id,leg1_bt_ticket_id,leg1_stake_cents,unverified_pilot_override,
                anomaly_code,halt_triggered,counts_toward_daily_cap,reason,meta_json)
                VALUES('legacy','execution-legacy','LIVE','MANUAL_INTERVENTION_REQUIRED',?,?,
                '2026-12-16','A - B','soccer','h2h',?,?,'first',?,?,100,0,'uncertain',1,1,'','{}')""",
                       (T0, T0, *PAIR, first.op_id, first.ticket_id))
            db.executemany("INSERT INTO pilot_submit_intents VALUES('legacy',?,?,?,?,100,?,?,?)", (
                ("LEG1", "a" * 64, "intent-1", PAIR[0], T0, 100, "ACCEPTED"),
                ("LEG2", "a" * 64, "intent-2", PAIR[1], T0, 101 if overfill else None,
                 "AMBIGUOUS_SUBMIT" if overfill else "REJECTED"),
            ))
        return path

    def test_imported_overfill_without_reservation_survives_ack_and_reopen(self):
        path = self._legacy_attempt(overfill=True)
        with PilotStore(path, clock=lambda: T0) as store:
            self.assertTrue(store.get_config().halted)
            self.assertEqual(self.bridge.financial_risk(), (0, 100))
            with self.subTest(stage="import"):
                self._assert_unknown(store)
            store.update_config({"acknowledge_halt": True})
            self.assertFalse(store.get_config().halted)
            with self.subTest(stage="ack"):
                self._assert_unknown(store)
        with PilotStore(path, clock=lambda: T0) as store:
            incident, = store.overfill_incidents()
            self.assertEqual((incident.leg, incident.exposure_upper_cents), (2, None))
            self.assertFalse(store._conn.execute("SELECT 1 FROM pilot_finance_v1_reservations").fetchone())
            self.assertFalse(store.get_config().live_enabled)
            self.assertEqual(store.submit_block("next", {}, {}), "external_overfill")
            with self.subTest(stage="reopen"):
                self._assert_unknown(store)

    def test_legacy_debit_without_incident_is_counted_once(self):
        path = self._legacy_attempt(overfill=False)
        with PilotStore(path, clock=lambda: T0) as store:
            self.assertEqual(store.overfill_incidents(), ())
            self.assertEqual(self.bridge.one_shot_risk(store), (0, 100))

    def test_imported_unbooked_second_intent_survives_ack_and_reopen(self):
        path = self._legacy_attempt(overfill=False)
        for outcome, observed in ((None, None), (None, 80), ("AMBIGUOUS_SUBMIT", None), ("AMBIGUOUS_SUBMIT", 80),
                                  ("ACCEPTED", 100), ("PARTIAL_ACCEPT", 80), ("REJECTED", 80)):
            with closing(sqlite3.connect(path, isolation_level=None)) as db:
                db.execute("UPDATE pilot_submit_intents SET outcome=?,observed_cents=? WHERE phase='LEG2'",
                           (outcome, observed))
                db.execute("UPDATE pilot_config SET halted=1")
            with PilotStore(path, clock=lambda: T0) as store:
                self.assertEqual(store.overfill_incidents(), ())
                with self.subTest(outcome=outcome, observed=observed, stage="open"):
                    self._assert_unknown(store)
                store.update_config({"acknowledge_halt": True})
                with self.subTest(outcome=outcome, observed=observed, stage="ack"):
                    self._assert_unknown(store)
            with PilotStore(path, clock=lambda: T0) as store:
                self.assertFalse(store.get_config().live_enabled)
                with self.subTest(outcome=outcome, observed=observed, stage="reopen"):
                    self._assert_unknown(store)

    def test_legacy_first_intent_requires_its_own_debit(self):
        _reserve(self.store)
        _claim(self.store)
        other = PilotLegFill("other", PAIR[0], "other-ticket", 100, "2.1", self.us(), home="A", away="B")
        self.bridge.record_leg1_placed(other)
        with self.subTest(stage="pending"):
            self._assert_unknown(self.store)
        self.store.resolve_submit("attempt", "LEG1", "AMBIGUOUS_SUBMIT")
        self.store.finalize_attempt("attempt", status=PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED,
                                    execution_state="LEG1_UNCERTAIN", finished_at=T0,
                                    halt_triggered=True, counts_toward_daily_cap=True)
        self.store.update_config({"acknowledge_halt": True})
        with PilotStore(self.path, clock=lambda: T0) as peer:
            with self.subTest(stage="ambiguous"):
                self._assert_unknown(peer)

    def test_legacy_crash_without_intent_is_not_proof_of_zero(self):
        _reserve(self.store)
        with self.subTest(stage="in-flight"):
            self._assert_unknown(self.store)
        self.store.recover_crashed_in_flight()
        self.store.update_config({"acknowledge_halt": True})
        with PilotStore(self.path, clock=lambda: T0) as peer:
            self.assertIsNone(peer.crash_barriers()[0].resolved_at)
            self._assert_unknown(peer)

    def test_old_writer_crash_before_barrier_import(self):
        _reserve(self.store)
        # Older code may finish recovery while the new reader is still open.
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute("UPDATE pilot_attempts SET status='MANUAL_INTERVENTION_REQUIRED',finished_at=?,"
                       "anomaly_code='crash_recovery_uncertain',halt_triggered=1", (T0,))
            db.execute("UPDATE pilot_config SET active_attempt_id=NULL")
        self.assertEqual(self.store.crash_barriers(), ())
        self._assert_unknown(self.store)

    def test_legacy_pending_claim_and_conflicting_ticket_bindings(self):
        path = self._legacy_attempt(overfill=False)
        with PilotStore(path, clock=lambda: T0) as store:
            db = store._conn
            ticket_id, op_id = db.execute("SELECT leg1_bt_ticket_id,leg1_bt_op_id FROM pilot_attempts").fetchone()
            db.execute("UPDATE pilot_submit_intents SET outcome=NULL,cents=250 WHERE phase='LEG1'")
            with self.subTest(stage="pending"):
                self._assert_unknown(store)
            db.execute("UPDATE pilot_submit_intents SET outcome='PARTIAL_ACCEPT' WHERE phase='LEG1'")
            self.assertEqual(self.bridge.one_shot_risk(store), (0, 100))
            for table, assignment in (
                ("pilot_submit_intents", "bookmaker='NikeSK'"),
                ("pilot_submit_intents", "observed_cents=110"),
                ("pilot_submit_intents", "outcome='REJECTED',observed_cents=NULL"),
                ("pilot_attempts", "leg1_ticket_id='different'"),
                ("pilot_attempts", "leg1_bt_ticket_id='different'"),
                ("pilot_attempts", "leg1_bt_op_id='different'"),
                ("pilot_attempts", "leg2_ticket_id='unexpected'"),
                ("pilot_attempts", "leg1_bookmaker='Tipos'"),
                ("pilot_attempts", "leg1_stake_cents=110"),
            ):
                with self.subTest(conflict=assignment):
                    where = " WHERE phase='LEG1'" if table == "pilot_submit_intents" else ""
                    db.execute(f"UPDATE {table} SET {assignment}{where}")
                    try:
                        self._assert_unknown(store)
                    finally:
                        # Restore the legacy fixture between independent conflicts.
                        db.execute("UPDATE pilot_submit_intents SET bookmaker=?,observed_cents=100,"
                                   "outcome='PARTIAL_ACCEPT' WHERE phase='LEG1'", (PAIR[0],))
                        db.execute("UPDATE pilot_attempts SET leg1_ticket_id='first',leg1_bt_ticket_id=?,"
                                   "leg1_bt_op_id=?,leg2_ticket_id=NULL,leg1_bookmaker=?,leg1_stake_cents=100",
                                   (ticket_id, op_id, PAIR[0]))
            db.execute("UPDATE pilot_submit_intents SET bookmaker='Tipos' WHERE phase='LEG1'")
            db.execute("UPDATE pilot_attempts SET leg1_bookmaker='Tipos'")
            with self.subTest(stage="foreign-book"):
                self._assert_unknown(store)

    def test_legacy_rejected_claim_with_second_debit_and_multiple_facts(self):
        path = self._legacy_attempt(overfill=False)
        with PilotStore(path, clock=lambda: T0) as store:
            op, ticket = store._conn.execute("SELECT leg1_bt_op_id,leg1_bt_ticket_id FROM pilot_attempts").fetchone()
            second = PilotLegFill("legacy", PAIR[1], "second", 100, "2.1", self.us(),
                                  home="A", away="B", outcome="away")
            self.bridge.record_arb_complete(PilotArbComplete("legacy", op, ticket, "first", 100, "2.1", second, 10))
            with self.subTest(stage="rejected"):
                self._assert_unknown(store)
            store._conn.execute("UPDATE pilot_submit_intents SET outcome='ACCEPTED' WHERE phase='LEG2'")
            self.assertEqual(self.bridge.one_shot_risk(store), (0, 200))
            store._conn.execute("UPDATE pilot_submit_intents SET cents=150,observed_cents=110 WHERE phase='LEG2'")
            with self.subTest(stage="understated"):
                self._assert_unknown(store)
            store._conn.execute("UPDATE pilot_submit_intents SET cents=100,observed_cents=100 WHERE phase='LEG2'")
            self.bridge.record_submit_uncertain(PilotUncertainRecord(
                "legacy", PAIR[1], "LEG2", 100, self.us(), "timeout", leg1_op_id=op))
            with self.subTest(stage="multiple"):
                self._assert_unknown(store)

    def _manual_verdict(self, action="reject", attempted=None, intermediate=(), **observed):
        _reserve(self.store)
        _claim(self.store)
        fact = self.bridge.record_submit_uncertain(PilotUncertainRecord(
            "attempt", PAIR[0], "LEG1", 100, self.us(), "timeout", **observed))
        self.store.resolve_submit("attempt", "LEG1", "AMBIGUOUS_SUBMIT")
        self.store.finalize_attempt("attempt", status=PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED,
                                    execution_state="LEG1_UNCERTAIN", finished_at=T0,
                                    halt_triggered=True, counts_toward_daily_cap=True)
        with self.subTest(stage="before-proof"):
            self._assert_unknown(self.store)
        self.now += 1

        def apply(action, ref, **data):
            expected = self.bridge._current_expected(ticket_id=fact.ticket_id, op_id=fact.op_id,
                                                     account_id=fact.account_id)
            self.ledger.apply("owner", dict(
                request_id=deterministic_pilot_uuid4("manual", ref), action=action, confirmed=True,
                expected=expected, data=dict(data,
                    evidence=dict(type="operator_receipt", reference=ref, at_us=self.us()))))

        for i, observation in enumerate(intermediate):
            apply("unknown", f"intermediate-{i}", op=fact.op_id, ticket=fact.ticket_id,
                  reason="pending", effective_us=self.us(), **observation)
        verdict = (dict(reason="refused", effective_us=self.us()) if action == "reject" else
                   dict(external_id="first", accepted_minor=100, accepted_odds="2.1", accepted_us=self.us()))
        if attempted is not None:
            verdict["attempted_minor"] = attempted
        apply(action, "receipt", op=fact.op_id, ticket=fact.ticket_id, **verdict)
        with self.ledger.locked() as db:
            reviews = db.execute("SELECT id FROM reviews WHERE ticket=? AND resolved_seq IS NULL",
                                 (fact.ticket_id,)).fetchall()
        self.assertTrue(reviews)
        for i, (review,) in enumerate(reviews):
            apply("resolve_review", f"review-{i}", review=review, reason="checked")
        self.assertEqual(self.bridge.financial_risk(), (0, 0 if action == "reject" else 100))
        return fact

    def test_intermediate_observations_survive_manual_acceptance_and_ack(self):
        for middle, expected in (
            (dict(observed={"accepted_minor": 135}), None),
            (dict(observed={"external_id": "different"}), None),
            (dict(attempted_minor=150), None),
            (dict(upper_minor=160), (0, 160)),
            (dict(observed={"accepted_minor": 100}), (0, 100)),
        ):
            with self.subTest(middle=middle):
                self._fresh_files()
                self._manual_verdict("accept", submitted_us=self.us(),
                                     intermediate=(middle, dict(upper_minor=100)))
                self.store.update_config({"acknowledge_halt": True})
                with PilotStore(self.path, clock=lambda: self.now) as peer:
                    if expected is None:
                        self._assert_unknown(peer)
                    else:
                        self.assertEqual(self.bridge.one_shot_risk(peer), expected)

    def test_manual_verdict_cannot_change_attempted_amount(self):
        for action in ("accept", "reject"):
            for attempted in (None, 100, 150):
                with self.subTest(action=action, attempted=attempted):
                    self._fresh_files()
                    self._manual_verdict(action, attempted, submitted_us=self.us())
                    for stage in ("before", "ack", "reopen"):
                        if stage == "ack":
                            self.store.update_config({"acknowledge_halt": True})
                        if stage == "reopen":
                            self.store.close()
                            self.ledger.close()
                            self.store = self.enterContext(PilotStore(self.path, clock=lambda: self.now))
                            self.ledger = self.enterContext(Ledger(self.root / "ledger.db", now=self.us))
                            self.bridge = PilotLedgerBridge(self.ledger)
                        if attempted == 150:
                            self._assert_unknown(self.store)
                        else:
                            self.assertEqual(self.bridge.one_shot_risk(self.store), self.bridge.financial_risk())

    def test_legacy_manual_rejection_needs_active_proof_without_observation(self):
        fact = self._manual_verdict(submitted_us=self.us())
        self.store.update_config({"acknowledge_halt": True})
        pinned = self.ledger.read("tickets", {"as_of_seq": 1})
        with PilotStore(self.path, clock=lambda: self.now) as peer:
            self.assertEqual(self.bridge.one_shot_risk(peer), (0, 0))
            self.assertEqual(self.ledger.read("tickets", {"as_of_seq": 1}), pinned)
            with self.bridge.submission_snapshot() as db:
                db.execute("UPDATE attempts SET provider_state='unknown' WHERE ticket=?", (fact.ticket_id,))
            with self.subTest(stage="conflicting-verdict"):
                self._assert_unknown(peer)
            with self.bridge.submission_snapshot() as db:
                db.execute("UPDATE attempts SET provider_state='rejected' WHERE ticket=?", (fact.ticket_id,))
            peer._conn.execute("UPDATE pilot_attempts SET halt_triggered=0")
            with self.subTest(stage="no-halt"):
                self._assert_unknown(peer)
            peer._conn.execute("UPDATE pilot_attempts SET halt_triggered=1")
            peer._conn.execute("UPDATE pilot_submit_intents SET observed_cents=80")
            self._assert_unknown(peer)

    def test_legacy_manual_rejection_cannot_erase_bt_observation(self):
        self._manual_verdict(observed_cents=80)
        self.store.update_config({"acknowledge_halt": True})
        self._assert_unknown(self.store)

    def test_finite_incident_without_a_bound_reservation_is_unknown(self):
        _reserve(self.store)
        _claim(self.store)
        self.store.observe_submit("attempt", "LEG1", 101)
        incident, = self.store.overfill_incidents()
        self.assertEqual(incident.exposure_upper_cents, 101)
        self._assert_unknown(self.store)

    def test_unknown_incident_overrides_a_booked_debit(self):
        self._overfill_ticket()
        self.store.resolve_submit("attempt", "LEG1",
                                  OverfillIncident("attempt", "intent-1", 1, 100, 101, None, self.now))
        self.assertEqual(self.bridge.financial_risk(), (0, 101))
        self._assert_unknown(self.store)

    def test_each_leg_adds_only_excess_above_its_own_debit_even_after_refund(self):
        first = self._overfill_ticket()
        self.store.resolve_submit("attempt", "LEG1",
                                  OverfillIncident("attempt", "intent-1", 1, 100, 101, 109, self.now))
        _claim(self.store, 2)
        self.now += 1
        fill = PilotLegFill(audit_attempt_id="attempt", bookmaker=PAIR[1], ticket_id="second", stake_cents=102,
                            odds="2.1", accepted_us=self.us(), home="A", away="B")
        self.bridge.record_arb_complete(PilotArbComplete(
            "attempt", first.op_id, first.ticket_id, "first", 101, "2.1", fill, 9))
        self.store.resolve_submit("attempt", "LEG2",
                                  OverfillIncident("attempt", "intent-2", 2, 100, 102, 106, self.now))
        self.assertEqual(self.bridge.financial_risk(), (0, 203))
        self.assertEqual(self.bridge.one_shot_risk(self.store), (0, 215))
        self.bridge.reconcile_ticket("REFUND", ticket_id=first.ticket_id, at_us=self.us(),
                                     evidence_ref="void", credit_ref="credit", gross_cents=101, fee_cents=1)
        self.assertEqual(self.bridge.one_shot_risk(self.store), (1, 114))

    def test_same_fill_higher_upper_survives_interruption_and_reopen(self):
        self._overfill_ticket()
        self.store.observe_submit("attempt", "LEG1", 101)
        incident = OverfillIncident("attempt", "intent-1", 1, 100, 101, 111, self.now)
        with patch.object(self.store, "_append_event_tx", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.store.resolve_submit("attempt", "LEG1", incident)
        self.assertEqual(len(self.store.overfill_incidents()), 1)
        self.assertEqual(len(self.store.pending_submits()), 1)
        self.store.resolve_submit("attempt", "LEG1", incident)
        for _ in range(2):
            with PilotStore(self.path, clock=lambda: self.now) as peer:
                self.assertEqual([i.exposure_upper_cents for i in peer.overfill_incidents()], [101, 111])
                self.assertTrue(peer.get_config().halted)
                self.assertEqual(self.bridge.one_shot_risk(peer), (0, 211))

    def test_same_fill_unknown_survives_ack_replay_and_crash(self):
        self._overfill_ticket()
        self.store.observe_submit("attempt", "LEG1", 101)
        self.store.resolve_submit("attempt", "LEG1",
                                  OverfillIncident("attempt", "intent-1", 1, 100, 101, None, self.now))
        with PilotStore(self.path, clock=lambda: self.now) as peer:
            peer.recover_crashed_in_flight()
            peer.update_config({"acknowledge_halt": True})
            with self.assertRaises(PilotConflictError):
                peer.resolve_submit("attempt", "LEG1", "ACCEPTED")
            self.assertIn("crash_barrier_open", peer.build_status()["enable_live_blockers"])
            self.assertIn("external_overfill", peer.build_status()["enable_live_blockers"])
            self._assert_unknown(peer)
            self.assertEqual([i.exposure_upper_cents for i in peer.overfill_incidents()], [101, None])

    def test_migrated_unknown_stays_unknown_after_bounded_recovery(self):
        self._overfill_ticket()
        self.store._conn.execute("UPDATE pilot_submit_intents SET observed_cents=101 WHERE phase='LEG1'")
        with PilotStore(self.path, clock=lambda: self.now) as peer:
            claim, = peer.pending_submits()
            peer.resolve_submit("attempt", "LEG1", self.bridge.recover_submit(claim))
        with PilotStore(self.path, clock=lambda: self.now) as peer:
            self.assertIsNone(peer.overfill_incidents()[0].exposure_upper_cents)
            self._assert_unknown(peer)

    def test_incident_cannot_follow_a_changed_claim_binding(self):
        self._overfill_ticket()
        self.store.observe_submit("attempt", "LEG1", 101)
        self.store._conn.execute("UPDATE pilot_submit_intents SET bookmaker=? WHERE phase='LEG1'", (PAIR[1],))
        self._assert_unknown(self.store)

    def test_unknown_second_leg_remains_unknown_during_ledger_review(self):
        first = self._overfill_ticket()
        self.store.resolve_submit("attempt", "LEG1",
                                  OverfillIncident("attempt", "intent-1", 1, 100, 101, 105, self.now))
        _claim(self.store, 2)
        self.now += 1
        fill = PilotLegFill(audit_attempt_id="attempt", bookmaker=PAIR[1], ticket_id="second", stake_cents=102,
                            odds="2.1", accepted_us=self.us(), home="A", away="B")
        self.bridge.record_leg2_unhedged(fill, leg1_op_id=first.op_id, reason="external_overfill")
        self.store.observe_submit("attempt", "LEG2", 102)
        self.store.resolve_submit("attempt", "LEG2",
                                  OverfillIncident("attempt", "intent-2", 2, 100, 102, None, self.now))
        self._assert_unknown(self.store)

    def test_upgrade_preserves_prior_incident_and_detects_lost_escalation(self):
        self._overfill_ticket()
        self.store.observe_submit("attempt", "LEG1", 101)
        # Reconstruct the exact pre-extension schema with its first observation.
        self.store._conn.execute("DROP TABLE IF EXISTS pilot_finance_v1_incident_bounds")
        self.store._conn.execute("DROP TABLE pilot_finance_v2_reservations")
        self.store.close()
        with PilotStore(self.path, clock=lambda: self.now) as peer:
            peer.resolve_submit("attempt", "LEG1",
                                OverfillIncident("attempt", "intent-1", 1, 100, 101, 120, self.now))
        with PilotStore(self.path, clock=lambda: self.now) as peer:
            self.assertEqual(self.bridge.one_shot_risk(peer), (0, 220))
            self.assertEqual(peer._conn.execute(
                "SELECT COUNT(*) FROM pilot_config_events WHERE event_type='external_overfill'").fetchone()[0], 2)
            with self.assertRaises(sqlite3.IntegrityError):
                peer._conn.execute("DELETE FROM pilot_finance_v1_incident_bounds")
            peer._conn.execute("DROP TABLE pilot_finance_v1_incident_bounds")
        with self.assertRaises(PilotUnavailableError):
            with PilotStore(self.path):
                pass

    def test_finalizing_an_unknown_micro_submit_never_confirms_zero(self):
        self.reserve()
        _claim(self.store)
        self.store.resolve_submit("attempt", "LEG1", "AMBIGUOUS_SUBMIT")
        self.store.finalize_attempt("attempt", status=PilotAttemptStatus.MANUAL_INTERVENTION_REQUIRED,
                                    execution_state="MANUAL_INTERVENTION_REQUIRED", finished_at=T0,
                                    counts_toward_daily_cap=True)
        self.store.update_config({"acknowledge_halt": True})
        self.assertIn("exposure_unknown", self.store.build_status()["enable_live_blockers"])
        with self.assertRaises(PilotLedgerError) as denied:
            self.bridge.one_shot_risk(self.store)
        self.assertEqual(denied.exception.code, "exposure_unknown")

    def test_previous_day_attempt_rejected_today_still_occupies_book_day(self):
        _reserve(self.store)
        _claim(self.store)
        self.now += 86400
        self.store.resolve_submit("attempt", "LEG1", "REJECTED")
        self.store.finalize_attempt("attempt", status=PilotAttemptStatus.ABORTED, execution_state="ABORTED",
                                    finished_at=self.now, counts_toward_daily_cap=False)
        with self.assertRaisesRegex(PilotConflictError, "one_shot_consumed"):
            self.reserve(aid="again", approval=dict(self.approval, expires_at=self.now + 10))

    def test_outstanding_replaces_reservation_leg_by_leg_and_refund_does_not_refill(self):
        self.reserve()
        self.assertEqual(self.bridge.one_shot_risk(self.store), (0, 200))
        _claim(self.store)
        self.now += 1
        fill = PilotLegFill(audit_attempt_id="attempt", bookmaker=PAIR[0], ticket_id="ticket", stake_cents=100,
                            odds="2.1", accepted_us=self.us(), home="A", away="B")
        ticket = self.bridge.record_leg1_placed(fill)
        self.assertEqual(self.bridge.one_shot_risk(self.store), (0, 200))
        self.store.resolve_submit("attempt", "LEG1", "ACCEPTED")
        self.bridge.reconcile_ticket("REFUND", ticket_id=ticket.ticket_id, at_us=self.us(),
                                     evidence_ref="void", credit_ref="credit", gross_cents=100)
        self.assertEqual(self.bridge.one_shot_risk(self.store), (0, 100))
        self.store.finalize_attempt("attempt", status=PilotAttemptStatus.STORNO_CONFIRMED,
                                    execution_state="STORNO_CONFIRMED", finished_at=self.now,
                                    counts_toward_daily_cap=False)
        self.assertEqual(self.bridge.one_shot_risk(self.store), (0, 0))
        with self.assertRaises(PilotConflictError):
            _reserve(self.store, "retry")

    def test_adjustment_alone_is_not_an_opening(self):
        path = self.root / "adjust.db"
        migrate(None, path, now=self.us())
        self.ledger = self.enterContext(Ledger(path, now=self.us))
        first = configure(self.ledger, "fortuna", self.us())
        self.bridge = PilotLedgerBridge(self.ledger)
        self.store.update_config({"mode": "dry_run"})
        self.now += 1
        with self.ledger.locked() as db:
            sample = db.execute("SELECT SUM(cash) FROM entries").fetchone()[0]
        raw = dict(bookmaker=PAIR[1], status="logged_in", logged_in=True, checked_at=self.now,
                   currency="EUR", balance_minor=sample)
        session = verified_check(self.store, PAIR[1], raw, lambda: self.now)
        with self.store.session_action() as owner:
            self.bridge.sync_live_account(session, proof=self.store.sync_proof(session, owner, 0))
        self.accounts = first, self.bridge.resolve_account_id(PAIR[1])
        self.store.update_config({"mode": "off"})
        with self.assertRaisesRegex(PilotLedgerError, "account_unverified"):
            self.reserve()
        with self.assertRaisesRegex(PilotLedgerError, "account_unverified"):
            self.bridge.exposure_cents(require_active=PAIR)

    def test_consumption_marker_prevents_reinitialization_after_loss_of_all_tables(self):
        self.reserve()
        self.store.close()
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            for (name,) in db.execute(
                    "SELECT name FROM sqlite_schema WHERE type='table' AND name GLOB 'pilot_finance_*'"
            ).fetchall():
                db.execute(f"DROP TABLE {name}")
        with self.assertRaises(PilotUnavailableError):
            with PilotStore(self.path):
                pass

    def test_charged_loss_and_credit_fee_prevent_next_reservation(self):
        self.now += 1
        fill = PilotLegFill(audit_attempt_id="old", bookmaker=PAIR[0], ticket_id="ticket", stake_cents=100,
                            odds="2.1", accepted_us=self.us(), home="A", away="B")
        ticket = self.bridge.record_leg1_placed(fill)
        self.bridge.reconcile_ticket("REFUND", ticket_id=ticket.ticket_id, at_us=self.us(),
                                     evidence_ref="void", credit_ref="credit", gross_cents=100, fee_cents=1)
        with self.assertRaisesRegex(PilotConflictError, "daily_loss_limit"):
            self.reserve()

    def test_open_review_blocks_without_exposure(self):
        with self.ledger.locked(write=True) as db:
            db.execute("INSERT INTO reviews(id,account,reason,opened_seq) "
                       "SELECT 'dispute',?,'dispute',MIN(seq) FROM events", (self.accounts[0],))
        with self.assertRaises(PilotLedgerError):
            self.reserve()

    def test_crash_after_ledger_commit_before_store_resolution(self):
        _reserve(self.store)
        _claim(self.store)
        self.now += 1
        fill = PilotLegFill(audit_attempt_id="attempt", bookmaker=PAIR[0], ticket_id="ticket", stake_cents=101,
                            odds="2.1", accepted_us=self.us(), sport="soccer", home="A", away="B", outcome="over")
        self.bridge.record_leg1_placed(fill)
        with PilotStore(self.path, clock=lambda: self.now) as peer:
            peer.recover_crashed_in_flight()
            claim, = peer.pending_submits()
            outcome = self.bridge.recover_submit(claim)
            self.assertEqual(getattr(outcome, "schema", None), "overfill_incident/v1")
            peer.resolve_submit("attempt", "LEG1", outcome)
            self.assertEqual(peer.overfill_incidents(), (outcome,))
            self.assertTrue(self.bridge.record_leg1_placed(fill).duplicate)
            self.assertEqual(self.bridge.financial_risk(), (0, 101))
            peer.update_config({"acknowledge_halt": True})
            self.assertIn("crash_barrier_open", peer.build_status()["enable_live_blockers"])

    def test_interruption_rolls_back_both_reservation_and_attempt(self):
        with patch.object(self.store, "_append_event_tx", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.reserve()
        self.assertFalse(self.store.get_config().active_attempt_id)
        self.assertEqual(self.reserve().reservation_id, "attempt")
        self.store.recover_crashed_in_flight()
        self.store.update_config({"acknowledge_halt": True})
        with self.assertRaises(PilotConflictError):
            self.reserve(aid="again")

    def test_dst_loss_windows(self):
        for month, day, hours in ((3, 28, 23), (10, 31, 25)):
            local = datetime(2027, month, day, 12, tzinfo=ZoneInfo("Europe/Bratislava"))
            start, end = bratislava_day_bounds(local.timestamp())
            self.assertEqual(end - start, hours * 3600)
            self.now = start
            fill = PilotLegFill(audit_attempt_id=f"dst-{month}", bookmaker=PAIR[0], ticket_id=f"dst-{month}",
                                stake_cents=100, odds="2.1", accepted_us=self.us(), home="A", away="B")
            ticket = self.bridge.record_leg1_placed(fill)
            self.bridge.reconcile_ticket("LOSS", ticket_id=ticket.ticket_id, at_us=self.us(), evidence_ref="loss")
            self.now = end - 1
            self.assertEqual(self.bridge.financial_risk(), (100, 0))
            self.now = end
            self.assertEqual(self.bridge.financial_risk(), (0, 0))


class MigrationTests(unittest.TestCase):
    def test_incomplete_or_unknown_schema_never_bootstraps_empty_quota(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "pilot.db"
            with PilotStore(path) as store:
                store._conn.execute("CREATE TABLE pilot_finance_v9_future(id INTEGER)")
            with self.assertRaises(PilotUnavailableError):
                with PilotStore(path):
                    pass

    def test_legacy_migration_preserves_history_and_detects_table_loss(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "pilot.db"
            with closing(sqlite3.connect(path, isolation_level=None)) as db:
                for ddl in _PILOT_DDL:
                    db.execute(ddl)
                before = db.execute(
                    "INSERT INTO pilot_config_events VALUES(NULL,'legacy',1,'{}')").lastrowid
            with PilotStore(path) as store:
                db = store._conn
                self.assertEqual(db.execute(
                    "SELECT event_type FROM pilot_config_events WHERE seq=?", (before,)).fetchone()[0], "legacy")
                self.assertIsNotNone(db.execute(
                    "SELECT 1 FROM sqlite_schema WHERE name='pilot_finance_v1_reservations'").fetchone())
                self.assertFalse(store.get_config().live_enabled)
                db.execute("DROP TABLE pilot_finance_v1_reservations")
            with self.assertRaises(PilotUnavailableError):
                with PilotStore(path):
                    pass
