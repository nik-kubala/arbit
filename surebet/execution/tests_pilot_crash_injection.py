"""Offline process death at every financial commit and simulated delivery.

The parent never shares a connection or a thread with the killed process. A
separate durable file is the provider oracle; recovery has no access to it.
"""
from contextlib import ExitStack
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from . import tests_broker_financial as lab
from .journal import ExecutionJournal, ExecutionState
from .pilot_engine import PilotEngine
from .pilot_ledger import PilotLedgerError
from .pilot_store import PilotStore
from .state_machine import ExecutionStateMachine
from .tests_pilot_engine import T0, _test_ledger
from .tests_ticket_status_bridge import _fixture_statuses


_KILLED = 73
_EID = "pilot-" + lab.A


class Boundaries:
    def __init__(self, root, target):
        self.root = root
        self.target = target
        self.active = False
        self.number = 0

    def edge(self, name):
        if self.active:
            self.number += 1
            with (self.root / "trace").open("a") as out:
                print(name, file=out)
            if self.target == self.number:
                os._exit(_KILLED)  # bypass finally, rollback, close and atexit

    def click(self, name):
        self.edge("before:" + name)
        with (self.root / "provider").open("a") as out:
            print(name, file=out, flush=True)
            os.fsync(out.fileno())
        self.edge("after:" + name)

    def instrument(self, case, adapters):
        for i, adapter in enumerate(adapters.values(), 1):
            submit = adapter.submit_leg

            def watched(*args, a=adapter, index=i, call=submit, **kwargs):
                trace = a._submit_trace
                mark = trace.mark

                def delivered(kind, **kw):
                    if kind == "click_delivered":
                        self.click("leg" + str(index))
                    return mark(kind, **kw)

                with patch.object(trace, "mark", delivered):
                    return call(*args, **kwargs)

            adapter.submit_leg = watched
        first = adapters["FortunaSK"]
        cancel = first.cancel_leg_online

        def storno(*args, **kwargs):
            self.click("storno")
            return cancel(*args, **kwargs)

        first.cancel_leg_online = storno
        self.active = True

    def connect(self):
        boundaries = self
        connect = sqlite3.connect

        class Watched(sqlite3.Connection):
            # Count transactions, not individual pages or statements which
            # SQLite always rolls back together. No SQL or values in the trace.
            clean = 0

            def around(self, operation):
                boundaries.edge("before:" + self.label)
                result = operation()
                self.clean = self.total_changes
                boundaries.edge("after:" + self.label)
                return result

            def commit(self):
                if self.in_transaction and self.total_changes != self.clean:
                    return self.around(super().commit)
                return super().commit()

            def __exit__(self, exc, value, tb):
                if exc is None:
                    self.commit()
                return super().__exit__(exc, value, tb)

            def execute(self, sql, *args):
                verb = sql.strip().split()[0].upper()
                execute = super().execute
                if verb in ("COMMIT", "END") and self.total_changes != self.clean:
                    return self.around(lambda: execute(sql, *args))
                if not self.in_transaction and verb in ("UPDATE", "INSERT", "DELETE", "REPLACE"):
                    return self.around(lambda: execute(sql, *args))
                if verb == "BEGIN":
                    self.clean = self.total_changes
                return execute(sql, *args)

        def open_db(path, *args, **kwargs):
            name = Path(str(path).split("?")[0]).name
            if name in ("journal", "state", "bettracker.sqlite3") and "mode=ro" not in str(path):
                db = connect(path, *args, factory=Watched, **kwargs)
                db.label = name
                return db
            return connect(path, *args, **kwargs)

        return patch.object(sqlite3, "connect", open_db)


def _restart(root, stack, now):
    clock = lambda: now
    store = stack.enter_context(PilotStore(root / "state", clock=clock))
    journal = stack.enter_context(ExecutionJournal(root / "journal"))
    ledger, bridge = _test_ledger(root, clock)
    stack.callback(ledger.close)
    return PilotEngine(store, journal, None, ledger_bridge=bridge, clock=clock)


def _worker(root, fault, target):
    boundaries = Boundaries(root, target)
    with boundaries.connect(), _fixture_statuses(), ExitStack() as stack:
        if fault == "restart" or fault.startswith("resolve"):
            boundaries.active = True
            engine = _restart(root, stack, T0 + 60)
            engine.store.update_config({"acknowledge_halt": True})
            if fault.startswith("resolve"):
                barrier, = engine.store.crash_barriers()
                bridge = engine.ledger_bridge
                if fault in ("resolve_plan", "resolve_reservation"):
                    if fault == "resolve_plan":
                        ExecutionStateMachine(engine.journal, _EID).abort("operator-stop", T0+60)
                    else:
                        assert not engine.journal.connection.execute("SELECT 1 FROM executions").fetchone()
                    close = bridge.resolve_pre_dispatch_crash
                else:
                    close = bridge.resolve_dispatch_crash
                if fault in ("resolve_storno", "resolve_veto", "resolve_hedge"):
                    from ..inspector.tests_bettracker_history import _cmd
                    with bridge.ledger.locked() as db:
                        rows = db.execute("SELECT id,op FROM tickets ORDER BY rowid").fetchall()
                    if fault == "resolve_hedge":
                        for i, (ticket, _) in enumerate(rows):
                            bridge.reconcile_ticket("LOSS" if i else "WIN", ticket_id=ticket,
                                at_us=int((T0+30)*1e6), evidence_ref=f"decision-{i}",
                                credit_ref=None if i else "win-credit", gross_cents=0 if i else 210)
                    for _, op in reversed(rows):
                        _cmd(bridge.ledger, "close", {}, op=op)
                close(engine.store, engine.journal, barrier.generation)
        else:
            case = lab.BrokerFinancial()
            stack.callback(case.doCleanups)
            case.setUp()
            case._socket_attempt(None if fault == "hedge" else fault, root=root, instrument=boundaries.instrument,
                                 admission_delay=0.25, arm_with_engine=True)


def _lines(root, name):
    path = root / name
    return path.read_text().splitlines() if path.exists() else []


class ProcessCrash(unittest.TestCase):
    def _trial(self, root, fault, target=0):
        (root / "trace").unlink(missing_ok=True)
        env = {k: os.environ[k] for k in ("PATH", "PYTHONPATH", "TMPDIR") if k in os.environ}
        env.update(HOME=str(root), PHASE_B_LIVE_EXECUTION="0")
        run = subprocess.run([sys.executable, "-B", "-m", __spec__.name, "_worker", str(root), fault, str(target)],
                             env=env, cwd=root, capture_output=True, timeout=30)
        self.assertEqual(run.returncode, _KILLED if target else 0, (fault, target, run.returncode))
        return _lines(root, "trace")

    def _verify(self, root, fault, *, resolving=None, completed=False):
        delivered = _lines(root, "provider")
        self.assertEqual(len(delivered), len(set(delivered)))
        expected = ["leg1", "storno"] if fault == "dispatch_stop" else ["leg1", "leg2", "storno"]
        self.assertEqual(delivered, expected[:len(delivered)])
        if "storno" in delivered:
            self.assertIn(fault, ("reject2", "dispatch_stop"))
        if resolving == "resolve_veto":
            self.assertEqual(delivered, ["leg1", "storno"])
        if resolving == "resolve_reservation":
            self.assertEqual(delivered, [])
        prior = None
        for now in (T0 + 60, T0 - 1):
            with ExitStack() as stack, _fixture_statuses():
                engine = _restart(root, stack, now)
                store, journal, bridge = engine.store, engine.journal, engine.ledger_bridge
                self.assertFalse(store.get_config().live_enabled)
                self.assertIsNone(store.get_config().active_attempt_id)
                consumed = store._conn.execute("SELECT count(*) FROM pilot_finance_v1_reservations").fetchone()[0]
                self.assertLessEqual(consumed, 1)
                if delivered:
                    self.assertEqual(consumed, 1)
                barriers = store.crash_barriers()
                if resolving:
                    self.assertEqual(len(barriers), 1)
                if consumed:
                    self.assertIn("one_shot_consumed", store.build_status()["enable_live_blockers"])
                    attempt = store._conn.execute("SELECT * FROM pilot_attempts").fetchone()
                    self.assertEqual(bool(barriers), attempt["anomaly_code"] == "crash_recovery_uncertain")
                if barriers:
                    self.assertEqual(len(barriers), 1)
                    if not resolving:
                        self.assertIsNone(barriers[0].resolved_at)
                    elif completed:
                        self.assertIsNotNone(barriers[0].resolved_at)
                    if store.get_config().halted:
                        store.update_config({"acknowledge_halt": True})
                    self.assertEqual(store.crash_barriers(), barriers)
                    self.assertEqual("crash_barrier_open" in store.build_status()["enable_live_blockers"],
                                     barriers[0].resolved_at is None)
                bound_overfill = False
                if journal.connection.execute("SELECT 1 FROM executions").fetchone():
                    journal.verify_execution_integrity(_EID)
                    sm = ExecutionStateMachine(journal, _EID)
                    self.assertNotIn(sm.state, (ExecutionState.LEG1_SUBMITTING, ExecutionState.LEG2_SUBMITTING,
                                                ExecutionState.STORNO_SUBMITTING))
                    deadline = sm.runtime.get("leg1_storno_deadline_at")
                    if deadline is not None:
                        self.assertLessEqual(deadline, T0 + 7)
                    if sm.state == ExecutionState.LEG2_REJECTED_STORNO_NEEDED:
                        self.assertFalse(sm.begin_storno("too-late", T0 - 1,
                            storno_activated=True, ticket_deadline_at=T0 + 300).external_submit_allowed)
                    for entry in journal.list_entries(_EID):
                        if entry.payload.get("outcome") == "external_overfill":
                            self.assertTrue(store.overfill_incidents())
                            bound_overfill = True
                for claim in store._conn.execute("SELECT * FROM pilot_submit_intents"):
                    if (claim["observed_cents"] or 0) > claim["cents"]:
                        self.assertTrue(any(i.intent_id == claim["intent_id"] and
                            i.accepted_cents == claim["observed_cents"] for i in store.overfill_incidents()))
                with bridge.ledger.locked() as db:
                    credits = db.execute("SELECT count(*) FROM events WHERE kind='credit'").fetchone()[0]
                    if resolving == "resolve_hedge":
                        self.assertEqual(delivered, ["leg1", "leg2"])
                        self.assertLessEqual(credits, 1)
                        if credits:
                            ref, = db.execute("SELECT json_extract(evidence,'$.reference') FROM events "
                                              "WHERE kind='credit'").fetchone()
                            self.assertEqual(ref, "win-credit")
                    else:
                        self.assertLessEqual(credits, int("storno" in delivered))
                        if credits:
                            self.assertEqual(sm.state, ExecutionState.STORNO_CONFIRMED)
                            self.assertTrue(sm.runtime["ledger_refund_confirmation"])
                            self.assertTrue(sm.runtime["cancellation_proof"])
                    booked = db.execute("SELECT coalesce(sum(open_cost),0) FROM entries").fetchone()[0]
                    accepted = db.execute("SELECT coalesce(sum(accepted_minor),0) FROM tickets").fetchone()[0]
                    settled = db.execute("SELECT coalesce(sum(settled_cost),0) FROM entries").fetchone()[0]
                    if resolving != "resolve_hedge":
                        self.assertEqual(settled, 100 * credits)
                    self.assertEqual(booked, accepted - settled)
                    if bound_overfill:
                        self.assertEqual(db.execute(
                            "SELECT count(*) FROM reviews r JOIN tickets t ON r.ticket=t.id "
                            "WHERE r.reason='recovery_required' AND t.accepted_minor=101"
                        ).fetchone()[0], 1)
                actual = sum(101 if fault.endswith("over" + leg[-1]) else 100
                             for leg in delivered if leg.startswith("leg") and fault != "reject" + leg[-1])
                self.assertLessEqual(accepted, actual)
                if bound_overfill:
                    self.assertEqual(accepted, actual)
                try:
                    _, upper = bridge.one_shot_risk(store)
                except PilotLedgerError as exc:
                    self.assertIn(exc.code, ("account_unverified", "exposure_unknown"))
                    if now < T0:
                        # Even the opening statement is in the future.
                        self.assertFalse(store.get_config().live_enabled)
                    else:
                        self.assertTrue(barriers or store.get_config().halted)
                else:
                    self.assertGreaterEqual(upper, actual - settled)
                state = (consumed, barriers, store.overfill_incidents(), accepted, credits)
                if prior is not None:
                    self.assertEqual(state, prior)
                prior = state
        self.assertEqual(_lines(root, "provider"), delivered)

    def _sweep(self, fault):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            trace = self._trial(root, fault)
            expected = ["leg1"] if fault.endswith("1") else ["leg1", "leg2"]
            if fault == "reject2":
                expected.append("storno")
            self.assertEqual(_lines(root, "provider"), expected)
            self.assertTrue({"journal", "state", *expected} <= {edge.split(":")[1] for edge in trace})
            if fault != "reject1":
                self.assertIn("after:bettracker.sqlite3", trace)
            self.assertEqual([s.replace("before:", "after:") for s in trace[::2]], trace[1::2])
            self._verify(root, fault)
        for index, edge in enumerate(trace, 1):
            with self.subTest(fault=fault, index=index, edge=edge), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                self.assertEqual(self._trial(root, fault, index), trace[:index])
                self._verify(root, fault)
        print(f"crash {fault}: {len(trace)} cuts", flush=True)

    def test_hedge(self):
        self._sweep("hedge")

    def test_refusal(self):
        self._sweep("reject1")

    def test_storno(self):
        self._sweep("reject2")

    def test_overfills(self):
        for fault in ("over1", "over2", "history_over1", "history_over2"):
            self._sweep(fault)

    def test_interrupted_recovery_and_ack(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            trace = self._trial(root, "reject2")
            for name in ("leg1", "leg2", "storno", "history_over1", "history_over2",
                         "resolve", "resolve_plan", "resolve_storno", "resolve_hedge",
                         "resolve_reservation", "resolve_veto"):
                with tempfile.TemporaryDirectory() as seed:
                    source = Path(seed)
                    fault = "reject2"
                    resolving = name if name.startswith("resolve") else None
                    if name.startswith("history") or resolving:
                        fault = {"resolve": "reject1", "resolve_plan": "reject1", "resolve_reservation": "reject1",
                                 "resolve_veto": "dispatch_stop",
                                 "resolve_storno": "reject2", "resolve_hedge": "hedge"}.get(name, name)
                        with tempfile.TemporaryDirectory() as baseline:
                            full = self._trial(Path(baseline), fault)
                        point = len(full) - full[::-1].index("after:journal")
                        if name == "resolve":
                            point = full.index("after:state", point) + 1
                        elif name in ("resolve_plan", "resolve_reservation"):
                            # The PLAN commit is the last journal write before the LEG1 intent.
                            prior = [n for n, edge in enumerate(full[:full.index("before:leg1")], 1)
                                     if edge == "after:journal"]
                            point = prior[-2] - int(name == "resolve_reservation")
                            self.assertEqual(full[point-1], "after:journal" if name == "resolve_plan" else "before:journal")
                        elif resolving:
                            # After both receipts and debits, immediately before finalize_attempt.
                            point = len(full) - 3
                            self.assertEqual(full[point-1], "before:state")
                    else:
                        point = trace.index("after:" + name) + 1
                    self._trial(source, fault, point)
                    (source / "broker.sock").unlink(missing_ok=True)
                    def restart(target):
                        with tempfile.TemporaryDirectory() as dest:
                            copy = Path(dest)
                            shutil.copytree(source, copy, dirs_exist_ok=True)
                            edges = self._trial(copy, resolving or "restart", target)
                            self._verify(copy, fault, resolving=resolving, completed=not target)
                            return edges
                    edges = restart(0)
                    if name in ("leg1", "leg2", "storno"):
                        self.assertIn("after:journal", edges)
                    if name.startswith("history"):
                        self.assertIn("after:bettracker.sqlite3", edges)
                    self.assertIn("after:state", edges)
                    for index in range(1, len(edges) + 1):
                        with self.subTest(name=name, index=index):
                            self.assertEqual(restart(index), edges[:index])
                    print(f"crash recovery {name}: {len(edges)} cuts", flush=True)


if __name__ == "__main__":
    if sys.argv[1:2] == ["_worker"]:
        _worker(Path(sys.argv[2]), sys.argv[3], int(sys.argv[4]))
    else:
        unittest.main()
