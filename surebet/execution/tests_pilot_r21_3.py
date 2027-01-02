"""R21.3 comprehensive tests: ArbSearch -> PilotArbDispatcher -> isolated exec-broker,
skip diagnostics, double-locked dry_run enforcement, CPU PSI defer, and SQLite concurrency.
"""
from __future__ import annotations

from contextlib import ExitStack, closing
from decimal import Decimal
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from typing import Any

from surebet.execution.adapters.base import (
    AdapterPrepareStatus,
    AdapterSubmitStatus,
    AnomalyCode,
    PrepareLegResult,
    SessionHealthResult as AdapterSessionHealth,
    SessionHealthStatus,
    SubmitLegResult,
)
from surebet.execution.journal import ExecutionJournal
from surebet.execution.tests_r38_receipts import synthetic_pair
from surebet.execution.pilot_contracts import PilotAttemptStatus, PilotSessionStatus, SessionHealthResult
from surebet.execution.pilot_engine import PilotEngine
from surebet.execution.pilot_exec_bridge import (
    PilotArbDispatcher,
    PilotDeferError,
    UnixSocketBookmakerAdapter,
    UnixSocketExecAuditStore,
    UnixSocketExecClient,
    arb_opp_to_pilot_opportunity,
    classify_skip_reason,
)
from surebet.execution.pilot_store import PilotStore
from surebet.inspector.arb_history import ArbHistory
from surebet.inspector.archive_writer import ArchiveWriter
from surebet.inspector.pilot_routes import _normalize_status_response

REPO_ROOT = Path(__file__).resolve().parents[2]
EXEC_BROKER_PATH = REPO_ROOT / "deploy" / "phase-b" / "pilot-broker" / "phaseb-exec-broker"


def _load_exec_broker_mod():
    loader = importlib.machinery.SourceFileLoader("_test_phaseb_exec_broker", str(EXEC_BROKER_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


EXEC_BROKER = _load_exec_broker_mod()


class _FakeAdapter:
    def __init__(self, bookmaker: str, *, balance_minor: int = 5000, live_odds: str = "2.05") -> None:
        self.bookmaker = bookmaker
        self.balance_minor = balance_minor
        self.live_odds = Decimal(live_odds)
        self.submit_calls: list[dict[str, Any]] = []
        self.prepare_calls: list[dict[str, Any]] = []
        self.betslip: str | None = None
        self.clear_blocked = False
        self.clear_calls = 0
        self._pilot_guard = None

    def check_session_health(self, *, response_meta=None, audit=None, leg=None):
        del response_meta, audit, leg
        return AdapterSessionHealth(
            bookmaker=self.bookmaker,
            healthy=True,
            status=SessionHealthStatus.LOGGED_IN,
            logged_in=True,
            checked_at=time.time(),
            balance_minor=self.balance_minor,
            detail="ok",
        )

    def prepare_leg(
        self,
        match_url: str,
        market: str,
        selection: str,
        stake_eur: int,
        min_acceptable_odds: Decimal,
        *,
        selection_id=None,
        market_id=None,
        event_name=None,
        expected_odds=None,
        allow_balance_below_stake=False,
        audit=None,
        leg=None,
    ) -> PrepareLegResult:
        if self.betslip is not None:
            raise AssertionError("Previous selection still on betslip")
        self.betslip = selection
        self.prepare_calls.append(
            {
                "match_url": match_url,
                "market": market,
                "selection": selection,
                "stake_eur": stake_eur,
                "selection_id": selection_id,
                "market_id": market_id,
                "allow_balance_below_stake": allow_balance_below_stake,
            }
        )
        now = time.time()
        sh = self.check_session_health()
        if audit is not None:
            audit.record_step(
                bookmaker=self.bookmaker,
                leg=leg,
                state="PREPARE",
                action="fill_stake",
                outcome="ok",
                expected_odds=expected_odds or min_acceptable_odds,
                observed_odds=self.live_odds,
                stake_cents=stake_eur * 100,
                ts=now,
            )
        return PrepareLegResult(
            ready=True,
            status=AdapterPrepareStatus.READY,
            bookmaker=self.bookmaker,
            match_url=match_url,
            market=market,
            selection=selection,
            stake_eur=stake_eur,
            min_acceptable_odds=min_acceptable_odds,
            prepared_at=now,
            observed_odds=self.live_odds,
            betslip_verified=True,
            selection_open=True,
            prepare_token=f"tok-{self.bookmaker}-{stake_eur}",
            session_health=sh,
            reason="ok",
        )

    def clear_prepared_leg(self, prepared, *, audit=None) -> bool:
        if prepared is None:
            return False
        # A second check of an empty slip delivers no clearance click.
        return self.betslip is None or self.clear_betslip(audit=audit)

    def clear_betslip(self, *, audit=None, leg=None) -> bool:
        self.clear_calls += 1
        if not self.clear_blocked:
            self.betslip = None
        empty = self.betslip is None
        if audit is not None:
            audit.record_step(
                bookmaker=self.bookmaker,
                leg=leg,
                state="CLEANUP",
                action="clear_betslip",
                outcome="ok" if empty else "clear_incomplete",
                ts=time.time(),
            )
        return empty

    def submit_leg(self, prepared_leg: PrepareLegResult, *, dry_run: bool = True, pilot_guard=None, audit=None, leg=None) -> SubmitLegResult:
        self.submit_calls.append({"dry_run": dry_run, "has_guard": pilot_guard is not None, "stake_eur": prepared_leg.stake_eur})
        now = time.time()
        if audit is not None:
            audit.record_step(
                bookmaker=self.bookmaker,
                leg=leg,
                state="SUBMIT",
                action="dry_run_halt" if dry_run else "submit_click",
                outcome="dry_run_halt" if dry_run else "ok",
                observed_odds=prepared_leg.observed_odds,
                stake_cents=prepared_leg.stake_cents,
                ts=now,
            )
        if dry_run:
            return SubmitLegResult(
                status=AdapterSubmitStatus.DRY_RUN_HALT,
                bookmaker=self.bookmaker,
                dry_run=True,
                observed_at=now,
                observed_odds=prepared_leg.observed_odds,
                reason="dry_run_stop_before_submit",
            )
        raise AssertionError("LIVE submit must NEVER happen in R21.3 verification tests!")


class _FakeDriver:
    def goto(self, url: str, *, timeout_ms: int = 25000):
        del url, timeout_ms

        class _Nav:
            def to_response_meta(self):
                return None

        return _Nav()

    def query_all(self, sel: str):
        del sel
        return []


class _FakeBrowserManager(EXEC_BROKER._WarmBrowserPoolManager):
    def __init__(self, root: Path, *, guard_ok: bool = True, guard_code: str = "", guard_msg: str = "") -> None:
        super().__init__(
            profiles_dir=root / "profiles",
            proxy_config=str(root / "proxy.json"),
            warm_stagger_sec=0.0,
            slot_launcher=self._launch_fake,
        )
        self.adapters = {
            "FortunaSK": _FakeAdapter("FortunaSK", balance_minor=2500, live_odds="2.04"),
            "NikeSK": _FakeAdapter("NikeSK", balance_minor=3000, live_odds="2.06"),
        }
        self.close_calls = 0
        self.guard_ok = guard_ok
        self.guard_code = guard_code
        self.guard_msg = guard_msg

    def check_host_guard(self, *, for_warm: bool = False):
        return self.guard_ok, self.guard_code, self.guard_msg

    def _launch_fake(self, bookmaker: str, *, pilot_guard=None):
        return {"adapter": self.adapters[bookmaker], "driver": _FakeDriver()}

    def close_browser(self, *, reason=""):
        super().close_browser(reason=reason)
        self.close_calls += 1


class _ExecBrokerThread:
    def __init__(self, sock_path: Path, handler: Any) -> None:
        self.sock_path = sock_path
        self.handler = handler
        self._sock: socket.socket | None = None
        self._stop = False
        self._thread: threading.Thread | None = None

    def __enter__(self):
        self._sock = EXEC_BROKER._acquire_listen_socket(str(self.sock_path))
        self._sock.settimeout(0.1)
        allowed = {os.geteuid()}

        def _run():
            assert self._sock is not None
            while not self._stop:
                try:
                    conn, _ = self._sock.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                with conn:
                    ok_c, _ = EXEC_BROKER._check_peer_cred(conn, allowed)
                    if not ok_c:
                        continue
                    raw, err = EXEC_BROKER._recv_json_line(conn)
                    if err or raw is None:
                        continue
                    req = json.loads(raw.decode("utf-8"))
                    reply = self.handler.handle(req)
                    EXEC_BROKER._sendall_bounded(conn, (json.dumps(reply, default=str) + "\n").encode("utf-8"))

        self._thread = threading.Thread(target=_run, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_a):
        self._stop = True
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        self.handler.cleanup_all(reason="test_exit")
        if self.sock_path.exists():
            self.sock_path.unlink()


def _make_skjern_opp(
    now: float,
    *,
    identity_verified: bool = True,
    identity_provisional: bool = False,
    settlement: str = "unverified",
    fortuna_url: str | None = "https://www.ifortuna.sk/stavkovanie/hadzana/skjern-nordsjaelland?filter=all",
    nike_url: str | None = "https://www.nike.sk/tipovanie/zapas/1020661393",
) -> dict[str, Any]:
    return {
        "key": "handball|skjern|nordsjaelland|totals_60.5",
        "state": "active",
        "klass": "confirmed" if identity_verified else "provisional",
        "market": "totals_60.5",
        "label": "Skjern - Nordsjaelland",
        "profit": 1.72,
        "live": False,
        "detected_at": now - 5.0,
        "identity_verified": identity_verified,
        "identity_provisional": identity_provisional,
        "settlement": settlement,
        "settlement_status": "incompatible" if settlement == "incompatible" else "unknown",
        "settlement_tiers": {"completed": settlement, "postponement": "unknown"},
        "event": {
            "id": "ev-skjern-1",
            "sport": "handball",
            "league": "Dánsko 1. liga",
            "home": "Skjern",
            "away": "Nordsjaelland",
            "start": now + 7200.0,
            "live": False,
        },
        "legs": [
            {
                "bookmaker": "FortunaSK",
                "price": 2.04,
                "outcome": "over",
                "fixture": "ufo:mtch:skjern-1",
                "market_id": "ufo:mkt:tot-605",
                "selection_id": "ufo:opt:over-605",
                "market_name": "Počet gólov v zápase",
                "selection_name": "Viac ako 60.5",
                "event_name": "Skjern - Nordsjaelland",
                "confirmed_at": now - 2.0,
                "hud_event_url": fortuna_url,
                "native_start": now + 7200.0,
                "semantics": {"family": "totals", "total": 60.5, "period": "ft", "ot": False},
            },
            {
                "bookmaker": "NikeSK",
                "price": 2.06,
                "outcome": "under",
                "fixture": "1020661393",
                "market_id": "973426131",
                "selection_id": "50",
                "market_name": "Počet gólov",
                "selection_name": "Menej ako 60.5",
                "event_name": "Skjern - Nordsjaelland",
                "confirmed_at": now - 2.0,
                "hud_event_url": nike_url,
                "native_start": now + 7200.0,
                "semantics": {"family": "totals", "total": 60.5, "period": "ft", "ot": False},
            },
        ],
    }


class TestPilotR213Integration(unittest.TestCase):
    def test_end_to_end_dispatcher_to_exec_broker_dry_run_skjern_and_skips(self) -> None:
        now = time.time()
        with tempfile.TemporaryDirectory(prefix="pilot_r213_") as td:
            td_p = Path(td)
            sock_path = Path("/tmp") / f"sb_exec_r213_{os.getpid()}.sock"
            audit_dir = td_p / "audit"
            lock_file = td_p / "locks" / "probe.lock"
            bm_mgr = _FakeBrowserManager(td_p)
            handler = EXEC_BROKER.ExecBrokerHandler(
                audit_dir=audit_dir,
                lock_file=str(lock_file),
                env={"PHASE_B_LIVE_EXECUTION": "0"},
                browser_manager=bm_mgr,
            )
            with (
                _ExecBrokerThread(sock_path, handler),
                PilotStore(td_p / "pilot_state.sqlite3", reset_live_on_boot=True, env={"PHASE_B_LIVE_EXECUTION": "0"}) as store,
                ExecutionJournal(td_p / "pilot_journal.sqlite3") as journal,
            ):
                client = UnixSocketExecClient(sock_path)
                self.assertTrue(client.health()["ok"])
                self.assertFalse(client.health()["exec_broker_live_allowed"])

                audit_store = UnixSocketExecAuditStore(client, audit_root=audit_dir)
                engine = PilotEngine(
                    store=store,
                    journal=journal,
                    audit_store=audit_store,
                    fortuna_adapter=UnixSocketBookmakerAdapter("FortunaSK", client),
                    nike_adapter=UnixSocketBookmakerAdapter("NikeSK", client),
                    env={"PHASE_B_LIVE_EXECUTION": "0"},
                )
                # Mark sessions logged in but stale (45 min old) — DRY_RUN must NOT deadlock!
                for bk in ("FortunaSK", "NikeSK"):
                    store.update_session_state(
                        bk,
                        SessionHealthResult(
                            bookmaker=bk,
                            status=PilotSessionStatus.LOGGED_IN,
                            logged_in=True,
                            checked_at=now - 2700.0,
                            balance_minor=2000,
                        ),
                        now_ts=now,
                    )
                # Enable DRY-RUN with allow_unverified_pilot=False first to verify strict diagnostic_identity block
                # (disable active_hours_enabled here because this wall-clock test may run at any local hour).
                store.update_config(
                    {"dry_run": True, "allow_unverified_pilot": False, "active_hours_enabled": False},
                    now_ts=now,
                )

                disp = PilotArbDispatcher(engine, attempt_cooldown_sec=0.0, skip_dedup_sec=0.0,
                                          dry_run_match_spacing_sec=0.0)

                # 1a. Diagnostic/provisional identity with allow_unverified_pilot=False -> BLOCKED as diagnostic_identity!
                gks_diag = _make_skjern_opp(now, identity_verified=False, identity_provisional=True, settlement="unverified")
                gks_diag["key"] = "prov:FortunaSK:ufo:mtch:1yo-0hr+NikeSK:1016985766|h2h|home@FortunaSK|away@NikeSK"
                gks_diag["market"] = "h2h"
                gks_diag["label"] = "GKS Katowice - Kedzierzyn Kozle"
                gks_diag["event"].update({"sport": "volleyball", "home": "GKS Katowice", "away": "Kedzierzyn Kozle"})
                # Detection-only rows have updated, never a pilot receipt.
                for leg in gks_diag["legs"]:
                    leg.pop("confirmed_at")
                gks_diag["legs"][0].update({"updated": now - 3.0, "event_name": "GKS Katowice - Kedzierzyn Kozle", "outcome": "home"})
                gks_diag["legs"][1].update({"updated": now - 3.0, "event_name": "GKS Katowice – Kedzierzyn-Kozle", "outcome": "away"})
                self.assertIsNone(disp.process_batch([gks_diag], now_ts=now))
                self.assertEqual(store.build_status(now_ts=now)["last_skip"]["reason_code"], "selection_proof_missing")
                self.assertFalse(store.list_attempts())
                gks_diag = synthetic_pair(gks_diag, now - 1)
                # Strict legacy gates apply on a LIVE-capable deployment. The broker
                # and the saved mode stay DRY; hard-DRY alone rehearses all matches.
                with patch.object(engine, "_env", {"PHASE_B_LIVE_EXECUTION": "1"}):
                    res_v = disp.process_batch([gks_diag], now_ts=now)
                self.assertIsNone(res_v)
                st_v = store.build_status(now_ts=now)
                self.assertIsNotNone(st_v["last_skip"])
                self.assertEqual(st_v["last_skip"]["reason_code"], "diagnostic_identity")
                self.assertEqual(len(bm_mgr.adapters["FortunaSK"].submit_calls), 0)

                # Now enable allow_unverified_pilot=True
                store.update_config(
                    {"dry_run": True, "allow_unverified_pilot": True, "active_hours_enabled": False},
                    now_ts=now,
                )

                # 1b. Explicitly blocked / mismatched identity stays HARD-BLOCKED even when allow_unverified_pilot=True!
                blocked_pair = _make_skjern_opp(now, identity_verified=False, identity_provisional=True, settlement="unverified")
                blocked_pair["identity_blocked"] = True
                res_b = disp.process_batch([synthetic_pair(blocked_pair, now - 1)], now_ts=now)
                self.assertIsNone(res_b)
                self.assertEqual(len(bm_mgr.adapters["FortunaSK"].submit_calls), 0)

                # 1c. R21.4: diagnostic_identity IS accepted when allow_unverified_pilot=True -> DRY_RUN_COMPLETE!
                res_diag = disp.process_batch([gks_diag], now_ts=now)
                self.assertIsNotNone(res_diag)
                assert res_diag is not None
                self.assertTrue(res_diag.allowed)
                self.assertTrue(res_diag.diagnostic_identity_override)
                self.assertIn("diagnostic_identity", res_diag.unverified_override_reasons)
                self.assertEqual(res_diag.status, PilotAttemptStatus.DRY_RUN_COMPLETE)
                diag_sum = json.loads((audit_dir / res_diag.attempt_id / "attempt.json").read_text(encoding="utf-8"))
                self.assertTrue(diag_sum["diagnostic_identity_override"])
                self.assertFalse(diag_sum["raw_identity_verified"])
                # With warm mode off the broker closes both fallback slots at finish.
                self.assertGreaterEqual(bm_mgr.close_calls, 1)
                for bk, adapter in bm_mgr.adapters.items():
                    self.assertFalse(bm_mgr.has_active_slot(bk))
                    self.assertEqual(adapter.clear_calls, 1)
                    self.assertIsNone(adapter.betslip)

                # 2. INCOMPATIBLE settlement -> HARD-BLOCKED & recorded as incompatible_settlement!
                incompat = _make_skjern_opp(now, identity_verified=True, settlement="incompatible")
                with patch.object(engine, "_env", {"PHASE_B_LIVE_EXECUTION": "1"}):
                    res_i = disp.process_batch([synthetic_pair(incompat, now - 1)], now_ts=now)
                self.assertIsNone(res_i)
                st_i = store.build_status(now_ts=now)
                self.assertEqual(st_i["last_skip"]["reason_code"], "incompatible_settlement")

                # 3. Missing match_url -> skipped cleanly before touching browser!
                no_url = _make_skjern_opp(now, fortuna_url=None)
                res_u = disp.process_batch([synthetic_pair(no_url, now - 1)], now_ts=now)
                self.assertIsNone(res_u)
                self.assertEqual(store.build_status(now_ts=now)["last_skip"]["reason_code"], "missing_match_url")

                # 4. Eligible Skjern-like unverified arb -> executes FULL DRY-RUN through exec-broker!
                self.assertTrue(client.warm_sync(True, blocking=True, logged_in_bookmakers=list(bm_mgr.adapters))["ok"])
                skjern = _make_skjern_opp(now, identity_verified=True, settlement="unverified")
                skjern = synthetic_pair(skjern, now - 1)
                res_ok = disp.process_batch([skjern], now_ts=now)
                self.assertIsNotNone(res_ok)
                assert res_ok is not None
                self.assertTrue(res_ok.allowed)
                self.assertFalse(res_ok.diagnostic_identity_override)
                self.assertEqual(res_ok.mode, "DRY_RUN")
                self.assertEqual(res_ok.status, PilotAttemptStatus.DRY_RUN_COMPLETE)
                self.assertFalse(res_ok.halt_triggered)
                # Zero real bets: both adapter submits had dry_run=True and no live guard
                for bk in ("FortunaSK", "NikeSK"):
                    self.assertEqual(len(bm_mgr.adapters[bk].submit_calls), 2)
                    self.assertTrue(all(c["dry_run"] for c in bm_mgr.adapters[bk].submit_calls))
                    self.assertTrue(all(not c["has_guard"] for c in bm_mgr.adapters[bk].submit_calls))
                # Native market names forwarded to adapters!
                self.assertEqual(bm_mgr.adapters["FortunaSK"].prepare_calls[-1]["market"], "Počet gólov v zápase")
                self.assertEqual(bm_mgr.adapters["NikeSK"].prepare_calls[-1]["market"], "Počet gólov")
                # Audit bundle written inside exec-broker audit_dir with attempt.json + timeline.jsonl
                att_dir = audit_dir / res_ok.attempt_id
                self.assertTrue((att_dir / "attempt.json").is_file())
                self.assertTrue((att_dir / "timeline.jsonl").is_file())
                summary = json.loads((att_dir / "attempt.json").read_text(encoding="utf-8"))
                self.assertEqual(summary["status"], "DRY_RUN_COMPLETE")
                self.assertEqual(summary["mode"], "DRY_RUN")
                # Stale sessions were refreshed automatically by prepare_leg!
                st_after = store.build_status(now_ts=now + 1.0)
                self.assertGreaterEqual(st_after["sessions"]["FortunaSK"]["last_checked_at"], now - 5.0)
                self.assertGreaterEqual(st_after["sessions"]["NikeSK"]["last_checked_at"], now - 5.0)
                self.assertEqual(st_after["sessions"]["FortunaSK"]["balance_minor"], 2500)
                for bk, adapter in bm_mgr.adapters.items():
                    self.assertEqual(summary["latency_waterfall"]["legs"][bk]["browser_mode"], "warm")
                    self.assertTrue(bm_mgr.is_slot_warm_ready(bk))
                    self.assertEqual(adapter.clear_calls, 2)
                    self.assertIsNone(adapter.betslip)

                # Normalized status preserves last_skip & recent_skips
                norm = _normalize_status_response(st_after, now_ts=now + 1.0)
                self.assertIsNotNone(norm["last_skip"])
                self.assertGreaterEqual(len(norm["recent_skips"]), 3)

                # 5. Reusing the same slots must invalidate the previous clean proof.
                nike = bm_mgr.adapters["NikeSK"]
                nike.clear_blocked = True
                failed = disp.process_batch([skjern], now_ts=now)
                self.assertIsNotNone(failed)
                assert failed is not None
                self.assertEqual(failed.status, PilotAttemptStatus.ABORTED)
                self.assertEqual(failed.reason, "dry_run_cleanup_incomplete:broker_clear_unverified")
                self.assertFalse(failed.halt_triggered)
                self.assertEqual(nike.betslip, "Menej ako 60.5")
                self.assertFalse(bm_mgr.has_active_slot("NikeSK"))
                self.assertIsNone(bm_mgr.adapters["FortunaSK"].betslip)
                self.assertTrue(bm_mgr.is_slot_warm_ready("FortunaSK"))
                for adapter in bm_mgr.adapters.values():
                    self.assertEqual(adapter.clear_calls, 3)
                    self.assertEqual(len(adapter.submit_calls), 3)
                    self.assertTrue(all(c["dry_run"] and not c["has_guard"] for c in adapter.submit_calls))
                failed_sum = json.loads((audit_dir / failed.attempt_id / "attempt.json").read_text(encoding="utf-8"))
                self.assertEqual(failed_sum["status"], "ABORTED")

    def test_double_lock_and_cpu_psi_guard_defer_without_halt(self) -> None:
        now = time.time()
        with tempfile.TemporaryDirectory(prefix="pilot_r213_psi_") as td:
            td_p = Path(td)
            sock_path = Path("/tmp") / f"sb_exec_psi_{os.getpid()}.sock"
            bm_mgr = _FakeBrowserManager(
                td_p,
                guard_ok=False,
                guard_code="cpu_psi_guard",
                guard_msg="CPU PSI some avg10=37.40 >= ceiling 35.00",
            )
            handler = EXEC_BROKER.ExecBrokerHandler(
                audit_dir=td_p / "audit",
                lock_file=str(td_p / "locks" / "probe.lock"),
                env={"PHASE_B_LIVE_EXECUTION": "0"},
                browser_manager=bm_mgr,
            )
            # Direct double-lock check: PHASE_B_LIVE_EXECUTION=0 refuses dry_run=False!
            refuse = handler.handle({"op": "start_attempt", "attempt_id": "20261216-180000_abcd1234", "dry_run": False})
            self.assertFalse(refuse["ok"])
            self.assertEqual(refuse["error"], "live_locked_by_exec_broker_env")

            with (
                _ExecBrokerThread(sock_path, handler),
                PilotStore(td_p / "pilot_state.sqlite3", reset_live_on_boot=True, env={"PHASE_B_LIVE_EXECUTION": "0"}) as store,
                ExecutionJournal(td_p / "pilot_journal.sqlite3") as journal,
            ):
                client = UnixSocketExecClient(sock_path)
                engine = PilotEngine(
                    store=store,
                    journal=journal,
                    audit_store=UnixSocketExecAuditStore(client, audit_root=td_p / "audit"),
                    fortuna_adapter=UnixSocketBookmakerAdapter("FortunaSK", client),
                    nike_adapter=UnixSocketBookmakerAdapter("NikeSK", client),
                    env={"PHASE_B_LIVE_EXECUTION": "0"},
                )
                store.update_config(
                    {"dry_run": True, "allow_unverified_pilot": True, "active_hours_enabled": False},
                    now_ts=now,
                )
                disp = PilotArbDispatcher(engine, attempt_cooldown_sec=0.0, skip_dedup_sec=0.0)
                res = disp.process_batch([synthetic_pair(_make_skjern_opp(now), now - 1)], now_ts=now)
                self.assertIsNotNone(res)
                assert res is not None
                self.assertFalse(res.allowed)
                self.assertFalse(res.halt_triggered, "cpu_psi_guard MUST defer cleanly without latching HALT!")
                self.assertIn("cpu_psi_guard", res.blocks)
                st = store.build_status(now_ts=now)
                self.assertFalse(st["halted"])
                self.assertEqual(st["last_skip"]["reason_code"], "cpu_psi_guard")

    def test_sqlite_concurrent_writes_zero_database_is_locked(self) -> None:
        """Concurrent writers/readers on ArbHistory(timeout=15.0), ArchiveWriter(timeout=15.0),
        PilotStore, and ExecutionJournal produce ZERO sqlite3.OperationalError: database is locked."""
        with tempfile.TemporaryDirectory(prefix="pilot_r213_sql_") as td, ExitStack() as stack:
            td_p = Path(td)
            hist = stack.enter_context(closing(ArbHistory(str(td_p / "arb_history.sqlite3"), defer_recovery=True, timeout=15.0)))
            stack.enter_context(closing(ArchiveWriter(hist, str(td_p / "pending.sqlite3"), timeout=15.0)))
            pstore = stack.enter_context(PilotStore(td_p / "pilot_state.sqlite3", reset_live_on_boot=True))
            errors: list[Exception] = []

            def _hist_worker(idx: int) -> None:
                try:
                    now = time.time()
                    for n in range(15):
                        key = f"k-{idx}-{n}"
                        hist.record(
                            "inspector",
                            "A",
                            "run-1",
                            {
                                "key": key,
                                "state": "active",
                                "profit": 1.2,
                                "market": "totals_2.5",
                                "label": f"Match {idx}-{n}",
                                "first_seen": now,
                                "last_seen": now,
                                "event": {"sport": "soccer", "home": "A", "away": "B", "start": now + 3600},
                                "legs": [],
                            },
                            {"seq": n, "digest": "d", "at": now, "checked_at": now},
                        )
                        hist.active_episode_context([], producer="inspector", lane="A", now=now)
                except Exception as exc:
                    errors.append(exc)

            def _pilot_worker(idx: int) -> None:
                try:
                    for n in range(25):
                        pstore.record_skip(
                            opportunity_key=f"opp-{idx}-{n}",
                            match_name=f"Team {idx} - Team {n}",
                            reason_code="diagnostic_identity",
                            reason_label_sk="Neoverená identita",
                            detail="test",
                        )
                        pstore.build_status()
                except Exception as exc:
                    errors.append(exc)

            threads = [
                threading.Thread(target=_hist_worker, args=(0,)),
                threading.Thread(target=_hist_worker, args=(1,)),
                threading.Thread(target=_pilot_worker, args=(0,)),
                threading.Thread(target=_pilot_worker, args=(1,)),
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=20.0)
            self.assertEqual(errors, [], f"Unexpected SQLite concurrency errors: {errors!r}")
            # Bounded skip ring buffer retains <= 10 entries
            self.assertLessEqual(len(pstore.get_recent_skips(limit=20)), 10)

    def test_tipos_arb_url_preserves_category_only_for_exact_fixture(self):
        now = time.time()
        opp = _make_skjern_opp(now)
        leg = opp["legs"][0]
        leg.update(bookmaker="Tipos", fixture="3102869")
        base = "https://tipkurz.etipos.sk/zapas/3102869"
        for url in (base, base + "cxx4492"):
            leg["hud_event_url"] = url
            converted = arb_opp_to_pilot_opportunity(opp, now_ts=now)
            self.assertIsNotNone(converted)
            self.assertEqual(next(x for x in converted.legs if x.bookmaker == "Tipos").match_url, url)
        for url in (base + "1cxx4492", base + "cxx", base + "cxx4/2", base + "?q=1",
                    base + "cxx4492#x", base.replace(".sk/", ".sk.invalid/"), "not-a-link"):
            with self.subTest(url=url):
                leg["hud_event_url"] = url
                self.assertIsNone(arb_opp_to_pilot_opportunity(opp, now_ts=now))

    def test_non_fortuna_nike_opportunities_ignored_and_skip_classifier(self) -> None:
        now = time.time()
        opp = _make_skjern_opp(now)
        # Verify FortunaSK & NikeSK match URL normalization on raw ArbSearch payloads
        opp_norm = _make_skjern_opp(now)
        opp_norm["legs"][0]["hud_event_url"] = "https://www.ifortuna.sk/stavkovanie/futbal/test-match"
        opp_norm["legs"][1]["hud_event_url"] = None
        opp_norm["legs"][1]["fixture"] = "1019414126"
        conv = arb_opp_to_pilot_opportunity(opp_norm, now_ts=now)
        self.assertIsNotNone(conv)
        assert conv is not None
        self.assertEqual(
            conv.legs[0].match_url,
            "https://www.ifortuna.sk/stavkovanie/futbal/test-match?filter=all&tab=offer",
        )
        self.assertEqual(conv.legs[1].match_url, "https://www.nike.sk/tipovanie/zapas/1019414126")

        opp["legs"][0]["bookmaker"] = "Tipos"
        self.assertIsNone(arb_opp_to_pilot_opportunity(opp, now_ts=now))
        opp["legs"][0].update(fixture="555", hud_event_url="https://tipkurz.etipos.sk/zapas/556")
        self.assertIsNone(arb_opp_to_pilot_opportunity(opp, now_ts=now))
        self.assertEqual(classify_skip_reason(["identity_unverified"])[0], "diagnostic_identity")
        self.assertEqual(classify_skip_reason(["settlement_incompatible"])[0], "incompatible_settlement")
        self.assertEqual(classify_skip_reason(["no_profitable_whole_euro_allocation"])[0], "below_min_profit")
        self.assertEqual(classify_skip_reason(["daily_cap_reached"])[0], "daily_limit")
        self.assertEqual(classify_skip_reason(["freshness_stale"])[0], "freshness_stale")


if __name__ == "__main__":
    unittest.main(verbosity=2)
