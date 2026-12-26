"""Offline unit tests for bounded one-shot DRY-RUN while Pilot stays OFF,
exec-broker concurrent warm_sync(desired_warm=False) cold-slot cleanup, and
R26d P2-2 guest_relogin_deferred HALT Telegram alert.
"""
from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
import unittest

from . import tests_pilot_warm_parallel as warm
from .journal import ExecutionJournal
from .pilot_contracts import (
    PilotAttemptStatus,
    PilotConflictError,
    PilotSessionStatus,
)
from .pilot_engine import PilotEngine, PilotGate
from .pilot_exec_bridge import (
    PilotArbDispatcher,
    UnixSocketBookmakerAdapter,
    UnixSocketExecAuditStore,
    UnixSocketExecClient,
    arb_opp_to_pilot_opportunity,
)
from .pilot_session_keeper import PilotSessionKeeper
from .pilot_store import PilotStore
from .tests_pilot_prepare_veto import NOW


class _InterceptingBrokerClient(UnixSocketExecClient):
    """In-process AF_UNIX-free client invoking ExecBrokerHandler with optional hook."""

    def __init__(self, handler: Any, *, on_call: Any | None = None) -> None:
        super().__init__("/nonexistent/exec-broker.sock")
        self._handler = handler
        self._on_call = on_call
        self.ops: list[str] = []
        self.responses: list[tuple[str, dict[str, Any]]] = []

    def call(self, payload: dict[str, Any], *, timeout_sec: float | None = None) -> dict[str, Any]:
        del timeout_sec
        op = str(payload.get("op") or "")
        self.ops.append(op)
        resp = self._handler.handle(payload)
        self.responses.append((op, resp))
        if self._on_call is not None:
            self._on_call(op, payload, resp)
        return resp


class _RecordingTelegram:
    def __init__(self) -> None:
        self.vnc_alerts: list[dict[str, Any]] = []
        self.anomaly_alerts: list[dict[str, Any]] = []

    def notify_session_vnc_required(self, **kwargs: Any) -> None:
        self.vnc_alerts.append(dict(kwargs))

    def notify_anomaly_stop(self, *args: Any, **kwargs: Any) -> None:
        self.anomaly_alerts.append({"args": args, "kwargs": dict(kwargs)})


class _DeferringReloginBridge:
    def __init__(self, *, defer_outcome: str = "deferred_cpu_psi") -> None:
        self.calls: list[tuple[str, str]] = []
        self._defer_outcome = defer_outcome

    def keepalive(self, bookmaker: str) -> dict[str, Any]:
        self.calls.append(("keepalive", bookmaker))
        return {
            "ok": True,
            "bookmaker": bookmaker,
            "status": "logged_out",
            "logged_in": False,
            "guest_detected": True,
        }

    def relogin(self, bookmaker: str) -> dict[str, Any]:
        self.calls.append(("relogin", bookmaker))
        return {
            "ok": True,
            "deferred": True,
            "defer_reason": "cpu_psi_high" if self._defer_outcome == "deferred_cpu_psi" else "single_flight_busy",
            "keepalive_status": self._defer_outcome,
            "relogin_attempted": False,
        }


def _make_raw_opp(
    now: float,
    book1: str,
    book2: str,
    *,
    settlement: str = "verified",
) -> dict[str, Any]:
    raw = warm._make_arb_opp(now, nike_odds=2.10)
    if book2 == "Tipos":
        raw["legs"][0]["bookmaker"] = book1
        raw["legs"][1].update(
            bookmaker="Tipos",
            fixture="555",
            market_id="778",
            selection_id="1",
            hud_event_url=None,
        )
    else:
        raw["legs"][0]["bookmaker"] = book1
        raw["legs"][1]["bookmaker"] = book2
    raw["settlement"] = settlement
    raw["settlement_status"] = settlement
    raw["settlement_tiers"] = {"completed": settlement, "postponement": settlement}
    from .tests_r38_receipts import synthetic_pair
    return synthetic_pair(raw, now - 1)


class TestBoundedOneShotDryRunWhenOff(unittest.TestCase):
    def _build_env(
        self,
        *,
        env: dict[str, str] | None = None,
        on_call: Any | None = None,
        now_ts: float = NOW,
    ) -> dict[str, Any]:
        root = Path(self.enterContext(TemporaryDirectory()))
        eff_env = dict(env if env is not None else {"PHASE_B_LIVE_EXECUTION": "0"})
        ads = {bk: warm._FakeWarmAdapter(bk, clock=lambda: now_ts) for bk in ("FortunaSK", "NikeSK", "Tipos")}
        launch_log: list[tuple[str, float]] = []
        close_log: list[tuple[str, float]] = []
        fixture = warm.TestPilotWarmParallelAndWaterfall()
        profiles_dir = root / "profiles"
        psi_ok = root / "psi_ok"
        mem_ok = root / "mem_ok"
        psi_ok.write_text("some avg10=4.00 avg60=4.00 avg300=3.00 total=1\n", encoding="utf-8")
        mem_ok.write_text("MemAvailable:   16777216 kB\n", encoding="utf-8")
        pool = warm.EXEC_BROKER._WarmBrowserPoolManager(
            profiles_dir=profiles_dir,
            proxy_config="/nonexistent/proxy.json",
            cpu_psi_path=str(psi_ok),
            meminfo_path=str(mem_ok),
            warm_stagger_sec=0.0,
            slot_launcher=fixture._make_slot_launcher(
                profiles_dir,
                ads,
                launch_log=launch_log,
                close_log=close_log,
            ),
        )
        handler = warm.EXEC_BROKER.ExecBrokerHandler(
            audit_dir=root / "audit",
            profiles_dir=profiles_dir,
            proxy_config="/nonexistent/proxy.json",
            lock_file=root / "locks" / "probe.lock",
            cpu_psi_path=str(psi_ok),
            meminfo_path=str(mem_ok),
            browser_manager=pool,
            env=eff_env,
        )
        self.addCleanup(handler.cleanup_all)
        client = _InterceptingBrokerClient(handler, on_call=on_call)
        store = PilotStore(root / "pilot.db", env=eff_env, clock=lambda: now_ts)
        self.addCleanup(store.close)
        journal = ExecutionJournal(root / "journal.db")
        self.addCleanup(journal.close)
        warm._seed_logged_in_sessions(store, now_ts)
        store.update_session_state(
            "Tipos",
            {"bookmaker": "Tipos", "status": "logged_in", "logged_in": True, "checked_at": now_ts},
            now_ts=now_ts,
        )
        engine = PilotEngine(
            store,
            journal,
            UnixSocketExecAuditStore(client),
            fortuna_adapter=UnixSocketBookmakerAdapter("FortunaSK", client),
            nike_adapter=UnixSocketBookmakerAdapter("NikeSK", client),
            exec_client=client,
            env=eff_env,
            clock=lambda: now_ts,
        )
        dispatcher = PilotArbDispatcher(engine, clock=lambda: now_ts)
        return {
            "root": root,
            "env": eff_env,
            "ads": ads,
            "pool": pool,
            "handler": handler,
            "client": client,
            "store": store,
            "journal": journal,
            "engine": engine,
            "dispatcher": dispatcher,
            "launch_log": launch_log,
            "close_log": close_log,
        }

    def _assert_cold_slots_closed(self, ctx: dict[str, Any], expected_bks: tuple[str, ...]) -> None:
        pool = ctx["pool"]
        ws = pool.warm_status()
        self.assertFalse(ws["desired_warm"])
        self.assertEqual(ws["state"], "off")
        for bk in ("FortunaSK", "NikeSK", "Tipos"):
            self.assertFalse(pool.has_active_slot(bk), f"{bk} slot remained active")
            self.assertEqual(pool._slots[bk].state, "off", f"{bk} slot state != off")
        launched = [bk for bk, _ in ctx["launch_log"]]
        closed = [bk for bk, _ in ctx["close_log"]]
        self.assertEqual(set(launched), set(expected_bks))
        for bk in expected_bks:
            self.assertEqual(closed.count(bk), launched.count(bk), f"unclosed cold slot for {bk}")
        self.assertIsNone(ctx["handler"]._pending_warm_teardown_reason)

    def test_one_shot_when_off_all_pairs_and_concurrent_warm_sync_off(self) -> None:
        for book1, book2 in (
            ("FortunaSK", "NikeSK"),
            ("FortunaSK", "Tipos"),
            ("NikeSK", "Tipos"),
        ):
            with self.subTest(pair=(book1, book2)):
                warm_sync_replies: list[dict[str, Any]] = []
                holder: dict[str, Any] = {}

                def _inject_warm_sync_off(op: str, _payload: dict[str, Any], _resp: dict[str, Any]) -> None:
                    if op in ("start_attempt", "prepare_parallel", "clear_betslips_and_park"):
                        reply = holder["handler"].handle(
                            {"op": "warm_sync", "desired_warm": False, "reason": "mode_off", "blocking": False}
                        )
                        warm_sync_replies.append(reply)

                ctx = self._build_env(on_call=_inject_warm_sync_off)
                holder["handler"] = ctx["handler"]

                cfg_before = ctx["store"].get_config()
                self.assertFalse(cfg_before.dry_run)
                self.assertFalse(cfg_before.live_enabled)
                self.assertEqual(ctx["engine"].get_status(now_ts=NOW)["mode"], "off")
                self.assertFalse(ctx["pool"].desired_warm)

                raw = _make_raw_opp(NOW, book1, book2)

                # Default allow_when_off=False stays blocked when OFF
                blocked = ctx["dispatcher"].trigger_dry_run_for_opportunity(raw, now_ts=NOW)
                self.assertFalse(blocked.allowed)
                self.assertEqual(blocked.blocks, ("pilot_mode_off",))
                self.assertEqual(ctx["store"].get_recent_skips()[0]["reason_code"], "pilot_mode_off")
                self.assertEqual(ctx["launch_log"], [])

                # Bounded one-shot succeeds while Pilot remains OFF
                res = ctx["dispatcher"].trigger_dry_run_for_opportunity(raw, now_ts=NOW, allow_when_off=True)
                self.assertTrue(res.allowed, res.reason)
                self.assertEqual(res.mode, "DRY_RUN")
                self.assertEqual(res.status, PilotAttemptStatus.DRY_RUN_COMPLETE, res.reason)
                self.assertFalse(res.halt_triggered)

                # Config stays OFF (dry_run=0, live_enabled=0) and process_batch stays inert
                cfg_after = ctx["store"].get_config()
                self.assertFalse(cfg_after.dry_run)
                self.assertFalse(cfg_after.live_enabled)
                self.assertIsNone(cfg_after.active_attempt_id)
                self.assertEqual(ctx["store"].get_today_live_count(now_ts=NOW), 0)
                self.assertIsNone(ctx["dispatcher"].process_batch([raw], now_ts=NOW))
                self.assertEqual(ctx["client"].ops.count("prepare_parallel"), 1)

                # Concurrent warm_sync(desired_warm=False) deferred cleanly during active attempt
                self.assertEqual(len(warm_sync_replies), 3)
                for reply in warm_sync_replies:
                    self.assertTrue(reply.get("ok"), reply)
                    self.assertTrue(reply.get("deferred_for_active_attempt"), reply)

                # Zero real submit clicks / zero storno clicks
                for bk, ad in ctx["ads"].items():
                    self.assertEqual(ad.cancel_calls, [])
                    if book2 == "Tipos":
                        self.assertEqual(ad.submit_calls, [])
                        self.assertNotIn("submit_leg", ctx["client"].ops)
                    else:
                        live_submits = [c for c in ad.submit_calls if not c.get("dry_run")]
                        self.assertEqual(live_submits, [])
                    self.assertEqual(len(ad.prepare_calls), int(bk in (book1, book2)))
                    self.assertEqual(ad.clear_betslip_calls, int(bk in (book1, book2)))

                # Cold-launched browser slots are cleanly closed with zero orphans and lock released
                self._assert_cold_slots_closed(ctx, (book1, book2))
                follow_up = ctx["handler"].handle(
                    {"op": "warm_sync", "desired_warm": False, "reason": "mode_off", "blocking": True}
                )
                self.assertTrue(follow_up.get("ok"), follow_up)
                self.assertFalse(follow_up.get("deferred_for_active_attempt", False))

    def test_fails_closed_on_live_env_live_enabled_and_halted(self) -> None:
        # 1. PHASE_B_LIVE_EXECUTION=1 (engine + store)
        ctx_env = self._build_env(env={"PHASE_B_LIVE_EXECUTION": "1"})
        raw_fn = _make_raw_opp(NOW, "FortunaSK", "NikeSK")
        res = ctx_env["dispatcher"].trigger_dry_run_for_opportunity(raw_fn, now_ts=NOW, allow_when_off=True)
        self.assertFalse(res.allowed)
        self.assertEqual(res.blocks, ("single_dry_run_requires_hard_dry",))
        with self.assertRaises(PilotConflictError) as cm_env:
            ctx_env["store"].reserve_attempt(
                attempt_id="att-env-1",
                execution_id="exec-env-1",
                mode="DRY_RUN",
                started_at=NOW,
                match_name="A - B",
                sport="soccer",
                market="totals_2.5",
                unverified_pilot_override=False,
                require_mode_armed=True,
                allow_single_dry_run_when_off=True,
            )
        self.assertEqual(cm_env.exception.code, "single_dry_run_requires_hard_dry")

        # 2. live_enabled=1 with PHASE_B_LIVE_EXECUTION=0 (engine + store)
        ctx_live = self._build_env(env={"PHASE_B_LIVE_EXECUTION": "0"})
        ctx_live["store"]._conn.execute("UPDATE pilot_config SET live_enabled = 1, dry_run = 0 WHERE id = 1")
        res_live = ctx_live["dispatcher"].trigger_dry_run_for_opportunity(raw_fn, now_ts=NOW, allow_when_off=True)
        self.assertFalse(res_live.allowed)
        self.assertEqual(res_live.blocks, ("single_dry_run_blocked_in_live",))
        with self.assertRaises(PilotConflictError) as cm_live:
            ctx_live["store"].reserve_attempt(
                attempt_id="att-live-1",
                execution_id="exec-live-1",
                mode="DRY_RUN",
                started_at=NOW,
                match_name="A - B",
                sport="soccer",
                market="totals_2.5",
                unverified_pilot_override=False,
                require_mode_armed=True,
                allow_single_dry_run_when_off=True,
            )
        self.assertEqual(cm_live.exception.code, "single_dry_run_blocked_in_live")

        # 3. reserve_attempt(mode="LIVE", allow_single_dry_run_when_off=True)
        ctx_mode = self._build_env()
        with self.assertRaises(PilotConflictError) as cm_mode:
            ctx_mode["store"].reserve_attempt(
                attempt_id="att-mode-1",
                execution_id="exec-mode-1",
                mode="LIVE",
                started_at=NOW,
                match_name="A - B",
                sport="soccer",
                market="totals_2.5",
                unverified_pilot_override=False,
                require_mode_armed=True,
                allow_single_dry_run_when_off=True,
            )
        self.assertEqual(cm_mode.exception.code, "single_dry_run_requires_dry_mode")

        # 4. halted=1 (engine + store)
        ctx_halt = self._build_env()
        ctx_halt["store"].latch_halt(code=warm.PilotEngine.__module__ and __import__("surebet.execution.pilot_contracts", fromlist=["PilotAnomalyCode"]).PilotAnomalyCode.OPERATOR_EMERGENCY_STOP, reason="test_halt", now_ts=NOW)
        res_halt = ctx_halt["dispatcher"].trigger_dry_run_for_opportunity(raw_fn, now_ts=NOW, allow_when_off=True)
        self.assertFalse(res_halt.allowed)
        self.assertEqual(res_halt.blocks, ("pilot_halted",))

        # 5. Non-bool truthy allow_single_dry_run_when_off=1 fails closed
        opp = arb_opp_to_pilot_opportunity(raw_fn, now_ts=NOW)
        assert opp is not None
        res_nonbool = ctx_mode["engine"].execute_opportunity(
            opp, now_ts=NOW, allow_single_dry_run_when_off=1  # type: ignore[arg-type]
        )
        self.assertFalse(res_nonbool.allowed)
        self.assertEqual(res_nonbool.blocks, ("pilot_mode_off",))

    def test_fails_closed_mid_prepare_if_env_or_live_flips(self) -> None:
        for flip_kind, expected_block in (
            ("env", "single_dry_run_requires_hard_dry"),
            ("live", "single_dry_run_blocked_in_live"),
        ):
            with self.subTest(flip_kind=flip_kind):
                env = {"PHASE_B_LIVE_EXECUTION": "0"}
                holder: dict[str, Any] = {}

                def _flip(op: str, _payload: dict[str, Any], _resp: dict[str, Any]) -> None:
                    if op == "prepare_parallel":
                        if flip_kind == "env":
                            holder["env"]["PHASE_B_LIVE_EXECUTION"] = "1"
                        else:
                            holder["store"]._conn.execute(
                                "UPDATE pilot_config SET live_enabled = 1, dry_run = 0 WHERE id = 1"
                            )

                ctx = self._build_env(env=env, on_call=_flip)
                holder["env"] = ctx["env"]
                holder["store"] = ctx["store"]
                raw = _make_raw_opp(NOW, "FortunaSK", "NikeSK")
                res = ctx["dispatcher"].trigger_dry_run_for_opportunity(raw, now_ts=NOW, allow_when_off=True)
                self.assertTrue(res.allowed)
                self.assertEqual(res.status, PilotAttemptStatus.ABORTED)
                self.assertIn(expected_block, res.reason)
                for ad in ctx["ads"].values():
                    self.assertEqual(ad.submit_calls, [])
                    self.assertEqual(ad.cancel_calls, [])
                self._assert_cold_slots_closed(ctx, ("FortunaSK", "NikeSK"))

    def test_fails_closed_on_active_vnc_active_attempt_and_bad_sessions(self) -> None:
        # 1. Active VNC login (even on 3rd bookmaker Tipos for FortunaSK x NikeSK pair)
        ctx_vnc = self._build_env()
        ctx_vnc["store"].update_session_state(
            "Tipos", {"status": "login_in_progress", "login_active": True}, now_ts=NOW
        )
        res_vnc = ctx_vnc["dispatcher"].trigger_dry_run_for_opportunity(
            _make_raw_opp(NOW, "FortunaSK", "NikeSK"), now_ts=NOW, allow_when_off=True
        )
        self.assertFalse(res_vnc.allowed)
        self.assertEqual(res_vnc.blocks, ("vnc_login_active",))

        # 2. Active in-flight attempt
        ctx_busy = self._build_env()
        ctx_busy["store"].reserve_attempt(
            attempt_id="att-busy-1",
            execution_id="exec-busy-1",
            mode="DRY_RUN",
            started_at=NOW,
            match_name="X - Y",
            sport="soccer",
            market="totals_2.5",
            unverified_pilot_override=False,
            require_mode_armed=True,
            allow_single_dry_run_when_off=True,
        )
        res_busy = ctx_busy["dispatcher"].trigger_dry_run_for_opportunity(
            _make_raw_opp(NOW, "FortunaSK", "NikeSK"), now_ts=NOW, allow_when_off=True
        )
        self.assertFalse(res_busy.allowed)
        self.assertEqual(res_busy.blocks, ("execution_in_progress",))

        # 3. Stale, future-skewed, logged_out, and needs_attention sessions for BOTH pairs
        bad_sessions = (
            ("stale", {"status": "logged_in", "logged_in": True, "checked_at": NOW - 901.0}),
            ("future", {"status": "logged_in", "logged_in": True, "checked_at": NOW + 61.0}),
            ("logged_out", {"status": "logged_out", "logged_in": False, "checked_at": NOW}),
            ("needs_attention", {"status": "needs_attention", "logged_in": False, "needs_attention": True, "checked_at": NOW}),
        )
        for pair, bad_bm in (
            (("FortunaSK", "NikeSK"), "NikeSK"),
            (("FortunaSK", "Tipos"), "Tipos"),
            (("NikeSK", "Tipos"), "NikeSK"),
        ):
            for label, patch in bad_sessions:
                with self.subTest(pair=pair, bad_bm=bad_bm, label=label):
                    ctx = self._build_env()
                    if label == "future":
                        # update_session_state rejects >60s future timestamps; seed directly to test reserve_attempt guard.
                        ctx["store"]._conn.execute(
                            "UPDATE pilot_sessions SET last_checked_at = ? WHERE bookmaker = ?",
                            (NOW + 61.0, bad_bm),
                        )
                    else:
                        ctx["store"].update_session_state(bad_bm, patch, now_ts=NOW)
                    res = ctx["dispatcher"].trigger_dry_run_for_opportunity(
                        _make_raw_opp(NOW, pair[0], pair[1]), now_ts=NOW, allow_when_off=True
                    )
                    self.assertFalse(res.allowed)
                    self.assertEqual(res.blocks, ("session_not_logged_in",))
                    self.assertEqual(ctx["launch_log"], [])

    def test_incompatible_settlement_blocks_strict_dry_and_live_gates(self) -> None:
        # Stateless decisions only, including both protected-first pairs with Tipos.
        for pair in (("FortunaSK", "NikeSK"), ("FortunaSK", "Tipos"), ("NikeSK", "Tipos")):
            raw = _make_raw_opp(NOW, *pair, settlement="incompatible")
            opp = arb_opp_to_pilot_opportunity(raw, now_ts=NOW)
            self.assertIsNotNone(opp)
            for dry_run in (True, False):
                with self.subTest(pair=pair, dry_run=dry_run):
                    gate = PilotGate.evaluate(
                        opp, allow_unverified_pilot=False, max_stake_eur=15,
                        now_ts=NOW, dry_run=dry_run, dry_run_all_matched=False,
                    )
                    self.assertFalse(gate.allowed)
                    self.assertIn("settlement_incompatible", gate.blocks)
            with self.assertRaisesRegex(ValueError, "dry_run_all_matched"):
                PilotGate.evaluate(
                    opp, allow_unverified_pilot=False, max_stake_eur=15,
                    now_ts=NOW, dry_run=False, dry_run_all_matched=True,
                )

    def test_preserves_gate_and_active_hours_when_off(self) -> None:
        # A single diagnostic from OFF records why LIVE would refuse this pair.
        ctx = self._build_env()
        self.assertEqual(ctx["engine"].get_status(now_ts=NOW)["mode"], "off")
        res = ctx["dispatcher"].trigger_dry_run_for_opportunity(
            _make_raw_opp(NOW, "FortunaSK", "NikeSK", settlement="incompatible"),
            now_ts=NOW,
            allow_when_off=True,
        )
        self.assertTrue(res.allowed)
        self.assertEqual(res.mode, "DRY_RUN")
        self.assertEqual(res.status, PilotAttemptStatus.DRY_RUN_COMPLETE)
        self.assertNotIn("settlement_incompatible", res.blocks)
        self.assertIn("settlement_incompatible", res.live_would_skip_reasons)
        row = ctx["store"].get_attempt(res.attempt_id)
        self.assertIsNotNone(row)
        meta = json.loads(row["meta_json"])
        audit = json.loads((Path(res.audit_dir) / "attempt.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["live_would_skip_reasons"], list(res.live_would_skip_reasons))
        self.assertEqual(audit["live_would_skip_reasons"], list(res.live_would_skip_reasons))

        self.assertFalse(res.storno_triggered)
        self.assertFalse(res.storno_confirmed)
        self.assertTrue(res.execution_id)
        self.assertEqual(len(ctx["journal"].list_intents(res.execution_id)), 0)
        self.assertEqual(ctx["client"].ops.count("submit_leg"), 2)
        self.assertNotIn("cancel_leg_online", ctx["client"].ops)
        for book, adapter in ctx["ads"].items():
            self.assertEqual(len(adapter.cancel_calls), 0)
            self.assertEqual(len(adapter.submit_calls), int(book in ("FortunaSK", "NikeSK")))
            for call in adapter.submit_calls:
                self.assertIs(call["dry_run"], True)
        self.assertEqual(ctx["store"].get_today_live_count(now_ts=NOW), 0)
        self.assertEqual(ctx["engine"].get_status(now_ts=NOW)["mode"], "off")
        cfg = ctx["store"].get_config()
        self.assertFalse(cfg.dry_run)
        self.assertFalse(cfg.live_enabled)
        self.assertIsNone(cfg.active_attempt_id)

        # A one-shot diagnostic cannot use the continuous DRY-RUN hours exemption.
        ctx_ah = self._build_env(now_ts=NOW)
        ah = ctx_ah["store"].get_active_hours_state(now_ts=NOW)
        outside_ts = float(ah["cutoff_at"]) + 60.0
        warm._seed_logged_in_sessions(ctx_ah["store"], outside_ts)
        for settlement in ("verified", "incompatible"):
            with self.subTest(outside_hours=settlement):
                res_ah = ctx_ah["dispatcher"].trigger_dry_run_for_opportunity(
                    _make_raw_opp(outside_ts, "FortunaSK", "NikeSK", settlement=settlement),
                    now_ts=outside_ts,
                    allow_when_off=True,
                )
                self.assertFalse(res_ah.allowed)
                self.assertEqual(res_ah.blocks, ("outside_active_hours",))
                self.assertEqual(ctx_ah["launch_log"], [])


class TestGuestReloginDeferredHaltAlert(unittest.TestCase):
    def _run_case(self, *, live_enabled: bool, defer_outcome: str) -> tuple[Any, _RecordingTelegram, dict[str, Any]]:
        root = Path(self.enterContext(TemporaryDirectory()))
        env = {"PHASE_B_LIVE_EXECUTION": "1" if live_enabled else "0"}
        store = PilotStore(root / "pilot.db", env=env, clock=lambda: NOW)
        self.addCleanup(store.close)
        warm._seed_logged_in_sessions(store, NOW)
        store.update_config({"auto_relogin_enabled": True}, now_ts=NOW)
        if live_enabled:
            store._conn.execute("UPDATE pilot_config SET live_enabled = 1, dry_run = 0 WHERE id = 1")
        tg = _RecordingTelegram()
        bridge = _DeferringReloginBridge(defer_outcome=defer_outcome)
        keeper = PilotSessionKeeper(
            store,
            bridge,
            telegram_notifier=tg,
            stagger_sec=20.0,
            manual_stagger_sec=0.0,
            clock=lambda: NOW,
        )
        res, ran = keeper._keepalive_one("FortunaSK", now=NOW, force=True)
        self.assertTrue(ran)
        assert res is not None
        return store, tg, res

    def test_guest_relogin_deferred_halts_and_emits_telegram_when_live(self) -> None:
        for defer_outcome in ("deferred_cpu_psi", "deferred_busy"):
            with self.subTest(defer_outcome=defer_outcome):
                store, tg, res = self._run_case(live_enabled=True, defer_outcome=defer_outcome)
                self.assertEqual(res["outcome"], defer_outcome)
                self.assertFalse(res["logged_in"])
                cfg = store.get_config()
                self.assertTrue(cfg.halted)
                self.assertFalse(cfg.live_enabled)
                sess = store.get_session("FortunaSK")
                self.assertEqual(sess.status, PilotSessionStatus.LOGGED_OUT)
                self.assertFalse(sess.logged_in)
                self.assertEqual(sess.detail, "guest_relogin_deferred")
                self.assertEqual(len(tg.vnc_alerts), 1)
                alert = tg.vnc_alerts[0]
                self.assertEqual(alert["bookmaker"], "FortunaSK")
                self.assertEqual(alert["reason"], "guest_relogin_deferred")
                self.assertFalse(alert["auto_relogin_attempted"])
                self.assertTrue(alert["pilot_halted"])

    def test_guest_relogin_deferred_does_not_halt_when_not_live(self) -> None:
        store, tg, res = self._run_case(live_enabled=False, defer_outcome="deferred_cpu_psi")
        self.assertEqual(res["outcome"], "deferred_cpu_psi")
        self.assertFalse(res["logged_in"])
        self.assertFalse(store.get_config().halted)
        self.assertEqual(store.get_session("FortunaSK").detail, "guest_relogin_deferred")
        self.assertEqual(tg.vnc_alerts, [])
