"""Focused stdlib tests for R31c session resilience and fork/thread exhaustion handling."""
from __future__ import annotations

import unittest
from typing import Any

from surebet.execution.pilot_contracts import (
    PILOT_BOOKMAKERS,
    PILOT_BOOKMAKERS_SET,
    SESSION_BOOKMAKERS,
    PilotSessionStatus,
    SessionHealthResult,
)
from surebet.execution.pilot_exec_bridge import PilotDeferError
from surebet.execution.pilot_session_keeper import PilotSessionKeeper
from surebet.execution.pilot_store import PilotStore

NOW = 1765960000.0
NON_LIVE_BOOKS = tuple(bm for bm in SESSION_BOOKMAKERS if bm not in PILOT_BOOKMAKERS_SET)


class _FakeTelegram:
    def __init__(self) -> None:
        self.alerts: list[dict[str, Any]] = []

    def notify_session_vnc_required(self, **kwargs: Any) -> None:
        self.alerts.append(dict(kwargs))


class _FakeSessionBridge:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.check_replies: dict[str, dict[str, Any]] = {}
        self.keepalive_replies: dict[str, dict[str, Any]] = {}
        self.keepalive_errors: dict[str, Exception] = {}

    def check(self, bookmaker: str) -> dict[str, Any]:
        self.calls.append(("check", bookmaker))
        if bookmaker in self.check_replies:
            return dict(self.check_replies[bookmaker])
        return {"ok": True, "bookmaker": bookmaker, "status": "logged_in", "logged_in": True}

    def keepalive(self, bookmaker: str) -> dict[str, Any]:
        self.calls.append(("keepalive", bookmaker))
        if bookmaker in self.keepalive_errors:
            raise self.keepalive_errors[bookmaker]
        if bookmaker in self.keepalive_replies:
            return dict(self.keepalive_replies[bookmaker])
        return {"ok": True, "bookmaker": bookmaker, "status": "logged_in", "logged_in": True}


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


class TestR31cSessionResilience(unittest.TestCase):
    def test_fork_and_thread_exhaustion_defers_busy_preserving_logged_in(self) -> None:
        cases = (
            ("FortunaSK", "keepalive", {"ok": True, "deferred": True, "defer_reason": "fork_limit_busy", "keepalive_status": "deferred_busy"}, "fork_limit_busy"),
            ("NikeSK", "keepalive", {"ok": False, "error": "broker_thread_exhausted"}, "broker_thread_exhausted"),
            ("Tipos", "check", {"ok": False, "http_status": 503, "error": "probe_failed", "transient": True, "defer_reason": "fork_limit_busy", "detail": "helper_rc_1"}, "fork_limit_busy"),
            ("TipsportSK", "check", {"ok": False, "error": "probe_failed", "detail": "RuntimeError: can't start new thread"}, "probe_failed"),
            ("MonacoBetSK", "check", {"ok": False, "error": "probe_failed", "detail": "fork rejected by cgroup pids.max"}, "probe_failed"),
            ("Synottip", "check", {"ok": False, "error": "probe_failed", "detail": "OSError: [Errno 11] Resource temporarily unavailable"}, "probe_failed"),
            ("Stake", "check", {"ok": False, "status": "needs_attention", "attention_reason": "broker_thread_exhausted"}, "broker_thread_exhausted"),
        )
        env_live = {"PHASE_B_LIVE_EXECUTION": "1"}
        tg = _FakeTelegram()
        bridge = _FakeSessionBridge()
        with PilotStore(":memory:", env=env_live, clock=lambda: NOW) as store:
            _seed_logged_in(store, SESSION_BOOKMAKERS, NOW)
            store.update_config({"mode": "live", "auto_relogin_enabled": True}, now_ts=NOW, env=env_live)
            run_ts = NOW + 1300.0
            for bm, op, reply, _reason in cases:
                if op == "keepalive":
                    bridge.keepalive_replies[bm] = reply
                else:
                    bridge.check_replies[bm] = reply
            keeper = PilotSessionKeeper(
                store,
                bridge,
                telegram_notifier=tg,
                clock=lambda: run_ts,
                sleep_fn=lambda _: None,
            )
            res = keeper.run_cycle(now_ts=run_ts, force=False)
            for bm, _op, _reply, expected_reason in cases:
                if bm == "MonacoBetSK":
                    self.assertNotIn(bm, res)
                    self.assertNotIn((_op, bm), bridge.calls)
                    sess = store.get_session(bm)
                    self.assertEqual((sess.checked_at, sess.logged_in, sess.manual_vnc_required), (NOW, True, False))
                    self.assertEqual(keeper._is_deferred(_reply), (True, "deferred_busy", expected_reason))
                    continue
                self.assertEqual(res[bm]["outcome"], "deferred_busy", (bm, res[bm]))
                self.assertEqual(res[bm]["detail"], expected_reason, (bm, res[bm]))
                sess = store.get_session(bm)
                self.assertTrue(sess.logged_in, bm)
                self.assertFalse(sess.manual_vnc_required, bm)
                self.assertEqual(sess.keepalive_status, "deferred_busy", bm)
                self.assertEqual(sess.keepalive_reason, expected_reason, bm)
                self.assertEqual(sess.checked_at, NOW, bm)
            self.assertFalse(store.get_config().halted)
            self.assertTrue(store.get_config().live_enabled)
            self.assertEqual(tg.alerts, [])

    def test_classify_defer_exc_handles_fork_busy_codes(self) -> None:
        bridge = _FakeSessionBridge()
        bridge.keepalive_errors["FortunaSK"] = PilotDeferError("fork_limit_busy", "os fork busy")
        bridge.keepalive_errors["NikeSK"] = PilotDeferError("broker_thread_exhausted", "no threads")
        with PilotStore(":memory:", clock=lambda: NOW) as store:
            _seed_logged_in(store, PILOT_BOOKMAKERS, NOW - 1300.0)
            keeper = PilotSessionKeeper(store, bridge, clock=lambda: NOW, sleep_fn=lambda _: None)
            keeper._startup_reconciled_non_live.update(NON_LIVE_BOOKS)
            res = keeper.run_cycle(now_ts=NOW, force=False)
            self.assertEqual(res["FortunaSK"]["outcome"], "deferred_busy")
            self.assertEqual(res["FortunaSK"]["detail"], "fork_limit_busy")
            self.assertEqual(res["NikeSK"]["outcome"], "deferred_busy")
            self.assertEqual(res["NikeSK"]["detail"], "broker_thread_exhausted")
            for bm in PILOT_BOOKMAKERS:
                sess = store.get_session(bm)
                self.assertTrue(sess.logged_in)
                self.assertFalse(sess.manual_vnc_required)

    def test_never_masks_logged_out_or_permanent_gates(self) -> None:
        cases = (
            ("FortunaSK", {"ok": True, "bookmaker": "FortunaSK", "status": "logged_out", "logged_in": False, "guest_detected": True, "defer_reason": "fork_limit_busy"}, "session_logged_out"),
            ("NikeSK", {"ok": True, "bookmaker": "NikeSK", "status": "needs_attention", "logged_in": False, "gate_kind": "http_403_forbidden", "defer_reason": "fork_limit_busy"}, "http_403_forbidden"),
            ("Tipos", {"ok": True, "bookmaker": "Tipos", "status": "needs_attention", "logged_in": False, "gate_kind": "captcha", "error": "broker_thread_exhausted"}, "captcha"),
            ("TipsportSK", {"ok": True, "bookmaker": "TipsportSK", "status": "needs_attention", "logged_in": False, "gate_kind": "challenge_2fa", "defer_reason": "fork_limit_busy"}, "challenge_2fa"),
            ("MonacoBetSK", {"ok": True, "bookmaker": "MonacoBetSK", "status": "needs_attention", "logged_in": False, "gate_kind": "cloudflare_waf", "detail": "can't start new thread"}, "cloudflare_waf"),
        )
        for bm, payload, _expected in cases:
            with self.subTest(bookmaker=bm):
                is_def, _st, _reason = PilotSessionKeeper._is_deferred(payload)
                self.assertFalse(is_def, (bm, payload))

        # End-to-end check on logged-in books: real logged_out and 403/captcha/2fa still fail closed!
        tg = _FakeTelegram()
        bridge = _FakeSessionBridge()
        bridge.keepalive_replies["FortunaSK"] = {
            "ok": True,
            "bookmaker": "FortunaSK",
            "status": "logged_out",
            "logged_in": False,
            "guest_detected": True,
            "defer_reason": "fork_limit_busy",
        }
        bridge.keepalive_replies["NikeSK"] = {
            "ok": True,
            "bookmaker": "NikeSK",
            "status": "needs_attention",
            "logged_in": False,
            "gate_kind": "http_403_forbidden",
            "defer_reason": "fork_limit_busy",
        }
        with PilotStore(":memory:", clock=lambda: NOW) as store:
            _seed_logged_in(store, PILOT_BOOKMAKERS, NOW - 1300.0)
            store.update_config({"auto_relogin_enabled": False}, now_ts=NOW)
            keeper = PilotSessionKeeper(
                store,
                bridge,
                telegram_notifier=tg,
                clock=lambda: NOW,
                sleep_fn=lambda _: None,
            )
            keeper._startup_reconciled_non_live.update(NON_LIVE_BOOKS)
            res = keeper.run_cycle(now_ts=NOW, force=False)
            self.assertEqual(res["FortunaSK"]["outcome"], "logged_out")
            self.assertFalse(store.get_session("FortunaSK").logged_in)
            self.assertEqual(res["NikeSK"]["outcome"], "manual_vnc_required")
            self.assertFalse(store.get_session("NikeSK").logged_in)
            self.assertTrue(store.get_session("NikeSK").manual_vnc_required)
            self.assertEqual(store.get_session("NikeSK").attention_reason, "http_403_forbidden")
            self.assertEqual(len(tg.alerts), 2)

    def test_startup_reconcile_recovers_tipsport_and_synottip_from_probe_failed_manual_vnc(self) -> None:
        tg = _FakeTelegram()
        bridge = _FakeSessionBridge()
        # Cycle 1: TipsportSK defers transiently with fork_limit_busy; Synottip recovers immediately.
        bridge.check_replies["TipsportSK"] = {
            "ok": False,
            "http_status": 503,
            "error": "probe_failed",
            "transient": True,
            "defer_reason": "fork_limit_busy",
            "detail": "helper_rc_1",
        }
        bridge.check_replies["Synottip"] = {
            "ok": True,
            "bookmaker": "Synottip",
            "status": "logged_in",
            "logged_in": True,
            "guest_detected": False,
        }
        with PilotStore(":memory:", clock=lambda: NOW) as store:
            _seed_logged_in(store, ("FortunaSK", "NikeSK"), NOW)
            for bm in ("TipsportSK", "Synottip"):
                store.update_session_state(
                    bm,
                    {
                        "status": "needs_attention",
                        "logged_in": False,
                        "needs_attention": True,
                        "attention_reason": "probe_failed",
                        "manual_vnc_required": True,
                        "last_checked_at": NOW - 1300.0,
                    },
                    now_ts=NOW - 1300.0,
                )
            keeper = PilotSessionKeeper(
                store,
                bridge,
                telegram_notifier=tg,
                clock=lambda: NOW,
                sleep_fn=lambda _: None,
            )
            keeper._startup_reconciled_non_live.update(("Tipos", "MonacoBetSK", "Stake"))

            res1 = keeper.run_cycle(now_ts=NOW, force=False)
            self.assertEqual(res1["TipsportSK"]["outcome"], "deferred_busy")
            self.assertEqual(res1["TipsportSK"]["detail"], "fork_limit_busy")
            self.assertEqual(res1["Synottip"]["outcome"], "ok")
            mc1 = store.get_session("Synottip")
            self.assertTrue(mc1.logged_in)
            self.assertFalse(mc1.needs_attention)
            self.assertFalse(mc1.manual_vnc_required)
            self.assertIsNone(mc1.attention_reason)
            self.assertEqual(tg.alerts, [])

            # Cycle 2: TipsportSK retries because fork_limit_busy did not exhaust startup reconcile, and recovers.
            bridge.check_replies["TipsportSK"] = {
                "ok": True,
                "bookmaker": "TipsportSK",
                "status": "logged_in",
                "logged_in": True,
                "guest_detected": False,
            }
            res2 = keeper.run_cycle(now_ts=NOW + 60.0, force=False)
            self.assertEqual(res2["TipsportSK"]["outcome"], "ok")
            ts2 = store.get_session("TipsportSK")
            self.assertTrue(ts2.logged_in)
            self.assertFalse(ts2.needs_attention)
            self.assertFalse(ts2.manual_vnc_required)
            self.assertIsNone(ts2.attention_reason)
            self.assertEqual(tg.alerts, [])


if __name__ == "__main__":
    unittest.main()
