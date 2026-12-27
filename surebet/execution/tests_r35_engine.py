"""R35 engine-gate regressions: offline and deterministic.

Covers the R35 reliability contract:
- LIVE never honours allow_unverified_pilot (gate + engine, zero adapter calls).
- DRY-RUN-only driver_connection_lost handling: durable cooldown, atomic 3-strike
  HALT with the dedicated DRIVER_CONNECTION_LOST_REPEATED code, and per-leg
  settlement of the healthy leg only (cleared OR proved-retired slot in the same
  broker reply; dry-only pairs send the full pair, others a subset request).
- Dispatcher broker pre-check (busy/PSI), DRY-RUN match spacing and 30s cooldown.
- warm_sync halted payload field and the _trigger_halt pool ruling.
- pilot_halted broker code defers pre-submit without latching a new HALT.
"""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

from surebet.execution import pilot_exec_bridge as bridge
from .journal import ExecutionJournal
from .pilot_audit import PilotAuditStore
from .pilot_contracts import (
    NON_LIVE_BOOKMAKERS,
    PHASE_B_LIVE_EXECUTION_ENV,
    PILOT_LEG1_BOOKMAKER,
    PILOT_LEG2_BOOKMAKER,
    MockPilotAdapter,
    PilotAnomalyCode,
    PilotAttemptStatus,
    PilotSessionStatus,
    PilotUnavailableError,
    SessionHealthResult,
    compute_desired_warm,
)
from .pilot_engine import PilotEngine, PilotGate
from .pilot_exec_bridge import (
    DEFER_BROKER_ERROR_CODES,
    PilotArbDispatcher,
    PilotDeferError,
    UnixSocketBookmakerAdapter,
    UnixSocketExecAuditStore,
    UnixSocketExecClient,
)
from .pilot_store import PilotStore
from .tests_pilot_engine import T0, _make_opp, _setup_live_engine, _tmp_root
from .tests_r38_receipts import dispatch_row as _make_arb_opp

HARD_DRY_ENV = {PHASE_B_LIVE_EXECUTION_ENV: "0"}
DEDICATED_HALT_CODE = PilotAnomalyCode.DRIVER_CONNECTION_LOST_REPEATED.value


def _lost() -> PilotUnavailableError:
    return PilotUnavailableError("driver_connection_lost", "cdp:12ms")


def _dry_engine(tmp, clock, fa, na):
    engine, store, journal, _audit, _msgs, _ledger = _setup_live_engine(
        tmp, fortuna=fa, nike=na, now_ref=clock, arm_live=False, env=HARD_DRY_ENV
    )
    engine.update_config({"mode": "dry_run", "active_hours_enabled": False}, now_ts=clock[0])
    return engine, store, journal


def _ready_raw(price, ts):
    return {
        "status": "READY",
        "live_odds": str(price),
        "selection_open": True,
        "observed_at": ts,
        "stake_cents": 500,
        "anomaly_code": "none",
        "metadata": {},
    }


class _FakeExecClient:
    """Records clear_betslips_and_park calls; returns canned cleared/failed/warm_pool evidence."""

    def __init__(self, cleared, failed=(), browsers=None, pool_reason=""):
        self.calls = []
        self._cleared = list(cleared)
        self._failed = list(failed)
        self._browsers = dict(browsers or {})
        self._pool_reason = pool_reason

    def clear_betslips_and_park(self, *, attempt_id=None, bookmakers=None, park=True, **_kw):
        self.calls.append({
            "attempt_id": attempt_id,
            "bookmakers": list(bookmakers or []),
            "park": park,
        })
        return {
            "ok": True,
            "cleared": list(self._cleared),
            "failed": list(self._failed),
            "warm_pool": {"browsers": dict(self._browsers), "reason": self._pool_reason},
        }


class _FakeBrokerClient:
    """Protocol-level fake of UnixSocketExecClient for dry-only pair engine flows."""

    def __init__(self, *, lost_books, clear_reply, with_parallel=False, raw=None, error=None):
        self.raw, self.error = raw or {}, error  # Overrides for the leg that kept its connection.
        self.lost_books = {lost_books} if isinstance(lost_books, str) else set(lost_books)
        self.clear_reply = clear_reply
        self.clear_calls = []
        self.warm_sync_calls = []
        if not with_parallel:
            self.prepare_parallel = None

    def _price(self, payload):
        if isinstance(payload, dict):
            for key in ("expected_odds", "min_acceptable_odds"):
                if payload.get(key) is not None:
                    return payload[key]
            for val in payload.values():
                found = self._price(val)
                if found is not None:
                    return found
        return None

    def call(self, payload, timeout_sec=30.0):
        op = payload.get("op")
        if op == "prepare_leg":
            book = payload.get("bookmaker")
            if book in self.lost_books:
                return {
                    "ok": False,
                    "http_status": 503,
                    "error": "driver_connection_lost",
                    "detail": "Page.navigate:15000ms",
                }
            if self.error:
                return {"ok": False, "http_status": 500, "error": self.error, "detail": "x"}
            req = payload.get("request") or {}
            return {"ok": True, "result": {**_ready_raw(self._price(req) or "2.10", T0), **self.raw}}
        if op == "check_session_health":
            return {
                "ok": True,
                "health": {
                    "bookmaker": payload.get("bookmaker"),
                    "status": "logged_in",
                    "logged_in": True,
                    "checked_at": T0,
                    "balance_minor": 25000,
                },
            }
        if op == "health":
            return {
                "ok": True,
                "active_attempt_id": None,
                "active_bookmaker": "FortunaSK",
                "cpu_psi_avg10": 0.0,
                "mem_avail_gib": 16.0,
                "warm_pool": {"browsers": {}},
            }
        return {"ok": True}

    def prepare_parallel(self, attempt_id, payloads):
        errors = {}
        results = {}
        for book, payload in payloads.items():
            if book in self.lost_books:
                errors[book] = {
                    "error": "driver_connection_lost",
                    "detail": "Page.navigate:15000ms",
                    "http_status": 503,
                }
            elif self.error:
                errors[book] = {"error": self.error, "detail": "x", "http_status": 500}
            else:
                results[book] = {**_ready_raw(self._price(payload) or "2.10", T0), **self.raw}
        return {"ok": True, "errors": errors, "results": results}

    def clear_betslips_and_park(self, *, attempt_id=None, bookmakers=None, park=True, **_kw):
        self.clear_calls.append({
            "attempt_id": attempt_id,
            "bookmakers": list(bookmakers or []),
            "park": park,
        })
        return self.clear_reply

    def warm_sync(self, desired, **kw):
        self.warm_sync_calls.append({"desired": desired, **kw})
        return {"ok": True}

    def health(self, *, timeout_sec=2.5):
        return {
            "ok": True,
            "active_attempt_id": None,
            "active_bookmaker": "FortunaSK",
            "cpu_psi_avg10": 0.0,
            "warm_pool": {"browsers": {}},
        }

    def start_attempt(self, *a, **kw):
        return {"ok": True}

    def finish_attempt(self, *a, **kw):
        return {"ok": True}


def _dry_pair_engine(tmp, clock, client):
    store = PilotStore(Path(tmp) / "pilot_state.sqlite3", env=HARD_DRY_ENV, clock=lambda: clock[0])
    journal = ExecutionJournal(Path(tmp) / "pilot_journal.sqlite3")
    audit_store = UnixSocketExecAuditStore(client, audit_root=Path(tmp) / "audit")
    engine = PilotEngine(
        store, journal, audit_store, exec_client=client, env=HARD_DRY_ENV, clock=lambda: clock[0]
    )
    for bk in ("FortunaSK", "Tipos"):
        store.update_session_state(
            bk,
            SessionHealthResult(
                bookmaker=bk,
                status=PilotSessionStatus.LOGGED_IN,
                logged_in=True,
                checked_at=clock[0],
                balance_minor=25000,
            ),
        )
    engine.update_config({"mode": "dry_run", "active_hours_enabled": False}, now_ts=clock[0])
    return engine, store, journal


def _dry_only_opp(now_ts=T0, **kw):
    opp = _make_opp(book1="FortunaSK", book2="Tipos", now_ts=now_ts, **kw)
    legs = tuple(
        replace(
            lg,
            storno_verified=lg.bookmaker not in NON_LIVE_BOOKMAKERS,
            storno_activated=lg.bookmaker not in NON_LIVE_BOOKMAKERS,
        )
        for lg in opp.legs
    )
    return replace(opp, legs=legs)


def _clear_reply(cleared=(), failed=(), browsers=None, pool_reason=""):
    return {
        "ok": True,
        "cleared": list(cleared),
        "failed": list(failed),
        "warm_pool": {"browsers": dict(browsers or {}), "reason": pool_reason},
    }


class TestLiveOverrideForbidden(unittest.TestCase):
    """LIVE must never execute on unverified identity/settlement, option armed or not."""

    def test_live_gate_blocks_unverified_settlement_with_option_armed(self) -> None:
        opp = _make_opp(
            settlement="unverified", settlement_completed="unverified", settlement_status="unknown"
        )
        dec = PilotGate.evaluate(opp, allow_unverified_pilot=True, max_stake_eur=15, now_ts=T0)
        self.assertFalse(dec.allowed)
        self.assertIn("settlement_unverified", dec.blocks)
        self.assertFalse(dec.unverified_pilot_override)

    def test_live_gate_blocks_diagnostic_identity_with_option_armed(self) -> None:
        opp = _make_opp(identity_verified=False, identity_status="diagnostic")
        dec = PilotGate.evaluate(opp, allow_unverified_pilot=True, max_stake_eur=15, now_ts=T0)
        self.assertFalse(dec.allowed)
        self.assertIn("identity_unverified", dec.blocks)

    def test_dry_run_gate_still_allows_override(self) -> None:
        opp = _make_opp(
            settlement="unverified", settlement_completed="unverified", settlement_status="unknown"
        )
        dec = PilotGate.evaluate(
            opp, allow_unverified_pilot=True, max_stake_eur=15, dry_run=True, now_ts=T0
        )
        self.assertTrue(dec.allowed)
        self.assertTrue(dec.unverified_pilot_override)

    def test_live_engine_zero_adapter_calls_with_option_armed(self) -> None:
        with _tmp_root() as tmp:
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER)
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
            engine, store, journal, _a, _m, _l = _setup_live_engine(
                tmp, fortuna=fa, nike=na, allow_unverified=True, arm_live=True
            )
            try:
                opp = _make_opp(
                    settlement="unverified",
                    settlement_completed="unverified",
                    settlement_status="unknown",
                    identity_verified=False,
                    identity_status="diagnostic",
                )
                res = engine.execute_opportunity(opp, now_ts=T0)
                self.assertFalse(res.allowed)
                self.assertEqual(fa.prepare_calls + na.prepare_calls, [])
                self.assertEqual(fa.submit_calls + na.submit_calls, [])
                self.assertFalse(store.get_config().halted)
            finally:
                store.close()
                journal.close()


    def test_last_barrier_names_a_revoked_or_live_override(self) -> None:
        for live, reason in ((True, "unverified_override_live_forbidden"), (False, "unverified_override_revoked")):
            with self.subTest(live=live), _tmp_root() as tmp:
                fa, na = MockPilotAdapter(PILOT_LEG1_BOOKMAKER), MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
                engine, store, journal, _a, _m, _l = _setup_live_engine(
                    tmp, fortuna=fa, nike=na, allow_unverified=True, arm_live=live
                )
                if not live:
                    engine.update_config({"mode": "dry_run", "active_hours_enabled": False}, now_ts=T0)
                evaluate, prepare = PilotGate.evaluate, na.prepare_leg

                def overridden(*a, **kw):  # The gate itself no longer lets such a LIVE decision through.
                    return replace(evaluate(*a, **kw), unverified_pilot_override=True)

                def revoke(*a, **kw):
                    if not live:
                        store.update_config({"allow_unverified_pilot": False}, now_ts=T0)
                    return prepare(*a, **kw)

                try:
                    with patch.object(PilotGate, "evaluate", overridden), patch.object(na, "prepare_leg", revoke):
                        res = engine.execute_opportunity(_make_opp(), now_ts=T0)
                    self.assertEqual(res.status, PilotAttemptStatus.ABORTED)
                    self.assertIn(reason, res.reason)
                    self.assertEqual(fa.submit_calls + na.submit_calls, [])
                finally:
                    store.close()
                    journal.close()


class TestDriverConnectionLost(unittest.TestCase):
    """DRY-RUN-only transient driver loss: ABORTED + cooldown, 3-strike dedicated HALT."""

    def test_first_loss_aborts_without_halt_and_cooldown_blocks_next(self) -> None:
        with _tmp_root() as tmp:
            clock = [T0]
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER, prepare_exception=_lost())
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
            engine, store, journal = _dry_engine(tmp, clock, fa, na)
            try:
                res = engine.execute_opportunity(_make_opp(now_ts=T0), now_ts=T0)
                self.assertEqual(res.status, PilotAttemptStatus.ABORTED)
                self.assertFalse(res.halt_triggered)
                self.assertIn("driver_connection_lost", res.blocks)
                self.assertFalse(store.get_config().halted)
                self.assertGreater(
                    store.driver_connection_lost_cooldown_remaining(now_ts=T0), 0.0
                )
                before = len(store.list_attempts())
                res2 = engine.execute_opportunity(_make_opp(opp_id="opp-2", now_ts=T0), now_ts=T0)
                self.assertFalse(res2.allowed)
                self.assertIn("driver_connection_cooldown", res2.blocks)
                self.assertEqual(len(store.list_attempts()), before)
            finally:
                store.close()
                journal.close()

    def test_cooldown_starts_at_the_loss_not_at_the_attempt_start(self) -> None:
        with _tmp_root() as tmp:
            clock = [T0]
            fa, na = MockPilotAdapter(PILOT_LEG1_BOOKMAKER), MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
            engine, store, journal = _dry_engine(tmp, clock, fa, na)

            def slow(*_a, **_k):
                clock[0] = T0 + 40.0
                raise _lost()

            try:
                with patch.object(fa, "prepare_leg", slow):
                    engine.execute_opportunity(_make_opp(now_ts=T0), now_ts=T0)
                self.assertAlmostEqual(store.driver_connection_lost_cooldown_remaining(now_ts=T0 + 40.0), 60.0)
            finally:
                store.close()
                journal.close()

    def test_owner_stop_or_off_replaces_the_code_that_keeps_the_pool(self) -> None:
        for act in (lambda e: e.emergency_stop("STOP", now_ts=T0 + 1),
                    lambda e: e.update_config({"mode": "off"}, now_ts=T0 + 1)):
            with _tmp_root() as tmp:
                engine, store, journal = _dry_engine(
                    tmp, [T0], MockPilotAdapter(PILOT_LEG1_BOOKMAKER), MockPilotAdapter(PILOT_LEG2_BOOKMAKER))
                try:
                    store.latch_halt(code=DEDICATED_HALT_CODE, reason="r", now_ts=T0)
                    self.assertTrue(compute_desired_warm(store.build_status(now_ts=T0, env=HARD_DRY_ENV))[0])
                    act(engine)
                    status = store.build_status(now_ts=T0 + 1, env=HARD_DRY_ENV)
                    self.assertEqual(store.get_config().halted_code, "operator_emergency_stop")
                    self.assertEqual(compute_desired_warm(status), (False, "pilot_halted"))
                finally:
                    store.close()
                    journal.close()

    def test_third_loss_within_window_latches_dedicated_halt_durably(self) -> None:
        with _tmp_root() as tmp:
            clock = [T0]
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER, prepare_exception=_lost())
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
            engine, store, journal = _dry_engine(tmp, clock, fa, na)
            db_path = store.db_path
            try:
                for i in range(3):
                    res = engine.execute_opportunity(
                        _make_opp(opp_id=f"opp-{i}", now_ts=clock[0]), now_ts=clock[0]
                    )
                    if i < 2:
                        self.assertEqual(res.status, PilotAttemptStatus.ABORTED)
                        self.assertFalse(res.halt_triggered)
                        self.assertFalse(store.get_config().halted)
                        clock[0] += 61.0
                    else:
                        self.assertTrue(res.halt_triggered)
                        self.assertEqual(
                            res.anomaly_code, PilotAnomalyCode.DRIVER_CONNECTION_LOST_REPEATED
                        )
                cfg = store.get_config()
                self.assertTrue(cfg.halted)
                self.assertEqual(cfg.halted_code, DEDICATED_HALT_CODE)
            finally:
                store.close()
                journal.close()
            reopened = PilotStore(db_path, env=HARD_DRY_ENV, clock=lambda: clock[0])
            try:
                self.assertTrue(reopened.get_config().halted)
                self.assertEqual(reopened.get_config().halted_code, DEDICATED_HALT_CODE)
            finally:
                reopened.close()

    def test_driver_loss_in_live_halts_with_zero_submits(self) -> None:
        with _tmp_root() as tmp:
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER, prepare_exception=_lost())
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
            engine, store, journal, _a, _m, _l = _setup_live_engine(
                tmp, fortuna=fa, nike=na, arm_live=True
            )
            try:
                res = engine.execute_opportunity(_make_opp(now_ts=T0), now_ts=T0)
                self.assertTrue(res.halt_triggered)
                self.assertEqual(fa.submit_calls + na.submit_calls, [])
                cfg = store.get_config()
                self.assertTrue(cfg.halted)
                self.assertNotEqual(cfg.halted_code, DEDICATED_HALT_CODE)
            finally:
                store.close()
                journal.close()

    def test_record_failure_falls_through_to_halt(self) -> None:
        with _tmp_root() as tmp:
            clock = [T0]
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER, prepare_exception=_lost())
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
            engine, store, journal = _dry_engine(tmp, clock, fa, na)
            try:
                with patch.object(
                    store, "record_driver_connection_lost", side_effect=OSError("disk full")
                ):
                    res = engine.execute_opportunity(_make_opp(now_ts=T0), now_ts=T0)
                self.assertTrue(res.halt_triggered)
                self.assertTrue(store.get_config().halted)
            finally:
                store.close()
                journal.close()

    def test_leg1_broken_clears_only_healthy_leg2(self) -> None:
        with _tmp_root() as tmp:
            clock = [T0]
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER, prepare_exception=_lost())
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
            engine, store, journal = _dry_engine(tmp, clock, fa, na)
            fake = _FakeExecClient(cleared=[PILOT_LEG2_BOOKMAKER])
            engine._exec_client = fake
            try:
                res = engine.execute_opportunity(_make_opp(now_ts=T0), now_ts=T0)
                self.assertEqual(res.status, PilotAttemptStatus.ABORTED)
                self.assertFalse(res.halt_triggered)
                self.assertEqual(len(fake.calls), 1)
                self.assertEqual(fake.calls[0]["bookmakers"], [PILOT_LEG2_BOOKMAKER])
            finally:
                store.close()
                journal.close()

    def test_leg2_broken_clears_only_healthy_leg1(self) -> None:
        with _tmp_root() as tmp:
            clock = [T0]
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER)
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER, prepare_exception=_lost())
            engine, store, journal = _dry_engine(tmp, clock, fa, na)
            fake = _FakeExecClient(cleared=[PILOT_LEG1_BOOKMAKER])
            engine._exec_client = fake
            try:
                res = engine.execute_opportunity(_make_opp(now_ts=T0), now_ts=T0)
                self.assertEqual(res.status, PilotAttemptStatus.ABORTED)
                self.assertFalse(res.halt_triggered)
                self.assertEqual(len(fake.calls), 1)
                self.assertEqual(fake.calls[0]["bookmakers"], [PILOT_LEG1_BOOKMAKER])
            finally:
                store.close()
                journal.close()

    def test_both_legs_broken_no_clear_call(self) -> None:
        with _tmp_root() as tmp:
            clock = [T0]
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER, prepare_exception=_lost())
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER, prepare_exception=_lost())
            engine, store, journal = _dry_engine(tmp, clock, fa, na)
            fake = _FakeExecClient(cleared=[])
            engine._exec_client = fake
            try:
                res = engine.execute_opportunity(_make_opp(now_ts=T0), now_ts=T0)
                self.assertEqual(res.status, PilotAttemptStatus.ABORTED)
                self.assertFalse(res.halt_triggered)
                self.assertEqual(fake.calls, [])
            finally:
                store.close()
                journal.close()

    def test_unverified_healthy_clear_escalates_to_halt(self) -> None:
        with _tmp_root() as tmp:
            clock = [T0]
            fa = MockPilotAdapter(PILOT_LEG1_BOOKMAKER, prepare_exception=_lost())
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
            engine, store, journal = _dry_engine(tmp, clock, fa, na)
            fake = _FakeExecClient(
                cleared=[],
                failed=[PILOT_LEG2_BOOKMAKER],
                browsers={PILOT_LEG2_BOOKMAKER: {"state": "ready", "last_error": ""}},
            )
            engine._exec_client = fake
            try:
                res = engine.execute_opportunity(_make_opp(now_ts=T0), now_ts=T0)
                self.assertTrue(res.halt_triggered)
                self.assertTrue(store.get_config().halted)
                self.assertEqual(len(fake.calls), 1)
                self.assertEqual(fake.calls[0]["bookmakers"], [PILOT_LEG2_BOOKMAKER])
            finally:
                store.close()
                journal.close()


class TestDryOnlyPairDriverLoss(unittest.TestCase):
    """FortunaSK x Tipos (dry-only): full-pair clear request, reply-judged settlement."""

    def _run(self, client, opp=None):
        tmp_cm = _tmp_root()
        tmp = tmp_cm.__enter__()
        self.addCleanup(tmp_cm.__exit__, None, None, None)
        clock = [T0]
        engine, store, journal = _dry_pair_engine(tmp, clock, client)
        self.addCleanup(journal.close)
        self.addCleanup(store.close)
        return engine.execute_opportunity(opp or _dry_only_opp(), now_ts=T0), store

    def test_tipos_lost_full_pair_request_aborted(self) -> None:
        client = _FakeBrokerClient(
            lost_books="Tipos", clear_reply=_clear_reply(cleared=["FortunaSK"])
        )
        res, store = self._run(client)
        self.assertEqual(res.status, PilotAttemptStatus.ABORTED)
        self.assertFalse(res.halt_triggered)
        self.assertFalse(store.get_config().halted)
        self.assertEqual(len(client.clear_calls), 1)
        self.assertEqual(client.clear_calls[0]["bookmakers"], ["FortunaSK", "Tipos"])

    def test_fortuna_lost_full_pair_request_aborted(self) -> None:
        client = _FakeBrokerClient(
            lost_books="FortunaSK", clear_reply=_clear_reply(cleared=["Tipos"])
        )
        res, store = self._run(client)
        self.assertEqual(res.status, PilotAttemptStatus.ABORTED)
        self.assertFalse(res.halt_triggered)
        self.assertFalse(store.get_config().halted)
        self.assertEqual(client.clear_calls[0]["bookmakers"], ["FortunaSK", "Tipos"])

    def test_healthy_failed_but_slot_retired_aborts(self) -> None:
        client = _FakeBrokerClient(
            lost_books="Tipos",
            clear_reply=_clear_reply(
                failed=["FortunaSK"],
                browsers={"FortunaSK": {"state": "error", "last_error": "cdp_broken"}},
            ),
        )
        res, store = self._run(client)
        self.assertEqual(res.status, PilotAttemptStatus.ABORTED)
        self.assertFalse(res.halt_triggered)
        self.assertFalse(store.get_config().halted)

    def test_healthy_failed_slot_still_ready_halts(self) -> None:
        client = _FakeBrokerClient(
            lost_books="Tipos",
            clear_reply=_clear_reply(
                failed=["FortunaSK"],
                browsers={"FortunaSK": {"state": "ready", "last_error": ""}},
            ),
        )
        res, store = self._run(client)
        self.assertTrue(res.halt_triggered)
        self.assertTrue(store.get_config().halted)

    def test_healthy_failed_unconfirmed_close_halts(self) -> None:
        client = _FakeBrokerClient(
            lost_books="Tipos",
            clear_reply=_clear_reply(
                failed=["FortunaSK"],
                browsers={
                    "FortunaSK": {"state": "error", "last_error": "browser_close_unconfirmed"}
                },
            ),
        )
        res, store = self._run(client)
        self.assertTrue(res.halt_triggered)
        self.assertTrue(store.get_config().halted)

    def test_lost_connection_never_hides_the_other_legs_halt(self) -> None:
        gate = {"status": "REJECTED", "selection_open": False, "reason": "captcha",
                "anomaly_code": PilotAnomalyCode.CHALLENGE_2FA_CAPTCHA.value}
        for parallel in (False, True):
            for lost, other in (("FortunaSK", "Tipos"), ("Tipos", "FortunaSK")):
                for extra, code in (({"raw": gate}, PilotAnomalyCode.CHALLENGE_2FA_CAPTCHA.value),
                                    ({"error": "prepare_failed"}, PilotAnomalyCode.UNHANDLED_EXCEPTION.value)):
                    with self.subTest(parallel=parallel, lost=lost, code=code):
                        res, store = self._run(_FakeBrokerClient(
                            lost_books=lost, clear_reply=_clear_reply(cleared=[other]), with_parallel=parallel, **extra))
                        cfg = store.get_config()
                        self.assertTrue(res.halt_triggered)
                        self.assertEqual((cfg.halted, str(getattr(cfg.halted_code, "value", cfg.halted_code))), (True, code))

    def test_both_lost_aborts_without_clear(self) -> None:
        client = _FakeBrokerClient(lost_books=("FortunaSK", "Tipos"), clear_reply=_clear_reply())
        res, store = self._run(client)
        self.assertEqual(res.status, PilotAttemptStatus.ABORTED)
        self.assertFalse(res.halt_triggered)
        self.assertEqual(client.clear_calls, [])

    def test_prepare_parallel_errors_path_full_pair_request(self) -> None:
        client = _FakeBrokerClient(
            lost_books="Tipos",
            clear_reply=_clear_reply(cleared=["FortunaSK"]),
            with_parallel=True,
        )
        res, store = self._run(client)
        self.assertEqual(res.status, PilotAttemptStatus.ABORTED)
        self.assertFalse(res.halt_triggered)
        self.assertFalse(store.get_config().halted)
        self.assertEqual(len(client.clear_calls), 1)
        self.assertEqual(client.clear_calls[0]["bookmakers"], ["FortunaSK", "Tipos"])


class TestRealBrokerClearReply(unittest.TestCase):
    """Validates the settlement judgment inputs against a REAL exec-broker handler."""

    def test_dry_only_pair_loss_and_full_pair_clear_reply_shape(self) -> None:
        from .tests_pilot_exit import A, _handler, _pool, driver

        park = Mock(return_value="about:blank")
        adapters = {}
        drivers = {}
        for book in ("FortunaSK", "Tipos"):
            client = Mock()
            client.is_broken = False
            drv = Mock(url="about:blank", park_blank=park)
            drv._client = client
            adapters[book] = Mock()
            adapters[book]._driver = drv
            drivers[book] = drv
        adapters["Tipos"].prepare_leg.side_effect = driver.CdpCommandTimeoutError(
            "Active CDP command timed out", method="Page.navigate", elapsed_ms=15000
        )
        from .pilot_contracts import PilotPrepareResult, PrepareStatus

        adapters["FortunaSK"].prepare_leg.return_value = PilotPrepareResult(
            status=PrepareStatus.READY,
            bookmaker="FortunaSK",
            observed_at=T0,
            live_odds=Decimal("2.10"),
            selection_open=True,
            prepare_token="tok-f",
            metadata={},
            reason="ready",
        )

        def launch(bookmaker=None, *a, **kw):
            book = bookmaker or "FortunaSK"
            return {"adapter": adapters[book], "driver": drivers[book]}

        pool = _pool(launch)
        pool.warm_sync(True, blocking=True)
        handler = _handler(pool)
        started = handler.handle(
            {"op": "start_attempt", "attempt_id": A, "dry_run": True, "pair": ["FortunaSK", "Tipos"]}
        )
        self.assertTrue(started["ok"], started)
        leg_req = {
            "match_url": "https://example.com/match",
            "market": "1X2",
            "selection": "home",
            "stake_eur": 5,
            "min_acceptable_odds": "2.0",
            "expected_odds": "2.10",
        }
        prepped = handler.handle({
            "op": "prepare_parallel",
            "attempt_id": A,
            "legs": {"FortunaSK": dict(leg_req), "Tipos": dict(leg_req)},
        })
        self.assertTrue(prepped["ok"], prepped)
        lost = prepped["errors"]["Tipos"]
        self.assertEqual(lost["error"], "driver_connection_lost")
        self.assertIn("FortunaSK", prepped["results"])
        slot = pool.warm_status()["browsers"]["Tipos"]
        self.assertEqual((slot["state"], slot["last_error"]), ("error", "cdp_broken"))
        reply = handler.handle({
            "op": "clear_betslips_and_park",
            "attempt_id": A,
            "bookmakers": ["FortunaSK", "Tipos"],
            "park": True,
        })
        self.assertTrue(reply["ok"], reply)
        self.assertNotIn("Tipos", reply["cleared"])
        self.assertNotIn("Tipos", reply["failed"])
        self.assertIn("warm_pool", reply)
        self.assertEqual(reply["warm_pool"]["browsers"]["Tipos"]["state"], "error")
        handler.handle({"op": "finish_attempt", "attempt_id": A, "summary": {}})


class TestReserveRejection(unittest.TestCase):
    def test_reserve_rejection_returns_empty_ids_and_no_row(self) -> None:
        with _tmp_root() as tmp:
            clock = [T0]
            client = _FakeBrokerClient(lost_books="Tipos", clear_reply=_clear_reply())
            store = PilotStore(Path(tmp) / "p.sqlite3", env=HARD_DRY_ENV, clock=lambda: clock[0])
            journal = ExecutionJournal(Path(tmp) / "j.sqlite3")
            audit = UnixSocketExecAuditStore(client, audit_root=Path(tmp) / "audit")
            engine = PilotEngine(
                store, journal, audit, exec_client=client, env=HARD_DRY_ENV, clock=lambda: clock[0]
            )
            try:
                engine.update_config({"mode": "dry_run", "active_hours_enabled": False}, now_ts=T0)
                res = engine.execute_opportunity(_dry_only_opp(), now_ts=T0)
                self.assertEqual(res.blocks, ("session_not_logged_in",))
                self.assertEqual(res.attempt_id, "")
                self.assertEqual(res.execution_id, "")
                self.assertEqual(len(store.list_attempts()), 0)
            finally:
                store.close()
                journal.close()


class TestDriverLossStore(unittest.TestCase):
    def test_atomic_threshold_latch_window_and_cooldown(self) -> None:
        with _tmp_root() as tmp:
            store = PilotStore(Path(tmp) / "s.sqlite3", env=HARD_DRY_ENV, clock=lambda: T0)
            try:
                c1 = store.record_driver_connection_lost(
                    attempt_id="a1", detail="x", now_ts=T0, halt_code=DEDICATED_HALT_CODE
                )
                self.assertEqual(c1, 1)
                self.assertFalse(store.get_config().halted)
                self.assertGreater(
                    store.driver_connection_lost_cooldown_remaining(now_ts=T0), 0.0
                )
                c2 = store.record_driver_connection_lost(
                    attempt_id="a2", now_ts=T0 + 10, halt_code=DEDICATED_HALT_CODE
                )
                self.assertEqual(c2, 2)
                self.assertFalse(store.get_config().halted)
                c3 = store.record_driver_connection_lost(
                    attempt_id="a3", now_ts=T0 + 20, halt_code=DEDICATED_HALT_CODE
                )
                self.assertEqual(c3, 3)
                cfg = store.get_config()
                self.assertTrue(cfg.halted)
                self.assertEqual(cfg.halted_code, DEDICATED_HALT_CODE)
                c4 = store.record_driver_connection_lost(attempt_id="a4", now_ts=T0 + 3700)
                self.assertEqual(c4, 1)
            finally:
                store.close()

    def test_latch_preserves_existing_halt_code(self) -> None:
        with _tmp_root() as tmp:
            store = PilotStore(Path(tmp) / "s.sqlite3", env=HARD_DRY_ENV, clock=lambda: T0)
            try:
                store.latch_halt(code="operator_emergency_stop", reason="stop", now_ts=T0)
                for i in range(3):
                    store.record_driver_connection_lost(
                        attempt_id=f"a{i}", now_ts=T0 + i, halt_code=DEDICATED_HALT_CODE
                    )
                self.assertEqual(store.get_config().halted_code, "operator_emergency_stop")
            finally:
                store.close()


class TestDispatcherGuards(unittest.TestCase):
    def setUp(self) -> None:
        self.now = [1797418800.0]
        # A bare Mock would fabricate an indeterminate keeper veto before the broker probe.
        self.engine = Mock(session_keeper=None)
        self.engine.get_status.return_value = {
            "mode": "dry_run",
            "active_hours": {"enabled": True, "in_window": True},
        }

    def _dispatcher(self, **kw) -> PilotArbDispatcher:
        kw.setdefault("attempt_cooldown_sec", 0.0)
        kw.setdefault("skip_dedup_sec", 0.0)
        return PilotArbDispatcher(self.engine, clock=lambda: self.now[0], **kw)

    def test_busy_broker_defers_without_attempt_and_next_batch_takes_current(self) -> None:
        disp = self._dispatcher()
        self.engine.broker_dispatch_block_reason = Mock(return_value="single_flight_busy")
        vanished = _make_arb_opp(self.now[0])
        res = disp.process_batch([vanished], now_ts=self.now[0])
        self.assertIsNone(res)
        self.engine.execute_opportunity.assert_not_called()
        self.assertEqual(disp._last_dry_opp_attempted, {})
        self.assertEqual(disp._last_dry_match_attempted, {})
        self.assertEqual(disp._last_attempt_finished_ts, 0.0)
        self.engine.broker_dispatch_block_reason = Mock(return_value=None)
        current = _make_arb_opp(self.now[0] + 1.0)
        current["key"] = "football|alpha|beta|totals_2.5"
        current["event"]["home"] = "Alpha"
        current["event"]["away"] = "Beta"
        res2 = disp.process_batch([current], now_ts=self.now[0] + 1.0)
        self.assertIsNotNone(res2)
        self.assertEqual(self.engine.execute_opportunity.call_count, 1)

    def test_psi_guard_defers_without_attempt(self) -> None:
        disp = self._dispatcher()
        self.engine.broker_dispatch_block_reason = Mock(return_value="cpu_psi_guard")
        res = disp.process_batch([_make_arb_opp(self.now[0])], now_ts=self.now[0])
        self.assertIsNone(res)
        self.engine.broker_dispatch_block_reason.assert_called_once_with()
        self.engine.execute_opportunity.assert_not_called()

    def test_non_string_probe_result_is_ignored(self) -> None:
        disp = self._dispatcher()
        res = disp.process_batch([_make_arb_opp(self.now[0])], now_ts=self.now[0])
        self.assertIsNotNone(res)
        self.assertEqual(self.engine.execute_opportunity.call_count, 1)

    def test_match_spacing_skips_same_match(self) -> None:
        disp = self._dispatcher(dry_run_match_spacing_sec=120.0)
        done = SimpleNamespace(
            allowed=True,
            mode="DRY_RUN",
            attempt_id="a1",
            status=SimpleNamespace(value="DRY_RUN_COMPLETE"),
            reason="r",
            blocks=(),
        )
        self.engine.execute_opportunity.return_value = done
        t = self.now[0]
        res1 = disp.process_batch([_make_arb_opp(t)], now_ts=t)
        self.assertIs(res1, done)
        res2 = disp.process_batch([_make_arb_opp(t + 10.0)], now_ts=t + 10.0)
        self.assertIsNone(res2)
        self.assertEqual(self.engine.execute_opportunity.call_count, 1)
        codes = [
            c.kwargs.get("reason_code") for c in self.engine.record_skip.call_args_list
        ]
        self.assertIn("dry_run_match_cooldown", codes)

    def test_reserve_rejection_starts_no_cooldown_gap(self) -> None:
        disp = self._dispatcher()
        rejected = SimpleNamespace(
            allowed=False,
            mode="DRY_RUN",
            attempt_id="",
            status=SimpleNamespace(value="ABORTED"),
            reason="r",
            blocks=("daily_cap_reached",),
        )
        self.engine.execute_opportunity.return_value = rejected
        res = disp.process_batch([_make_arb_opp(self.now[0])], now_ts=self.now[0])
        self.assertIs(res, rejected)
        self.assertEqual(disp._last_attempt_finished_ts, 0.0)
        self.assertEqual(disp._last_dry_match_attempted, {})
        self.engine.execute_opportunity.return_value = SimpleNamespace(
            allowed=True,
            mode="DRY_RUN",
            attempt_id="a2",
            status=SimpleNamespace(value="DRY_RUN_COMPLETE"),
            reason="r",
            blocks=(),
        )
        res2 = disp.process_batch([_make_arb_opp(self.now[0] + 1.0)], now_ts=self.now[0] + 1.0)
        self.assertIsNotNone(res2)
        self.assertEqual(self.engine.execute_opportunity.call_count, 2)

    def test_reserved_abort_marks_match_spacing(self) -> None:
        disp = self._dispatcher()
        aborted = SimpleNamespace(
            allowed=False,
            mode="DRY_RUN",
            attempt_id="a1",
            status=SimpleNamespace(value="ABORTED"),
            reason="r",
            blocks=("x",),
        )
        self.engine.execute_opportunity.return_value = aborted
        t = self.now[0]
        res1 = disp.process_batch([_make_arb_opp(t)], now_ts=t)
        self.assertIsNone(res1)
        self.assertEqual(disp._last_attempt_finished_ts, t)
        res2 = disp.process_batch([_make_arb_opp(t + 5.0)], now_ts=t + 5.0)
        self.assertIsNone(res2)
        self.assertEqual(self.engine.execute_opportunity.call_count, 1)
        codes = [c.kwargs.get("reason_code") for c in self.engine.record_skip.call_args_list]
        self.assertIn("dry_run_match_cooldown", codes)
        res3 = disp.process_batch([_make_arb_opp(t + 121.0)], now_ts=t + 121.0)
        self.assertIsNone(res3)
        self.assertEqual(self.engine.execute_opportunity.call_count, 2)

    def test_dry_run_cooldown_30s_after_aborted_attempt(self) -> None:
        disp = self._dispatcher(attempt_cooldown_sec=30.0)
        aborted = SimpleNamespace(
            allowed=False,
            mode="DRY_RUN",
            attempt_id="a1",
            status=SimpleNamespace(value="ABORTED"),
            reason="r",
            blocks=("x",),
        )
        self.engine.execute_opportunity.return_value = aborted
        t = self.now[0]
        disp.process_batch([_make_arb_opp(t)], now_ts=t)
        self.assertEqual(self.engine.execute_opportunity.call_count, 1)
        other = _make_arb_opp(t + 10.0)
        other["key"] = "football|alpha|beta|totals_2.5"
        other["event"]["home"] = "Alpha"
        other["event"]["away"] = "Beta"
        res2 = disp.process_batch([other], now_ts=t + 10.0)
        self.assertIsNone(res2)
        self.assertEqual(self.engine.execute_opportunity.call_count, 1)


class TestWarmSyncHalted(unittest.TestCase):
    def test_halted_payload_field(self) -> None:
        sock = MagicMock()
        sock.__enter__.return_value = sock
        sock.recv.side_effect = [b'{"ok":true}\n']
        with patch.object(bridge.socket, "socket", return_value=sock):
            client = UnixSocketExecClient("unused.sock")
            client.warm_sync(True, reason="r", halted=True, halted_read_at=12.5)
            payload = json.loads(sock.sendall.call_args[0][0].decode().strip())
            self.assertEqual((payload["halted"], payload["halted_read_at"]), (True, 12.5))
            sock.reset_mock()
            sock.recv.side_effect = [b'{"ok":true}\n']
            client.warm_sync(False, reason="r2")
            payload2 = json.loads(sock.sendall.call_args[0][0].decode().strip())
            self.assertNotIn("halted", payload2)

    def test_sync_warm_pool_sends_real_halt_state(self) -> None:
        with _tmp_root() as tmp:
            engine, store, journal, _a, _m, _l = _setup_live_engine(
                tmp, arm_live=False, env=HARD_DRY_ENV
            )
            calls = []

            def fake_warm_sync(desired, **kw):
                calls.append({"desired": desired, **kw})
                return {"ok": True}

            engine._exec_client = SimpleNamespace(warm_sync=fake_warm_sync)
            try:
                engine.sync_warm_pool(now_ts=T0)
                self.assertEqual(len(calls), 1)
                self.assertIs(calls[0]["halted"], False)
                store.latch_halt(code="operator_emergency_stop", reason="x", now_ts=T0)
                engine.sync_warm_pool(now_ts=T0)
                self.assertEqual(len(calls), 2)
                self.assertIs(calls[1]["halted"], True)
            finally:
                store.close()
                journal.close()

    def test_trigger_halt_pool_ruling(self) -> None:
        with _tmp_root() as tmp:
            engine, store, journal, _a, _m, _l = _setup_live_engine(
                tmp, arm_live=False, env=HARD_DRY_ENV
            )
            try:
                with patch.object(engine, "_trigger_warm_sync_async") as sync:
                    engine._trigger_halt(
                        code=PilotAnomalyCode.UNHANDLED_EXCEPTION, reason="boom", now_ts=T0
                    )
                    self.assertEqual(sync.call_count, 1)
                    self.assertIs(sync.call_args.args[0], False)
                    self.assertIs(sync.call_args.kwargs["halted"], True)
                with (
                    patch.object(engine, "_trigger_warm_sync_async") as sync,
                    patch(
                        "surebet.execution.pilot_engine.compute_desired_warm",
                        return_value=(True, "halted_session_checks"),
                    ),
                ):
                    engine._trigger_halt(
                        code=PilotAnomalyCode.DRIVER_CONNECTION_LOST_REPEATED,
                        reason="rep",
                        now_ts=T0,
                    )
                    self.assertEqual(sync.call_count, 1)
                    self.assertIs(sync.call_args.args[0], True)
                    self.assertIs(sync.call_args.kwargs["halted"], True)
            finally:
                store.close()
                journal.close()


class TestPilotHaltedDefer(unittest.TestCase):
    def test_bridge_defer_gating(self) -> None:
        self.assertIn("pilot_halted", DEFER_BROKER_ERROR_CODES)
        adapter = UnixSocketBookmakerAdapter(PILOT_LEG1_BOOKMAKER, object())
        with self.assertRaises(PilotDeferError) as ctx:
            adapter._raise_if_broker_error(
                {"ok": False, "error": "pilot_halted", "detail": "halted"}, defer_allowed=True
            )
        self.assertEqual(ctx.exception.code, "pilot_halted")
        with self.assertRaises(PilotUnavailableError):
            adapter._raise_if_broker_error(
                {"ok": False, "error": "pilot_halted", "detail": "halted"}, defer_allowed=False
            )

    def test_engine_defers_pre_submit_without_new_halt(self) -> None:
        with _tmp_root() as tmp:
            clock = [T0]
            fa = MockPilotAdapter(
                PILOT_LEG1_BOOKMAKER,
                prepare_exception=PilotDeferError("pilot_halted", "broker halted"),
            )
            na = MockPilotAdapter(PILOT_LEG2_BOOKMAKER)
            engine, store, journal = _dry_engine(tmp, clock, fa, na)
            try:
                res = engine.execute_opportunity(_make_opp(now_ts=T0), now_ts=T0)
                self.assertEqual(res.status, PilotAttemptStatus.ABORTED)
                self.assertFalse(res.halt_triggered)
                self.assertFalse(store.get_config().halted)
            finally:
                store.close()
                journal.close()


class _FakeHealthClient:
    def __init__(self, halted):
        self.halted = halted
        self.warm_sync_calls = []

    def health(self, *, timeout_sec=2.5):
        return {
            "ok": True,
            "halted": self.halted,
            "active_attempt_id": None,
            "active_bookmaker": "FortunaSK",
            "cpu_psi_avg10": 0.0,
            "warm_pool": {"browsers": {}},
        }

    def warm_sync(self, desired, **kw):
        self.warm_sync_calls.append({"desired": desired, **kw})
        return {"ok": True}


class TestBrokerHaltGate(unittest.TestCase):
    def _engine(self, tmp):
        engine, store, journal, _a, _m, _l = _setup_live_engine(tmp, arm_live=False, env=HARD_DRY_ENV)
        engine.update_config({"mode": "dry_run", "active_hours_enabled": False}, now_ts=T0)
        self.addCleanup(journal.close)
        self.addCleanup(store.close)
        return engine, store

    def test_broker_locked_store_cleared_pushes_unlock_then_dispatches(self):
        with _tmp_root() as tmp:
            engine, store = self._engine(tmp)
            fake = _FakeHealthClient(halted=True)
            engine._exec_client = fake
            reason = engine.broker_dispatch_block_reason()
            self.assertEqual(reason, "pilot_halted")
            self.assertEqual(len(fake.warm_sync_calls), 1)
            self.assertIs(fake.warm_sync_calls[0]["halted"], False)
            disp = PilotArbDispatcher(engine, attempt_cooldown_sec=0.0, skip_dedup_sec=0.0, clock=lambda: T0)
            res = disp.process_batch([_make_arb_opp(T0)], now_ts=T0)
            self.assertIsNone(res)
            self.assertEqual(len(store.list_attempts()), 0)
            fake.halted = False
            res2 = disp.process_batch([_make_arb_opp(T0)], now_ts=T0)
            self.assertIsNotNone(res2)
            self.assertEqual(len(store.list_attempts()), 1)

    def test_broker_locked_store_halted_stays_locked(self):
        with _tmp_root() as tmp:
            engine, store = self._engine(tmp)
            store.latch_halt(code="operator_emergency_stop", reason="x", now_ts=T0)
            fake = _FakeHealthClient(halted=True)
            engine._exec_client = fake
            reason = engine.broker_dispatch_block_reason()
            self.assertEqual(reason, "pilot_halted")
            self.assertEqual(fake.warm_sync_calls, [])
            disp = PilotArbDispatcher(engine, attempt_cooldown_sec=0.0, skip_dedup_sec=0.0, clock=lambda: T0)
            res = disp.process_batch([_make_arb_opp(T0)], now_ts=T0)
            self.assertIsNone(res)
            self.assertEqual(len(store.list_attempts()), 0)
            self.assertEqual(fake.warm_sync_calls, [])

    def test_sync_computed_before_halt_cannot_unlock_broker(self):
        import time

        with _tmp_root() as tmp:
            engine, store = self._engine(tmp)
            fake = _FakeHealthClient(halted=False)
            engine._exec_client = fake
            store.latch_halt(code="operator_emergency_stop", reason="x", now_ts=T0)
            engine._trigger_warm_sync_async(False, "r", halted=False)
            deadline = time.monotonic() + 2.0
            while not fake.warm_sync_calls and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(len(fake.warm_sync_calls), 1)
            self.assertIs(fake.warm_sync_calls[0]["halted"], True)

    def test_sync_wanted_before_a_halt_arrives_as_a_close(self):
        import threading

        with _tmp_root() as tmp:
            engine, store = self._engine(tmp)
            sent = []
            engine._exec_client = SimpleNamespace(warm_sync=lambda desired, **kw: sent.append((desired, kw["halted"])))
            store.latch_halt(code="uncertain", reason="x", now_ts=T0)
            engine._trigger_warm_sync_async(True, "mode_dry_run", halted=False)
            for thread in threading.enumerate():
                if thread.name == "pilot-warm-sync":
                    thread.join(2.0)
            self.assertEqual(sent, [(False, True)])

    def test_unreadable_state_closes_and_locks_the_broker(self):
        import threading

        for broken in ("get_config", "build_status"):
            with self.subTest(broken=broken), _tmp_root() as tmp:
                engine, store = self._engine(tmp)
                sent = []
                engine._exec_client = SimpleNamespace(warm_sync=lambda desired, **kw: sent.append((desired, kw["halted"])))
                with patch.object(store, broken, side_effect=RuntimeError("disk I/O error")):
                    engine._trigger_warm_sync_async(True, "mode_dry_run", halted=False)
                    for thread in threading.enumerate():
                        if thread.name == "pilot-warm-sync":
                            thread.join(2.0)
                self.assertEqual(sent, [(False, True)])


if __name__ == "__main__":
    unittest.main()
