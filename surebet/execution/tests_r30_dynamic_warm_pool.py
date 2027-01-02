"""R30 Track C offline unit tests: priority-ordered dynamic RAM-gated warm SPA pool."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any
import unittest
from unittest.mock import MagicMock, patch

from surebet.execution.adapters.base import SessionHealthStatus
from surebet.execution.adapters.driver import ActiveCdpPageDriver, NavigationResponse
from surebet.execution.adapters.monacobet import MonacoBetDryRunAdapter
from surebet.execution.adapters.stake import StakeDryRunAdapter
from surebet.execution.adapters.synottip import SynottipDryRunAdapter
from surebet.execution.adapters.tipsport import TipsportDryRunAdapter
from surebet.execution.readers.models import AccessGateKind

REPO_ROOT = Path(__file__).resolve().parents[2]
BROKER_PATH = REPO_ROOT / "deploy" / "phase-b" / "pilot-broker" / "phaseb-exec-broker"
ALL_7: tuple[str, ...] = ("FortunaSK", "NikeSK", "Tipos", "Synottip", "MonacoBetSK", "Stake", "TipsportSK")
TIER23: tuple[str, ...] = ("Synottip", "MonacoBetSK", "Stake", "TipsportSK")


def _load_broker_module(name: str = "_exec_broker_r30_test"):
    loader = importlib.machinery.SourceFileLoader(name, str(BROKER_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class _FakeDriver:
    def __init__(self, url: str = "about:blank", *, eval_results=None) -> None:
        self._url = url
        self._eval_results = list(eval_results or [True])
        self.eval_calls: list[str] = []
        self.park_blank_calls = 0
        self.park_shell_calls: list[str] = []
        self.disable_net_calls = 0
        self.enable_net_calls = 0
        self.goto_calls: list[tuple[str, int, bool]] = []
        self.invalidated = 0

    @property
    def url(self) -> str:
        return self._url

    def evaluate(self, js: str):
        self.eval_calls.append(js)
        if not self._eval_results:
            return False
        return self._eval_results.pop(0) if len(self._eval_results) > 1 else self._eval_results[0]

    def _invalidate_doc_cache(self) -> None:
        self.invalidated += 1

    def disable_network(self) -> bool:
        self.disable_net_calls += 1
        return True

    def ensure_network_enabled(self) -> bool:
        self.enable_net_calls += 1
        return True

    def park_blank(self) -> str:
        self.park_blank_calls += 1
        self._url = "about:blank"
        self.disable_network()
        return "about:blank"

    def park_shell(self, bookmaker: str) -> str:
        self.park_shell_calls.append(bookmaker)
        self._url = _SHELLS.get(bookmaker, "about:blank")
        self.disable_network()
        return self._url

    def goto(self, url: str, *, timeout_ms: int = 25000, force_full: bool = False):
        self.goto_calls.append((url, timeout_ms, force_full))
        self._url = url
        return NavigationResponse(url=url, status=200, content_type="text/html")


_SHELLS = {
    "FortunaSK": "https://www.ifortuna.sk/stavkovanie/vysledky",
    "NikeSK": "https://www.nike.sk/o-nas",
    "Tipos": "https://tipkurz.etipos.sk/sk/top-zapasy",
    "Synottip": "https://sport.synottip.sk/",
    "MonacoBetSK": "https://kurzy.monacobet.sk/kurzy",
    "Stake": "https://stake.com/",
    "TipsportSK": "https://www.tipsport.sk/",
}


class _FakeAdapter:
    def __init__(self, bookmaker: str, *, clear_ok: bool = True) -> None:
        self.bookmaker = bookmaker
        self.clear_ok = clear_ok
        self.health_calls = 0

    def check_session_health(self, *, response_meta=None, audit=None, leg=None):
        del response_meta, audit, leg
        self.health_calls += 1
        return MagicMock(
            bookmaker=self.bookmaker,
            status=SessionHealthStatus.LOGGED_IN,
            logged_in=True,
            healthy=True,
            checked_at=1797424230.0,
            balance_minor=None,
            currency="EUR",
            needs_attention=False,
            attention_reason=None,
            gate=AccessGateKind.NONE,
            anomaly_code="none",
            detail="ok",
        )

    def prepare_leg(self, match_url, market, selection, stake_eur, min_odds, **kwargs):
        del market, selection, stake_eur, min_odds, kwargs
        return MagicMock(
            ready=True,
            status="READY",
            bookmaker=self.bookmaker,
            observed_odds="2.10",
            expected_odds="2.00",
            stake_eur=5,
            stake_cents=500,
            max_stake_cents=10000,
            selection_open=True,
            prepare_token=f"tok-{self.bookmaker}",
            storno_available=False,
            storno_deadline_at=None,
            anomaly_code="NONE",
            reason="",
            metadata={},
            session_health=None,
            observed_at=1797424230.0,
            _leg_identity=(self.bookmaker, match_url),
        )

    def clear_prepared_leg(self, prepared, *, audit=None) -> bool:
        del prepared, audit
        return self.clear_ok

    def clear_betslip(self, *, audit=None, leg=None) -> bool:
        del audit, leg
        return self.clear_ok


class _FakeCdpClient:
    def __init__(self, *, url: str = "about:blank", eval_handler=None) -> None:
        self.url = url
        self.eval_handler = eval_handler
        self.sent: list[tuple[str, dict]] = []
        self.events: list[dict] = []

    def send(self, method: str, params=None, *, session_id=None, timeout=None):
        del session_id, timeout
        p = dict(params or {})
        self.sent.append((method, p))
        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "f1", "url": self.url}}}
        if method == "Page.navigate":
            self.url = str(p.get("url") or "about:blank")
            self.events.append({"sessionId": "s1", "method": "Page.loadEventFired", "params": {}})
            return {"frameId": "f1"}
        if method == "Runtime.evaluate":
            val = self.eval_handler(str(p.get("expression") or "")) if self.eval_handler else False
            return {"result": {"value": val}}
        if method == "Target.getTargets":
            return {"targetInfos": [{"targetId": "t1", "type": "page", "url": self.url}]}
        if method == "Target.attachToTarget":
            return {"sessionId": "s1"}
        return {}

    def drain_events(self) -> None:
        self.events.clear()

    def pump_events(self, duration: float = 0.025):
        del duration
        out = list(self.events)
        self.events.clear()
        return out

    def navigate_blank(self, *, session_id=None, timeout=None):
        del session_id, timeout
        self.url = "about:blank"
        self.sent.append(("Page.navigate", {"url": "about:blank"}))
        self.events.append({"sessionId": "s1", "method": "Page.loadEventFired", "params": {}})
        return {"frameId": "f1"}

    def close(self) -> None:
        return None


class _StubEl:
    def __init__(self, visible: bool = True) -> None:
        self._visible = visible

    def is_visible(self) -> bool:
        return self._visible


class _StubROView:
    def __init__(self, url: str = "", title: str = "") -> None:
        self.url = url
        self._title = title

    def title(self) -> str:
        return self._title

    def locator(self, _sel: str):
        return type("_Loc", (), {"count": lambda _s: 0, "first": None})()


class _StubShellDriver:
    def __init__(self, url: str, *, vis_selectors: set[str] | None = None, title: str = "") -> None:
        self.url = url
        self._vis = set(vis_selectors or ())
        self._title = title

    def title(self) -> str:
        return self._title

    def query_all(self, selector: str):
        parts = [p.strip() for p in selector.split(",") if p.strip()]
        if any(p in self._vis for p in parts) or selector in self._vis:
            return [_StubEl(True)]
        return []

    def readonly_page_view(self):
        return _StubROView(self.url, self._title)


class TestR30DynamicWarmPool(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_broker_module()

    def _set_mem(self, mem_p: Path, gib: float) -> None:
        mem_p.write_text(f"MemAvailable:   {int(gib * 1024 * 1024)} kB\n", encoding="utf-8")

    def _make_env(
        self,
        root: Path,
        *,
        mem_gib: float = 16.0,
        on_launch=None,
        on_close=None,
    ):
        profiles_dir = root / "profiles"
        psi_p = root / "psi"
        mem_p = root / "mem"
        psi_p.write_text("some avg10=4.00 avg60=3.50 avg300=3.00 total=1\n", encoding="utf-8")
        self._set_mem(mem_p, mem_gib)

        ads = {bk: _FakeAdapter(bk) for bk in ALL_7}
        drvs: dict[str, _FakeDriver] = {}
        alive: dict[str, bool] = {}
        launch_log: list[str] = []
        close_log: list[str] = []

        def _launcher(bk: str, *, pilot_guard=None):
            del pilot_guard
            prof = profiles_dir / bk
            prof.mkdir(parents=True, exist_ok=True)
            launch_log.append(bk)
            if on_launch is not None:
                on_launch(bk)
            alive[bk] = True
            drv = _FakeDriver("about:blank")
            drvs[bk] = drv
            return {
                "adapter": ads[bk],
                "driver": drv,
                "profile_path": prof,
                "tab_count": 1,
                "parked_url": "about:blank",
                "rss_mib": 250.0,
                "alive_fn": lambda _bk=bk: bool(alive.get(_bk, False)),
                "close_fn": lambda _bk=bk: (
                    alive.__setitem__(_bk, False),
                    close_log.append(_bk),
                    on_close(_bk) if on_close is not None else None,
                ),
            }

        pool = self.mod._WarmBrowserPoolManager(
            profiles_dir=profiles_dir,
            proxy_config="/nonexistent/proxy.json",
            cpu_psi_path=str(psi_p),
            meminfo_path=str(mem_p),
            warm_stagger_sec=0.0,
            slot_launcher=_launcher,
        )
        handler = self.mod.ExecBrokerHandler(
            audit_dir=root / "audit",
            profiles_dir=profiles_dir,
            proxy_config="/nonexistent/proxy.json",
            lock_file=str(root / "locks" / "probe.lock"),
            cpu_psi_path=str(psi_p),
            meminfo_path=str(mem_p),
            browser_manager=pool,
            env={"PHASE_B_LIVE_EXECUTION": "0"},
        )
        return pool, handler, mem_p, ads, drvs, alive, launch_log, close_log

    def test_constants_and_shell_urls_preserve_r29_compat(self) -> None:
        self.assertEqual(self.mod.WARM_BOOKMAKER_ORDER, ("FortunaSK", "NikeSK", "Tipos"))
        self.assertEqual(self.mod.WARM_ALL_BOOKMAKER_ORDER, ALL_7)
        self.assertEqual(self.mod.WARM_ADMIT_MIN_MEM_GIB, 10.2)
        self.assertEqual(self.mod.WARM_SLOT3_MIN_MEM_GIB, 10.2)
        self.assertEqual(self.mod.WARM_SHED_MIN_MEM_GIB, 9.5)
        self.assertEqual(self.mod.HARD_MIN_MEM_GIB, 9)
        self.assertEqual(set(self.mod.WARM_SHELL_URLS.keys()), {"FortunaSK", "NikeSK", "Tipos"})
        self.assertEqual(self.mod.WARM_ALL_SHELL_URLS, _SHELLS)

    def test_priority_admission_and_ram_gate_and_logged_out_never_warmed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pool, handler, mem_p, _ads, drvs, _alive, launch_log, close_log = self._make_env(Path(td), mem_gib=15.0)
            try:
                # 1) Passing out-of-order logged_in_bookmakers warms strictly in priority order; logged-out books stay off.
                res = handler.handle({
                    "op": "warm_sync",
                    "desired_warm": True,
                    "blocking": True,
                    "logged_in_bookmakers": ["MonacoBetSK", "Stake", "Tipos", "Synottip", "UnknownBK"],
                })
                self.assertTrue(res["ok"], res)
                self.assertEqual(launch_log, ["FortunaSK", "NikeSK", "Tipos", "Synottip", "Stake"])
                wp = res["warm_pool"]
                self.assertEqual(wp["state"], "ready")
                self.assertEqual(
                    set(wp["browsers"].keys()),
                    {"FortunaSK", "NikeSK", "Tipos", "Synottip", "Stake"},
                )
                self.assertNotIn("MonacoBetSK", wp["browsers"])
                self.assertNotIn("TipsportSK", wp["browsers"])
                self.assertEqual(drvs["Synottip"].url, "https://sport.synottip.sk/")
                self.assertEqual(drvs["Stake"].url, _SHELLS["Stake"])
                self.assertNotIn("MonacoBetSK", drvs)
                self.assertEqual(drvs["Synottip"].disable_net_calls, 1)

                # 2) Logged-out books remain off even at 20 GiB free, and narrowing prunes newly logged-out idle slots.
                self._set_mem(mem_p, 20.0)
                res2 = handler.handle({
                    "op": "warm_sync",
                    "desired_warm": True,
                    "blocking": True,
                    "logged_in_bookmakers": ["FortunaSK", "NikeSK", "Tipos"],
                })
                self.assertTrue(res2["ok"], res2)
                self.assertEqual(close_log, ["Stake", "Synottip"])
                self.assertEqual(set(res2["warm_pool"]["browsers"].keys()), {"FortunaSK", "NikeSK", "Tipos"})

                # 3) Below 10.2 GiB skips all non-primary admissions cleanly while keeping FortunaSK/NikeSK ready.
                pool.warm_sync(False, reason="reset", blocking=True)
                launch_log.clear()
                self._set_mem(mem_p, 10.0)
                res3 = handler.handle({
                    "op": "warm_sync",
                    "desired_warm": True,
                    "blocking": True,
                    "logged_in_bookmakers": list(ALL_7),
                })
                self.assertTrue(res3["ok"], res3)
                self.assertEqual(launch_log, ["FortunaSK", "NikeSK"])
                self.assertEqual(res3["warm_pool"]["state"], "ready")
                self.assertNotIn("MonacoBetSK", res3["warm_pool"]["browsers"])
                for bk in ("Tipos", "Synottip", "Stake", "TipsportSK"):
                    self.assertEqual(res3["warm_pool"]["browsers"][bk]["state"], "off")
                    self.assertIsNone(res3["warm_pool"]["browsers"][bk]["last_error"])

                # 4) Invalid logged_in_bookmakers payload fails cleanly with 400.
                for bad in ("FortunaSK", [123], {"FortunaSK": True}):
                    err = handler.handle({"op": "warm_sync", "desired_warm": True, "logged_in_bookmakers": bad})
                    self.assertFalse(err["ok"])
                    self.assertEqual(err["http_status"], 400)
            finally:
                handler.cleanup_all(reason="test_done")

    def test_ram_drop_mid_warmup_skips_remaining_extra_slots(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mem_ref: list[Path] = []

            def _on_launch(bk: str) -> None:
                if bk == "Tipos" and mem_ref:
                    self._set_mem(mem_ref[0], 10.0)

            pool, handler, mem_p, _ads, _drvs, _alive, launch_log, _close_log = self._make_env(
                root, mem_gib=16.0, on_launch=_on_launch
            )
            mem_ref.append(mem_p)
            try:
                st = pool.warm_sync(True, blocking=True, logged_in_bookmakers=list(ALL_7))
                self.assertEqual(launch_log, ["FortunaSK", "NikeSK", "Tipos"])
                self.assertEqual(st["state"], "ready")
                self.assertEqual(st["browsers"]["Tipos"]["state"], "ready")
                self.assertNotIn("MonacoBetSK", st["browsers"])
                for bk in ("Synottip", "Stake", "TipsportSK"):
                    self.assertEqual(st["browsers"][bk]["state"], "off")
            finally:
                handler.cleanup_all(reason="test_done")

    def test_one_failed_launch_does_not_keep_later_books_cold(self) -> None:
        def _on_launch(bk: str) -> None:
            if bk == "Tipos":
                raise RuntimeError("launch failed")

        with tempfile.TemporaryDirectory() as td:
            pool, handler, _mem, _ads, _drvs, _alive, _launch_log, _close_log = self._make_env(
                Path(td), mem_gib=16.0, on_launch=_on_launch)
            try:
                browsers = pool.warm_sync(True, blocking=True, logged_in_bookmakers=list(ALL_7))["browsers"]
                self.assertNotEqual(browsers["Tipos"]["state"], "ready")
                self.assertNotIn("MonacoBetSK", browsers)
                self.assertEqual({browsers[bk]["state"] for bk in ("Synottip", "Stake", "TipsportSK")}, {"ready"})
            finally:
                handler.cleanup_all(reason="test_done")

    def test_omitted_logged_in_keeps_r29_three_slot_behavior(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pool, handler, _mem_p, _ads, _drvs, _alive, launch_log, _close_log = self._make_env(Path(td), mem_gib=20.0)
            try:
                st = pool.warm_sync(True, blocking=True)
                self.assertEqual(launch_log, ["FortunaSK", "NikeSK", "Tipos"])
                self.assertEqual(set(st["browsers"].keys()), {"FortunaSK", "NikeSK", "Tipos"})
                # Once dynamic admission is set, a follow-up warm_sync(True) with None preserves it.
                pool.warm_sync(True, blocking=True, logged_in_bookmakers=["FortunaSK", "NikeSK", "Tipos", "Synottip"])
                self.assertEqual(launch_log, ["FortunaSK", "NikeSK", "Tipos", "Synottip"])
                st_keep = pool.warm_sync(True, blocking=True)
                self.assertIn("Synottip", st_keep["browsers"])
                self.assertEqual(st_keep["browsers"]["Synottip"]["state"], "ready")
                # warm_sync(False) clears dynamic admission back to R29 default.
                pool.warm_sync(False, reason="mode_off", blocking=True)
                launch_log.clear()
                st_reset = pool.warm_sync(True, blocking=True)
                self.assertEqual(launch_log, ["FortunaSK", "NikeSK", "Tipos"])
                self.assertEqual(set(st_reset["browsers"].keys()), {"FortunaSK", "NikeSK", "Tipos"})
            finally:
                handler.cleanup_all(reason="test_done")

    def test_reverse_priority_shedding_and_busy_primary_protection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mem_ref: list[Path] = []
            closed_order: list[str] = []

            def _on_close(bk: str) -> None:
                closed_order.append(bk)
                # Closing Stake frees enough RAM to cross back >= 9.5 GiB!
                if bk == "Stake" and mem_ref:
                    self._set_mem(mem_ref[0], 9.6)

            pool, handler, mem_p, _ads, _drvs, _alive, _launch_log, _close_log = self._make_env(
                root, mem_gib=16.0, on_close=_on_close
            )
            mem_ref.append(mem_p)
            try:
                pool.warm_sync(True, blocking=True, logged_in_bookmakers=list(ALL_7))

                # 1) Hysteresis: 9.6 GiB does NOT shed anything.
                self._set_mem(mem_p, 9.6)
                self.assertEqual(pool._maybe_shed_warm_slots(), [])
                self.assertEqual(len(closed_order), 0)

                # 2) Drop to 9.3 GiB: sheds TipsportSK then Stake, stops once RAM returns to 9.6 GiB.
                self._set_mem(mem_p, 9.3)
                st = pool.warm_status()
                self.assertEqual(closed_order, ["TipsportSK", "Stake"])
                self.assertEqual(st["state"], "ready")
                self.assertNotIn("MonacoBetSK", st["browsers"])
                for kept in ("FortunaSK", "NikeSK", "Tipos", "Synottip"):
                    self.assertEqual(st["browsers"][kept]["state"], "ready", kept)
                for shed_bk in ("TipsportSK", "Stake"):
                    self.assertEqual(st["browsers"][shed_bk]["state"], "off", shed_bk)

                # 3) Persistent low RAM with Stake in flight & Synottip busy in active attempt:
                #    sheds Tipos ONLY; NEVER sheds busy or primary slots!
                self._set_mem(mem_p, 16.0)
                pool.warm_sync(True, blocking=True, logged_in_bookmakers=["Stake", "Tipos", "Synottip"])
                closed_order.clear()
                self._set_mem(mem_p, 9.1)
                with handler._state_lock:
                    handler._bookmaker_op_in_flight.add("Stake")
                    handler._active_attempt_id = "att_shed_guard"
                    handler._touched_slots.add("Synottip")
                try:
                    shed = pool._maybe_shed_warm_slots()
                finally:
                    with handler._state_lock:
                        handler._bookmaker_op_in_flight.clear()
                        handler._active_attempt_id = None
                        handler._touched_slots.clear()
                self.assertEqual(shed, ["Tipos"])
                self.assertEqual(closed_order, ["Tipos"])
                self.assertTrue(pool.has_active_slot("FortunaSK"))
                self.assertTrue(pool.has_active_slot("NikeSK"))
                self.assertTrue(pool.has_active_slot("Stake"))
                self.assertTrue(pool.has_active_slot("Synottip"))

                # 4) Once no longer busy, remaining non-primary slots shed in exact reverse order, never touching primary pair.
                closed_order.clear()
                mem_ref.clear()
                shed2 = pool._maybe_shed_warm_slots()
                self.assertEqual(shed2, ["Stake", "Synottip"])
                self.assertTrue(pool.has_active_slot("FortunaSK"))
                self.assertTrue(pool.has_active_slot("NikeSK"))
            finally:
                handler.cleanup_all(reason="test_done")

    def test_prepare_parallel_sheds_idle_extra_slots_before_prepare(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pool, handler, mem_p, _ads, _drvs, _alive, _launch_log, close_log = self._make_env(Path(td), mem_gib=16.0)
            try:
                pool.warm_sync(True, blocking=True, logged_in_bookmakers=list(ALL_7))
                start = handler.handle({"op": "start_attempt", "attempt_id": "att_r30_shed_prep", "dry_run": True})
                self.assertTrue(start["ok"], start)
                self._set_mem(mem_p, 9.2)
                legs = {
                    bk: {
                        "match_url": self.mod.DEFAULT_SESSION_URLS[bk],
                        "market": "1x2",
                        "selection": "1",
                        "stake_eur": 5,
                        "min_acceptable_odds": "2.00",
                        "expected_odds": "2.00",
                    }
                    for bk in ("FortunaSK", "NikeSK")
                }
                prep = handler.handle({"op": "prepare_parallel", "attempt_id": "att_r30_shed_prep", "legs": legs})
                self.assertTrue(prep["ok"], prep)
                self.assertEqual(close_log, ["TipsportSK", "Stake", "Synottip", "Tipos"])
                self.assertTrue(pool.has_active_slot("FortunaSK"))
                self.assertTrue(pool.has_active_slot("NikeSK"))
                handler.handle({"op": "finish_attempt", "attempt_id": "att_r30_shed_prep"})
            finally:
                handler.cleanup_all(reason="test_done")

    def test_standalone_warm_check_session_health_tier23_and_active_attempt_reject(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pool, handler, _mem_p, _ads, drvs, _alive, _launch_log, _close_log = self._make_env(Path(td), mem_gib=20.0)
            try:
                # Inactive Tier 2/3 slot rejected (no cold launch via exec-broker health check).
                for bk in TIER23:
                    err = handler.handle({"op": "check_session_health", "bookmaker": bk})
                    self.assertFalse(err["ok"], (bk, err))
                    self.assertEqual(err["error"], "access_stop" if bk == "MonacoBetSK" else "invalid_bookmaker")

                pool.warm_sync(True, blocking=True, logged_in_bookmakers=list(ALL_7))

                # Active Tier 2/3 slots allow standalone check_session_health with force_full=True + re-park.
                for bk in TIER23:
                    if bk == "MonacoBetSK":
                        self.assertNotIn(bk, drvs)
                        self.assertEqual(handler.handle({"op": "check_session_health", "bookmaker": bk})["error"],
                                         "access_stop")
                        continue
                    drvs[bk].goto_calls.clear()
                    drvs[bk].park_shell_calls.clear()
                    res = handler.handle({"op": "check_session_health", "bookmaker": bk})
                    self.assertTrue(res["ok"], (bk, res))
                    self.assertEqual(res["health"]["bookmaker"], bk)
                    self.assertEqual(res["health"]["status"], "logged_in")
                    self.assertEqual(res["browser_mode"], "warm")
                    self.assertEqual(drvs[bk].goto_calls, [(self.mod.DEFAULT_SESSION_URLS[bk], 25000, True)])
                    self.assertEqual(drvs[bk].park_shell_calls, [bk])

                # Mutating ops remain strictly gated on self._pair.
                for bk in TIER23:
                    for bad_op in ("prepare_leg", "recheck_prepared_leg", "submit_leg", "cancel_leg_online"):
                        err = handler.handle({"op": bad_op, "bookmaker": bk})
                        self.assertFalse(err["ok"], (bk, bad_op, err))
                        self.assertEqual(err["error"], "invalid_bookmaker", (bk, bad_op, err))

                # Active attempt rejects standalone Tier 2/3 check_session_health.
                start = handler.handle({"op": "start_attempt", "attempt_id": "att_r30_chk_blk", "dry_run": True})
                self.assertTrue(start["ok"], start)
                try:
                    for bk in TIER23:
                        blk = handler.handle({"op": "check_session_health", "bookmaker": bk})
                        self.assertFalse(blk["ok"], (bk, blk))
                        self.assertEqual(blk["error"], "invalid_bookmaker", (bk, blk))
                finally:
                    handler.handle({"op": "finish_attempt", "attempt_id": "att_r30_chk_blk"})
            finally:
                handler.cleanup_all(reason="test_done")

    def test_finish_attempt_cleanup_keeps_clean_eligible_tier23_and_retires_dirty(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pool, handler, _mem_p, _ads, drvs, _alive, _launch_log, close_log = self._make_env(Path(td), mem_gib=20.0)
            try:
                pool.warm_sync(True, blocking=True, logged_in_bookmakers=["FortunaSK", "NikeSK", "Tipos", "Synottip"])
                legs = {
                    bk: {
                        "match_url": self.mod.DEFAULT_SESSION_URLS[bk],
                        "market": "1x2",
                        "selection": "1",
                        "stake_eur": 5,
                        "min_acceptable_odds": "2.00",
                        "expected_odds": "2.00",
                    }
                    for bk in ("FortunaSK", "Synottip")
                }
                # Clean dry run keeps warm-eligible Synottip alive & parked on shell.
                aid1 = "att_r30_syn_clean"
                self.assertTrue(handler.handle({"op": "start_attempt", "attempt_id": aid1, "dry_run": True, "pair": ["FortunaSK", "Synottip"]})["ok"])
                self.assertTrue(handler.handle({"op": "prepare_parallel", "attempt_id": aid1, "legs": legs})["ok"])
                clr = handler.handle({"op": "clear_betslips_and_park", "attempt_id": aid1, "bookmakers": ["FortunaSK", "Synottip"], "park": True})
                self.assertTrue(clr["ok"], clr)
                self.assertEqual(clr["parked"]["Synottip"], "https://sport.synottip.sk/")
                fin = handler.handle({"op": "finish_attempt", "attempt_id": aid1})
                self.assertTrue(fin["ok"], fin)
                self.assertNotIn("Synottip", close_log)
                self.assertEqual(drvs["Synottip"].url, "https://sport.synottip.sk/")

                # Dirty dry run retires Synottip cleanly.
                aid2 = "att_r30_syn_dirty"
                self.assertTrue(handler.handle({"op": "start_attempt", "attempt_id": aid2, "dry_run": True, "pair": ["FortunaSK", "Synottip"]})["ok"])
                self.assertTrue(handler.handle({"op": "prepare_parallel", "attempt_id": aid2, "legs": legs})["ok"])
                fin2 = handler.handle({"op": "finish_attempt", "attempt_id": aid2})
                self.assertTrue(fin2["ok"], fin2)
                self.assertIn("Synottip", close_log)
                self.assertEqual(fin2["warm_pool"]["browsers"]["Synottip"]["state"], "error")
            finally:
                handler.cleanup_all(reason="test_done")

    def test_warm_teardown_all_active_slots_and_single_tier23_slot(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pool, handler, _mem_p, _ads, _drvs, _alive, _launch_log, close_log = self._make_env(Path(td), mem_gib=20.0)
            try:
                pool.warm_sync(True, blocking=True, logged_in_bookmakers=["FortunaSK", "NikeSK", "Tipos", "Synottip", "MonacoBetSK"])
                r_one = handler.handle({"op": "warm_teardown", "bookmaker": "MonacoBetSK", "reason": "test_single"})
                self.assertTrue(r_one["ok"], r_one)
                self.assertEqual(r_one["torn_down"], ["MonacoBetSK"])
                self.assertEqual(r_one["warm_pool"]["browsers"]["MonacoBetSK"]["state"], "off")
                self.assertEqual(r_one["warm_pool"]["browsers"]["Synottip"]["state"], "ready")

                close_log.clear()
                r_all = handler.handle({"op": "warm_teardown", "reason": "vnc_login_start:FortunaSK"})
                self.assertTrue(r_all["ok"], r_all)
                self.assertEqual(r_all["torn_down"], ["FortunaSK", "NikeSK", "Tipos", "Synottip"])
                self.assertEqual(r_all["warm_pool"]["state"], "off")
                self.assertFalse(r_all["warm_pool"]["desired_warm"])
                self.assertEqual(set(close_log), {"FortunaSK", "NikeSK", "Tipos", "Synottip"})
                for bk, snap in r_all["warm_pool"]["browsers"].items():
                    self.assertEqual(snap["state"], "off", bk)
            finally:
                handler.cleanup_all(reason="test_done")

    def test_tier23_park_uses_full_goto_and_no_spa_nav_and_fresh_adapter_on_reuse(self) -> None:
        for bk in TIER23:
            drv = _FakeDriver("https://example.invalid/other")
            self.assertIsNone(self.mod._try_spa_goto(drv, bk, self.mod.DEFAULT_SESSION_URLS[bk], env={"PHASEB_WARM_SPA_SHELL": "1"}))
            self.assertEqual(drv.eval_calls, [])

            called_super: list[str] = []

            def _super_goto(url: str, *, timeout_ms: int = 25000, _d=drv, _cs=called_super):
                del timeout_ms
                _cs.append(url)
                _d._url = url
                return NavigationResponse(url=url, status=200, content_type="text/html")

            with patch.object(self.mod, "_eval_driver_js", return_value=True):
                parked = self.mod._park_warm_shell(drv, bk, super_goto=_super_goto, env={"PHASEB_WARM_SPA_SHELL": "1"})
            if bk == "MonacoBetSK":
                self.assertEqual((parked, called_super, drv.disable_net_calls), ("about:blank", [], 1))
                continue
            self.assertEqual(parked, _SHELLS[bk])
            self.assertEqual(called_super, [_SHELLS[bk]])
            self.assertEqual(drv.disable_net_calls, 1)

        # Reuse detaches a previous OOPIF adapter; a stopped slot cannot even be acquired.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cdp = _FakeCdpClient()
            cdp_drv = ActiveCdpPageDriver(cdp, session_id="s1")
            alive: dict[str, bool] = {}
            cls_map = {
                "Synottip": SynottipDryRunAdapter,
                "MonacoBetSK": MonacoBetDryRunAdapter,
                "Stake": StakeDryRunAdapter,
                "TipsportSK": TipsportDryRunAdapter,
            }

            def _launcher(bk: str, *, pilot_guard=None):
                del pilot_guard
                alive[bk] = True
                return {
                    "adapter": cls_map[bk](cdp_drv, poll_interval_s=self.mod.BROKER_ADAPTER_POLL_INTERVAL_S, minimal_prep_screenshots=True),
                    "driver": cdp_drv,
                    "profile_path": root / "profiles" / bk,
                    "tab_count": 1,
                    "parked_url": _SHELLS[bk],
                    "rss_mib": 220.0,
                    "alive_fn": lambda _bk=bk: bool(alive.get(_bk, False)),
                    "close_fn": lambda _bk=bk: alive.__setitem__(_bk, False),
                }

            psi, mem = root / "psi", root / "mem"
            psi.write_text("some avg10=4.00 avg60=3.50 avg300=3.00 total=1\n", encoding="utf-8")
            self._set_mem(mem, 16)
            pool = self.mod._WarmBrowserPoolManager(
                profiles_dir=root / "profiles",
                proxy_config="/nonexistent/proxy.json",
                warm_stagger_sec=0.0,
                slot_launcher=_launcher,
                cpu_psi_path=str(psi),
                meminfo_path=str(mem),
            )
            try:
                for bk, exp_cls in cls_map.items():
                    if bk == "MonacoBetSK":
                        with self.assertRaisesRegex(RuntimeError, "access_stop"):
                            pool.acquire_slot_adapter(bk)
                        self.assertNotIn(bk, alive)
                        # Exercise the real frame cleanup offline, without admitting a stopped slot.
                        previous = exp_cls(cdp_drv)
                        previous._composite._oopif_session_id = "old-frame"
                        previous._event_id = "12345"
                        fresh = self.mod._build_dry_run_adapter(bk, cdp_drv, previous=previous)
                        self.assertEqual(cdp.sent.count(("Target.detachFromTarget", {"sessionId": "old-frame"})), 1)
                        self.assertIsInstance(fresh, exp_cls)
                        self.assertIsNot(fresh, previous)
                        self.assertIsNone(fresh._event_id)
                        continue
                    ad1, _d1, m1, _ = pool.acquire_slot_adapter(bk)
                    self.assertEqual(m1, "cold_fallback")
                    self.assertIsInstance(ad1, exp_cls)
                    ad1._event_id = "12345"
                    ad2, _d2, m2, _ = pool.acquire_slot_adapter(bk)
                    self.assertEqual(m2, "warm")
                    self.assertIsInstance(ad2, exp_cls)
                    self.assertIsNot(ad2, ad1)
                    self.assertIsNone(ad2._event_id)
            finally:
                pool.close_browser()

    def test_transport_failure_checks_available_gates_without_accepting_login(self):
        from contextlib import redirect_stderr
        from io import StringIO
        from types import SimpleNamespace

        root = self.enterContext(tempfile.TemporaryDirectory())
        pool, handler, _, ads, *_ = self._make_env(Path(root))
        self.addCleanup(handler.cleanup_all, reason="test_done")
        pool.warm_sync(True, blocking=True, logged_in_bookmakers=list(ALL_7))
        for book in ("FortunaSK", "Synottip"):
            url = self.mod.DEFAULT_SESSION_URLS[book]
            for broken in (False, True):
                for title, headers, expected in (
                    ("Just a moment...", {}, "cloudflare_waf"),
                    ("", {"cf-mitigated": "challenge-boundary_canary"}, "cloudflare_waf"),
                    ("", {}, "transport_error"),
                ):
                    with self.subTest(book=book, broken=broken, expected=expected, title=bool(title)):
                        drv = _StubShellDriver(url, title=title)
                        nav = NavigationResponse(url=url, status=200, headers=headers,
                                                 error_text="" if broken else "boundary_canary")
                        drv.goto = MagicMock(return_value=nav)
                        log = StringIO()
                        with (patch.object(handler, "_acquire_bookmaker", return_value=(ads[book], drv, "warm", 0)),
                              patch.object(pool._slots[book], "client", SimpleNamespace(is_broken=broken)),
                              patch.object(pool, "retire_slot") as retire,
                              patch.object(handler, "_slot_tab_count", return_value=1), redirect_stderr(log)):
                            reply = handler.handle({"op": "check_session_health", "bookmaker": book})
                        self.assertTrue(reply["ok"])
                        health = reply["health"]
                        self.assertFalse(health["logged_in"] or health["healthy"])
                        self.assertNotIn("boundary_canary", str(reply) + log.getvalue())
                        self.assertEqual(health["attention_reason"], expected)
                        self.assertEqual(health["transient"], expected == "transport_error")
                        drv.goto.assert_called_once()
                        retire.assert_called_once()
            if book != "Synottip":
                continue
            for status, selectors, title, expected in (
                (200, set(), "Just a moment...", "cloudflare_waf"),
                (None, {'input[autocomplete="one-time-code"]'}, "", "challenge_2fa"),
                (503, {'input[autocomplete="one-time-code"]'}, "", "challenge_2fa"),
                (None, set(), "", "transport_error"),
            ):
                with self.subTest(shell=book, status=status, expected=expected):
                    drv = _StubShellDriver(url, title=title, vis_selectors=selectors)
                    health = self.mod._check_tier23_shell_session_health(
                        book, drv, ads[book], {"status": status, "url": url, "error_text": "boundary_canary"})
                    wire = self.mod._serialize_session_health(health)
                    self.assertEqual(wire["attention_reason"], expected)
                    self.assertEqual(wire["transient"], expected == "transport_error")
                    self.assertFalse(wire["logged_in"])

    def test_expiry_before_response_is_not_a_warm_transport_defer(self):
        from .pilot_session_keeper import PilotSessionKeeper

        root = self.enterContext(tempfile.TemporaryDirectory())
        pool, handler, _, ads, *_ = self._make_env(Path(root))
        self.addCleanup(handler.cleanup_all, reason="test_done")
        pool.warm_sync(True, blocking=True, logged_in_bookmakers=list(ALL_7))
        book = "TipsportSK"
        url = self.mod.DEFAULT_SESSION_URLS[book]
        for status, expired, title, reason, transient in (
            (None, True, "", "session_expiry_unconfirmed", False),
            (None, True, "Just a moment...", "cloudflare_waf", False),
            (None, False, "", "transport_error", True),
            (503, True, "", "http_503", True),
        ):
            with self.subTest(reason=reason):
                drv = _StubShellDriver(url, title=title)
                meta = {"url": url, "status": status, "javascript_dialog": {"logged_out_alert": expired}}
                drv.goto = MagicMock()
                drv.goto.return_value.to_response_meta.return_value = meta
                with (patch.object(handler, "_acquire_bookmaker", return_value=(ads[book], drv, "warm", 0)),
                      patch.object(pool, "retire_slot"), patch.object(handler, "_slot_tab_count", return_value=1)):
                    reply = handler.handle({"op": "check_session_health", "bookmaker": book})
                self.assertTrue(reply["ok"], reply.get("error"))
                health = reply["health"]
                self.assertEqual((health["status"], health["logged_in"]), ("needs_attention", False))
                self.assertEqual((health["attention_reason"], health["transient"]), (reason, transient))
                if reason == "session_expiry_unconfirmed":
                    self.assertFalse(PilotSessionKeeper._is_deferred(health)[0])
                    shell = self.mod._check_tier23_shell_session_health(book, drv, ads[book], meta)
                    wire = self.mod._serialize_session_health(shell)
                    self.assertEqual(wire["attention_reason"], reason)
                    self.assertFalse(wire["transient"] or wire["logged_in"])

    def test_r2_session_rpc_and_diagnostics_emit_only_bounded_codes(self):
        from contextlib import redirect_stderr
        from io import StringIO
        from types import SimpleNamespace

        marker, book = "boundary_canary", "FortunaSK"
        root = self.enterContext(tempfile.TemporaryDirectory())
        _, handler, _, ads, *_ = self._make_env(Path(root))
        self.addCleanup(handler.cleanup_all, reason="test_done")
        driver = _FakeDriver()
        self.enterContext(patch.object(handler, "_acquire_bookmaker", return_value=(ads[book], driver, "warm", 0)))
        request = {"op": "check_session_health", "bookmaker": book}
        health = SimpleNamespace(bookmaker=book, status="needs_attention", gate="captcha",
                                 logged_in=False, healthy=False, attention_reason=marker, detail=marker,
                                 metadata={"gate_reason": marker, "missing": marker, "transient": True})
        log = StringIO()
        with redirect_stderr(log), patch.object(ads[book], "check_session_health", return_value=health):
            wire = handler.handle(request)
        self.assertEqual(wire["health"]["gate"], "captcha")
        self.assertFalse(wire["health"]["transient"])
        self.assertIn("check_session_health", log.getvalue())
        for stage, result in (("rpc", wire), ("stderr", log.getvalue())):
            with self.subTest(stage=stage):
                self.assertNotIn(marker, str(result))
        for error in (RuntimeError(marker), RuntimeError("mem_guard:" + marker), ValueError(marker), None):
            with self.subTest(error=type(error).__name__), redirect_stderr(log):
                nav = SimpleNamespace(to_response_meta=lambda: {"error_text": marker})
                with patch.object(driver, "goto", side_effect=error, return_value=nav):
                    result = handler.handle(request)
                if error is None:
                    self.assertEqual(result["health"]["attention_reason"], "transport_error")
                else:
                    self.assertFalse(result["ok"])
                self.assertNotIn(marker, str(result))
                self.assertNotIn(marker, log.getvalue())

    def test_unavailable_or_partial_adapter_evidence_cannot_report_success(self):
        from types import SimpleNamespace

        empty = self.mod._serialize_session_health(object())
        self.assertEqual((empty["status"], empty["logged_in"]), ("needs_attention", False))
        for source in ({"metadata": {"detail": "captcha"}}, {"error": "captcha:boundary_canary"},
                       {"gate": {"kind": "main_document_load_failed", "reason": "captcha"}}):
            with self.subTest(field=tuple(source)):
                health = SimpleNamespace(status="needs_attention", transient=True,
                                         attention_reason="transport_error", **source)
                wire = self.mod._serialize_session_health(health)
                self.assertEqual((wire["attention_reason"], wire["transient"]), ("captcha", False))
                self.assertNotIn("boundary_canary", str(wire))

    def test_r2_session_serialization_keeps_stop_precedence_and_rejects_false_success(self):
        from types import SimpleNamespace

        for prefix, expected in (("captcha_selector", "captcha"), ("waf_selector", "cloudflare_waf"),
                                 ("2fa_selector", "challenge_2fa"), ("2fa_text", "challenge_2fa")):
            with self.subTest(prefix=prefix):
                diagnostic = prefix + ":boundary_canary"
                raw = SimpleNamespace(bookmaker="FortunaSK", status="needs_attention", logged_in=False,
                                      healthy=False, attention_reason=diagnostic, detail=diagnostic,
                                      gate="none", metadata={"transient": True})
                result = self.mod._serialize_session_health(raw)
                self.assertEqual(result["attention_reason"], expected)
                self.assertFalse(result["transient"])
                self.assertNotIn("boundary_canary", str(result))
        for delta in ({"reason": "session_expired_or_logged_out"}, {"detail": "boundary_canary"},
                      {"metadata": {"gate_reason": "captcha", "transient": True}},
                      {"gate": "boundary_canary"}, {"status": "boundary_canary"},
                      {"anomaly_code": "boundary_canary"}):
            with self.subTest(fields=tuple(delta)):
                raw = dict(bookmaker="FortunaSK", status="logged_in", logged_in=True, healthy=True,
                           detail="ok", gate="none", attention_reason=None)
                result = self.mod._serialize_session_health(SimpleNamespace(**{**raw, **delta}))
                self.assertFalse(result["logged_in"] or result["healthy"])
                self.assertTrue(result["needs_attention"])
                self.assertNotIn("boundary_canary", str(result))
                if "metadata" in delta:
                    self.assertEqual(result["attention_reason"], "captcha")
                    self.assertFalse(result["transient"])

    def test_waf_on_http_200_reports_only_rule_and_skips_parking_navigation(self) -> None:
        from contextlib import redirect_stderr
        from io import StringIO

        with tempfile.TemporaryDirectory() as td:
            pool, handler, _, ads, drvs, *_ = self._make_env(Path(td))
            self.addCleanup(handler.cleanup_all, reason="test_done")
            pool.warm_sync(True, blocking=True, logged_in_bookmakers=list(ALL_7))
            for bk, title, headers, rule in (
                ("TipsportSK", "Just a moment...", {}, "cloudflare_title"),
                ("Synottip", "", {"cf-mitigated": "challenge-private-value"}, "cf-mitigated"),
            ):
                drv = _StubShellDriver(self.mod.DEFAULT_SESSION_URLS[bk], title=title)
                log = StringIO()
                with redirect_stderr(log):
                    health = self.mod._check_tier23_shell_session_health(
                        bk, drv, ads[bk], {"status": 200, "headers": headers})
                self.assertEqual(health.attention_reason, "cloudflare_waf")
                self.assertIn(f"rule={rule} http_status=200", log.getvalue())
                self.assertNotIn("private-value", log.getvalue())
                drvs[bk].park_shell_calls.clear()
                with patch.object(ads[bk], "check_session_health", return_value=health):
                    res = handler.handle({"op": "check_session_health", "bookmaker": bk})
                self.assertEqual(res["health"]["gate"], "cloudflare_waf")
                self.assertFalse(res["health"]["logged_in"])
                self.assertEqual(drvs[bk].park_shell_calls, [])
                self.assertEqual(drvs[bk].url, "about:blank")

    def test_waf_log_drops_invalid_http_status(self) -> None:
        from contextlib import redirect_stderr
        from io import StringIO

        with tempfile.TemporaryDirectory() as td:
            _, handler, _, ads, *_ = self._make_env(Path(td))
            self.addCleanup(handler.cleanup_all, reason="test_done")
            bk = "TipsportSK"
            drv = _StubShellDriver(self.mod.DEFAULT_SESSION_URLS[bk], title="Just a moment...")
            log = StringIO()
            with redirect_stderr(log):
                health = self.mod._check_tier23_shell_session_health(bk, drv, ads[bk], {"status": 99})
            self.assertEqual(health.attention_reason, "cloudflare_waf")
            self.assertIn("rule=cloudflare_title http_status=none", log.getvalue())

    def test_challenge_on_503_and_login_wall_versus_otp(self) -> None:
        from surebet.execution.readers.models import AccessGateKind, AccessGateSignals, AccessGateVerdict

        bk, url = "Synottip", self.mod.DEFAULT_SESSION_URLS["Synottip"]
        ad = object.__new__(SynottipDryRunAdapter)
        ad._wrapper = lambda: None
        check = lambda title, status: self.mod._serialize_session_health(
            self.mod._check_tier23_shell_session_health(bk, _StubShellDriver(url, title=title), ad, {"status": status}))
        waf = check("Just a moment...", 503)
        self.assertEqual((waf["gate"], waf["transient"]), ("cloudflare_waf", False))
        outage = check("Service unavailable", 503)
        self.assertEqual((outage["attention_reason"], outage["transient"]), ("http_503", True))
        for reason, status in (("login_wall_dom:x", "logged_out"), ("login_url_path:/login", "logged_out"),
                               ("otp_required", "needs_attention")):
            gate = AccessGateVerdict(blocked=True, kind=AccessGateKind.LOGIN_REQUIRED, reason=reason,
                                     signals=AccessGateSignals())
            with self.subTest(reason=reason), patch(
                    "surebet.execution.readers.waf.detect_access_gate", return_value=gate):
                self.assertEqual(check("", 200)["status"], status)

    def test_redirect_chain_separates_origin_trust_from_login_proof(self) -> None:
        bk, url = "Synottip", self.mod.DEFAULT_SESSION_URLS["Synottip"]
        ad = object.__new__(SynottipDryRunAdapter)
        ad._event_id, ad._wrapper = None, lambda: None

        def check(location, title="", final=url, vis=None):
            return self.mod._serialize_session_health(self.mod._check_tier23_shell_session_health(
                bk, _StubShellDriver(final, title=title, vis_selectors=vis or set()), ad,
                {"status": 200, "url": final, "redirect_chain": [{"url": url, "location": location, "status": 302}]}))

        waf = check("/cdn-cgi/challenge-platform/x", "Just a moment...")
        self.assertEqual((waf["status"], waf["gate"]), ("needs_attention", "cloudflare_waf"))
        guest = {'input[type="password"]', '[data-test-role="login"]'}
        self.assertEqual(check("/maintenance", vis=guest)["gate"], "maintenance")
        login = url.rstrip("/") + "/login"
        self.assertEqual(check("/login", final=login, vis=guest)["status"], "logged_out")
        self.assertEqual(check("/login", "Just a moment...", final=login)["gate"], "cloudflare_waf")
        for vis in (guest | {'input[autocomplete="one-time-code"]'},
                    guest | {'a[data-test-role="menu__toggle menu__toggle--player"]', 'a[data-test-role="header--deposit"]'}):
            self.assertEqual(check("/login", final=login, vis=vis)["status"], "needs_attention")
        self.assertEqual(check("/login", final=url, vis=guest)["status"], "needs_attention")
        for final in (url, login):
            blocked = check("/cdn-cgi/challenge-platform/x", final=final, vis=guest)
            self.assertEqual(blocked["status"], "needs_attention")
            self.assertNotIn(blocked["attention_reason"], (None, "http_redirect_302"))
        host = url.split("/")[2]
        for bad in (f"https://{host}:badport/", "https://[broken/", "https://evil.example/login",
                    f"http://{host}/"):
            with self.subTest(location=bad):
                self.assertEqual(check(bad)["attention_reason"], "unexpected_origin")
        for bad in (f"https://{host}:badport/", "https://[broken/"):
            self.assertEqual(check("/", final=bad)["attention_reason"], "unexpected_origin")

    def test_unconfirmed_blank_retires_slot_without_reloading_site(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pool, handler, _, _, drvs, alive, *_ = self._make_env(Path(td))
            self.addCleanup(handler.cleanup_all, reason="test_done")
            bk = "TipsportSK"
            pool.warm_sync(True, blocking=True, logged_in_bookmakers=list(ALL_7))
            drvs[bk]._url = self.mod.DEFAULT_SESSION_URLS[bk]
            drvs[bk].park_shell_calls.clear()
            with patch.object(drvs[bk], "park_blank", return_value="about:blank"):
                self.assertIsNone(pool.park_slot(bk, blank_only=True))
            self.assertFalse(alive[bk])
            self.assertEqual(drvs[bk].park_shell_calls, [])

    def test_tier23_shell_session_health_fail_closed(self) -> None:
        drv_syn_ok = _StubShellDriver("https://sport.synottip.sk/", vis_selectors={'a[data-test-role="menu__toggle menu__toggle--player"]', 'a[data-test-role="header--deposit"]'})
        syn_ad = object.__new__(SynottipDryRunAdapter)
        syn_ad._event_id = None
        syn_ad._wrapper = lambda: None
        self.assertTrue(self.mod._should_use_tier23_shell_health("Synottip", syn_ad, "https://sport.synottip.sk/"))
        h = self.mod._check_tier23_shell_session_health("Synottip", drv_syn_ok, syn_ad, {"status": 200})
        self.assertEqual(h.status, SessionHealthStatus.LOGGED_IN)

        drv_syn_guest = _StubShellDriver("https://sport.synottip.sk/", vis_selectors={'[data-test-role="login"]'})
        self.assertEqual(self.mod._check_tier23_shell_session_health("Synottip", drv_syn_guest, syn_ad, {"status": 200}).status, SessionHealthStatus.LOGGED_OUT)

        stake_ad = object.__new__(StakeDryRunAdapter)
        stake_ad._event_id = None
        self.assertEqual(
            self.mod._check_tier23_shell_session_health("Stake", _StubShellDriver("https://stake.com/sports", vis_selectors={'[data-testid="wallet-button"]'}), stake_ad, {"status": 200}).status,
            SessionHealthStatus.LOGGED_IN,
        )
        self.assertEqual(
            self.mod._check_tier23_shell_session_health("Stake", _StubShellDriver("https://evil.example/sports", vis_selectors={'[data-testid="wallet-button"]'}), stake_ad, {"status": 200}).status,
            SessionHealthStatus.NEEDS_ATTENTION,
        )

        tip_ad = object.__new__(TipsportDryRunAdapter)
        tip_ad._event_id = None
        self.assertEqual(
            self.mod._check_tier23_shell_session_health("TipsportSK", _StubShellDriver("https://www.tipsport.sk/kurzy", vis_selectors={'[data-atid*="logout" i]'}), tip_ad, {"status": 200}).status,
            SessionHealthStatus.LOGGED_IN,
        )
        self.assertEqual(
            self.mod._check_tier23_shell_session_health("TipsportSK", _StubShellDriver("https://www.tipsport.sk/kurzy", title="Tipsport.sk | Chyba"), tip_ad, {"status": 200}).status,
            SessionHealthStatus.NEEDS_ATTENTION,
        )
        self.assertEqual(
            self.mod._check_tier23_shell_session_health("TipsportSK", _StubShellDriver("https://www.tipsport.sk/kurzy"), tip_ad, {"status": 403}).status,
            SessionHealthStatus.NEEDS_ATTENTION,
        )

    def test_all_7_js_snippets_syntax_checked_in_node_and_shell_settle_fast(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node binary unavailable")
        snippets: list[tuple[str, str]] = []
        for bk, shell_url in _SHELLS.items():
            _, shell_path, _ = self.mod._url_origin_and_path(shell_url)
            snippets.append((f"shell_ready:{bk}", self.mod._shell_ready_js(bk, shell_path)))
            snippets.append((f"settle_shell:{bk}", self.mod._settling_ready_js(bk, target_url=shell_url)))
            snippets.append((f"settle_default:{bk}", self.mod._settling_ready_js(bk)))
        for bk, match_url in (
            ("Tipos", "https://tipkurz.etipos.sk/zapas/12345c1"),
            ("Synottip", "https://sport.synottip.sk/zapas/12345c1"),
            ("TipsportSK", "https://www.tipsport.sk/kurzy/zapas/a-b/12345"),
            ("Stake", "https://stake.com/sports/soccer/epl/arsenal-chelsea"),
        ):
            snippets.append((f"settle_match:{bk}", self.mod._settling_ready_js(bk, target_url=match_url)))
        for label, js in snippets:
            with self.subTest(snippet=label):
                proc = subprocess.run([node_bin, "-e", f"new Function({js!r})"], capture_output=True, text=True, check=False)
                self.assertEqual(proc.returncode, 0, f"{label}: {proc.stderr}\nJS={js}")

        # Non-match shell URLs on Synottip, TipsportSK, Stake do NOT wait for match odds selectors.
        self.assertNotIn("event-detail-content", self.mod._settling_ready_js("Synottip", target_url="https://sport.synottip.sk/"))
        self.assertNotIn("data-atid='odd'", self.mod._settling_ready_js("TipsportSK", target_url="https://www.tipsport.sk/kurzy"))
        self.assertNotIn("fixture-outcome", self.mod._settling_ready_js("Stake", target_url="https://stake.com/sports"))

        for bk, url in (
            ("Synottip", "https://sport.synottip.sk/"),
            ("TipsportSK", "https://www.tipsport.sk/kurzy"),
            ("Stake", "https://stake.com/sports"),
            ("MonacoBetSK", "https://kurzy.monacobet.sk/kurzy"),
        ):
            drv = _FakeDriver(url, eval_results=[True])
            t0 = time.monotonic()
            self.assertTrue(self.mod._settle_page_after_goto(drv, bk, target_url=url, poll_interval_s=0.01, timeout_s=7.0))
            self.assertLess(time.monotonic() - t0, 0.5)
            self.assertEqual(len(drv.eval_calls), 1)


if __name__ == "__main__":
    unittest.main()
