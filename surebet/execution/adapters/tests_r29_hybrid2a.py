"""Offline unit tests for R29 Hybrid 2a (3-slot warm pool + same-origin SPA shell + Network gating).

Covers:
1. 3-slot warm pool (FortunaSK, NikeSK, Tipos) + DEFAULT_PILOT_PAIR 2-tuple isolation +
   R31c RAM admission and shedding of Tipos while FortunaSK/NikeSK stay ready.
2. _finish_attempt_cleanup keeps warm Tipos alive (parks on shell) on clean dry run,
   retires/closes it if dirty/unverified, desired_warm=False, or halt_triggered.
3. acquire_slot_adapter("Tipos") yields a fresh TiposDryRunAdapter on each warm reuse
   (zero LiveExecutionForbiddenError on 2nd attempt).
4. Network.disable on park + Network.enable & _apply_nonfunctional_asset_blocks on acquire.
5. Same-origin SPA goto() for FortunaSK (pushState+popstate), NikeSK (React Router v6
   router.navigate, strictly refusing direct A->B), Tipos (pushState+popstate, oddKey event-ID
   check, logout-rg fail-closed), stale-DOM rejection falling back to full super().goto(),
   and PHASEB_WARM_SPA_SHELL=0 revert.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from surebet.execution.adapters.driver import ActiveCdpPageDriver, NavigationResponse
from surebet.execution.adapters.tipos import TiposDryRunAdapter

REPO_ROOT = Path(__file__).resolve().parents[3]
BROKER_PATH = REPO_ROOT / "deploy" / "phase-b" / "pilot-broker" / "phaseb-exec-broker"


def _load_broker_module(name: str = "_exec_broker_r29_test"):
    loader = importlib.machinery.SourceFileLoader(name, str(BROKER_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class _FakeDriver:
    def __init__(self, url: str = "about:blank", *, eval_results=None) -> None:
        self._url = url
        self._eval_results = list(eval_results or [])
        self.eval_calls: list[str] = []
        self.park_blank_calls = 0
        self.park_shell_calls: list[str] = []
        self.disable_net_calls = 0
        self.enable_net_calls = 0
        self.invalidated = 0

    @property
    def url(self) -> str:
        return self._url

    def evaluate(self, js: str):
        self.eval_calls.append(js)
        if not self._eval_results:
            return False
        val = self._eval_results.pop(0) if len(self._eval_results) > 1 else self._eval_results[0]
        if isinstance(val, Exception):
            raise val
        return val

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
        self._url = _FakeDriver._SHELLS.get(bookmaker, "about:blank")
        self.disable_network()
        return self._url

    _SHELLS = {
        "FortunaSK": "https://www.ifortuna.sk/stavkovanie/vysledky",
        "NikeSK": "https://www.nike.sk/o-nas",
        "Tipos": "https://tipkurz.etipos.sk/sk/top-zapasy",
    }


class _FakeAdapter:
    def __init__(self, bookmaker: str, *, clear_ok: bool = True) -> None:
        self.bookmaker = bookmaker
        self.clear_ok = clear_ok
        self.clear_prepared_calls = 0
        self.prepare_calls = 0

    def prepare_leg(self, match_url, market, selection, stake_eur, min_odds, **kwargs):
        del market, selection, stake_eur, min_odds, kwargs
        self.prepare_calls += 1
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
            prepare_token=f"tok-{self.bookmaker}-{self.prepare_calls}",
            storno_available=False,
            storno_deadline_at=None,
            anomaly_code="NONE",
            reason="",
            metadata={},
            session_health=None,
            observed_at=1797418800.0,
            _leg_identity=(self.bookmaker, match_url),
        )

    def clear_prepared_leg(self, prepared, *, audit=None) -> bool:
        del prepared, audit
        self.clear_prepared_calls += 1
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
            expr = str(p.get("expression") or "")
            if self.eval_handler is not None:
                val = self.eval_handler(expr)
            else:
                val = False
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


class TestR29Hybrid2a(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_broker_module()

    @staticmethod
    def _set_mem(path: Path, gib: float) -> None:
        path.write_text(f"MemAvailable:   {int(gib * 1024 * 1024)} kB\n", encoding="utf-8")

    def _make_pool_and_handler(
        self,
        root: Path,
        *,
        mem_gib: float = 16.0,
        psi_val: float = 5.0,
        adapters: dict[str, _FakeAdapter] | None = None,
        drivers: dict[str, _FakeDriver] | None = None,
        launch_log: list[str] | None = None,
        close_log: list[str] | None = None,
    ):
        profiles_dir = root / "profiles"
        psi_p = root / "psi"
        mem_p = root / "mem"
        psi_p.write_text(f"some avg10={psi_val:.2f} avg60=4.00 avg300=3.00 total=1\n", encoding="utf-8")
        self._set_mem(mem_p, mem_gib)
        ads = adapters if adapters is not None else {bk: _FakeAdapter(bk) for bk in ("FortunaSK", "NikeSK", "Tipos", "Synottip")}
        drvs = drivers if drivers is not None else {}
        alive: dict[str, bool] = {}
        l_log = launch_log if launch_log is not None else []
        c_log = close_log if close_log is not None else []

        def _launcher(bk: str, *, pilot_guard=None):
            del pilot_guard
            prof = profiles_dir / bk
            prof.mkdir(parents=True, exist_ok=True)
            l_log.append(bk)
            alive[bk] = True
            drv = _FakeDriver("about:blank")
            drvs[bk] = drv
            return {
                "adapter": ads[bk],
                "driver": drv,
                "profile_path": prof,
                "tab_count": 1,
                "parked_url": "about:blank",
                "rss_mib": 300.0,
                "alive_fn": lambda _bk=bk: bool(alive.get(_bk, False)),
                "close_fn": lambda _bk=bk: (alive.__setitem__(_bk, False), c_log.append(_bk)),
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
            lock_file=root / "locks" / "probe.lock",
            cpu_psi_path=str(psi_p),
            meminfo_path=str(mem_p),
            browser_manager=pool,
            env={"PHASE_B_LIVE_EXECUTION": "0"},
        )
        return pool, handler, mem_p, ads, drvs, alive

    def test_constants_and_default_pilot_pair_isolation(self) -> None:
        self.assertEqual(self.mod.ALLOWED_BOOKMAKERS, frozenset(("FortunaSK", "NikeSK")))
        self.assertEqual(self.mod.DEFAULT_PILOT_PAIR, ("FortunaSK", "NikeSK"))
        self.assertEqual(self.mod.WARM_BOOKMAKER_ORDER, ("FortunaSK", "NikeSK", "Tipos"))
        self.assertEqual(self.mod.HARD_MIN_MEM_GIB, 9)
        self.assertEqual(self.mod.WARM_ADMIT_MIN_MEM_GIB, 10.2)
        self.assertEqual(self.mod.WARM_SLOT3_MIN_MEM_GIB, 10.2)
        self.assertEqual(self.mod.WARM_SHED_MIN_MEM_GIB, 9.5)
        self.assertEqual(
            self.mod.WARM_SHELL_URLS,
            {
                "FortunaSK": "https://www.ifortuna.sk/stavkovanie/vysledky",
                "NikeSK": "https://www.nike.sk/o-nas",
                "Tipos": "https://tipkurz.etipos.sk/sk/top-zapasy",
            },
        )
        with tempfile.TemporaryDirectory() as td:
            pool, handler, _mem_p, _ads, _drvs, _alive = self._make_pool_and_handler(Path(td), mem_gib=16.0)
            try:
                self.assertEqual(handler._pair, ("FortunaSK", "NikeSK"))
                pool.warm_sync(True, reason="mode_dry_run", blocking=True)
                # Omitting pair defaults to 2-tuple DEFAULT_PILOT_PAIR (never 3-tuple).
                r_start = handler.handle({"op": "start_attempt", "attempt_id": "20261219T200000Z_r29def", "dry_run": True})
                self.assertTrue(r_start["ok"], r_start)
                self.assertEqual(handler._pair, ("FortunaSK", "NikeSK"))
                # Omitting bookmakers in clear_betslips_and_park also defaults to DEFAULT_PILOT_PAIR.
                r_clr = handler.handle({"op": "clear_betslips_and_park", "attempt_id": "20261219T200000Z_r29def"})
                self.assertTrue(r_clr["ok"], r_clr)
                r_fin = handler.handle({"op": "finish_attempt", "attempt_id": "20261219T200000Z_r29def"})
                self.assertTrue(r_fin["ok"], r_fin)
                self.assertEqual(handler._pair, ("FortunaSK", "NikeSK"))
                # Single-slot warm_teardown for Tipos is accepted (not 400 invalid_bookmaker).
                r_td = handler.handle({"op": "warm_teardown", "bookmaker": "Tipos", "reason": "test_tipos_td"})
                self.assertTrue(r_td["ok"], r_td)
                self.assertEqual(r_td["torn_down"], ["Tipos"])
                self.assertEqual(r_td["warm_pool"]["browsers"]["Tipos"]["state"], "off")
                self.assertEqual(r_td["warm_pool"]["browsers"]["FortunaSK"]["state"], "ready")
            finally:
                handler.cleanup_all(reason="test_done")

    def test_slot3_ram_guard_leaves_tipos_off_and_keeps_pool_ready(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            launch_log: list[str] = []
            pool, handler, mem_p, _ads, _drvs, alive = self._make_pool_and_handler(
                Path(td), mem_gib=10.0, launch_log=launch_log
            )
            try:
                st = pool.warm_sync(True, reason="mode_dry_run", blocking=True)
                self.assertEqual(launch_log, ["FortunaSK", "NikeSK"])
                self.assertEqual(st["state"], "ready")
                self.assertEqual(st["browsers"]["FortunaSK"]["state"], "ready")
                self.assertEqual(st["browsers"]["NikeSK"]["state"], "ready")
                self.assertEqual(st["browsers"]["Tipos"]["state"], "off")
                self.assertIsNone(st["browsers"]["Tipos"]["last_error"])

                # Even just below admission, repeated sync must not start another warmup.
                self._set_mem(mem_p, 10.19)
                with patch.object(pool, "_run_staggered_warmup") as m_warm:
                    st2 = pool.warm_sync(True, reason="mode_dry_run", blocking=True)
                m_warm.assert_not_called()
                self.assertEqual(st2["state"], "ready")
                self.assertEqual(st2["browsers"]["Tipos"]["state"], "off")
                self.assertEqual(launch_log, ["FortunaSK", "NikeSK"])

                # Admission is inclusive.
                self._set_mem(mem_p, 10.2)
                st3 = pool.warm_sync(True, reason="mode_dry_run", blocking=True)
                self.assertEqual(launch_log, ["FortunaSK", "NikeSK", "Tipos"])
                self.assertEqual(st3["state"], "ready")
                self.assertEqual(st3["browsers"]["Tipos"]["state"], "ready")

                # The same 10 GiB that blocked admission must preserve an already-warm slot.
                self._set_mem(mem_p, 10.0)
                st4 = pool.warm_status()
                self.assertEqual(st4["state"], "ready")
                self.assertEqual(st4["browsers"]["Tipos"]["state"], "ready")

                # A crash below admission still degrades the pool.
                alive["Tipos"] = False
                st5 = pool.warm_status()
                self.assertEqual(st5["browsers"]["Tipos"]["state"], "error")
                self.assertEqual(st5["state"], "degraded")
            finally:
                handler.cleanup_all(reason="test_done")

    def test_slot3_shed_below_boundary_preserves_primary_pair(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            launch_log: list[str] = []
            close_log: list[str] = []
            pool, handler, mem_p, *_ = self._make_pool_and_handler(
                Path(td), mem_gib=11.5, launch_log=launch_log, close_log=close_log
            )
            try:
                # The original R29 fixture is now above the R31c admission threshold.
                initial = pool.warm_sync(True, reason="mode_dry_run", blocking=True)
                self.assertEqual(launch_log, ["FortunaSK", "NikeSK", "Tipos"])
                self.assertEqual(initial["state"], "ready")
                self.assertEqual(initial["browsers"]["Tipos"]["state"], "ready")

                self._set_mem(mem_p, 9.5)
                self.assertEqual(pool.warm_status()["browsers"]["Tipos"]["state"], "ready")
                self.assertEqual(close_log, [])

                self._set_mem(mem_p, 9.49)
                shed = pool.warm_status()
                self.assertEqual(close_log, ["Tipos"])
                self.assertEqual(shed["state"], "ready")
                self.assertEqual(shed["browsers"]["Tipos"]["state"], "off")
                self.assertIsNone(shed["browsers"]["Tipos"]["last_error"])
                for bk in ("FortunaSK", "NikeSK"):
                    self.assertEqual(shed["browsers"][bk]["state"], "ready")

                self._set_mem(mem_p, 12.5)
                restored = pool.warm_sync(True, reason="mode_dry_run", blocking=True)
                self.assertEqual(launch_log, ["FortunaSK", "NikeSK", "Tipos", "Tipos"])
                self.assertEqual(restored["state"], "ready")
                self.assertEqual(restored["browsers"]["Tipos"]["state"], "ready")
            finally:
                handler.cleanup_all(reason="test_done")

    def test_host_ram_floor_applies_to_cold_and_warm_launches(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pool, handler, mem_p, *_ = self._make_pool_and_handler(Path(td))
            try:
                for warm in (False, True):
                    with self.subTest(for_warm=warm):
                        self._set_mem(mem_p, 8.99)
                        self.assertEqual(pool.check_host_guard(for_warm=warm)[:2], (False, "mem_guard"))
                        self._set_mem(mem_p, 9.0)
                        self.assertTrue(pool.check_host_guard(for_warm=warm)[0])
            finally:
                handler.cleanup_all(reason="test_done")

    def test_finish_attempt_cleanup_keeps_clean_warm_tipos_and_closes_dirty_or_off(self) -> None:
        legs_fn_tipos = {
            bk: {
                "match_url": self.mod.DEFAULT_SESSION_URLS[bk],
                "market": "1x2",
                "selection": "1",
                "stake_eur": 5,
                "min_acceptable_odds": "2.00",
                "expected_odds": "2.00",
            }
            for bk in ("FortunaSK", "Tipos")
        }
        with tempfile.TemporaryDirectory() as td:
            close_log: list[str] = []
            pool, handler, _mem_p, _ads, drvs, _alive = self._make_pool_and_handler(
                Path(td), mem_gib=16.0, close_log=close_log
            )
            try:
                pool.warm_sync(True, reason="mode_dry_run", blocking=True)
                # 1) Clean dry run on ("FortunaSK", "Tipos"): cleared & parked back on shell, NEVER closed.
                aid1 = "20261219T200100Z_r29t1"
                self.assertTrue(handler.handle({"op": "start_attempt", "attempt_id": aid1, "dry_run": True, "pair": ["FortunaSK", "Tipos"]})["ok"])
                self.assertTrue(handler.handle({"op": "prepare_parallel", "attempt_id": aid1, "legs": legs_fn_tipos})["ok"])
                clr = handler.handle({"op": "clear_betslips_and_park", "attempt_id": aid1, "bookmakers": ["FortunaSK", "Tipos"], "park": True})
                self.assertTrue(clr["ok"], clr)
                self.assertEqual(clr["parked"]["Tipos"], self.mod.WARM_SHELL_URLS["Tipos"])
                fin1 = handler.handle({"op": "finish_attempt", "attempt_id": aid1})
                self.assertTrue(fin1["ok"], fin1)
                self.assertNotIn("Tipos", close_log)
                self.assertEqual(fin1["warm_pool"]["browsers"]["Tipos"]["state"], "ready")
                self.assertEqual(fin1["warm_pool"]["browsers"]["Tipos"]["parked_url"], self.mod.WARM_SHELL_URLS["Tipos"])
                self.assertEqual(drvs["Tipos"].url, self.mod.WARM_SHELL_URLS["Tipos"])

                # 2) Dirty dry run (skip clear_betslips_and_park): Tipos retired/closed!
                aid2 = "20261219T200200Z_r29t2"
                self.assertTrue(handler.handle({"op": "start_attempt", "attempt_id": aid2, "dry_run": True, "pair": ["FortunaSK", "Tipos"]})["ok"])
                self.assertTrue(handler.handle({"op": "prepare_parallel", "attempt_id": aid2, "legs": legs_fn_tipos})["ok"])
                fin2 = handler.handle({"op": "finish_attempt", "attempt_id": aid2})
                self.assertTrue(fin2["ok"], fin2)
                self.assertIn("Tipos", close_log)
                self.assertFalse(pool.has_active_slot("Tipos"))
                self.assertEqual(fin2["warm_pool"]["browsers"]["Tipos"]["state"], "error")
                self.assertIn("dry_cleanup_unverified", fin2["warm_pool"]["browsers"]["Tipos"]["last_error"])

                # 3) Clean dry run with desired_warm=False closes Tipos (and pool).
                close_log.clear()
                pool.warm_sync(True, reason="mode_dry_run", blocking=True)
                aid3 = "20261219T200300Z_r29t3"
                self.assertTrue(handler.handle({"op": "start_attempt", "attempt_id": aid3, "dry_run": True, "pair": ["FortunaSK", "Tipos"]})["ok"])
                self.assertTrue(handler.handle({"op": "prepare_parallel", "attempt_id": aid3, "legs": legs_fn_tipos})["ok"])
                self.assertTrue(handler.handle({"op": "clear_betslips_and_park", "attempt_id": aid3, "bookmakers": ["FortunaSK", "Tipos"], "park": False})["ok"])
                with pool._pool_lock:
                    pool._desired_warm = False
                fin3 = handler.handle({"op": "finish_attempt", "attempt_id": aid3})
                self.assertTrue(fin3["ok"], fin3)
                self.assertIn("Tipos", close_log)
                self.assertEqual(fin3["warm_pool"]["state"], "off")

                # 4) Non-warm Synottip is STILL unconditionally closed after clean finish.
                close_log.clear()
                pool.warm_sync(True, reason="mode_dry_run", blocking=True)
                legs_fn_syn = {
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
                aid4 = "20261219T200400Z_r29t4"
                self.assertTrue(handler.handle({"op": "start_attempt", "attempt_id": aid4, "dry_run": True, "pair": ["FortunaSK", "Synottip"]})["ok"])
                self.assertTrue(handler.handle({"op": "prepare_parallel", "attempt_id": aid4, "legs": legs_fn_syn})["ok"])
                self.assertTrue(handler.handle({"op": "clear_betslips_and_park", "attempt_id": aid4, "bookmakers": ["FortunaSK", "Synottip"]})["ok"])
                fin4 = handler.handle({"op": "finish_attempt", "attempt_id": aid4})
                self.assertTrue(fin4["ok"], fin4)
                self.assertIn("Synottip", close_log)
                self.assertNotIn("Tipos", close_log)
            finally:
                handler.cleanup_all(reason="test_done")

    def test_acquire_tipos_yields_fresh_adapter_per_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cdp_drv = ActiveCdpPageDriver(_FakeCdpClient(url="https://tipkurz.etipos.sk/sk/top-zapasy"), session_id="s1")
            alive = {"Tipos": True}

            def _launcher(bk: str, *, pilot_guard=None):
                del pilot_guard
                assert bk == "Tipos"
                return {
                    "adapter": TiposDryRunAdapter(
                        cdp_drv,
                        poll_interval_s=self.mod.BROKER_ADAPTER_POLL_INTERVAL_S,
                        minimal_prep_screenshots=True,
                    ),
                    "driver": cdp_drv,
                    "profile_path": root / "profiles" / bk,
                    "tab_count": 1,
                    "parked_url": self.mod.WARM_SHELL_URLS["Tipos"],
                    "rss_mib": 290.0,
                    "alive_fn": lambda: bool(alive["Tipos"]),
                    "close_fn": lambda: alive.__setitem__("Tipos", False),
                }

            pool = self.mod._WarmBrowserPoolManager(
                profiles_dir=root / "profiles",
                proxy_config="/nonexistent/proxy.json",
                warm_stagger_sec=0.0,
                slot_launcher=_launcher,
            )
            try:
                # Cold launch slot directly via acquire_slot_adapter.
                ad1, drv1, mode1, _ms1 = pool.acquire_slot_adapter("Tipos")
                self.assertEqual(mode1, "cold_fallback")
                self.assertIs(drv1, cdp_drv)
                self.assertIsInstance(ad1, TiposDryRunAdapter)
                self.assertIsNone(ad1._event_id)

                # Simulate attempt 1 binding _event_id; old adapter stays on slot until clear_prepared_slot finishes.
                ad1._event_id = "3066369"
                with patch.object(ad1, "clear_prepared_leg", return_value=True) as m_clr:
                    self.assertTrue(pool.clear_prepared_slot("Tipos", object(), audit=None))
                m_clr.assert_called_once()
                self.assertIs(pool._slots["Tipos"].adapter, ad1)

                # Attempt 2 warm reuse MUST instantiate a fresh TiposDryRunAdapter with _event_id=None.
                ad2, drv2, mode2, _ms2 = pool.acquire_slot_adapter("Tipos")
                self.assertEqual(mode2, "warm")
                self.assertIs(drv2, cdp_drv)
                self.assertIsInstance(ad2, TiposDryRunAdapter)
                self.assertIsNot(ad2, ad1)
                self.assertIsNone(ad2._event_id)
                self.assertTrue(ad2._minimal_prep_screenshots)

                # prepare_leg on attempt 2 proceeds past the repeated-preparation guard (no LiveExecutionForbiddenError).
                with patch("surebet.execution.adapters.tipos._TiposPreparation.prepare_leg", return_value=MagicMock(ready=True)):
                    res = ad2.prepare_leg(
                        "https://tipkurz.etipos.sk/zapas/3066348cxx11",
                        "1x2",
                        "1",
                        5,
                        "2.00",
                        fixture="3066348",
                    )
                self.assertTrue(res.ready)
            finally:
                pool.close_browser()

    def test_launch_slot_headless_tipos_and_network_disable_enable_asset_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prof = root / "profiles" / "Tipos"
            prof.mkdir(parents=True, exist_ok=True)
            fake_client = _FakeCdpClient(url="about:blank")
            captured_cmds: list[list[str]] = []

            class _FakeRelay:
                port = 18080

                def __enter__(self):
                    return self

                def __exit__(self, *_a):
                    return False

            fake_proc = MagicMock()
            fake_proc.pid = 99999
            fake_proc.poll.return_value = None

            def _eval_handler(expr: str):
                if "location.pathname" in expr and "top-zapasy" in expr:
                    return True
                return False

            fake_client.eval_handler = _eval_handler

            pool = self.mod._WarmBrowserPoolManager(
                profiles_dir=root / "profiles",
                proxy_config=str(root / "proxy.json"),
                chrome_bin="/usr/bin/chromium",
                warm_stagger_sec=0.0,
            )
            with (
                patch.object(self.mod, "_load_proxy_route_fail_closed", return_value={"scheme": "http", "host": "127.0.0.1", "port": 3128, "username": "u", "password": "p"}),
                patch("tools.prefill_proxy.relay", return_value=_FakeRelay()),
                patch.object(self.mod.subprocess, "Popen", side_effect=lambda cmd, **_kw: (captured_cmds.append(list(cmd)), fake_proc)[1]),
                patch.object(self.mod, "_wait_cdp_ws", return_value="ws://127.0.0.1:9999/devtools/browser/1"),
                patch("surebet.execution.adapters.driver.ActiveCdpClient", return_value=fake_client),
                patch("surebet.execution.adapters.driver.cleanup_stale_profile_locks"),
                patch("surebet.execution.adapters.driver.ensure_persist_session_cookies_pref"),
                patch("surebet.execution.adapters.driver.clear_saved_session_tabs"),
                patch("surebet.execution.adapters.driver.enforce_single_cdp_tab", return_value=1),
                patch.object(self.mod, "_read_process_tree_rss_mib", return_value=285.0),
                patch.dict(os.environ, {"PHASEB_WARM_SPA_SHELL": "1", "PHASEB_BLOCK_NONFUNCTIONAL_ASSETS": "1"}, clear=False),
            ):
                slot = pool._slots["Tipos"]
                with slot.lock:
                    pool._launch_slot_locked(slot)
                try:
                    self.assertEqual(len(captured_cmds), 1)
                    self.assertIn("--headless=new", captured_cmds[0])
                    self.assertIn("--js-flags=--max-old-space-size=256", captured_cmds[0])

                    # park_shell navigates to Tipos shell and sends Network.disable.
                    fake_client.sent.clear()
                    parked = slot.driver.park_shell("Tipos")
                    self.assertEqual(parked, self.mod.WARM_SHELL_URLS["Tipos"])
                    methods = [m for m, _ in fake_client.sent]
                    self.assertIn("Page.navigate", methods)
                    self.assertEqual(methods[-1], "Network.disable")

                    # acquire_slot_adapter re-enables Network AND re-applies NONFUNCTIONAL_BLOCKED_URL_PATTERNS.
                    fake_client.sent.clear()
                    slot.state = "ready"
                    ad_reused, _drv, mode, _ms = pool.acquire_slot_adapter("Tipos")
                    self.assertEqual(mode, "warm")
                    self.assertIsInstance(ad_reused, TiposDryRunAdapter)
                    self.assertEqual(
                        fake_client.sent[:2],
                        [
                            ("Network.enable", {}),
                            ("Network.setBlockedURLs", {"urls": list(self.mod.NONFUNCTIONAL_BLOCKED_URL_PATTERNS)}),
                        ],
                    )

                    # park_blank also sends Network.disable.
                    fake_client.sent.clear()
                    self.assertEqual(slot.driver.park_blank(), "about:blank")
                    self.assertIn("Network.disable", [m for m, _ in fake_client.sent])

                    # With PHASEB_BLOCK_NONFUNCTIONAL_ASSETS=0, acquire sends Network.enable only.
                    fake_client.sent.clear()
                    with patch.dict(os.environ, {"PHASEB_BLOCK_NONFUNCTIONAL_ASSETS": "0"}, clear=False):
                        slot.driver.ensure_network_enabled()
                    self.assertEqual(fake_client.sent, [("Network.enable", {})])
                finally:
                    fake_proc.poll.return_value = 0
                    pool.close_slot("Tipos")

    def test_spa_goto_shell_park_stale_guard_logout_rg_and_killswitch(self) -> None:
        # 1) FortunaSK shell -> match via pushState+popstate (0 full reload).
        f_drv = _FakeDriver(
            "https://www.ifortuna.sk/stavkovanie/vysledky",
            eval_results=["[]", True, False, True],
        )
        with patch.object(self.mod.time, "sleep"):
            resp_f = self.mod._try_spa_goto(
                f_drv,
                "FortunaSK",
                "https://www.ifortuna.sk/stavkovanie/futbal/slovan-trnava?filter=all",
                env={"PHASEB_WARM_SPA_SHELL": "1"},
            )
        self.assertIsInstance(resp_f, NavigationResponse)
        self.assertEqual(resp_f.status, 200)
        self.assertEqual(resp_f.url, "https://www.ifortuna.sk/stavkovanie/futbal/slovan-trnava?filter=all")
        self.assertIn("pushState", f_drv.eval_calls[1])
        self.assertIn("PopStateEvent", f_drv.eval_calls[1])
        self.assertGreaterEqual(f_drv.invalidated, 1)

        # 2) NikeSK /o-nas -> match via React Router v6 router.navigate.
        n_drv = _FakeDriver(
            "https://www.nike.sk/o-nas",
            eval_results=["[]", True, True],
        )
        resp_n = self.mod._try_spa_goto(
            n_drv,
            "NikeSK",
            "https://www.nike.sk/tipovanie/zapas/1018299175",
            env={"PHASEB_WARM_SPA_SHELL": "1"},
        )
        self.assertIsInstance(resp_n, NavigationResponse)
        self.assertIn("memoizedProps.router", n_drv.eval_calls[1].replace("mp.router", "memoizedProps.router"))
        self.assertIn("router.navigate", n_drv.eval_calls[1])

        # NikeSK direct A -> B MUST refuse SPA (returns None -> deterministic full reload).
        n_ab = _FakeDriver("https://www.nike.sk/tipovanie/zapas/1017022027", eval_results=["[\"974917126\"]", True, True])
        self.assertIsNone(
            self.mod._try_spa_goto(
                n_ab,
                "NikeSK",
                "https://www.nike.sk/tipovanie/zapas/1018299175",
                env={"PHASEB_WARM_SPA_SHELL": "1"},
            )
        )
        self.assertEqual(n_ab.eval_calls, [])

        # NikeSK missing router (trigger returns False) falls back immediately (returns None).
        n_norouter = _FakeDriver("https://www.nike.sk/o-nas", eval_results=["[]", False])
        self.assertIsNone(
            self.mod._try_spa_goto(
                n_norouter,
                "NikeSK",
                "https://www.nike.sk/tipovanie/zapas/1018299175",
                env={"PHASEB_WARM_SPA_SHELL": "1"},
            )
        )

        # 3) Tipos shell -> match via pushState+popstate; logout-rg fails closed immediately.
        t_drv = _FakeDriver(
            "https://tipkurz.etipos.sk/sk/top-zapasy",
            eval_results=["[]", True, True],
        )
        resp_t = self.mod._try_spa_goto(
            t_drv,
            "Tipos",
            "https://tipkurz.etipos.sk/zapas/3066369cxx87",
            env={"PHASEB_WARM_SPA_SHELL": "1"},
        )
        self.assertIsInstance(resp_t, NavigationResponse)
        self.assertEqual(resp_t.url, "https://tipkurz.etipos.sk/zapas/3066369cxx87")
        self.assertIn("3066369", t_drv.eval_calls[2])

        t_logout = _FakeDriver(
            "https://tipkurz.etipos.sk/sk/top-zapasy",
            eval_results=["[]", True, "logout_rg"],
        )
        resp_lo = self.mod._try_spa_goto(
            t_logout,
            "Tipos",
            "https://tipkurz.etipos.sk/zapas/3066369cxx87",
            env={"PHASEB_WARM_SPA_SHELL": "1"},
        )
        self.assertIsInstance(resp_lo, NavigationResponse)
        self.assertIn("logout-rg", resp_lo.url)

        # 4) Stale-DOM rejection: readiness stays False until timeout -> returns None (triggers full reload).
        clock = [50.0]
        stale_drv = _FakeDriver(
            "https://www.ifortuna.sk/stavkovanie/vysledky",
            eval_results=['["old-1"]', True, False],
        )
        with (
            patch.object(self.mod.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(self.mod.time, "sleep", side_effect=lambda dt: clock.__setitem__(0, clock[0] + dt)),
        ):
            self.assertIsNone(
                self.mod._try_spa_goto(
                    stale_drv,
                    "FortunaSK",
                    "https://www.ifortuna.sk/stavkovanie/futbal/new-match",
                    timeout_s=0.12,
                    env={"PHASEB_WARM_SPA_SHELL": "1"},
                )
            )
        self.assertIn(json.dumps('["old-1"]'), stale_drv.eval_calls[2])

        # 5) PHASEB_WARM_SPA_SHELL=0 cleanly reverts both goto and park_shell to blank/full reload.
        off_drv = _FakeDriver("https://www.ifortuna.sk/stavkovanie/vysledky", eval_results=["[]", True, True])
        self.assertIsNone(
            self.mod._try_spa_goto(
                off_drv,
                "FortunaSK",
                "https://www.ifortuna.sk/stavkovanie/futbal/match-a",
                env={"PHASEB_WARM_SPA_SHELL": "0"},
            )
        )
        self.assertEqual(off_drv.eval_calls, [])
        parked_off = self.mod._park_warm_shell(
            off_drv,
            "FortunaSK",
            super_goto=lambda *_a, **_kw: NavigationResponse(url="x", status=200),
            env={"PHASEB_WARM_SPA_SHELL": "0"},
        )
        self.assertEqual(parked_off, "about:blank")
        self.assertEqual(off_drv.park_blank_calls, 1)

        # 6) _park_warm_shell("Tipos") falls back to about:blank immediately on logout-rg or logged_out.
        for bad_verdict in ("logout_rg", "logged_out"):
            tp_drv = _FakeDriver("https://tipkurz.etipos.sk/zapas/3066369cxx87", eval_results=[True, bad_verdict])
            parked = self.mod._park_warm_shell(
                tp_drv,
                "Tipos",
                super_goto=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not reload on logout_rg")),
                env={"PHASEB_WARM_SPA_SHELL": "1"},
            )
            self.assertEqual(parked, "about:blank")
            self.assertEqual(tp_drv.park_blank_calls, 1)

    def test_generated_js_syntax_and_node_stale_dom_semantics(self) -> None:
        node_bin = shutil.which("node")
        snippets = [
            self.mod._settling_ready_js("FortunaSK"),
            self.mod._settling_ready_js("NikeSK"),
            self.mod._settling_ready_js("Tipos"),
            self.mod._odds_fingerprint_js("FortunaSK"),
            self.mod._odds_fingerprint_js("NikeSK"),
            self.mod._odds_fingerprint_js("Tipos"),
            self.mod._spa_trigger_js("FortunaSK", "/stavkovanie/futbal/a-b?filter=all"),
            self.mod._spa_trigger_js("NikeSK", "/tipovanie/zapas/1018299175"),
            self.mod._spa_trigger_js("Tipos", "/zapas/3066369cxx87"),
            self.mod._shell_ready_js("FortunaSK", "/stavkovanie/vysledky"),
            self.mod._shell_ready_js("NikeSK", "/o-nas"),
            self.mod._shell_ready_js("Tipos", "/sk/top-zapasy"),
            self.mod._spa_match_ready_js("FortunaSK", target_path="/stavkovanie/futbal/a-b", pre_fp='["old-1"]'),
            self.mod._spa_match_ready_js("NikeSK", target_path="/tipovanie/zapas/1018299175", pre_fp='["974917126"]'),
            self.mod._spa_match_ready_js("Tipos", target_path="/zapas/3066369cxx87", pre_fp='["3066348-1"]', expected_event_id="3066369"),
        ]
        self.assertIn("logout-rg", self.mod._settling_ready_js("Tipos"))
        if not node_bin:
            self.skipTest("node binary unavailable")
        for js in snippets:
            proc = subprocess.run([node_bin, "-e", f"new Function({js!r})"], capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, f"{proc.stderr}\nJS={js}")

        # Exercise NikeSK router.navigate, FortunaSK stale pre_fp, and Tipos oddKey/logout-rg semantics in node.
        harness = f"""
const assert = require('assert');
function makeEl(attrs = {{}}, props = {{}}, extra = {{}}) {{
  return Object.assign({{
    getAttribute: (k) => (k in attrs ? attrs[k] : null),
    closest: () => null,
    parentElement: null,
    innerText: '',
    getBoundingClientRect: () => ({{ width: 10, height: 10 }}),
  }}, props, extra);
}}
function runWith(env, expr) {{
  global.window = {{
    getComputedStyle: () => ({{ display: 'block', visibility: 'visible', opacity: '1' }}),
    history: env.history || {{ pushState: () => {{}} }},
    dispatchEvent: env.dispatchEvent || (() => {{}}),
  }};
  global.PopStateEvent = class PopStateEvent {{ constructor(t) {{ this.type = t; }} }};
  global.location = env.location;
  global.document = {{
    getElementById: (id) => (env.byId && env.byId[id]) || null,
    querySelector: (sel) => (env.sel && env.sel[sel]?.[0]) || null,
    querySelectorAll: (sel) => (env.sel && env.sel[sel]) || [],
  }};
  return eval(expr);
}}
// NikeSK router.navigate invoked from React fiber on #root.
let navigated = null;
const rootEl = makeEl({{}}, {{}}, {{
  __reactContainer$abc: {{
    memoizedProps: null,
    child: {{ memoizedProps: {{ router: {{ navigate: (p) => {{ navigated = p; }} }} }} }},
  }},
}});
assert.strictEqual(runWith({{ location: {{ pathname: '/o-nas', href: 'https://www.nike.sk/o-nas' }}, byId: {{ root: rootEl }}, sel: {{ 'body > div': [rootEl] }} }}, {json.dumps(self.mod._spa_trigger_js('NikeSK', '/tipovanie/zapas/1018299175'))}), true);
assert.strictEqual(navigated, '/tipovanie/zapas/1018299175');

// FortunaSK rejects stale pre_fp and accepts new odds data-id.
const fExpr = {json.dumps(self.mod._spa_match_ready_js('FortunaSK', target_path='/stavkovanie/futbal/new', pre_fp='["old-1"]'))};
assert.strictEqual(runWith({{
  location: {{ pathname: '/stavkovanie/futbal/new', href: 'https://www.ifortuna.sk/stavkovanie/futbal/new' }},
  sel: {{ 'div#user-box-view': [makeEl()], 'button.odds-button[data-id]': [makeEl({{ 'data-id': 'old-1' }})] }},
}}, fExpr), false);
assert.strictEqual(runWith({{
  location: {{ pathname: '/stavkovanie/futbal/new', href: 'https://www.ifortuna.sk/stavkovanie/futbal/new' }},
  sel: {{ 'div#user-box-view': [makeEl()], 'button.odds-button[data-id]': [makeEl({{ 'data-id': 'new-2' }})] }},
}}, fExpr), true);

// Tipos rejects wrong event oddKey, accepts matching oddKey, and returns logout_rg immediately.
const tExpr = {json.dumps(self.mod._spa_match_ready_js('Tipos', target_path='/zapas/3066369cxx87', pre_fp='["3066348-1"]', expected_event_id='3066369'))};
assert.strictEqual(runWith({{
  location: {{ pathname: '/zapas/3066369cxx87', href: 'https://tipkurz.etipos.sk/zapas/3066369cxx87' }},
  sel: {{ '.ticket-main-wrapper': [makeEl()], '.event-detail-content [data-test-role="rate"]': [makeEl({{}}, {{}}, {{ __reactFiber$1: {{ memoizedProps: {{ oddKey: '3066348-1' }} }} }})] }},
}}, tExpr), false);
assert.strictEqual(runWith({{
  location: {{ pathname: '/zapas/3066369cxx87', href: 'https://tipkurz.etipos.sk/zapas/3066369cxx87' }},
  sel: {{ '.ticket-main-wrapper': [makeEl()], '.event-detail-content [data-test-role="rate"]': [makeEl({{}}, {{}}, {{ __reactFiber$1: {{ memoizedProps: {{ oddKey: '3066369-9' }} }} }})] }},
}}, tExpr), true);
assert.strictEqual(runWith({{
  location: {{ pathname: '/logout-rg', href: 'https://tipkurz.etipos.sk/logout-rg' }},
  sel: {{}},
}}, tExpr), 'logout_rg');
"""
        proc = subprocess.run([node_bin, "-e", harness], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
