"""Focused stdlib-compatible tests for R27 7-bookmaker PilotSessionKeeper."""
from __future__ import annotations

import threading
import unittest
from typing import Any

from surebet.execution.pilot_contracts import (
    PILOT_BOOKMAKERS,
    PILOT_BOOKMAKERS_SET,
    PILOT_RELOGIN_COOLDOWN_SEC,
    SESSION_BOOKMAKERS,
    PilotSessionStatus,
    PilotValidationError,
    SessionHealthResult,
)
from surebet.execution.pilot_session_keeper import MIN_PERIODIC_STAGGER_SEC, PilotSessionKeeper
from surebet.execution.pilot_store import PilotStore

NON_LIVE_BOOKS = tuple(bm for bm in SESSION_BOOKMAKERS if bm not in PILOT_BOOKMAKERS_SET)
NOW = 1765950000.0


class _FakeTelegram:
    def __init__(self) -> None:
        self.alerts: list[dict[str, Any]] = []

    def notify_session_vnc_required(self, **kwargs: Any) -> None:
        self.alerts.append(dict(kwargs))


class _FakeExecClient:
    """Reflects exec-broker's real 3 warm slots (FortunaSK, NikeSK, Tipos)."""

    _WARM_BOOKS = ("FortunaSK", "NikeSK", "Tipos")

    def __init__(self) -> None:
        self.warm_checks: list[str] = []

    def warm_status(self, *, timeout_sec: float = 2.0) -> dict[str, Any]:
        del timeout_sec
        return {
            "ok": True,
            "warm_pool": {
                "browsers": {
                    bm: {"state": "ready", "browser_mode": "warm"}
                    for bm in self._WARM_BOOKS
                }
            },
        }

    def check_session_health(self, bookmaker: str) -> dict[str, Any]:
        self.warm_checks.append(bookmaker)
        return {
            "ok": True,
            "browser_mode": "warm",
            "health": {
                "ok": True,
                "bookmaker": bookmaker,
                "status": "logged_in",
                "logged_in": True,
                "healthy": True,
                "balance_minor": 5000,
            },
        }


class _FakeSessionBridge:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.check_replies: dict[str, dict[str, Any]] = {}
        self.keepalive_replies: dict[str, dict[str, Any]] = {}

    def check(self, bookmaker: str) -> dict[str, Any]:
        self.calls.append(("check", bookmaker))
        if bookmaker in self.check_replies:
            return dict(self.check_replies[bookmaker])
        return {"ok": True, "bookmaker": bookmaker, "status": "logged_in", "logged_in": True}

    def keepalive(self, bookmaker: str) -> dict[str, Any]:
        self.calls.append(("keepalive", bookmaker))
        if bookmaker in self.keepalive_replies:
            return dict(self.keepalive_replies[bookmaker])
        return {"ok": True, "bookmaker": bookmaker, "status": "logged_in", "logged_in": True}

    def relogin(self, bookmaker: str) -> dict[str, Any]:
        self.calls.append(("relogin", bookmaker))
        raise AssertionError(f"relogin must never be called for {bookmaker}")


class _All7StoreContract:
    """Thin delegate around real PilotStore implementing the widened 7-book defer/failure contract."""

    def __init__(self, store: PilotStore) -> None:
        self._store = store
        self.defer_calls: list[tuple[str, str, str | None]] = []
        self.failure_calls: list[tuple[str, str, bool]] = []

    @property
    def max_session_age_sec(self) -> float:
        return self._store.max_session_age_sec

    def get_config(self) -> Any:
        return self._store.get_config()

    def get_session(self, bookmaker: str) -> SessionHealthResult:
        return self._store.get_session(bookmaker)

    def get_all_sessions(self) -> dict[str, SessionHealthResult]:
        return self._store.get_all_sessions()

    def update_session_state(self, bookmaker: str, snapshot: Any, **kwargs: Any) -> tuple[SessionHealthResult, bool]:
        return self._store.update_session_state(bookmaker, snapshot, **kwargs)

    def record_keepalive_defer(
        self,
        bookmaker: str,
        *,
        status: str,
        reason: str | None = None,
        now_ts: float | None = None,
    ) -> SessionHealthResult:
        self.defer_calls.append((bookmaker, status, reason))
        if bookmaker in PILOT_BOOKMAKERS_SET or bookmaker == "Tipos":
            return self._store.record_keepalive_defer(bookmaker, status=status, reason=reason, now_ts=now_ts)
        prev = self._store.get_session(bookmaker)
        sess, _ = self._store.update_session_state(
            bookmaker,
            {
                "status": prev.status.value,
                "logged_in": prev.logged_in,
                "needs_attention": prev.needs_attention,
                "attention_reason": prev.attention_reason,
                "last_checked_at": prev.checked_at,
                "last_keepalive_at": prev.last_keepalive_at,
                "keepalive_status": status,
                "keepalive_reason": reason,
                "manual_vnc_required": prev.manual_vnc_required,
            },
            now_ts=now_ts,
        )
        return sess

    def __getattr__(self, name):
        return getattr(self._store, name)

    def release_auto_login(self, bookmaker: str, **kwargs: Any) -> None:
        self._store.release_auto_login(bookmaker, **kwargs)

    def count_auto_logins(self, bookmaker: str, *, since: float) -> int:
        return self._store.count_auto_logins(bookmaker, since=since)

    def record_relogin_failure(
        self,
        bookmaker: str,
        *,
        reason: str,
        attempted_at: float | None = None,
        cooldown_sec: int = PILOT_RELOGIN_COOLDOWN_SEC,
        cooldown_from: float | None = None,
        auto_relogin_attempted: bool = True,
        now_ts: float | None = None,
    ) -> tuple[SessionHealthResult, bool]:
        self.failure_calls.append((bookmaker, reason, bool(auto_relogin_attempted)))
        if bookmaker in PILOT_BOOKMAKERS_SET or bookmaker == "Tipos":
            return self._store.record_relogin_failure(
                bookmaker,
                reason=reason,
                cooldown_from=cooldown_from,
                attempted_at=attempted_at,
                cooldown_sec=cooldown_sec,
                auto_relogin_attempted=auto_relogin_attempted,
                now_ts=now_ts,
            )
        assert auto_relogin_attempted is False
        now_eff = NOW if now_ts is None else now_ts
        # Route through real PilotStore.update_session_state so live_enabled halt logic is exercised.
        return self._store.update_session_state(
            bookmaker,
            {
                "status": "needs_attention",
                "logged_in": False,
                "needs_attention": True,
                "attention_reason": reason,
                "last_checked_at": now_eff,
                "keepalive_status": "relogin_failed",
                "keepalive_reason": reason,
                "auto_relogin_status": "manual_vnc_required",
                "auto_relogin_reason": reason,
                "auto_relogin_cooldown_until": now_eff + float(max(PILOT_RELOGIN_COOLDOWN_SEC, cooldown_sec)),
                "manual_vnc_required": True,
                "detail": reason,
            },
            now_ts=now_eff,
        )


def _seed_logged_in(store: PilotStore, books: tuple[str, ...], ts: float) -> None:
    for bm in books:
        store.update_session_state(
            bm,
            SessionHealthResult(
                bookmaker=bm,
                status=PilotSessionStatus.LOGGED_IN,
                logged_in=True,
                checked_at=ts,
                balance_minor=5000 if bm in PILOT_BOOKMAKERS_SET else None,
            ),
            now_ts=ts,
        )


class TestPilotSessionKeeperAllSeven(unittest.TestCase):
    def test_stagger_only_between_due_accounts_and_allow_vnc_while_waiting(self):
        with PilotStore(":memory:", clock=lambda: NOW) as store:
            _seed_logged_in(store, SESSION_BOOKMAKERS, NOW)
            _seed_logged_in(store, ("FortunaSK", "TipsportSK"), NOW - 1300)
            lock, sleeps, bridge = threading.Lock(), [], _FakeSessionBridge()

            def login_during_pause(seconds):
                self.assertTrue(lock.acquire(blocking=False))
                try:
                    sleeps.append(seconds)
                    store.update_session_state("NikeSK", {
                        "login_active": True, "logged_in": False, "status": "login_in_progress",
                    })
                finally:
                    lock.release()

            keeper = PilotSessionKeeper(store, bridge, session_lock=lock, clock=lambda: NOW,
                                        sleep_fn=login_during_pause)
            results = keeper.run_cycle()
            self.assertEqual(sleeps, [25.0])
            self.assertEqual(bridge.calls, [("keepalive", "FortunaSK")])
            self.assertEqual(results["TipsportSK"]["detail"], "vnc_login_active")
            self.assertFalse(lock.locked())
            self.assertEqual(store.get_session("NikeSK").keepalive_status, "idle")

    def test_no_trailing_wait_or_startup_probe_after_explicit_logout(self):
        with PilotStore(":memory:", clock=lambda: NOW) as store:
            _seed_logged_in(store, SESSION_BOOKMAKERS, NOW)
            _seed_logged_in(store, ("FortunaSK",), NOW - 1300)
            store.update_session_state("TipsportSK", {"status": "logged_out", "logged_in": False, "detail": "logout"})
            sleeps, bridge = [], _FakeSessionBridge()
            keeper = PilotSessionKeeper(store, bridge, clock=lambda: NOW, sleep_fn=sleeps.append)
            keeper.run_cycle()
            self.assertEqual(bridge.calls, [("keepalive", "FortunaSK")])
            self.assertEqual(sleeps, [])

    def test_periodic_staggered_keepalive_all_7_logged_in_bookmakers(self) -> None:
        sleeps: list[float] = []
        bridge = _FakeSessionBridge()
        exec_client = _FakeExecClient()
        with PilotStore(":memory:", clock=lambda: NOW) as raw_store:
            _seed_logged_in(raw_store, SESSION_BOOKMAKERS, NOW - 1300.0)
            keeper = PilotSessionKeeper(
                raw_store,
                bridge,
                exec_client=exec_client,
                stagger_sec=25.0,
                clock=lambda: NOW,
                sleep_fn=sleeps.append,
            )
            res = keeper.run_cycle(now_ts=NOW, force=False)
            admitted = tuple(b for b in SESSION_BOOKMAKERS if b != "MonacoBetSK")
            self.assertEqual(tuple(res.keys()), admitted)
            self.assertTrue(all(res[bm]["outcome"] == "ok" for bm in admitted))
            self.assertEqual(exec_client.warm_checks, ["FortunaSK", "NikeSK", "Tipos"])
            self.assertEqual(bridge.calls, [("check", bm) for bm in NON_LIVE_BOOKS if bm not in ("Tipos", "MonacoBetSK")])
            self.assertEqual(sleeps, [25.0] * (len(admitted) - 1))
            self.assertNotEqual(raw_store.get_session("MonacoBetSK").last_keepalive_at, NOW)
            for bm in admitted:
                sess = raw_store.get_session(bm)
                self.assertTrue(sess.logged_in)
                self.assertEqual(sess.last_keepalive_at, NOW)

            bridge.calls.clear()
            exec_client.warm_checks.clear()
            self.assertEqual(keeper.run_cycle(now_ts=NOW + 60.0, force=False), {})
            self.assertEqual(bridge.calls, [])
            self.assertEqual(exec_client.warm_checks, [])

    def test_skips_logged_out_non_live_and_blocks_guest_relogin_deferred(self) -> None:
        bridge = _FakeSessionBridge()
        exec_client = _FakeExecClient()
        with PilotStore(":memory:", clock=lambda: NOW) as raw_store:
            _seed_logged_in(raw_store, PILOT_BOOKMAKERS + ("Tipos",), NOW - 1300.0)
            raw_store.update_session_state(
                "Synottip",
                {
                    "status": "logged_out",
                    "logged_in": False,
                    "keepalive_status": "deferred_cpu_psi",
                    "detail": "guest_relogin_deferred",
                    "last_checked_at": NOW - 1300.0,
                },
                now_ts=NOW - 1300.0,
            )
            raw_store.update_session_state(
                "Stake",
                {"status": "logged_out", "logged_in": False, "last_checked_at": NOW - 1300.0},
                now_ts=NOW - 1300.0,
            )
            raw_store.update_session_state(
                "TipsportSK",
                {"status": "needs_attention", "logged_in": False, "last_checked_at": NOW - 1300.0},
                now_ts=NOW - 1300.0,
            )
            keeper = PilotSessionKeeper(
                raw_store,
                bridge,
                exec_client=exec_client,
                clock=lambda: NOW,
                sleep_fn=lambda _: None,
            )
            # Mark startup reconciliation complete to verify steady-state post-startup behavior.
            # R32b: AUTO_RELOGIN SK book (Synottip) retries guest_relogin_deferred; Stake never does.
            keeper._startup_reconciled_non_live.update(NON_LIVE_BOOKS)
            self.assertTrue(keeper._is_due_for_periodic(raw_store.get_session("Synottip"), 1200, NOW))
            stake_deferred = SessionHealthResult(
                bookmaker="Stake",
                status=PilotSessionStatus.LOGGED_OUT,
                logged_in=False,
                checked_at=NOW - 30.0,
                keepalive_status="deferred_cpu_psi",
                detail="guest_relogin_deferred",
            )
            self.assertFalse(keeper._is_due_for_periodic(stake_deferred, 1200, NOW))
            nike_deferred = SessionHealthResult(
                bookmaker="NikeSK",
                status=PilotSessionStatus.LOGGED_OUT,
                logged_in=False,
                checked_at=NOW - 30.0,
                keepalive_status="deferred_cpu_psi",
                detail="guest_relogin_deferred",
            )
            self.assertTrue(keeper._is_due_for_periodic(nike_deferred, 1200, NOW))

            res = keeper.run_cycle(now_ts=NOW, force=False)
            # R34c: the cycle really visits the deferred guest instead of only calling it due.
            self.assertEqual(set(res), {"FortunaSK", "NikeSK", "Tipos", "Synottip"})
            self.assertEqual(exec_client.warm_checks, ["FortunaSK", "NikeSK", "Tipos"])
            self.assertEqual(bridge.calls, [("check", "Synottip")])

    def test_explicit_bookmakers_cannot_override_access_stop(self) -> None:
        bridge = _FakeSessionBridge()
        exec_client = _FakeExecClient()
        with PilotStore(":memory:", clock=lambda: NOW) as raw_store:
            keeper = PilotSessionKeeper(
                raw_store,
                bridge,
                exec_client=exec_client,
                clock=lambda: NOW,
                sleep_fn=lambda _: None,
            )
            res = keeper.run_cycle(force=True, bookmakers=("Synottip", "MonacoBetSK"), now_ts=NOW)
            self.assertEqual(tuple(res.keys()), ("Synottip",))
            self.assertEqual(exec_client.warm_checks, [])
            self.assertEqual(bridge.calls, [("check", "Synottip")])
            with self.assertRaises(PilotValidationError):
                keeper.run_cycle(force=True, bookmakers=("UnknownBook",), now_ts=NOW)
            # R32b: Stake remains excluded from auto-relogin; 6 SK books are allowed.
            with self.assertRaises(PilotValidationError):
                keeper.attempt_preexec_relogin("Stake", now_ts=NOW)
            with self.assertRaises(PilotValidationError):
                keeper._call_bridge_relogin("Stake")

    def test_non_live_logout_and_attention_never_halt_live_pilot_and_alert_once(self) -> None:
        env_live = {"PHASE_B_LIVE_EXECUTION": "1"}
        tg = _FakeTelegram()
        bridge = _FakeSessionBridge()
        exec_client = _FakeExecClient()
        bridge.check_replies["Synottip"] = {
            "ok": True,
            "bookmaker": "Synottip",
            "status": "logged_out",
            "logged_in": False,
            "guest_detected": True,
        }
        bridge.check_replies["TipsportSK"] = {
            "ok": True,
            "bookmaker": "TipsportSK",
            "status": "needs_attention",
            "logged_in": False,
            "gate_kind": "cloudflare_waf",
            "gate_blocked": True,
        }
        with PilotStore(":memory:", env=env_live, clock=lambda: NOW) as raw_store:
            _seed_logged_in(raw_store, ("FortunaSK", "NikeSK"), NOW)
            _seed_logged_in(raw_store, ("Synottip", "TipsportSK"), NOW - 1300.0)
            raw_store.update_config({"mode": "live", "auto_relogin_enabled": False}, now_ts=NOW, env=env_live)
            store = _All7StoreContract(raw_store)
            keeper = PilotSessionKeeper(
                store,  # type: ignore[arg-type]
                bridge,
                exec_client=exec_client,
                telegram_notifier=tg,
                clock=lambda: NOW,
                sleep_fn=lambda _: None,
            )
            keeper._startup_reconciled_non_live.update(("Tipos", "MonacoBetSK", "Stake"))
            res = keeper.run_cycle(now_ts=NOW, force=False)
            self.assertEqual(res["Synottip"]["outcome"], "logged_out")
            self.assertFalse(res["Synottip"]["relogin_attempted"])
            self.assertEqual(res["TipsportSK"]["outcome"], "manual_vnc_required")
            self.assertFalse(res["TipsportSK"]["relogin_attempted"])
            self.assertEqual(
                store.failure_calls,
                [("TipsportSK", "cloudflare_waf", False)],
            )
            self.assertEqual(bridge.calls, [("check", "TipsportSK"), ("check", "Synottip")])
            cfg = raw_store.get_config()
            self.assertFalse(cfg.halted)
            self.assertTrue(cfg.live_enabled)
            self.assertEqual(len(tg.alerts), 2)
            self.assertTrue(all(a["pilot_halted"] is False and a["auto_relogin_attempted"] is False for a in tg.alerts))

            # Repeat cycle -> zero duplicate alerts, zero relogin calls.
            keeper.run_cycle(now_ts=NOW + 60.0, force=True, bookmakers=("Synottip", "TipsportSK"))
            self.assertEqual(len(tg.alerts), 2)
            self.assertTrue(all(op == "check" for op, _ in bridge.calls))

    def test_startup_reconcile_non_live_once_without_alerts_or_spam(self) -> None:
        tg = _FakeTelegram()
        bridge = _FakeSessionBridge()
        exec_client = _FakeExecClient()
        bridge.check_replies["Synottip"] = {
            "ok": True, "bookmaker": "Synottip", "status": "logged_in",
            "logged_in": True, "guest_detected": False,
        }
        bridge.check_replies["MonacoBetSK"] = {
            "ok": True, "bookmaker": "MonacoBetSK", "status": "logged_in",
            "logged_in": True, "guest_detected": False,
        }
        bridge.check_replies["Stake"] = {
            "ok": True, "bookmaker": "Stake", "status": "logged_out",
            "logged_in": False, "guest_detected": True,
        }
        bridge.check_replies["TipsportSK"] = {
            "ok": True, "bookmaker": "TipsportSK", "status": "needs_attention",
            "logged_in": False, "needs_attention": True,
            "attention_reason": "access_gate_blocked:http_403_forbidden",
        }
        with PilotStore(":memory:", clock=lambda: NOW) as raw_store:
            _seed_logged_in(raw_store, ("FortunaSK", "NikeSK", "Tipos"), NOW)
            raw_store.update_session_state(
                "Synottip",
                {"status": "needs_attention", "logged_in": False, "needs_attention": True, "attention_reason": "probe_inconclusive"},
                now_ts=NOW - 1300.0,
            )
            raw_store.update_session_state(
                "MonacoBetSK", {"status": "logged_out", "logged_in": False}, now_ts=NOW - 1300.0
            )
            raw_store.update_session_state(
                "Stake", {"status": "logged_out", "logged_in": False}, now_ts=NOW - 1300.0
            )
            raw_store.update_session_state(
                "TipsportSK", {"status": "logged_out", "logged_in": False}, now_ts=NOW - 1300.0
            )
            keeper = PilotSessionKeeper(
                raw_store,
                bridge,
                exec_client=exec_client,
                telegram_notifier=tg,
                clock=lambda: NOW,
                sleep_fn=lambda _: None,
            )
            res1 = keeper.run_cycle(now_ts=NOW, force=False)
            self.assertEqual(res1["Synottip"]["outcome"], "ok")
            self.assertNotIn("MonacoBetSK", res1)
            self.assertNotIn(("check", "MonacoBetSK"), bridge.calls)
            self.assertEqual(res1["Stake"]["outcome"], "logged_out")
            self.assertEqual(res1["TipsportSK"]["outcome"], "needs_attention")
            self.assertTrue(raw_store.get_session("Synottip").logged_in)
            self.assertFalse(raw_store.get_session("MonacoBetSK").logged_in)
            self.assertFalse(raw_store.get_session("Stake").logged_in)
            self.assertFalse(raw_store.get_session("TipsportSK").logged_in)
            self.assertEqual(raw_store.get_session("TipsportSK").attention_reason, "access_gate_blocked:http_403_forbidden")
            self.assertFalse(raw_store.get_session("TipsportSK").manual_vnc_required)
            self.assertEqual(tg.alerts, [])
            self.assertEqual(exec_client.warm_checks, [])

            # Cycle 2 right after: Stake & TipsportSK are NOT re-probed (reconciled once per boot!).
            bridge.calls.clear()
            keeper.run_cycle(now_ts=NOW + 60.0, force=False)
            self.assertEqual(bridge.calls, [])

            # After interval elapses only the newly logged-in, admitted book uses bridge.check.
            bridge.calls.clear()
            exec_client.warm_checks.clear()
            keeper.run_cycle(now_ts=NOW + 700.0, force=False)
            self.assertEqual(exec_client.warm_checks, ["FortunaSK", "NikeSK", "Tipos"])
            self.assertEqual(bridge.calls, [("check", "Synottip")])

    def test_tipos_real_store_logout_never_halts_live_pilot(self) -> None:
        env_live = {"PHASE_B_LIVE_EXECUTION": "1"}
        tg = _FakeTelegram()
        bridge = _FakeSessionBridge()
        bridge.check_replies["Tipos"] = {
            "ok": True,
            "bookmaker": "Tipos",
            "status": "logged_out",
            "logged_in": False,
            "guest_detected": True,
        }
        with PilotStore(":memory:", env=env_live, clock=lambda: NOW) as raw_store:
            _seed_logged_in(raw_store, ("FortunaSK", "NikeSK"), NOW)
            _seed_logged_in(raw_store, ("Tipos",), NOW - 1300.0)
            raw_store.update_config({"mode": "live", "auto_relogin_enabled": False}, now_ts=NOW, env=env_live)
            keeper = PilotSessionKeeper(
                raw_store,
                bridge,
                telegram_notifier=tg,
                clock=lambda: NOW,
                sleep_fn=lambda _: None,
            )
            res = keeper.run_cycle(now_ts=NOW, force=False)
            self.assertEqual(res["Tipos"]["outcome"], "logged_out")
            self.assertFalse(raw_store.get_config().halted)
            self.assertTrue(raw_store.get_config().live_enabled)
            self.assertFalse(raw_store.get_session("Tipos").logged_in)
            self.assertEqual(len(tg.alerts), 1)
            self.assertFalse(tg.alerts[0]["pilot_halted"])

    def test_non_live_defer_preserves_logged_in_and_stagger_lock_invariants(self) -> None:
        bridge = _FakeSessionBridge()
        bridge.check_replies["Synottip"] = {"ok": True, "deferred": True, "defer_reason": "cpu_psi_high"}
        lock = threading.Lock()
        with PilotStore(":memory:", clock=lambda: NOW) as raw_store:
            _seed_logged_in(raw_store, ("Synottip",), NOW - 1300.0)
            store = _All7StoreContract(raw_store)
            keeper = PilotSessionKeeper(
                store,  # type: ignore[arg-type]
                bridge,
                session_lock=lock,
                stagger_sec=5.0,
                clock=lambda: NOW,
                sleep_fn=lambda _: None,
            )
            self.assertGreaterEqual(keeper.stagger_sec, MIN_PERIODIC_STAGGER_SEC)
            self.assertTrue(lock.acquire(blocking=False))
            try:
                self.assertEqual(keeper.run_cycle(now_ts=NOW, force=False), {})
                self.assertEqual(bridge.calls, [])
            finally:
                lock.release()
            res = keeper.run_cycle(now_ts=NOW, force=False)
            self.assertEqual(res["Synottip"]["outcome"], "deferred_cpu_psi")
            self.assertEqual(store.defer_calls, [("Synottip", "deferred_cpu_psi", "cpu_psi_high")])
            sess = raw_store.get_session("Synottip")
            self.assertTrue(sess.logged_in)
            self.assertEqual(sess.checked_at, NOW - 1300.0)
            self.assertFalse(raw_store.get_config().halted)


if __name__ == "__main__":
    unittest.main()
