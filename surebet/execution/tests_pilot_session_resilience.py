"""Comprehensive unit, security-invariant, and real offline Chromium E2E tests for R22 Fix #2.

Covers:
1. PilotStore schema migration (legacy pre-R22 DB -> R22 keepalive/relogin columns),
   safe defaults (auto_keepalive_enabled=True, auto_relogin_enabled=False opt-in),
   non-halting CPU PSI/busy defer, and durable anti-lockout cooldown persistence.
2. PilotSessionKeeper serialized FortunaSK -> >=20s stagger -> NikeSK keep-alive,
   CPU PSI / busy / VNC / active-attempt skips, 1-attempt autofill relogin success,
   strict 0-retry circuit breaker on 2FA/CAPTCHA/WAF/empty-autofill/failure +
   1 Slovak Telegram alert + live pilot HALT if armed.
3. PilotEngine pre-execution relogin hook (seamless 1-attempt recovery, fail-closed
   no-duplicate-alert halt on failure, non-halting defer on CPU PSI/busy lock).
4. Static security & AST invariant checks (ZERO sqlite3/Login Data/Cookies reads,
   ZERO password .value crossing CDP, ZERO CPUQuota= in deploy/phase-b/**).
5. Real offline headless Chromium E2E tests against loopback mock FortunaSK & NikeSK
   pages verifying keep-alive, SIGINT cookie flush, 1-tab enforcement, CPU PSI & lock
   defers, autofill relogin success with canary password NEVER crossing CDP or logs,
   and fail-closed 2FA / CAPTCHA / empty-autofill aborts.
"""
from __future__ import annotations

import ast
from decimal import Decimal
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import unittest
import urllib.parse

from surebet.chrome_flags import chrome_keychain_args
from surebet.execution.adapters.base import (
    SessionHealthResult as AdapterSessionHealth,
    SessionHealthStatus,
)
from surebet.execution.adapters.driver import ActiveCdpClient, ActiveCdpPageDriver, enforce_single_cdp_tab
from surebet.execution.adapters.relogin import run_autofill_relogin, run_session_keepalive
from surebet.execution.journal import ExecutionJournal
from surebet.execution.pilot_audit import PilotAuditStore
from surebet.execution.pilot_contracts import (
    MockPilotAdapter,
    PILOT_DEFAULT_KEEPALIVE_INTERVAL_SEC,
    PILOT_RELOGIN_COOLDOWN_SEC,
    PilotAttemptStatus,
    PilotLegInput,
    PilotOpportunity,
    PilotSessionStatus,
    PilotValidationError,
    SessionHealthResult,
)
from surebet.execution.pilot_session_keeper import PilotSessionKeeper
from surebet.execution.pilot_store import PilotStore
from surebet.execution.pilot_telegram import PilotTelegramNotifier

REPO_ROOT = Path(__file__).resolve().parents[2]
RELOGIN_CLI = REPO_ROOT / "deploy" / "phase-b" / "pilot-broker" / "phaseb-session-relogin"
RELOGIN_MOD_PATH = REPO_ROOT / "surebet" / "execution" / "adapters" / "relogin.py"
KEEPER_MOD_PATH = REPO_ROOT / "surebet" / "execution" / "pilot_session_keeper.py"
BROKER_CLI = REPO_ROOT / "deploy" / "phase-b" / "pilot-broker" / "phaseb-pilot-broker"


def _find_chrome_bin() -> str | None:
    for cand in (
        os.environ.get("PHASE_B_CHROME_BIN", ""),
        shutil.which("chromium") or "",
        shutil.which("chromium-browser") or "",
        shutil.which("google-chrome") or "",
        "/usr/bin/chromium",
        "/usr/bin/google-chrome",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    ):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


class _MockTelegramCapture:
    def __init__(self) -> None:
        self.sent: list[str] = []

    @property
    def enabled(self) -> bool:
        return True

    def send_message(self, text: str) -> tuple[str, bool]:
        self.sent.append(text)
        return ("successes", True)


class _FakeSessionBridge:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.keepalive_replies: dict[str, list[dict[str, Any]]] = {"FortunaSK": [], "NikeSK": []}
        self.relogin_replies: dict[str, list[dict[str, Any]]] = {"FortunaSK": [], "NikeSK": []}

    def keepalive(self, bookmaker: str) -> dict[str, Any]:
        self.calls.append(("keepalive", bookmaker))
        q = self.keepalive_replies.get(bookmaker) or []
        if q:
            return q.pop(0) if len(q) > 1 else dict(q[0])
        return {"ok": True, "bookmaker": bookmaker, "status": "logged_in", "logged_in": True, "balance_minor": 5000}

    def relogin(self, bookmaker: str) -> dict[str, Any]:
        self.calls.append(("relogin", bookmaker))
        q = self.relogin_replies.get(bookmaker) or []
        if q:
            return q.pop(0) if len(q) > 1 else dict(q[0])
        return {
            "ok": True,
            "bookmaker": bookmaker,
            "status": "logged_in",
            "logged_in": True,
            "relogin_attempted": True,
            "auto_relogin_status": "ok",
            "auto_relogin_reason": "ok",
            "balance_minor": 6200,
        }


def _make_live_opp(now: float) -> PilotOpportunity:
    return PilotOpportunity(
        opportunity_id="opp-r22-relogin-test",
        sport="soccer",
        market="totals_2.5",
        home="Slovan Bratislava",
        away="Spartak Trnava",
        match_name="Slovan Bratislava - Spartak Trnava",
        competition="Nike Liga",
        detected_at=now - 2.0,
        event_start_at=now + 3600.0,
        is_live=False,
        settlement="verified",
        settlement_status="compatible",
        settlement_completed="verified",
        identity_verified=True,
        identity_status="verified",
        legs=(
            PilotLegInput(
                bookmaker="FortunaSK",
                price=Decimal("2.15"),
                outcome="over",
                fixture="f-100",
                market_id="m-1",
                selection_id="s-1",
                confirmed_at=now - 2.0,
                event_start_at=now + 3600.0,
                match_url="https://www.ifortuna.sk/zapas/f-100",
                home="Slovan Bratislava",
                away="Spartak Trnava",
                sport="soccer",
            ),
            PilotLegInput(
                bookmaker="NikeSK",
                price=Decimal("2.15"),
                outcome="under",
                fixture="n-200",
                market_id="m-2",
                selection_id="s-2",
                confirmed_at=now - 2.0,
                event_start_at=now + 3600.0,
                match_url="https://www.nike.sk/tipovanie/zapas/n-200",
                home="Slovan Bratislava",
                away="Spartak Trnava",
                sport="soccer",
            ),
        ),
    )


# ---------------------------------------------------------------------------
# 1. PilotStore Migration, Defaults & Persistence Tests
# ---------------------------------------------------------------------------


class TestPilotStoreSessionResilience(unittest.TestCase):
    def test_legacy_db_migrates_cleanly_with_safe_r22_defaults(self) -> None:
        with tempfile.TemporaryDirectory(prefix="pilot_r22_mig_") as td:
            db_path = Path(td) / "pilot_state.sqlite3"
            # Create legacy pre-R22 tables without keepalive/relogin columns.
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """CREATE TABLE pilot_config (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    live_enabled INTEGER NOT NULL,
                    dry_run INTEGER NOT NULL,
                    allow_unverified_pilot INTEGER NOT NULL,
                    max_stake_eur INTEGER NOT NULL,
                    daily_limit INTEGER NOT NULL,
                    halted INTEGER NOT NULL,
                    halted_code TEXT,
                    halted_reason TEXT,
                    halted_at REAL,
                    halted_attempt_id TEXT,
                    active_attempt_id TEXT,
                    updated_at REAL NOT NULL
                ) STRICT"""
            )
            conn.execute(
                """CREATE TABLE pilot_sessions (
                    bookmaker TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    logged_in INTEGER NOT NULL,
                    needs_attention INTEGER NOT NULL,
                    attention_reason TEXT,
                    balance_minor INTEGER,
                    currency TEXT NOT NULL,
                    last_checked_at REAL,
                    last_login_at REAL,
                    login_active INTEGER NOT NULL,
                    vnc_started_at REAL,
                    detail TEXT NOT NULL,
                    updated_at REAL NOT NULL
                ) STRICT"""
            )
            conn.execute(
                "INSERT INTO pilot_config VALUES (1, 1, 0, 0, 10, 3, 0, NULL, NULL, NULL, NULL, NULL, 1700000000.0)"
            )
            conn.execute(
                "INSERT INTO pilot_sessions VALUES ('FortunaSK', 'logged_in', 1, 0, NULL, 4200, 'EUR', 1700000000.0, 1699999000.0, 0, NULL, 'ok', 1700000000.0)"
            )
            conn.commit()
            conn.close()

            with PilotStore(db_path, reset_live_on_boot=True, clock=lambda: 1700000100.0) as store:
                cfg = store.get_config()
                self.assertFalse(cfg.live_enabled)  # Lock #4 boot reset intact!
                self.assertTrue(cfg.auto_keepalive_enabled)
                self.assertFalse(cfg.auto_relogin_enabled)  # Strictly opt-in!
                self.assertEqual(cfg.keepalive_interval_sec, PILOT_DEFAULT_KEEPALIVE_INTERVAL_SEC)
                self.assertEqual(cfg.max_stake_eur, 10)

                st = store.build_status(now_ts=1700000100.0)
                self.assertTrue(st["auto_keepalive_enabled"])
                self.assertFalse(st["auto_relogin_enabled"])
                self.assertEqual(st["keepalive_interval_sec"], 1200)
                self.assertEqual(st["keepalive_stagger_sec"], 25)
                self.assertEqual(st["relogin_cooldown_sec"], 1200)
                self.assertTrue(st["sessions"]["FortunaSK"]["logged_in"])
                self.assertEqual(st["sessions"]["FortunaSK"]["balance_minor"], 4200)
                self.assertFalse(st["sessions"]["FortunaSK"]["manual_vnc_required"])
                self.assertEqual(st["sessions"]["FortunaSK"]["keepalive_status"], "idle")

                # Validate config toggles & bounds
                st2 = store.update_config(
                    {"auto_keepalive_enabled": False, "auto_relogin_enabled": True, "keepalive_interval_sec": 900},
                    now_ts=1700000110.0,
                )
                self.assertFalse(st2["auto_keepalive_enabled"])
                self.assertTrue(st2["auto_relogin_enabled"])
                self.assertEqual(st2["keepalive_interval_sec"], 900)

                for bad_patch in (
                    {"auto_keepalive_enabled": "yes"},
                    {"auto_relogin_enabled": 1},
                    {"keepalive_interval_sec": 120},
                    {"keepalive_interval_sec": 9999},
                    {"keepalive_interval_sec": True},
                ):
                    with self.assertRaises(PilotValidationError):
                        store.update_config(bad_patch, now_ts=1700000120.0)

    def test_defer_preserves_session_and_relogin_failure_persists_cooldown_across_restart(self) -> None:
        t = 1765900000.0
        with tempfile.TemporaryDirectory(prefix="pilot_r22_cd_") as td:
            db_path = Path(td) / "pilot_state.sqlite3"
            env_live = {"PHASE_B_LIVE_EXECUTION": "1"}
            with PilotStore(db_path, env=env_live, clock=lambda: t) as store:
                for bm in ("FortunaSK", "NikeSK"):
                    store.update_session_state(
                        bm,
                        SessionHealthResult(
                            bookmaker=bm,
                            status=PilotSessionStatus.LOGGED_IN,
                            logged_in=True,
                            checked_at=t,
                            balance_minor=5000,
                        ),
                        now_ts=t,
                    )
                store.update_config({"mode": "live"}, now_ts=t, env=env_live)

                # CPU PSI defer MUST NOT overwrite logged_in, checked_at, balance, or halt live pilot!
                d_sess = store.record_keepalive_defer(
                    "NikeSK", status="deferred_cpu_psi", reason="cpu_psi_high", now_ts=t + 10
                )
                self.assertTrue(d_sess.logged_in)
                self.assertEqual(d_sess.balance_minor, 5000)
                self.assertEqual(d_sess.checked_at, t)
                self.assertEqual(d_sess.keepalive_status, "deferred_cpu_psi")
                self.assertFalse(store.get_config().halted)
                self.assertTrue(store.get_config().live_enabled)

                # Relogin failure MUST latch manual_vnc_required, durable >=20m cooldown, AND halt live pilot!
                f_sess, halted = store.record_relogin_failure(
                    "NikeSK",
                    reason="challenge_2fa",
                    attempted_at=t + 20,
                    cooldown_sec=PILOT_RELOGIN_COOLDOWN_SEC,
                    now_ts=t + 20,
                )
                self.assertTrue(halted)
                self.assertTrue(f_sess.manual_vnc_required)
                self.assertTrue(f_sess.needs_attention)
                self.assertFalse(f_sess.logged_in)
                self.assertEqual(f_sess.auto_relogin_status, "manual_vnc_required")
                self.assertEqual(f_sess.auto_relogin_reason, "challenge_2fa")
                self.assertGreaterEqual(f_sess.auto_relogin_cooldown_until or 0.0, t + 20 + 1200)
                self.assertTrue(store.get_config().halted)
                self.assertFalse(store.get_config().live_enabled)

            # Reopen SQLite from disk -> cooldown & manual_vnc_required survive restart!
            with PilotStore(db_path, env=env_live, clock=lambda: t + 120) as store2:
                st = store2.build_status(now_ts=t + 120)
                nk = st["sessions"]["NikeSK"]
                self.assertTrue(nk["manual_vnc_required"])
                self.assertEqual(nk["auto_relogin_status"], "manual_vnc_required")
                self.assertGreaterEqual(nk["auto_relogin_cooldown_remaining_sec"], 1099)

                # Manual VNC login verified -> clears manual_vnc_required & cooldown!
                store2.update_session_state(
                    "NikeSK",
                    {"status": "logged_in", "logged_in": True, "balance_minor": 5100, "last_checked_at": t + 130},
                    now_ts=t + 130,
                )
                st_ok = store2.build_status(now_ts=t + 130)
                nk_ok = st_ok["sessions"]["NikeSK"]
                self.assertTrue(nk_ok["logged_in"])
                self.assertFalse(nk_ok["manual_vnc_required"])
                self.assertEqual(nk_ok["auto_relogin_cooldown_remaining_sec"], 0)
                self.assertEqual(nk_ok["auto_relogin_status"], "idle")


# ---------------------------------------------------------------------------
# 2. PilotSessionKeeper Serialized Keep-Alive & 1-Attempt Relogin Tests
# ---------------------------------------------------------------------------


class TestPilotSessionKeeper(unittest.TestCase):
    def test_nike_late_check_preserves_defer_evidence_and_reports_one_loss(self):
        now = 1765920000.0
        bridge = _FakeSessionBridge()
        tg = _MockTelegramCapture()
        deferred = {"deferred": True, "defer_reason": "mem_low"}
        guest = {"bookmaker": "NikeSK", "status": "logged_out", "logged_in": False, "guest_detected": True}
        bridge.keepalive_replies["NikeSK"] = [deferred, deferred, guest]
        with PilotStore(":memory:", clock=lambda: now) as store:
            store.update_session_state("NikeSK", {"status": "logged_in", "logged_in": True,
                                       "last_checked_at": now, "last_keepalive_at": now}, now_ts=now)
            keeper = PilotSessionKeeper(store, bridge, telegram_notifier=PilotTelegramNotifier(sender=tg))
            with self.assertLogs("surebet.execution.pilot_session_keeper", level="WARNING") as logs:
                for delay in (1200, 1230):
                    keeper.run_cycle(now_ts=now + delay, bookmakers=("NikeSK",))
                    self.assertEqual(store.get_session("NikeSK").checked_at, now)
                lost = keeper.run_cycle(now_ts=now + 2040, bookmakers=("NikeSK",))
            self.assertEqual(lost["NikeSK"]["outcome"], "logged_out")
            self.assertEqual(sum("mem_low" in line for line in logs.output), 1)
            self.assertTrue(any("via=session" in line and "logged_out" in line and "2040" in line for line in logs.output))
            # Auto-login is off: a later check may find the operator's login, but never logs in itself.
            keeper.run_cycle(now_ts=now + 3600, bookmakers=("NikeSK",))
            keeper.run_cycle(now_ts=now + 3610, force=True, bookmakers=("NikeSK",))
            self.assertEqual(len(tg.sent), 1)
            self.assertFalse(store.get_config().halted)
            self.assertNotIn(("relogin", "NikeSK"), bridge.calls)

    def test_guest_proof_survives_local_relogin_deferral_and_rechecks_before_fallback(self):
        now = 1765920000.0
        bm = "NikeSK"
        guest = {"bookmaker": bm, "status": "logged_out", "logged_in": False, "guest_detected": True}
        deferred = {"deferred": True, "defer_reason": "cpu_psi_high", "relogin_attempted": False}
        for recovered in (False, True):
            with self.subTest(recovered=recovered), PilotStore(":memory:", clock=lambda: now) as store:
                store.update_session_state(bm, {"status": "logged_in", "logged_in": True, "last_checked_at": now})
                store.update_config({"auto_relogin_enabled": True})
                bridge = _FakeSessionBridge()
                ok = {"bookmaker": bm, "logged_in": True, "status": "logged_in"}
                bridge.keepalive_replies[bm] = [guest, ok if recovered else guest]
                bridge.relogin_replies[bm] = [deferred, {**ok, "relogin_attempted": True}]
                keeper = PilotSessionKeeper(store, bridge)
                result = keeper.run_cycle(now_ts=now + 900, bookmakers=(bm,))[bm]
                self.assertFalse(result["logged_in"])
                self.assertFalse(result["relogin_attempted"])
                sess = store.get_session(bm)
                self.assertEqual(sess.status, PilotSessionStatus.LOGGED_OUT)
                self.assertFalse(sess.logged_in)
                self.assertEqual(sess.keepalive_status, "deferred_cpu_psi")
                self.assertIsNone(sess.auto_relogin_attempted_at)
                self.assertEqual(keeper.run_cycle(now_ts=now + 930, bookmakers=(bm,)), {})
                keeper.run_cycle(now_ts=now + 1200, bookmakers=(bm,))
                self.assertTrue(store.get_session(bm).logged_in)
                self.assertEqual(bridge.calls[2:], [("keepalive", bm)] + ([] if recovered else [("relogin", bm)]))

    def test_unknown_health_never_triggers_relogin_or_renews_session(self):
        now = 1765920000.0
        for reply in ({"status": "unknown"}, {"status": "logged_out", "logged_in": False, "guest_detected": False},
                      {"status": "logged_in", "logged_in": "false"},
                      {"status": "logged_in", "logged_in": True, "bookmaker": "FortunaSK"},
                      {"ok": False, "status": "logged_in", "logged_in": True}):
            with self.subTest(reply=reply), PilotStore(":memory:", clock=lambda: now) as store:
                store.update_config({"auto_relogin_enabled": True}, now_ts=now)
                bridge = _FakeSessionBridge()
                bridge.keepalive_replies["NikeSK"] = [reply]
                result = PilotSessionKeeper(store, bridge).run_cycle(force=True, bookmakers=("NikeSK",))
                self.assertEqual(bridge.calls, [("keepalive", "NikeSK")])
                self.assertEqual(result["NikeSK"]["outcome"], "manual_vnc_required")
                self.assertIsNone(store.get_session("NikeSK").last_keepalive_at)

    def test_expired_vnc_requires_positive_inactivity_before_checks_resume(self) -> None:
        now = 1765910000.0
        bridge = _FakeSessionBridge()
        with PilotStore(":memory:", clock=lambda: now) as store:
            store.update_session_state("Tipos", {"status": "login_in_progress", "login_active": True},
                                       now_ts=now - 3600)
            store.update_session_state("NikeSK", {"status": "logged_in", "logged_in": True}, now_ts=now - 680)
            keeper = PilotSessionKeeper(store, bridge, clock=lambda: now, sleep_fn=lambda _: None)
            state = {"ok": True, "bookmaker": "Tipos", "schema": "surebet.phase_b.vnc_login_status.v1",
                     "started_at": None, "checked_at": now,
                     "last_checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                     "status": "inactive", "active": False, "active_units": [], "dry_run": False}
            bridge.login_status = lambda bk: state
            for extra in ({}, {"vnc_service_active": True}, {"vnc_service_active": False, "bookmaker": "NikeSK"},
                          {"bookmaker": "Tipos", "active_units": ["other"]}):
                state.update(extra)
                keeper.run_cycle()
                self.assertTrue(store.get_session("Tipos").login_active)
                self.assertEqual(bridge.calls, [])
            state["active_units"] = []
            bridge.check = lambda bm: bridge.calls.append(("check", bm)) or {"ok": True, "bookmaker": bm}
            keeper.run_cycle()
            self.assertFalse(store.get_session("Tipos").login_active)
            self.assertFalse(store.get_session("Tipos").logged_in)
            self.assertEqual(bridge.calls, [("check", "Tipos")])
            self.assertTrue(store.get_session("Tipos").needs_attention)
            keeper.run_cycle(bookmakers=("NikeSK",))
            self.assertEqual(bridge.calls, [("check", "Tipos"), ("keepalive", "NikeSK")])
            self.assertEqual(store.get_session("NikeSK").checked_at, now)

    def test_tipos_periodic_probe_never_uses_warm_slot_or_retries_challenge(self) -> None:
        now = 1765910000.0
        bridge = _FakeSessionBridge()
        seen = []
        def check(bm):
            seen.append(bm)
            return {"bookmaker": bm, "ok": True, "status": "needs_attention",
                    "gate_kind": "challenge_2fa", "logged_in": False, "guest_detected": True}
        bridge.check = check
        with PilotStore(":memory:", clock=lambda: now) as store:
            store.update_session_state("Tipos", {"status": "logged_in", "logged_in": True}, now_ts=now - 700)
            keeper = PilotSessionKeeper(store, bridge, clock=lambda: now, sleep_fn=lambda _: None)
            keeper._startup_reconciled_non_live.update(("TipsportSK", "Synottip", "Stake", "MonacoBetSK"))
            keeper.run_cycle()
            keeper.run_cycle(now_ts=now + 1800)
            self.assertEqual(seen, ["Tipos"])
            self.assertEqual(bridge.calls, [])
            self.assertTrue(store.get_session("Tipos").manual_vnc_required)

    def test_serialized_keepalive_stagger_and_balance_update(self) -> None:
        now = 1765910000.0
        sleeps: list[float] = []
        bridge = _FakeSessionBridge()
        bridge.keepalive_replies["FortunaSK"] = [
            {"ok": True, "bookmaker": "FortunaSK", "status": "logged_in", "logged_in": True, "currency": "EUR", "checked_at": now, "balance_minor": 7350}
        ]
        bridge.keepalive_replies["NikeSK"] = [
            {"ok": True, "bookmaker": "NikeSK", "status": "logged_in", "logged_in": True, "currency": "EUR", "checked_at": now, "balance_minor": 8120}
        ]
        with PilotStore(":memory:", clock=lambda: now) as store:
            for bm in ("FortunaSK", "NikeSK"):
                store.update_session_state(
                    bm,
                    SessionHealthResult(
                        bookmaker=bm,
                        status=PilotSessionStatus.LOGGED_IN,
                        logged_in=True,
                        checked_at=now - 1300.0,  # > 1200s interval -> due!
                        balance_minor=5000,
                    ),
                    now_ts=now - 1300.0,
                )
            keeper = PilotSessionKeeper(
                store,
                bridge,
                stagger_sec=25.0,
                clock=lambda: now,
                sleep_fn=sleeps.append,
            )
            keeper._startup_reconciled_non_live.update(("Tipos", "TipsportSK", "Synottip", "Stake", "MonacoBetSK"))
            res = keeper.run_cycle(now_ts=now, force=False)
            self.assertEqual(bridge.calls, [("keepalive", "FortunaSK"), ("keepalive", "NikeSK")])
            self.assertEqual(sleeps, [25.0])  # >= 20s stagger enforced between FortunaSK and NikeSK!
            self.assertEqual(res["FortunaSK"]["outcome"], "ok")
            self.assertEqual(res["NikeSK"]["outcome"], "ok")

            st = store.build_status(now_ts=now)
            self.assertEqual(st["sessions"]["FortunaSK"]["balance_minor"], 7350)
            self.assertEqual(st["sessions"]["FortunaSK"]["last_keepalive_at"], now)
            self.assertEqual(st["sessions"]["FortunaSK"]["keepalive_status"], "ok")
            self.assertEqual(st["sessions"]["NikeSK"]["balance_minor"], 8120)
            self.assertEqual(st["sessions"]["NikeSK"]["last_checked_at"], now)

            # Immediate second tick (not due yet) -> 0 browser calls!
            bridge.calls.clear()
            res2 = keeper.run_cycle(now_ts=now + 60.0, force=False)
            self.assertEqual(res2, {})
            self.assertEqual(bridge.calls, [])

    def test_keepalive_skips_cleanly_on_cpu_psi_busy_vnc_and_active_attempt(self) -> None:
        now = 1765920000.0
        bridge = _FakeSessionBridge()
        bridge.keepalive_replies["FortunaSK"] = [
            {"ok": True, "deferred": True, "defer_reason": "cpu_psi_high", "keepalive_status": "deferred_cpu_psi"}
        ]
        bridge.keepalive_replies["NikeSK"] = [
            {"ok": True, "deferred": True, "defer_reason": "lock_busy", "keepalive_status": "deferred_busy"}
        ]
        with PilotStore(":memory:", clock=lambda: now) as store:
            for bm in ("FortunaSK", "NikeSK"):
                store.update_session_state(
                    bm,
                    SessionHealthResult(
                        bookmaker=bm,
                        status=PilotSessionStatus.LOGGED_IN,
                        logged_in=True,
                        checked_at=now - 1500.0,
                        balance_minor=4500,
                    ),
                    now_ts=now - 1500.0,
                )
            keeper = PilotSessionKeeper(store, bridge, clock=lambda: now, sleep_fn=lambda _: None)
            res = keeper.run_cycle(now_ts=now, force=False)
            self.assertEqual(res["FortunaSK"]["outcome"], "deferred_cpu_psi")
            self.assertEqual(res["NikeSK"]["outcome"], "deferred_busy")
            st = store.build_status(now_ts=now)
            # Logged-in state and balances untouched!
            self.assertTrue(st["sessions"]["FortunaSK"]["logged_in"])
            self.assertEqual(st["sessions"]["FortunaSK"]["keepalive_status"], "deferred_cpu_psi")
            self.assertTrue(st["sessions"]["NikeSK"]["logged_in"])
            self.assertEqual(st["sessions"]["NikeSK"]["keepalive_status"], "deferred_busy")
            self.assertFalse(st["halted"])

            # Active VNC -> skips with 0 bridge calls and outcome="deferred_busy" (matches UI contract)
            bridge.calls.clear()
            store.update_session_state(
                "FortunaSK",
                {"status": "login_in_progress", "logged_in": False, "login_active": True, "last_checked_at": now},
                now_ts=now,
            )
            res_vnc = keeper.run_cycle(now_ts=now + 10.0, force=True)
            self.assertEqual(bridge.calls, [])
            self.assertEqual(res_vnc["NikeSK"]["outcome"], "deferred_busy")
            self.assertEqual(res_vnc["NikeSK"]["detail"], "vnc_login_active")

            # Cooldown without manual_vnc_required -> outcome="logged_out", detail="cooldown_active"
            store.update_session_state(
                "FortunaSK",
                {
                    "status": "logged_out",
                    "logged_in": False,
                    "login_active": False,
                    "manual_vnc_required": False,
                    "auto_relogin_cooldown_until": now + 900.0,
                    "last_checked_at": now + 15.0,
                },
                now_ts=now + 15.0, confirmed_vnc_stop=True,
            )
            store.update_config({"auto_relogin_enabled": True}, now_ts=now + 15.0)
            bridge.keepalive_replies["FortunaSK"] = [
                {"ok": True, "bookmaker": "FortunaSK", "status": "logged_out", "logged_in": False, "guest_detected": True}
            ]
            res_cd = keeper.run_cycle(now_ts=now + 20.0, force=True, bookmakers=("FortunaSK",))
            self.assertEqual(bridge.calls, [("keepalive", "FortunaSK")])
            self.assertEqual(res_cd["FortunaSK"]["outcome"], "logged_out")
            self.assertEqual(res_cd["FortunaSK"]["detail"], "cooldown_active")

    def test_auto_relogin_1_attempt_success_and_circuit_breaker_zero_retry_loop(self) -> None:
        now = 1765930000.0
        env_live = {"PHASE_B_LIVE_EXECUTION": "1"}
        tg_cap = _MockTelegramCapture()
        notifier = PilotTelegramNotifier(sender=tg_cap, clock=lambda: now)
        bridge = _FakeSessionBridge()

        with PilotStore(":memory:", env=env_live, clock=lambda: now) as store:
            for bm in ("FortunaSK", "NikeSK"):
                store.update_session_state(
                    bm,
                    SessionHealthResult(
                        bookmaker=bm,
                        status=PilotSessionStatus.LOGGED_IN,
                        logged_in=True,
                        checked_at=now - 10.0,
                        balance_minor=5000,
                    ),
                    now_ts=now - 10.0,
                )
            store.update_config({"mode": "live", "auto_relogin_enabled": True}, now_ts=now, env=env_live)

            # Case A: FortunaSK logged out -> 1-attempt autofill relogin SUCCEEDS (no halt, no alert!)
            # Case B: NikeSK logged out -> 1-attempt autofill hits 2FA -> manual_vnc_required + cooldown + HALT + 1 alert!
            bridge.keepalive_replies["FortunaSK"] = [
                {"ok": True, "bookmaker": "FortunaSK", "status": "logged_out", "logged_in": False, "guest_detected": True}
            ]
            bridge.relogin_replies["FortunaSK"] = [
                {
                    "ok": True,
                    "bookmaker": "FortunaSK",
                    "status": "logged_in",
                    "logged_in": True,
                    "relogin_attempted": True,
                    "auto_relogin_status": "ok",
                    "auto_relogin_reason": "ok",
                    "currency": "EUR", "checked_at": now, "balance_minor": 9100,
                }
            ]
            bridge.keepalive_replies["NikeSK"] = [
                {"ok": True, "bookmaker": "NikeSK", "status": "logged_out", "logged_in": False, "guest_detected": True}
            ]
            bridge.relogin_replies["NikeSK"] = [
                {
                    "ok": True,
                    "bookmaker": "NikeSK",
                    "status": "needs_attention",
                    "logged_in": False,
                    "needs_attention": True,
                    "manual_vnc_required": True,
                    "relogin_attempted": True,
                    "auto_relogin_status": "manual_vnc_required",
                    "auto_relogin_reason": "challenge_2fa",
                }
            ]

            check_time = now + 1300.0
            bridge.relogin_replies["FortunaSK"][0]["checked_at"] = check_time
            keeper = PilotSessionKeeper(
                store,
                bridge,
                telegram_notifier=notifier,
                clock=lambda: check_time,
                sleep_fn=lambda _: None,
            )
            res = keeper.run_cycle(now_ts=check_time, force=False)
            self.assertEqual(res["FortunaSK"]["outcome"], "relogin_ok")
            self.assertTrue(res["FortunaSK"]["relogin_attempted"])
            self.assertEqual(res["NikeSK"]["outcome"], "manual_vnc_required")
            self.assertTrue(res["NikeSK"]["manual_vnc_required"])

            st = store.build_status(now_ts=now + 1300.0, env=env_live)
            self.assertTrue(st["sessions"]["FortunaSK"]["logged_in"])
            self.assertEqual(st["sessions"]["FortunaSK"]["balance_minor"], 9100)
            self.assertEqual(st["sessions"]["FortunaSK"]["auto_relogin_status"], "ok")
            self.assertFalse(st["sessions"]["NikeSK"]["logged_in"])
            self.assertTrue(st["sessions"]["NikeSK"]["manual_vnc_required"])
            self.assertEqual(st["sessions"]["NikeSK"]["auto_relogin_status"], "manual_vnc_required")
            self.assertEqual(st["sessions"]["NikeSK"]["auto_relogin_reason"], "challenge_2fa")
            self.assertGreaterEqual(st["sessions"]["NikeSK"]["auto_relogin_cooldown_remaining_sec"], 1200)
            # Live pilot was armed -> MUST be halted immediately!
            self.assertTrue(st["halted"])
            self.assertFalse(st["live_enabled"])
            # Strictly 1 Slovak Telegram alert!
            self.assertEqual(len(tg_cap.sent), 1)
            self.assertIn("VNC", tg_cap.sent[0])
            self.assertIn("Niké", tg_cap.sent[0])
            self.assertIn("2FA", tg_cap.sent[0])

            # Repeated manual keep-alive during cooldown -> ZERO extra relogin attempts, ZERO extra alerts!
            bridge.calls.clear()
            bridge.keepalive_replies["NikeSK"] = [
                {"ok": True, "bookmaker": "NikeSK", "status": "logged_out", "logged_in": False, "guest_detected": True}
            ]
            res2 = keeper.run_cycle(now_ts=now + 1400.0, force=True, bookmakers=("NikeSK",))
            self.assertEqual(bridge.calls, [("keepalive", "NikeSK")])  # NO relogin call!
            self.assertEqual(res2["NikeSK"]["outcome"], "manual_vnc_required")
            self.assertEqual(len(tg_cap.sent), 1)  # Still strictly 1 alert!


# ---------------------------------------------------------------------------
# 3. PilotEngine Pre-Execution Relogin Hook Tests
# ---------------------------------------------------------------------------


class TestPilotEnginePreExecReloginHook(unittest.TestCase):
    def test_preexec_hook_recovers_logged_out_or_halts_once_with_single_alert(self) -> None:
        from .tests_live_settlement import SimulatedEngine, lab_opp

        now = 1765940000.0
        env_live = {"PHASE_B_LIVE_EXECUTION": "1"}
        with tempfile.TemporaryDirectory(prefix="pilot_r22_preexec_") as td:
            db_path = Path(td) / "pilot_state.sqlite3"
            j_path = Path(td) / "pilot_journal.sqlite3"
            audit_dir = Path(td) / "audit"
            tg_cap = _MockTelegramCapture()
            notifier = PilotTelegramNotifier(sender=tg_cap, clock=lambda: now)
            bridge = _FakeSessionBridge()

            class _FlakyAuthAdapter(MockPilotAdapter):
                def __init__(self, bm: str, *, logged_out_first: bool = False) -> None:
                    super().__init__(
                        bm,
                        balance_minor=5000,
                        prepare_odds=Decimal("2.15"),
                        submit_accepted_odds=Decimal("2.15"),
                    )
                    self._logged_out_first = logged_out_first

                def check_session_health(self, *, response_meta=None, audit=None, leg=None):
                    del response_meta, audit, leg
                    if self._logged_out_first:
                        return SessionHealthResult(
                            bookmaker=self.bookmaker,
                            status=PilotSessionStatus.LOGGED_OUT,
                            logged_in=False,
                            checked_at=now,
                            detail="idle_logout",
                        )
                    return super().check_session_health()

            with PilotStore(db_path, env=env_live, clock=lambda: now) as store, ExecutionJournal(j_path) as journal:
                audit_store = PilotAuditStore(audit_dir)
                for bm in ("FortunaSK", "NikeSK"):
                    store.update_session_state(
                        bm,
                        SessionHealthResult(
                            bookmaker=bm,
                            status=PilotSessionStatus.LOGGED_IN,
                            logged_in=True,
                            checked_at=now,
                            balance_minor=5000,
                        ),
                        now_ts=now,
                    )
                # Fixed epoch 1765940000.0 is 03:53 CET; disable active_hours_enabled for this relogin-only test.
                store.update_config(
                    {"mode": "live", "auto_relogin_enabled": True, "active_hours_enabled": False},
                    now_ts=now,
                    env=env_live,
                )

                keeper = PilotSessionKeeper(store, bridge, telegram_notifier=notifier, clock=lambda: now)
                from .tests_pilot_engine import _test_ledger
                ledger, ledger_bridge = _test_ledger(td, lambda: now)
                self.addCleanup(ledger.close)
                f_ad = _FlakyAuthAdapter("FortunaSK", logged_out_first=False)
                n_ad = _FlakyAuthAdapter("NikeSK", logged_out_first=True)
                engine = SimulatedEngine(
                    store=store,
                    journal=journal,
                    audit_store=audit_store,
                    fortuna_adapter=f_ad,
                    nike_adapter=n_ad,
                    ledger_bridge=ledger_bridge,
                    telegram_notifier=notifier,
                    session_keeper=keeper,
                    env=env_live,
                    clock=lambda: now,
                )

                # Case 1: Pre-exec relogin FAILS (autofill_empty) -> halts live pilot, sends STRICTLY 1 Telegram alert!
                bridge.relogin_replies["NikeSK"] = [
                    {
                        "ok": True,
                        "bookmaker": "NikeSK",
                        "status": "needs_attention",
                        "logged_in": False,
                        "needs_attention": True,
                        "manual_vnc_required": True,
                        "relogin_attempted": True,
                        "auto_relogin_status": "manual_vnc_required",
                        "auto_relogin_reason": "autofill_empty",
                    }
                ]
                res_fail = engine.execute_opportunity(lab_opp(_make_live_opp(now)), now_ts=now)
                self.assertFalse(res_fail.allowed)
                self.assertTrue(res_fail.halt_triggered)
                self.assertEqual(len(tg_cap.sent), 1)  # Strictly 1 alert (NO duplicate from _trigger_halt!)
                self.assertTrue(store.get_session("NikeSK").manual_vnc_required)
                self.assertTrue(store.get_config().halted)

                # Reset via manual VNC check + acknowledge halt -> now test Case 2: Pre-exec relogin SUCCEEDS!
                now += 1300  # Two submitted logins are always at least 1200 s apart.
                store.update_session_state("FortunaSK", {"status": "logged_in", "logged_in": True, "balance_minor": 5000,
                                                         "last_checked_at": now}, now_ts=now)
                store.update_session_state(
                    "NikeSK",
                    {"status": "logged_in", "logged_in": True, "balance_minor": 5000, "last_checked_at": now + 20},
                    now_ts=now + 20,
                )
                store.update_config({"acknowledge_halt": True}, now_ts=now + 21, env=env_live)
                store.update_config({"mode": "live"}, now_ts=now + 22, env=env_live)
                bridge.relogin_replies["NikeSK"] = [
                    {
                        "ok": True,
                        "bookmaker": "NikeSK",
                        "status": "logged_in",
                        "logged_in": True,
                        "relogin_attempted": True,
                        "auto_relogin_status": "ok",
                        "auto_relogin_reason": "ok",
                        "balance_minor": 5500,
                    }
                ]
                # Case 2: Pre-exec relogin SUCCEEDS -> seamless live execution (HEDGED, zero halt!)
                res_ok = engine.execute_opportunity(lab_opp(_make_live_opp(now + 25)), now_ts=now + 25,
                                                     dispatch_claim=lambda at: True)
                self.assertTrue(res_ok.allowed)
                self.assertEqual(res_ok.status, PilotAttemptStatus.HEDGED)
                self.assertFalse(store.get_config().halted)

                # Case 3: Pre-exec relogin deferred by CPU PSI -> aborts cleanly WITHOUT halting or burning cooldown!
                now += 1300
                for book in ("FortunaSK", "NikeSK"):
                    store.update_session_state(book, {"status": "logged_in", "logged_in": True, "balance_minor": 5000,
                                                      "last_checked_at": now + 30}, now_ts=now + 30)
                bridge.relogin_replies["NikeSK"] = [
                    {"ok": True, "deferred": True, "defer_reason": "cpu_psi_high", "keepalive_status": "deferred_cpu_psi", "submit_started": False}
                ]
                res_def = engine.execute_opportunity(lab_opp(_make_live_opp(now + 40)), now_ts=now + 40)
                self.assertFalse(res_def.allowed)
                self.assertFalse(res_def.halt_triggered)
                self.assertIn("cpu_psi_guard", res_def.blocks)
                self.assertFalse(store.get_config().halted)
                self.assertFalse(store.get_session("NikeSK").manual_vnc_required)


# ---------------------------------------------------------------------------
# 4. Static Security & AST Invariant Audit
# ---------------------------------------------------------------------------


class TestSessionResilienceSecurityInvariants(unittest.TestCase):
    def test_zero_sqlite_or_credential_db_reads_or_password_extraction(self) -> None:
        for path in (RELOGIN_MOD_PATH, RELOGIN_CLI, KEEPER_MOD_PATH, BROKER_CLI):
            src = path.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertNotEqual(alias.name, "sqlite3", f"Forbidden sqlite3 import in {path}")
                elif isinstance(node, ast.ImportFrom):
                    self.assertNotEqual(node.module, "sqlite3", f"Forbidden sqlite3 import in {path}")
                elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    if path in (RELOGIN_MOD_PATH, RELOGIN_CLI):
                        self.assertNotIn(
                            node.func.attr,
                            ("input_value", "screenshot", "outer_html"),
                            f"Forbidden DOM/value/screenshot call .{node.func.attr}() in {path}",
                        )
            # Never open Login Data or Cookies files!
            self.assertNotRegex(src, r"""open\([^)]*(?:Login Data|Cookies)""", f"Forbidden credential file open in {path}")

    def test_network_disable_failure_fails_closed_with_zero_clicks(self) -> None:
        """If Network.disable fails on a CDP driver, run_autofill_relogin MUST abort fail-closed (0 clicks)."""
        clicks: list[str] = []

        class _FakeBtn:
            def is_visible(self) -> bool:
                return True

            def is_enabled(self) -> bool:
                return True

            def click(self, **_kw) -> None:
                clicks.append("clicked")

            def inner_text(self) -> str:
                return "Prihlásiť"

        class _FailingNetworkDisableDriver:
            url = "https://www.ifortuna.sk/stavkovanie"

            def title(self) -> str:
                return "Fortuna SK"

            def goto(self, url: str, **_kw):
                return {"url": url, "status": 200}

            def query_all(self, selector: str):
                if selector == "button#login-btn":
                    return [_FakeBtn()]
                return []

            def wait_ms(self, _ms: int) -> None:
                pass

            def eval_json_readonly(self, _expr: str):
                return {"gateKind": None, "gateReason": "ok"}

            def _send(self, method: str, _params=None):
                if method == "Network.disable":
                    raise RuntimeError("cdp_network_disable_failed")
                return {}

        res = run_autofill_relogin(_FailingNetworkDisableDriver(), "FortunaSK", settle_sec=0.2)
        self.assertFalse(res["logged_in"])
        self.assertTrue(res["manual_vnc_required"])
        self.assertEqual(res["auto_relogin_reason"], "network_disable_failed")
        self.assertEqual(res["submit_clicks"], 0)
        self.assertEqual(clicks, [])

    def test_zero_cpu_quota_anywhere_in_deploy_phase_b(self) -> None:
        import re as _re

        deploy_root = REPO_ROOT / "deploy" / "phase-b"
        active_quota_re = _re.compile(r"^\s*(?:-\s*p\s*)?[\"']?CPUQuota=")
        for path in sorted(deploy_root.rglob("*")):
            if path.is_dir() or path.suffix in (".pyc", ".md") or "__pycache__" in path.parts:
                continue
            if path.name in ("test_deploy_phase_b.py", "test_readonly_pilot.py", "test_pilot_broker.py", "verify-offline.sh", "verify-readonly-pilot.sh"):
                continue
            text = path.read_text(encoding="utf-8")
            for lineno, raw in enumerate(text.splitlines(), start=1):
                stripped = raw.strip()
                if stripped.startswith("#"):
                    continue
                if "systemd" in path.parts:
                    self.assertNotIn("CPUQuota=", stripped, f"Active CPUQuota= in systemd unit {path}:{lineno}")
                else:
                    self.assertIsNone(
                        active_quota_re.search(stripped),
                        f"Active CPUQuota= directive found in {path}:{lineno}: {stripped!r}",
                    )


# ---------------------------------------------------------------------------
# 5. Real Offline Headless Chromium E2E Tests (Mock FortunaSK & NikeSK Pages)
# ---------------------------------------------------------------------------


_CANARY_PASSWORD = "CANARY_NO_LEAK_PW_88421!"


class _MockBookmakerState:
    def __init__(self) -> None:
        self.scenario: str = "fortuna_autofill_ok"
        self.logged_in_tokens: set[str] = set()
        self.submit_count: int = 0
        self.last_post_had_canary_pw: bool = False
        self.gesture_beacons: int = 0
        self.requests: list[tuple[str, str, str]] = []


def _js_charcodes_expr(val: str) -> str:
    if not val:
        return "''"
    return "String.fromCharCode(" + ",".join(str(ord(c)) for c in val) + ")"


def _make_mock_handler(state: _MockBookmakerState):
    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            del fmt, args

        def _is_authed(self) -> bool:
            cookie = self.headers.get("Cookie") or ""
            return any(f"sid={tok}" in cookie for tok in state.logged_in_tokens)

        def do_GET(self) -> None:
            state.requests.append(("GET", self.path, self.headers.get("Cookie") or ""))
            sc = state.scenario
            authed = self._is_authed()

            if self.path.startswith("/fortuna"):
                if authed or sc == "fortuna_already_logged_in":
                    html = """<!doctype html><html><head><title>Fortuna SK</title></head><body>
                    <header id="header">
                      <div id="user-box-view"><div id="user-box"><span class="money">42,50 €</span></div></div>
                      <button id="my-account-button">Účet</button>
                    </header>
                    <input type="password" style="display:none" value="" />
                    </body></html>"""
                else:
                    pw_val = _CANARY_PASSWORD if sc in ("fortuna_autofill_ok", "fortuna_2fa_after_submit", "fortuna_login_error") else ""
                    user_val = "demo_owner" if pw_val else ""
                    captcha_html = '<div class="g-recaptcha" data-sitekey="mock">CAPTCHA</div>' if sc == "fortuna_captcha_modal" else ""
                    html = f"""<!doctype html><html><head><title>Fortuna SK</title></head><body>
                    <header id="header">
                      <button id="login-btn" onclick="openLogin()">Prihlásiť</button>
                      <a href="/registracia">Registrácia</a>
                    </header>
                    <div id="login-modal" style="display:none; width:360px; height:240px;">
                      {captcha_html}
                      <form id="login-form" method="POST" action="/fortuna/login">
                        <input id="u" name="username" type="text" autocomplete="username" value="" />
                        <input id="p" name="password" type="password" autocomplete="current-password" value="" />
                        <button type="submit" data-test="login-submit">Prihlásiť sa</button>
                      </form>
                    </div>
                    <script>
                      function openLogin() {{
                        document.getElementById('login-modal').style.display = 'block';
                        setTimeout(function() {{
                          document.getElementById('u').value = {json.dumps(user_val)};
                          document.getElementById('p').value = {_js_charcodes_expr(pw_val)};
                        }}, 150);
                      }}
                    </script>
                    </body></html>"""
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                if sc == "fortuna_already_logged_in":
                    state.logged_in_tokens.add("f_sess_1")
                    self.send_header("Set-Cookie", "sid=f_sess_1; Path=/; Max-Age=3600")
                self.end_headers()
                self.wfile.write(html.encode("utf-8"))
                return

            if self.path.startswith("/nike"):
                if authed or sc == "nike_already_logged_in":
                    html = """<!doctype html><html><head><title>Niké SK</title></head><body>
                    <header data-atid="header-container">
                      <span data-atid="infobox-username">demo_owner</span>
                      <span data-atid="infobox-deposit-value">88,20 €</span>
                    </header>
                    </body></html>"""
                else:
                    pw_val = _CANARY_PASSWORD if sc in ("nike_autofill_ok", "nike_2fa_after_submit") else ""
                    user_val = "demo_owner" if pw_val else ""
                    html = f"""<!doctype html><html><head><title>Niké SK</title></head><body>
                    <header data-atid="header-container">
                      <button data-atid="header-login-button" onclick="openNikeLogin()">Prihlásiť sa</button>
                      <button data-atid="registracia">Registrácia</button>
                    </header>
                    <div id="nike-login-dialog" role="dialog" style="display:none; width:360px; height:240px;">
                      <form id="nike-form" method="POST" action="/nike/login">
                        <input id="nu" name="nick" type="text" autocomplete="username" value="" />
                        <input id="np" name="password" type="password" autocomplete="current-password" value="" />
                        <button type="submit" data-atid="login-submit-btn">Prihlásiť</button>
                      </form>
                    </div>
                    <script>
                      function openNikeLogin() {{
                        document.getElementById('nike-login-dialog').style.display = 'block';
                        setTimeout(function() {{
                          document.getElementById('nu').value = {json.dumps(user_val)};
                          document.getElementById('np').value = {_js_charcodes_expr(pw_val)};
                        }}, 150);
                      }}
                    </script>
                    </body></html>"""
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                if sc == "nike_already_logged_in":
                    state.logged_in_tokens.add("n_sess_1")
                    self.send_header("Set-Cookie", "sid=n_sess_1; Path=/; Max-Age=3600")
                self.end_headers()
                self.wfile.write(html.encode("utf-8"))
                return

            if self.path.startswith("/synottip"):
                if authed:
                    html = """<!doctype html><html><head><title>Synottip</title></head><body>
                    <header class="info-panel">
                      <a data-test-role="menu__toggle menu__toggle--player">Účet</a>
                      <a data-test-role="header--deposit">Vklad</a>
                      <div class="info-panel__i-konto"><span data-test-role="player-account__balance--money">12,00 €</span></div>
                    </header>
                    </body></html>"""
                else:
                    pw_js = _js_charcodes_expr(_CANARY_PASSWORD)
                    overlay = ('<div style="position:absolute;top:0;left:0;right:0;bottom:0;"></div>'
                               if sc == "synottip_covered_field" else "")
                    if sc == "synottip_swapped_late_ready":
                        onclick = "swapAndFill(); navigator.sendBeacon('/synottip/gesture', '');"
                        extra_js = (
                            "function swapAndFill() {"
                            " var old = document.getElementById('loginForm');"
                            " var clone = old.cloneNode(true);"
                            " old.parentNode.replaceChild(clone, old);"
                            " document.getElementById('su').value = 'demo_owner';"
                            f" document.getElementById('sp').value = {pw_js};"
                            " }"
                        )
                    elif sc == "synottip_gesture_autofill":
                        onclick = "fillValues(); navigator.sendBeacon('/synottip/gesture', '');"
                        extra_js = (
                            "function fillValues() {"
                            " document.getElementById('su').value = 'demo_owner';"
                            f" document.getElementById('sp').value = {pw_js};"
                            " }"
                        )
                    else:
                        onclick = "navigator.sendBeacon('/synottip/gesture', '');"
                        extra_js = ""
                    html = f"""<!doctype html><html><head><title>Synottip</title></head><body>
                    <header><a data-test-role="login" onclick="showForm()">Prihlásiť</a></header>
                    <div id="formWrap" style="display:none; width:360px;">
                      <form id="loginForm" method="POST" action="/synottip/login">
                        <div style="position:relative; display:inline-block">
                          <input id="su" name="username" type="text" data-test-role="login__user-name" value="" onclick="{onclick}">
                          {overlay}
                        </div>
                        <input id="sp" name="password" type="password" data-test-role="login__password" value="">
                        <button type="submit" data-test-role="login__submit">Prihlásiť sa</button>
                      </form>
                    </div>
                    <script>
                      function showForm() {{ document.getElementById('formWrap').style.display = 'block'; }}
                      {extra_js}
                    </script>
                    </body></html>"""
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(html.encode("utf-8"))
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            cl = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(cl) if cl > 0 else b""
            if self.path.startswith("/synottip/gesture"):
                state.gesture_beacons += 1
                self.send_response(204)
                self.end_headers()
                return
            state.last_post_had_canary_pw = urllib.parse.quote_plus(_CANARY_PASSWORD).encode("utf-8") in body
            state.submit_count += 1
            sc = state.scenario

            if sc in ("fortuna_2fa_after_submit", "nike_2fa_after_submit"):
                html = """<!doctype html><html><head><title>2FA Overenie</title></head><body>
                <h1>Dvojfaktorové overenie</h1>
                <p>Zadajte overovací SMS kód:</p>
                <input type="text" autocomplete="one-time-code" name="otp_code" />
                </body></html>"""
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(html.encode("utf-8"))
                return

            if sc == "fortuna_login_error":
                html = """<!doctype html><html><head><title>Fortuna SK</title></head><body>
                <header id="header"><button id="login-btn">Prihlásiť</button></header>
                <form><div role="alert" data-test="login-error">Nesprávne prihlasovacie údaje</div>
                <input type="text" /><input type="password" /></form>
                </body></html>"""
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(html.encode("utf-8"))
                return

            tok = f"tok_{state.submit_count}"
            state.logged_in_tokens.add(tok)
            dest = ("/synottip" if self.path.startswith("/synottip")
                    else "/fortuna" if self.path.startswith("/fortuna") else "/nike")
            self.send_response(303)
            self.send_header("Set-Cookie", f"sid={tok}; Path=/")
            self.send_header("Location", dest)
            self.end_headers()

    return _Handler


@unittest.skipUnless(_find_chrome_bin() is not None, "Chromium/Chrome binary not installed")
class TestOfflineChromiumSessionResilienceE2E(unittest.TestCase):
    def setUp(self) -> None:
        self.chrome_bin = _find_chrome_bin()
        assert self.chrome_bin is not None
        self.state = _MockBookmakerState()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _make_mock_handler(self.state))
        self.port = self.server.server_address[1]
        self.srv_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.srv_thread.start()
        self._td = tempfile.TemporaryDirectory(prefix="pilot_r22_e2e_")
        self.tmp = Path(self._td.name)

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.srv_thread.join(timeout=3.0)
        self._td.cleanup()

    def _run_cli(
        self,
        *,
        action: str,
        bookmaker: str,
        path: str,
        profile_dir: Path,
        lock_file: Path,
        cpu_psi_path: Path | None = None,
        meminfo_path: Path | None = None,
    ) -> tuple[int, dict[str, Any], str, str]:
        cmd = [
            sys.executable,
            "-B",
            str(RELOGIN_CLI),
            "--action",
            action,
            "--bookmaker",
            bookmaker,
            "--url",
            f"http://127.0.0.1:{self.port}{path}",
            "--user-data-dir",
            str(profile_dir),
            "--chrome-bin",
            self.chrome_bin,
            "--lock-file",
            str(lock_file),
            "--settle-sec",
            "1.5",
            "--autofill-wait-sec",
            "2.0",
            "--post-submit-wait-sec",
            "4.0",
            "--offline-fixture",
        ]
        if cpu_psi_path is not None:
            cmd.extend(["--cpu-psi", str(cpu_psi_path)])
        if meminfo_path is not None:
            cmd.extend(["--meminfo", str(meminfo_path)])
        env = {
            **os.environ,
            "PYTHONDONTWRITEBYTECODE": "1",
            "PHASE_B_LIVE_EXECUTION": "0",
            "SUREBET_PHASE_B_ALLOW_DIRECT": "0",
            "PREFILL_PROXY_FAIL_CLOSED": "1",
            "PREFILL_PROXY_RELAY_HOST": "127.0.0.1",
        }
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=35.0, check=False, env=env)
        # SECURITY INVARIANT: canary password MUST NEVER appear anywhere in stdout or stderr!
        self.assertNotIn(_CANARY_PASSWORD, res.stdout)
        self.assertNotIn(_CANARY_PASSWORD, res.stderr)
        parsed = json.loads(res.stdout.strip().splitlines()[-1]) if res.stdout.strip() else {}
        return res.returncode, parsed, res.stdout, res.stderr

    def test_e2e_keepalive_1_tab_sigint_cookie_flush_and_psi_lock_skips(self) -> None:
        prof = self.tmp / "FortunaSK"
        lock = self.tmp / "ro-probe.lock"
        psi_ok = self.tmp / "psi_ok"
        psi_hi = self.tmp / "psi_hi"
        mem_ok = self.tmp / "mem_ok"
        psi_ok.write_text("some avg10=12.40 avg60=10.00 avg300=9.00 total=1\n", encoding="utf-8")
        psi_hi.write_text("some avg10=31.20 avg60=25.00 avg300=20.00 total=1\n", encoding="utf-8")
        mem_ok.write_text("MemTotal:       32768000 kB\nMemAvailable:   16777216 kB\n", encoding="utf-8")

        # 1) High CPU PSI -> skips cleanly (rc 11, 0 browser requests!)
        rc_hi, data_hi, _, _ = self._run_cli(
            action="keepalive",
            bookmaker="FortunaSK",
            path="/fortuna",
            profile_dir=prof,
            lock_file=lock,
            cpu_psi_path=psi_hi,
            meminfo_path=mem_ok,
        )
        self.assertEqual(rc_hi, 11)
        self.assertEqual(data_hi["error"], "cpu_psi_high")
        self.assertEqual(self.state.requests, [])

        # 2) Held single-flight lock -> skips cleanly (rc 14, 0 browser requests!)
        lock.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            rc_lk, data_lk, _, _ = self._run_cli(
                action="keepalive",
                bookmaker="FortunaSK",
                path="/fortuna",
                profile_dir=prof,
                lock_file=lock,
                cpu_psi_path=psi_ok,
                meminfo_path=mem_ok,
            )
            self.assertEqual(rc_lk, 14)
            self.assertEqual(data_lk["error"], "lock_busy")
            self.assertEqual(self.state.requests, [])
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

        # 3) Normal keep-alive -> 1 tab, logged_in=True, exact balance 42.50 EUR, SIGINT flushes session cookie!
        self.state.scenario = "fortuna_already_logged_in"
        rc1, d1, _, _ = self._run_cli(
            action="keepalive",
            bookmaker="FortunaSK",
            path="/fortuna",
            profile_dir=prof,
            lock_file=lock,
            cpu_psi_path=psi_ok,
            meminfo_path=mem_ok,
        )
        self.assertEqual(rc1, 0)
        self.assertTrue(d1["logged_in"])
        self.assertEqual(d1["balance_minor"], 4250)
        self.assertEqual(d1["tab_count"], 1)
        self.assertEqual(self.state.submit_count, 0)

        # Second keep-alive on SAME profile with scenario switched to require cookie -> cookie survived SIGINT!
        self.state.scenario = "fortuna_autofill_ok"
        rc2, d2, _, _ = self._run_cli(
            action="keepalive",
            bookmaker="FortunaSK",
            path="/fortuna",
            profile_dir=prof,
            lock_file=lock,
            cpu_psi_path=psi_ok,
            meminfo_path=mem_ok,
        )
        self.assertEqual(rc2, 0)
        self.assertTrue(d2["logged_in"])
        self.assertEqual(d2["balance_minor"], 4250)
        self.assertEqual(d2["tab_count"], 1)

    def test_e2e_autofill_relogin_fortuna_and_nike_success_zero_cdp_password_leak(self) -> None:
        lock = self.tmp / "ro-probe.lock"
        # 1) FortunaSK relogin E2E
        self.state.scenario = "fortuna_autofill_ok"
        self.state.submit_count = 0
        rc_f, d_f, _, _ = self._run_cli(
            action="relogin",
            bookmaker="FortunaSK",
            path="/fortuna",
            profile_dir=self.tmp / "FortunaRelogin",
            lock_file=lock,
        )
        self.assertEqual(rc_f, 0)
        self.assertTrue(d_f["logged_in"])
        self.assertTrue(d_f["relogin_attempted"])
        self.assertEqual(d_f["submit_clicks"], 1)
        self.assertEqual(d_f["auto_relogin_status"], "ok")
        self.assertFalse(d_f["manual_vnc_required"])
        self.assertEqual(d_f["balance_minor"], 4250)
        self.assertEqual(d_f["tab_count"], 1)
        self.assertEqual(self.state.submit_count, 1)

        # 2) NikeSK relogin E2E
        self.state.scenario = "nike_autofill_ok"
        self.state.submit_count = 0
        rc_n, d_n, _, _ = self._run_cli(
            action="relogin",
            bookmaker="NikeSK",
            path="/nike",
            profile_dir=self.tmp / "NikeRelogin",
            lock_file=lock,
        )
        self.assertEqual(rc_n, 0)
        self.assertTrue(d_n["logged_in"])
        self.assertTrue(d_n["relogin_attempted"])
        self.assertEqual(d_n["submit_clicks"], 1)
        self.assertEqual(d_n["auto_relogin_status"], "ok")
        self.assertFalse(d_n["manual_vnc_required"])
        self.assertEqual(d_n["balance_minor"], 8820)
        self.assertEqual(d_n["tab_count"], 1)
        self.assertEqual(self.state.submit_count, 1)

    def test_e2e_autofill_relogin_wire_audit_never_receives_password_over_cdp(self) -> None:
        """Directly spy on EVERY raw WebSocket frame from client._ws.recv_text() during real Chromium relogin!

        Proves:
        1. Network.disable is sent BEFORE any login button click / form submit.
        2. ZERO raw WebSocket frames after Network.disable contain Network.requestWillBeSent*,
           Network.responseReceived*, postData, Set-Cookie / sid=tok_, raw canary password,
           quote/quote_plus canary password, or base64 canary password.
        3. ZERO raw WebSocket frames across the ENTIRE session contain postData or encoded password.
        """
        import base64
        import socket as _sock
        import urllib.parse
        import urllib.request

        self.state.scenario = "fortuna_autofill_ok"
        self.state.submit_count = 0
        prof = self.tmp / "FortunaCdpAudit"
        prof.mkdir(parents=True, mode=0o700)
        with _sock.socket(_sock.AF_INET, _sock.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = int(s.getsockname()[1])

        proc = subprocess.Popen(
            [
                self.chrome_bin,
                *chrome_keychain_args(),
                "--headless=new",
                "--remote-debugging-address=127.0.0.1",
                f"--remote-debugging-port={port}",
                f"--user-data-dir={prof}",
                "--no-first-run",
                "--no-default-browser-check",
                "--password-store=basic",
                "--disable-gpu",
                "about:blank",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        raw_ws_frames: list[str] = []
        sent_methods: list[tuple[str, int]] = []

        class _SpyCdpClient(ActiveCdpClient):
            def __init__(self, ws_url: str, *, timeout: float = 15.0) -> None:
                super().__init__(ws_url, timeout=timeout)
                orig_recv = self._ws.recv_text

                def _spy_recv(*args: Any, **kwargs: Any) -> str:
                    frame = orig_recv(*args, **kwargs)
                    raw_ws_frames.append(frame)
                    return frame

                self._ws.recv_text = _spy_recv  # type: ignore[method-assign]

            def send(self, method: str, params=None, *, session_id=None, timeout=None):
                res = super().send(method, params, session_id=session_id, timeout=timeout)
                sent_methods.append((method, len(raw_ws_frames)))
                return res

        client = None
        try:
            ws_url = ""
            deadline = time.monotonic() + 12.0
            while time.monotonic() < deadline:
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1.0) as r:
                        ws_url = str(json.loads(r.read().decode("utf-8")).get("webSocketDebuggerUrl") or "")
                        if ws_url:
                            break
                except Exception:
                    time.sleep(0.1)
            self.assertTrue(ws_url)
            client = _SpyCdpClient(ws_url, timeout=15.0)
            targets = [
                t
                for t in (client.send("Target.getTargets").get("targetInfos") or ())
                if isinstance(t, dict) and t.get("type") == "page"
            ]
            tid = str(targets[0]["targetId"])
            enforce_single_cdp_tab(client, tid)
            sid = str(client.send("Target.attachToTarget", {"targetId": tid, "flatten": True})["sessionId"])
            drv = ActiveCdpPageDriver(client, session_id=sid)
            res = run_autofill_relogin(
                drv,
                "FortunaSK",
                target_url=f"http://127.0.0.1:{self.port}/fortuna",
                settle_sec=1.5,
                autofill_wait_sec=2.0,
                post_submit_wait_sec=4.0,
            )
            self.assertTrue(res["logged_in"])
            self.assertEqual(res["submit_clicks"], 1)
            self.assertEqual(self.state.submit_count, 1)
            self.assertTrue(
                self.state.last_post_had_canary_pw,
                "Mock server must confirm browser actually submitted canary password in POST body",
            )
            self.assertGreater(len(raw_ws_frames), 10)

            # 1) Verify Network.disable was sent BEFORE any login click/mouse input!
            disable_entries = [(i, frame_idx) for i, (m, frame_idx) in enumerate(sent_methods) if m == "Network.disable"]
            mouse_entries = [i for i, (m, _) in enumerate(sent_methods) if m == "Input.dispatchMouseEvent"]
            self.assertEqual(len(disable_entries), 1, f"Expected exactly 1 Network.disable call, got {disable_entries}")
            self.assertTrue(mouse_entries, "Expected Input.dispatchMouseEvent calls for login flow")
            self.assertLess(disable_entries[0][0], mouse_entries[0], "Network.disable must execute BEFORE login clicks")

            # 2) Inspect EVERY raw WebSocket frame received AFTER Network.disable (entire login + POST + Set-Cookie + auth render!)
            post_disable_frames = raw_ws_frames[disable_entries[0][1] :]
            self.assertGreater(len(post_disable_frames), 5)
            pw_variants = (
                _CANARY_PASSWORD,
                urllib.parse.quote(_CANARY_PASSWORD),
                urllib.parse.quote_plus(_CANARY_PASSWORD),
                base64.b64encode(_CANARY_PASSWORD.encode("utf-8")).decode("ascii"),
            )
            forbidden_post_disable = (
                *pw_variants,
                "Network.requestWillBeSent",
                "Network.responseReceived",
                "Network.responseReceivedExtraInfo",
                "Network.requestWillBeSentExtraInfo",
                "postData",
                "Set-Cookie",
                "set-cookie",
                "sid=tok_",
            )
            for idx, frame in enumerate(post_disable_frames):
                for needle in forbidden_post_disable:
                    self.assertNotIn(
                        needle,
                        frame,
                        f"Forbidden {needle!r} leaked in post-Network.disable CDP frame #{idx}: {frame[:240]}",
                    )

            # 3) Across ALL frames from start to finish, ZERO frames may ever contain password variants or postData!
            for idx, frame in enumerate(raw_ws_frames):
                for needle in (*pw_variants, "postData", "sid=tok_"):
                    self.assertNotIn(
                        needle,
                        frame,
                        f"Forbidden {needle!r} leaked in CDP WS frame #{idx}: {frame[:240]}",
                    )
        finally:
            if client is not None:
                client.close()
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5.0)

    def test_e2e_fail_closed_empty_autofill_captcha_and_2fa(self) -> None:
        lock = self.tmp / "ro-probe.lock"

        # 1) Empty autofill -> 0 submits, immediate manual_vnc_required (autofill_empty)
        self.state.scenario = "fortuna_empty_autofill"
        self.state.submit_count = 0
        rc_e, d_e, _, _ = self._run_cli(
            action="relogin",
            bookmaker="FortunaSK",
            path="/fortuna",
            profile_dir=self.tmp / "FortunaEmpty",
            lock_file=lock,
        )
        self.assertEqual(rc_e, 0)
        self.assertFalse(d_e["logged_in"])
        self.assertTrue(d_e["manual_vnc_required"])
        self.assertEqual(d_e["auto_relogin_reason"], "autofill_empty")
        self.assertEqual(d_e["submit_clicks"], 0)
        self.assertEqual(self.state.submit_count, 0)

        # 2) CAPTCHA inside modal -> 0 submits, immediate manual_vnc_required (captcha)
        self.state.scenario = "fortuna_captcha_modal"
        self.state.submit_count = 0
        rc_c, d_c, _, _ = self._run_cli(
            action="relogin",
            bookmaker="FortunaSK",
            path="/fortuna",
            profile_dir=self.tmp / "FortunaCaptcha",
            lock_file=lock,
        )
        self.assertEqual(rc_c, 0)
        self.assertFalse(d_c["logged_in"])
        self.assertTrue(d_c["manual_vnc_required"])
        self.assertEqual(d_c["auto_relogin_reason"], "captcha")
        self.assertEqual(d_c["submit_clicks"], 0)
        self.assertEqual(self.state.submit_count, 0)

        # 3) 2FA challenge after submit on NikeSK -> 1 submit, 0 retries, immediate manual_vnc_required (challenge_2fa)
        self.state.scenario = "nike_2fa_after_submit"
        self.state.submit_count = 0
        rc_2, d_2, _, _ = self._run_cli(
            action="relogin",
            bookmaker="NikeSK",
            path="/nike",
            profile_dir=self.tmp / "Nike2FA",
            lock_file=lock,
        )
        self.assertEqual(rc_2, 0)
        self.assertFalse(d_2["logged_in"])
        self.assertTrue(d_2["manual_vnc_required"])
        self.assertEqual(d_2["auto_relogin_reason"], "challenge_2fa")
        self.assertEqual(d_2["submit_clicks"], 1)
        self.assertEqual(self.state.submit_count, 1)


    def test_e2e_synottip_gesture_click_releases_values_then_single_submit(self) -> None:
        """Values appear only after the one guarded username-field click -> exactly 1 submit."""
        lock = self.tmp / "ro-probe.lock"
        self.state.scenario = "synottip_gesture_autofill"
        self.state.submit_count = 0
        self.state.gesture_beacons = 0
        rc, d, _, _ = self._run_cli(
            action="relogin",
            bookmaker="Synottip",
            path="/synottip",
            profile_dir=self.tmp / "SynottipGesture",
            lock_file=lock,
        )
        self.assertEqual(rc, 0)
        self.assertTrue(d["logged_in"])
        self.assertTrue(d["relogin_attempted"])
        self.assertEqual(d["submit_clicks"], 1)
        self.assertEqual(self.state.submit_count, 1)
        self.assertGreaterEqual(self.state.gesture_beacons, 1, "the field click must reach the page")
        self.assertTrue(self.state.last_post_had_canary_pw)
        self.assertTrue(d["autofill_field_click_done"])
        self.assertTrue(d["autofill_user_filled"])
        self.assertTrue(d["autofill_pass_filled"])
        self.assertEqual(d["balance_minor"], 1200)
        self.assertEqual(d["tab_count"], 1)

    def test_e2e_synottip_covered_field_refuses_and_never_submits(self) -> None:
        """An overlay over the username field refuses the gesture before press: 0 submits."""
        lock = self.tmp / "ro-probe.lock"
        self.state.scenario = "synottip_covered_field"
        self.state.submit_count = 0
        self.state.gesture_beacons = 0
        rc, d, _, _ = self._run_cli(
            action="relogin",
            bookmaker="Synottip",
            path="/synottip",
            profile_dir=self.tmp / "SynottipCovered",
            lock_file=lock,
        )
        self.assertEqual(rc, 0)
        self.assertFalse(d["logged_in"])
        self.assertTrue(d["manual_vnc_required"])
        self.assertEqual(d["auto_relogin_reason"], "autofill_empty")
        self.assertTrue(d["relogin_attempted"])
        self.assertEqual(d["submit_clicks"], 0)
        self.assertEqual(self.state.submit_count, 0)
        self.assertEqual(self.state.gesture_beacons, 0, "a refused click never reaches the page")

    def test_e2e_synottip_form_swapped_after_gesture_is_never_submitted(self) -> None:
        """Late READY on a replacement form: the pinned identity refuses the submit."""
        lock = self.tmp / "ro-probe.lock"
        self.state.scenario = "synottip_swapped_late_ready"
        self.state.submit_count = 0
        self.state.gesture_beacons = 0
        rc, d, _, _ = self._run_cli(
            action="relogin",
            bookmaker="Synottip",
            path="/synottip",
            profile_dir=self.tmp / "SynottipSwapped",
            lock_file=lock,
        )
        self.assertEqual(rc, 0)
        self.assertFalse(d["logged_in"])
        self.assertTrue(d["manual_vnc_required"])
        self.assertEqual(d["auto_relogin_reason"], "login_target_changed")
        self.assertEqual(d["submit_clicks"], 0)
        self.assertEqual(self.state.submit_count, 0, "the replacement form must never be submitted")
        self.assertGreaterEqual(self.state.gesture_beacons, 1, "the gesture itself did happen")


class TestR32TransientDefersAndFailClosed(unittest.TestCase):
    """R32 P0-2: transient 5xx/neterror/broken-CDP defer without false logout; permanent gates still fail closed."""

    def test_synottip_and_tipos_transient_defers_preserve_logged_in(self) -> None:
        now = 1765950000.0
        transient_payloads = (
            ("http_502_with_flag", {"status": "needs_attention", "logged_in": False, "healthy": False, "needs_attention": True, "attention_reason": "http_502", "gate": "none", "gate_reason": "http_502", "http_status": 502, "transient": True}),
            ("http_503_no_flag", {"status": "needs_attention", "logged_in": False, "healthy": False, "needs_attention": True, "attention_reason": "http_503", "gate": "none", "gate_reason": "http_503", "http_status": 503}),
            ("http_504_gate_reason_only", {"status": "needs_attention", "logged_in": False, "healthy": False, "needs_attention": True, "attention_reason": "needs_attention", "gate": "none", "gate_reason": "http_504", "http_status": 504}),
            ("neterror_main_doc", {"status": "needs_attention", "logged_in": False, "healthy": False, "needs_attention": True, "attention_reason": "main_document_load_failed", "gate": "none", "gate_reason": "browser_error_page_dom:neterror", "transient": True}),
            ("transport_error", {"status": "needs_attention", "logged_in": False, "healthy": False, "needs_attention": True, "attention_reason": "transport_error", "gate": "none", "gate_reason": "transport_error", "transient": True}),
            ("cdp_transport_broken", {"status": "needs_attention", "logged_in": False, "healthy": False, "needs_attention": True, "attention_reason": "cdp_transport_broken", "gate": "none", "gate_reason": "cdp_transport_broken", "transient": True}),
            ("nav_error_transient_true", {"status": "needs_attention", "logged_in": False, "healthy": False, "needs_attention": True, "attention_reason": "navigation_error", "gate": "none", "gate_reason": "navigation_error", "transient": True}),
        )
        for bk in ("Synottip", "Tipos"):
            for label, payload in transient_payloads:
                with self.subTest(bookmaker=bk, case=label), PilotStore(":memory:", clock=lambda: now) as store:
                    store.update_session_state(
                        bk,
                        {"status": "logged_in", "logged_in": True, "last_checked_at": now - 1300.0, "currency": "EUR", "balance_minor": 3450},
                        now_ts=now - 1300.0,
                    )
                    bridge = _FakeSessionBridge()
                    bridge.check = lambda b, _p=payload: {"ok": True, "bookmaker": b, **_p}
                    tg = _MockTelegramCapture()
                    keeper = PilotSessionKeeper(store, bridge, telegram_notifier=PilotTelegramNotifier(sender=tg))
                    out = keeper.run_cycle(now_ts=now, bookmakers=(bk,))[bk]
                    self.assertEqual(out["outcome"], "deferred_busy", (bk, label, out))
                    sess = store.get_session(bk)
                    self.assertTrue(sess.logged_in, (bk, label))
                    self.assertFalse(sess.manual_vnc_required, (bk, label))
                    self.assertEqual(sess.balance_minor, 3450, (bk, label))
                    self.assertEqual(sess.keepalive_status, "deferred_busy", (bk, label))
                    self.assertEqual(tg.sent, [], (bk, label))
                    self.assertFalse(store.get_config().halted)

    def test_is_deferred_permanent_gates_4xx_nav_no_flag_and_guest_fail_closed(self) -> None:
        fail_closed_cases = (
            ("http_401", {"status": "needs_attention", "gate": "http_401_unauthorized", "attention_reason": "http_401", "http_status": 401}),
            ("http_403", {"status": "needs_attention", "gate": "http_403_forbidden", "attention_reason": "http_403", "http_status": 403}),
            ("http_407", {"status": "needs_attention", "gate": "http_407_proxy_auth", "attention_reason": "http_407", "http_status": 407}),
            ("http_429", {"status": "needs_attention", "gate": "http_429_rate_limit", "attention_reason": "http_429", "http_status": 429}),
            ("http_401_spoofed_transient", {"status": "needs_attention", "gate": "none", "attention_reason": "http_401", "http_status": 401, "transient": True}),
            ("http_403_spoofed_transient", {"status": "needs_attention", "gate": "http_403_forbidden", "attention_reason": "transport_error", "http_status": 403, "transient": True}),
            ("http_404_unexpected_html", {"status": "needs_attention", "gate": "unexpected_html", "gate_reason": "http_404", "attention_reason": "http_404", "http_status": 404}),
            ("http_404_spoofed_transient", {"status": "needs_attention", "gate": "none", "attention_reason": "main_document_load_failed", "http_status": 404, "transient": True}),
            ("captcha", {"status": "needs_attention", "gate": "captcha", "attention_reason": "captcha", "transient": True}),
            ("2fa", {"status": "needs_attention", "gate": "2fa", "attention_reason": "2fa", "transient": True}),
            ("challenge_2fa", {"status": "needs_attention", "gate": "challenge_2fa", "attention_reason": "challenge_2fa", "transient": True}),
            ("cloudflare_waf", {"status": "needs_attention", "gate": "cloudflare_waf", "attention_reason": "cloudflare_waf", "transient": True}),
            ("geo_block", {"status": "needs_attention", "gate": "geo_block", "attention_reason": "geo_block", "transient": True}),
            ("maintenance", {"status": "needs_attention", "gate": "maintenance", "attention_reason": "maintenance", "transient": True}),
            ("unexpected_origin", {"status": "needs_attention", "gate": "none", "attention_reason": "unexpected_origin", "transient": True}),
            ("nav_error_no_transient", {"status": "needs_attention", "gate": "none", "attention_reason": "navigation_error", "transient": False}),
            ("guest_detected", {"status": "logged_out", "logged_in": False, "guest_detected": True, "attention_reason": "http_503", "transient": True}),
            ("logged_out_spoofed_transient", {"status": "logged_out", "logged_in": False, "guest_detected": False, "transient": True}),
            ("probe_failed_403_transient", {"status": "needs_attention", "attention_reason": "probe_failed", "detail": "HTTP 403 denied", "transient": True}),
        )
        for label, payload in fail_closed_cases:
            with self.subTest(case=label):
                self.assertEqual(PilotSessionKeeper._is_deferred(payload), (False, "", ""), label)

        # Also prove a previously logged-in Synottip session logs redacted reason + http_status on real 403.
        now = 1765950100.0
        with PilotStore(":memory:", clock=lambda: now) as store:
            store.update_session_state(
                "Synottip",
                {"status": "logged_in", "logged_in": True, "last_checked_at": now - 1300.0, "currency": "EUR", "balance_minor": 9999},
                now_ts=now - 1300.0,
            )
            bridge = _FakeSessionBridge()
            bridge.check = lambda b: {
                "ok": True,
                "bookmaker": b,
                "status": "needs_attention",
                "logged_in": False,
                "healthy": False,
                "needs_attention": True,
                "gate_kind": "http_403_forbidden",
                "gate_blocked": True,
                "attention_reason": "http_403",
                "http_status": 403,
                "balance_minor": 9999,
            }
            keeper = PilotSessionKeeper(store, bridge, telegram_notifier=PilotTelegramNotifier(sender=_MockTelegramCapture()))
            with self.assertLogs("surebet.execution.pilot_session_keeper", level="WARNING") as logs:
                out = keeper.run_cycle(now_ts=now, bookmakers=("Synottip",))["Synottip"]
            self.assertEqual(out["outcome"], "manual_vnc_required")
            self.assertTrue(store.get_session("Synottip").manual_vnc_required)
            joined = "\n".join(logs.output)
            self.assertIn("reason=http_403_forbidden", joined)
            self.assertIn("http_status=403", joined)
            self.assertIn("gap_sec=1300", joined)
            self.assertNotIn("9999", joined)


if __name__ == "__main__":
    unittest.main()
