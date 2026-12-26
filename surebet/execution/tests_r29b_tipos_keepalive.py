"""Focused offline regression tests for R29b warm Tipos keep-alive & session check."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import time
from typing import Any
import unittest
from unittest.mock import MagicMock, patch

from surebet.execution.adapters.base import SessionHealthStatus
from surebet.execution.adapters.driver import ActiveCdpElement, NavigationResponse
from surebet.execution.adapters.tipos import TIPOS_ACTIVE_SELECTORS, TiposDryRunAdapter
from surebet.execution.pilot_session_keeper import PilotSessionKeeper
from surebet.execution.pilot_store import PilotStore

try:
    from surebet.inspector.pilot_routes import register_pilot_routes
    from surebet.inspector.server import RouteRegistry
    from surebet.inspector.tests_pilot_routes import (
        ORIGIN,
        POST_CREDS,
        _call,
        _running_server,
        _write_auth,
    )
    _HAS_PILOT_ROUTES = True
except ModuleNotFoundError as _exc:
    if _exc.name != "requests":
        raise
    _HAS_PILOT_ROUTES = False

REPO_ROOT = Path(__file__).resolve().parents[2]
BROKER_PATH = REPO_ROOT / "deploy" / "phase-b" / "pilot-broker" / "phaseb-exec-broker"
NOW = 1797424230.0
TIPOS_SHELL = "https://tipkurz.etipos.sk/sk/top-zapasy"


def _load_broker_module(name: str = "_exec_broker_r29b_test"):
    loader = importlib.machinery.SourceFileLoader(name, str(BROKER_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class _StubEl(ActiveCdpElement):
    def __init__(self, *, visible: bool = True, text: str = "", wrapper_val: Any = None) -> None:
        self._visible = visible
        self._text = text
        self._wrapper_val = wrapper_val

    def is_visible(self) -> bool:
        return self._visible

    def inner_text(self) -> str:
        return self._text

    def get_attribute(self, name: str) -> str | None:
        del name
        return None

    def _call_on_remote(self, function_declaration: str, args: list[dict[str, Any]] | None = None) -> Any:
        del function_declaration, args
        return self._wrapper_val


class _StubTiposDriver:
    def __init__(self, url: str, wrapper_val: Any) -> None:
        self.url = url
        self._wrapper_val = wrapper_val

    def query_all(self, selector: str) -> list[_StubEl]:
        if selector == ".ticket-main-wrapper":
            return [_StubEl(wrapper_val=self._wrapper_val)]
        if selector == "body":
            return [_StubEl(text="")]
        return []

    def readonly_page_view(self):
        drv = self
        return type(
            "_ROView",
            (),
            {
                "url": drv.url,
                "title": lambda _s: "Tipos",
                "locator": lambda _s, _sel: type("_Loc", (), {"count": lambda _l: 0, "first": None})(),
            },
        )()


def _make_tipos_dry(drv: _StubTiposDriver, event_id: str | None = None) -> TiposDryRunAdapter:
    with patch.object(TiposDryRunAdapter, "__init__", lambda self, d, **kw: None):
        ad = TiposDryRunAdapter.__new__(TiposDryRunAdapter)
    ad._driver = drv
    ad._bookmaker = "Tipos"
    ad._selectors = TIPOS_ACTIVE_SELECTORS
    ad._action_timeout_s = 1.0
    ad._poll_interval_s = 0.01
    ad._clock = lambda: NOW
    ad._audit = None
    ad._default_audit = None
    ad._pilot_guard = None
    ad._audit_market = ()
    ad._last_hit_error = None
    ad._event_id = event_id
    ad._target = None
    return ad


class _FakeKeeperBridge:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def check(self, bookmaker: str) -> dict[str, Any]:
        self.calls.append(("check", bookmaker))
        return {
            "ok": True,
            "bookmaker": bookmaker,
            "status": "logged_in",
            "logged_in": True,
            "guest_detected": False,
            "checked_at": NOW,
        }

    def keepalive(self, bookmaker: str) -> dict[str, Any]:
        self.calls.append(("keepalive", bookmaker))
        raise AssertionError(f"keepalive must not be called for {bookmaker}")

    def relogin(self, bookmaker: str) -> dict[str, Any]:
        self.calls.append(("relogin", bookmaker))
        raise AssertionError(f"relogin must never be called for {bookmaker}")


class _FakeWarmExecClient:
    def __init__(self, tipos_state: str = "ready", health_resp: dict[str, Any] | None = None) -> None:
        self.tipos_state = tipos_state
        self.health_resp = health_resp
        self.checks: list[str] = []

    def warm_status(self, *, timeout_sec: float = 2.0) -> dict[str, Any]:
        del timeout_sec
        return {
            "ok": True,
            "warm_pool": {
                "browsers": {
                    "FortunaSK": {"state": "ready", "browser_mode": "warm"},
                    "NikeSK": {"state": "ready", "browser_mode": "warm"},
                    "Tipos": {"state": self.tipos_state, "browser_mode": "warm" if self.tipos_state != "off" else "off"},
                }
            },
        }

    def check_session_health(self, bookmaker: str, *, timeout_sec: float = 45.0) -> dict[str, Any]:
        del timeout_sec
        self.checks.append(bookmaker)
        if self.health_resp is not None:
            return dict(self.health_resp)
        return {
            "ok": True,
            "browser_mode": "warm",
            "health": {
                "bookmaker": bookmaker,
                "status": "logged_in",
                "logged_in": True,
                "healthy": True,
                "checked_at": NOW,
                "balance_minor": None,
                "gate": "none",
                "needs_attention": False,
            },
        }


class _FakeTg:
    def __init__(self) -> None:
        self.alerts: list[dict[str, Any]] = []

    def notify_session_vnc_required(self, **kwargs: Any) -> None:
        self.alerts.append(dict(kwargs))


class TestPilotSessionKeeperWarmTipos(unittest.TestCase):
    def test_warm_ready_uses_exec_broker_not_session_broker(self) -> None:
        bridge = _FakeKeeperBridge()
        ec = _FakeWarmExecClient(tipos_state="ready")
        with PilotStore(":memory:", clock=lambda: NOW) as store:
            keeper = PilotSessionKeeper(store, bridge, exec_client=ec, clock=lambda: NOW, sleep_fn=lambda _: None)
            res = keeper._call_bridge_keepalive("Tipos")
            self.assertTrue(res["via_warm_pool"])
            self.assertEqual(ec.checks, ["Tipos"])
            self.assertEqual(bridge.calls, [])

            out = keeper.run_cycle(force=True, bookmakers=("Tipos",), now_ts=NOW)
            self.assertEqual(out["Tipos"]["outcome"], "ok")
            self.assertTrue(store.get_session("Tipos").logged_in)
            self.assertEqual(bridge.calls, [])

    def test_warm_busy_defers_without_session_broker_collision(self) -> None:
        bridge = _FakeKeeperBridge()
        ec = _FakeWarmExecClient(
            tipos_state="busy",
            health_resp={"ok": False, "error": "single_flight_busy", "detail": "busy"},
        )
        with PilotStore(":memory:", clock=lambda: NOW) as store:
            keeper = PilotSessionKeeper(store, bridge, exec_client=ec, clock=lambda: NOW, sleep_fn=lambda _: None)
            res = keeper._call_bridge_keepalive("Tipos")
            self.assertTrue(res["deferred"])
            self.assertEqual(res["keepalive_status"], "deferred_busy")
            self.assertTrue(res["via_warm_pool"])
            self.assertEqual(ec.checks, ["Tipos"])
            self.assertEqual(bridge.calls, [])

    def test_warm_off_falls_back_to_bridge_check(self) -> None:
        bridge = _FakeKeeperBridge()
        ec = _FakeWarmExecClient(tipos_state="off")
        with PilotStore(":memory:", clock=lambda: NOW) as store:
            keeper = PilotSessionKeeper(store, bridge, exec_client=ec, clock=lambda: NOW, sleep_fn=lambda _: None)
            res = keeper._call_bridge_keepalive("Tipos")
            self.assertEqual(res["status"], "logged_in")
            self.assertEqual(ec.checks, [])
            self.assertEqual(bridge.calls, [("check", "Tipos")])

    def test_warm_tipos_logout_rg_never_invokes_autofill_relogin(self) -> None:
        env_live = {"PHASE_B_LIVE_EXECUTION": "1"}
        tg = _FakeTg()
        bridge = _FakeKeeperBridge()
        ec = _FakeWarmExecClient(
            tipos_state="ready",
            health_resp={
                "ok": True,
                "browser_mode": "warm",
                "health": {
                    "bookmaker": "Tipos",
                    "status": "logged_out",
                    "logged_in": False,
                    "healthy": False,
                    "checked_at": NOW,
                    "gate": "none",
                    "needs_attention": False,
                    "detail": "tipos_logout_rg",
                },
            },
        )
        with PilotStore(":memory:", env=env_live, clock=lambda: NOW) as store:
            for bk in ("FortunaSK", "NikeSK"):
                store.update_session_state(bk, {"status": "logged_in", "logged_in": True, "last_checked_at": NOW}, now_ts=NOW)
            store.update_session_state("Tipos", {"status": "logged_in", "logged_in": True, "last_checked_at": NOW - 1300.0}, now_ts=NOW - 1300.0)
            store.update_config({"mode": "live", "auto_relogin_enabled": True}, now_ts=NOW, env=env_live)
            keeper = PilotSessionKeeper(store, bridge, exec_client=ec, telegram_notifier=tg, clock=lambda: NOW, sleep_fn=lambda _: None)
            out = keeper.run_cycle(force=True, bookmakers=("Tipos",), now_ts=NOW)
            self.assertEqual(out["Tipos"]["outcome"], "manual_vnc_required")
            self.assertFalse(out["Tipos"]["relogin_attempted"])
            self.assertEqual(bridge.calls, [])
            self.assertEqual(ec.checks, ["Tipos"])
            self.assertTrue(store.get_config().live_enabled)
            self.assertFalse(store.get_config().halted)
            self.assertEqual(len(tg.alerts), 1)
            # Tipos now supports relogin for ordinary expiry. logout-rg must stay parked.
            self.assertEqual(store.get_session("Tipos").attention_reason, "logout_rg")
            self.assertEqual(keeper.attempt_preexec_relogin("Tipos", now_ts=NOW + 3600), (None, False))
            self.assertEqual(bridge.calls, [])


class TestExecBrokerTiposKeepalive(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_broker_module()

    def _make_handler(self, root: Path):
        goto_calls: list[tuple[str, int, bool | None]] = []
        parked: list[str] = []

        class _FakeDrv:
            def __init__(self) -> None:
                self.url = TIPOS_SHELL
                self._eval_calls = 0

            def goto(self, url: str, *, timeout_ms: int = 25000, force_full: bool = False):
                goto_calls.append((url, timeout_ms, force_full))
                self.url = url
                return NavigationResponse(url=url, status=200, content_type="text/html")

            def evaluate(self, js: str):
                del js
                self._eval_calls += 1
                return True

        class _FakeAdapter:
            def __init__(self, bk: str) -> None:
                self.bk = bk

            def check_session_health(self, *, response_meta=None, audit=None, leg=None):
                del response_meta, audit, leg
                return MagicMock(
                    bookmaker=self.bk,
                    status=SessionHealthStatus.LOGGED_IN,
                    logged_in=True,
                    healthy=True,
                    checked_at=NOW,
                    balance_minor=None,
                    currency="EUR",
                    needs_attention=False,
                    attention_reason=None,
                    gate="none",
                    anomaly_code="none",
                    detail="ok",
                )

        drv_map = {bk: _FakeDrv() for bk in ("FortunaSK", "NikeSK", "Tipos")}
        ad_map = {bk: _FakeAdapter(bk) for bk in ("FortunaSK", "NikeSK", "Tipos")}

        class _FakePool:
            desired_warm = True
            has_unconfirmed_close = False

            def warm_status(self):
                return {
                    "desired_warm": True,
                    "reason": "mode_dry_run",
                    "state": "ready",
                    "browsers": {
                        bk: {"state": "ready", "browser_mode": "warm", "parked_url": TIPOS_SHELL, "rss_mib": 10.0, "tab_count": 1}
                        for bk in self._order()
                    },
                    "total_rss_mib": 30.0,
                    "updated_at": NOW,
                }

            def _order(self):
                return ("FortunaSK", "NikeSK", "Tipos")

            def pause_background_warmup(self):
                return None

            def check_host_guard(self, *, for_warm: bool = False):
                del for_warm
                return True, "", ""

            def acquire_slot_adapter(self, bookmaker: str, *, pilot_guard=None):
                del pilot_guard
                return ad_map[bookmaker], drv_map[bookmaker], "warm", 1.0

            def park_slot(self, bookmaker: str, *, clear_betslip: bool = False, audit=None):
                del clear_betslip, audit
                parked.append(bookmaker)
                return TIPOS_SHELL if bookmaker == "Tipos" else "about:blank"

            def close_slot(self, bookmaker: str):
                del bookmaker

            def close_browser(self):
                return None

            def slot_tab_count(self, bookmaker: str):
                del bookmaker
                return 1

        handler = self.mod.ExecBrokerHandler(
            audit_dir=root / "audit",
            profiles_dir=root / "profiles",
            lock_file=str(root / "probe.lock"),
            browser_manager=_FakePool(),
            env={"PHASE_B_LIVE_EXECUTION": "0"},
        )
        return handler, goto_calls, parked

    def test_default_url_and_settling_predicates(self) -> None:
        self.assertEqual(self.mod.DEFAULT_SESSION_URLS["Tipos"], TIPOS_SHELL)

        shell_js = self.mod._settling_ready_js("Tipos", target_url=TIPOS_SHELL)
        self.assertIn(".ticket-main-wrapper", shell_js)
        self.assertIn("logout-rg", shell_js)
        self.assertIn("input[type='password'], [data-test-role='login']", shell_js)
        self.assertNotIn('.event-detail-content [data-test-role=\\"rate\\"]', shell_js)

        match_js = self.mod._settling_ready_js("Tipos", target_url="https://tipkurz.etipos.sk/zapas/12345c1")
        self.assertIn(".ticket-main-wrapper", match_js)
        self.assertIn('.event-detail-content [data-test-role=\\"rate\\"]', match_js)

        default_js = self.mod._settling_ready_js("Tipos")
        self.assertIn('.event-detail-content [data-test-role=\\"rate\\"]', default_js)

    def test_settle_shell_url_returns_immediately_without_7s_wait(self) -> None:
        seen_js: list[str] = []

        class _QuickDrv:
            def evaluate(self, js: str):
                seen_js.append(js)
                return True

        t0 = time.monotonic()
        verdict = self.mod._settle_page_after_goto(
            _QuickDrv(),
            "Tipos",
            target_url=TIPOS_SHELL,
            poll_interval_s=0.01,
            timeout_s=7.0,
        )
        elapsed = time.monotonic() - t0
        self.assertTrue(verdict)
        self.assertLess(elapsed, 0.5)
        self.assertEqual(len(seen_js), 1)
        self.assertIn(".ticket-main-wrapper", seen_js[0])
        self.assertNotIn('.event-detail-content [data-test-role=\\"rate\\"]', seen_js[0])

    def test_standalone_tipos_check_allowed_and_mutations_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            handler, goto_calls, parked = self._make_handler(Path(td))
            self.assertEqual(handler._pair, ("FortunaSK", "NikeSK"))

            # Standalone check_session_health("Tipos") accepted with full nav + immediate re-park.
            res = handler.handle({"op": "check_session_health", "bookmaker": "Tipos"})
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["health"]["bookmaker"], "Tipos")
            self.assertEqual(res["health"]["status"], "logged_in")
            self.assertEqual(res["browser_mode"], "warm")
            self.assertEqual(goto_calls, [(TIPOS_SHELL, 25000, True)])
            self.assertEqual(parked, ["Tipos"])

            # Mutating / execution ops strictly remain gated on self._pair.
            for bad_op in ("prepare_leg", "recheck_prepared_leg", "submit_leg"):
                err = handler.handle({"op": bad_op, "bookmaker": "Tipos"})
                self.assertFalse(err["ok"], (bad_op, err))
                self.assertEqual(err["error"], "invalid_bookmaker", (bad_op, err))

            # During an active FortunaSK/NikeSK attempt, standalone Tipos check is also rejected.
            start = handler.handle({"op": "start_attempt", "attempt_id": "att_r29b_01", "dry_run": True})
            self.assertTrue(start["ok"], start)
            try:
                blocked = handler.handle({"op": "check_session_health", "bookmaker": "Tipos"})
                self.assertFalse(blocked["ok"], blocked)
                self.assertEqual(blocked["error"], "invalid_bookmaker", blocked)
            finally:
                handler.handle({"op": "finish_attempt", "attempt_id": "att_r29b_01", "summary": {}})

    def test_tipos_goto_force_full_bypasses_spa(self) -> None:
        # Exercise the exact force_full guard defined on _ManagedCdpDriver.goto in phaseb-exec-broker.
        src = BROKER_PATH.read_text(encoding="utf-8")
        self.assertIn("def goto(self, url: str, *, timeout_ms: int = 25000, force_full: bool = False):", src)
        self.assertIn("if not force_full:", src)
        self.assertIn("_settle_page_after_goto(self, self._bk, target_url=url)", src)

        called: list[str] = []

        class _Base:
            def goto(self, url: str, *, timeout_ms: int = 25000):
                called.append(f"super:{url}:{timeout_ms}")
                return NavigationResponse(url=url, status=200, content_type="text/html")

        class _Sub(_Base):
            _bk = "Tipos"

            def ensure_network_enabled(self):
                called.append("net_on")

            def goto(self, url: str, *, timeout_ms: int = 25000, force_full: bool = False):
                self.ensure_network_enabled()
                if not force_full:
                    spa_resp = self.mod._try_spa_goto(self, self._bk, url)
                    if spa_resp is not None:
                        return spa_resp
                resp = super().goto(url, timeout_ms=timeout_ms)
                self.mod._settle_page_after_goto(self, self._bk, target_url=url)
                return resp

        _Sub.mod = self.mod
        with patch.object(self.mod, "_try_spa_goto", side_effect=AssertionError("SPA must be bypassed")) as spa_m, \
             patch.object(self.mod, "_settle_page_after_goto", return_value=True) as settle_m:
            resp = _Sub().goto(TIPOS_SHELL, timeout_ms=25000, force_full=True)
        self.assertEqual(resp.status, 200)
        spa_m.assert_not_called()
        settle_m.assert_called_once()
        self.assertEqual(settle_m.call_args.kwargs.get("target_url"), TIPOS_SHELL)
        self.assertEqual(called, ["net_on", f"super:{TIPOS_SHELL}:25000"])


class TestTiposDryRunAdapterSessionHealth(unittest.TestCase):
    def test_shell_logged_in_when_unbound(self) -> None:
        ad = _make_tipos_dry(_StubTiposDriver(TIPOS_SHELL, [True, False, []]), event_id=None)
        h = ad.check_session_health(record_audit=False)
        self.assertEqual(h.status, SessionHealthStatus.LOGGED_IN)
        self.assertTrue(h.logged_in)
        self.assertTrue(h.healthy)

    def test_logout_rg_is_a_stop_and_guest_wrapper_returns_logged_out(self) -> None:
        ad_rg = _make_tipos_dry(_StubTiposDriver("https://tipkurz.etipos.sk/logout-rg", [True, False, []]), event_id=None)
        h_rg = ad_rg.check_session_health(record_audit=False)
        self.assertEqual(h_rg.status, SessionHealthStatus.NEEDS_ATTENTION)
        self.assertFalse(h_rg.logged_in)
        self.assertEqual(h_rg.detail, "logout_rg")

        ad_guest = _make_tipos_dry(_StubTiposDriver(TIPOS_SHELL, [False, False, []]), event_id=None)
        h_guest = ad_guest.check_session_health(record_audit=False)
        self.assertEqual(h_guest.status, SessionHealthStatus.LOGGED_OUT)
        self.assertFalse(h_guest.logged_in)
        self.assertEqual(h_guest.detail, "tipos_guest_detected")

    def test_rejects_foreign_and_error_urls_when_unbound(self) -> None:
        for bad_url in (
            "https://evil.example.com/sk/top-zapasy",
            "https://tipkurz.etipos.sk.evil.com/sk/top-zapasy",
            "https://tipkurz.etipos.sk/error/500",
            "https://tipkurz.etipos.sk/sk/top-zapasy?x=LOGOUT-RG",
        ):
            with self.subTest(bad_url=bad_url):
                ad = _make_tipos_dry(_StubTiposDriver(bad_url, [True, False, []]), event_id=None)
                h = ad.check_session_health(record_audit=False)
                self.assertFalse(h.logged_in)
                self.assertFalse(h.healthy)

    def test_bound_event_id_still_requires_on_event(self) -> None:
        ad = _make_tipos_dry(_StubTiposDriver(TIPOS_SHELL, [True, False, []]), event_id=None)
        # Bind _event_id via prepare_leg entry path (super().prepare_leg stops immediately or mocked).
        with patch("surebet.execution.adapters.tipos._TiposPreparation.prepare_leg", return_value="bound"):
            ad.prepare_leg("https://tipkurz.etipos.sk/zapas/12345c99", fixture="12345")
        self.assertEqual(ad._event_id, "12345")

        # On shell URL after binding _event_id -> rejected (must be on matching /zapas/12345...).
        h_shell = ad.check_session_health(record_audit=False)
        self.assertEqual(h_shell.status, SessionHealthStatus.NEEDS_ATTENTION)
        self.assertFalse(h_shell.logged_in)
        self.assertFalse(h_shell.healthy)

        # On matching event URL -> accepted.
        ad._driver.url = "https://tipkurz.etipos.sk/zapas/12345c99"
        h_match = ad.check_session_health(record_audit=False)
        self.assertEqual(h_match.status, SessionHealthStatus.LOGGED_IN)
        self.assertTrue(h_match.logged_in)
        self.assertTrue(h_match.healthy)


@unittest.skipUnless(_HAS_PILOT_ROUTES, "requests not installed in this Python runtime")
class TestPilotRoutesWarmTiposCheck(unittest.TestCase):
    def _run_check(self, tipos_state: str, *, exec_resp: dict[str, Any] | None = None):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td).resolve()
            os.chmod(td_p, 0o700)
            auth = td_p / "bt.auth"
            _write_auth(auth)
            store = PilotStore(td_p / "pilot.sqlite3", env={"PHASE_B_LIVE_EXECUTION": "0"}, clock=lambda: NOW)
            try:
                store.update_config({"mode": "dry_run"}, now_ts=NOW)
                bridge_calls: list[tuple[str, str]] = []
                exec_checks: list[str] = []
                teardowns: list[str] = []

                class _Bridge:
                    def check(self, bm: str) -> dict[str, Any]:
                        bridge_calls.append(("check", bm))
                        return {
                            "ok": True,
                            "bookmaker": bm,
                            "status": "logged_in",
                            "logged_in": True,
                            "checked_at": NOW,
                        }

                class _Exec:
                    def health(self, *, timeout_sec: float | None = None) -> dict[str, Any]:
                        del timeout_sec
                        return {
                            "ok": True,
                            "exec_broker_live_allowed": False,
                            "warm_pool": {
                                "desired_warm": True,
                                "reason": "mode_dry_run",
                                "state": "ready",
                                "browsers": {
                                    "FortunaSK": {"state": "ready", "browser_mode": "warm"},
                                    "NikeSK": {"state": "ready", "browser_mode": "warm"},
                                    "Tipos": {"state": tipos_state, "browser_mode": "warm" if tipos_state != "off" else "off"},
                                },
                            },
                        }

                    def warm_teardown(self, *, bookmaker=None, reason: str = "", holdoff_sec=None, timeout_sec=None):
                        del bookmaker, holdoff_sec, timeout_sec
                        teardowns.append(reason)
                        return {"ok": True, "torn_down": ["FortunaSK", "NikeSK"]}

                    def check_session_health(self, bookmaker: str, *, timeout_sec: float = 45.0):
                        del timeout_sec
                        exec_checks.append(bookmaker)
                        if exec_resp is not None:
                            return dict(exec_resp)
                        return {
                            "ok": True,
                            "health": {
                                "bookmaker": bookmaker,
                                "status": "logged_in",
                                "logged_in": True,
                                "healthy": True,
                                "checked_at": NOW,
                                "balance_minor": None,
                            },
                        }

                routes = RouteRegistry()
                register_pilot_routes(
                    routes,
                    store,
                    ORIGIN,
                    auth,
                    session_bridge=_Bridge(),
                    exec_client=_Exec(),
                    clock=lambda: NOW,
                )
                with _running_server(routes) as port:
                    st, _hdrs, raw = _call(port, "POST", "/api/pilot/session/Tipos/check", body={}, headers=POST_CREDS)
                    return st, json.loads(raw), bridge_calls, exec_checks, teardowns
            finally:
                store.close()

    def test_tipos_ready_reuses_warm_exec_client(self) -> None:
        st, body, bridge_calls, exec_checks, teardowns = self._run_check("ready")
        self.assertEqual(st, 200, body)
        self.assertTrue(body["session"]["logged_in"])
        self.assertEqual(exec_checks, ["Tipos"])
        self.assertEqual(bridge_calls, [])
        self.assertEqual(teardowns, [])

    def test_tipos_off_falls_back_to_session_broker(self) -> None:
        st, body, bridge_calls, exec_checks, teardowns = self._run_check("off")
        self.assertEqual(st, 200, body)
        self.assertEqual(exec_checks, [])
        self.assertEqual(bridge_calls, [("check", "Tipos")])
        self.assertEqual(teardowns, ["session_check:Tipos"])

    def test_tipos_busy_returns_409_without_bridge_fallback(self) -> None:
        st, body, bridge_calls, exec_checks, teardowns = self._run_check(
            "ready",
            exec_resp={"ok": False, "error": "single_flight_busy", "http_status": 409},
        )
        self.assertEqual(st, 409, body)
        self.assertEqual(body["error"], "execution_in_progress")
        self.assertEqual(exec_checks, ["Tipos"])
        self.assertEqual(bridge_calls, [])
        self.assertEqual(teardowns, [])


class TestR29cKeeperRecoveryAndDefer(unittest.TestCase):
    def _make_store(self, td: Path) -> PilotStore:
        store = PilotStore(td / "pilot.sqlite3", env={"PHASE_B_LIVE_EXECUTION": "0"}, clock=lambda: NOW)
        store.update_config({"mode": "dry_run", "auto_keepalive_enabled": True, "auto_relogin_enabled": True}, now_ts=NOW)
        return store

    def test_recovers_tipos_stuck_on_active_browser_lock_via_warm_exec(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = self._make_store(Path(td))
            try:
                store.update_session_state(
                    "Tipos",
                    {
                        "status": "needs_attention",
                        "logged_in": False,
                        "needs_attention": True,
                        "attention_reason": "active_browser_lock",
                        "last_checked_at": NOW - 1000.0,
                        "keepalive_status": "relogin_failed",
                        "keepalive_reason": "active_browser_lock",
                        "manual_vnc_required": True,
                        "detail": "active_browser_lock",
                    },
                    now_ts=NOW - 1000.0,
                )
                bridge = _FakeKeeperBridge()
                exec_cli = _FakeWarmExecClient(tipos_state="ready")
                keeper = PilotSessionKeeper(
                    store,
                    bridge,
                    exec_client=exec_cli,
                    stagger_sec=20.0,
                    clock=lambda: NOW,
                    sleep_fn=lambda _s: None,
                )
                res = keeper.run_cycle(now_ts=NOW, force=False, bookmakers=("Tipos",))
                self.assertEqual(res["Tipos"]["outcome"], "ok")
                self.assertTrue(res["Tipos"]["logged_in"])
                self.assertFalse(res["Tipos"]["relogin_attempted"])
                self.assertEqual(exec_cli.checks, ["Tipos"])
                self.assertEqual(bridge.calls, [])

                sess = store.get_session("Tipos")
                self.assertEqual(sess.status.value, "logged_in")
                self.assertTrue(sess.logged_in)
                self.assertFalse(sess.needs_attention)
                self.assertIsNone(sess.attention_reason)
                self.assertFalse(sess.manual_vnc_required)
                self.assertEqual(sess.keepalive_status, "ok")
            finally:
                store.close()

    def test_does_not_auto_reconcile_other_manual_vnc_reasons(self) -> None:
        for reason in ("session_logged_out", "captcha"):
            with tempfile.TemporaryDirectory() as td:
                store = self._make_store(Path(td))
                try:
                    store.update_session_state(
                        "Tipos",
                        {
                            "status": "needs_attention",
                            "logged_in": False,
                            "needs_attention": True,
                            "attention_reason": reason,
                            "last_checked_at": NOW - 1000.0,
                            "keepalive_status": "relogin_failed",
                            "keepalive_reason": reason,
                            "manual_vnc_required": True,
                            "detail": reason,
                        },
                        now_ts=NOW - 1000.0,
                    )
                    bridge = _FakeKeeperBridge()
                    exec_cli = _FakeWarmExecClient(tipos_state="ready")
                    keeper = PilotSessionKeeper(
                        store,
                        bridge,
                        exec_client=exec_cli,
                        stagger_sec=20.0,
                        clock=lambda: NOW,
                        sleep_fn=lambda _s: None,
                    )
                    res = keeper.run_cycle(now_ts=NOW, force=False, bookmakers=("Tipos",))
                    self.assertEqual(res, {}, reason)
                    self.assertEqual(exec_cli.checks, [], reason)
                    self.assertEqual(bridge.calls, [], reason)
                    sess = store.get_session("Tipos")
                    self.assertFalse(sess.logged_in, reason)
                    self.assertTrue(sess.manual_vnc_required, reason)
                finally:
                    store.close()

    def test_warming_and_bookmaker_operation_busy_defer_without_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = self._make_store(Path(td))
            try:
                store.update_session_state(
                    "Tipos",
                    {
                        "status": "logged_in",
                        "logged_in": True,
                        "needs_attention": False,
                        "attention_reason": None,
                        "last_checked_at": NOW - 1000.0,
                        "keepalive_status": "ok",
                        "manual_vnc_required": False,
                    },
                    now_ts=NOW - 1000.0,
                )
                bridge = _FakeKeeperBridge()
                warming_cli = _FakeWarmExecClient(tipos_state="warming")
                keeper_w = PilotSessionKeeper(
                    store,
                    bridge,
                    exec_client=warming_cli,
                    stagger_sec=20.0,
                    clock=lambda: NOW,
                    sleep_fn=lambda _s: None,
                )
                res_w = keeper_w.run_cycle(now_ts=NOW, force=False, bookmakers=("Tipos",))
                self.assertEqual(res_w["Tipos"]["outcome"], "deferred_busy")
                self.assertEqual(res_w["Tipos"]["detail"], "warm_slot_warming")
                self.assertEqual(warming_cli.checks, [])
                self.assertEqual(bridge.calls, [])
                self.assertTrue(store.get_session("Tipos").logged_in)

                busy_cli = _FakeWarmExecClient(
                    tipos_state="ready",
                    health_resp={"ok": False, "error": "bookmaker_operation_busy", "detail": "busy_op"},
                )
                keeper_b = PilotSessionKeeper(
                    store,
                    bridge,
                    exec_client=busy_cli,
                    stagger_sec=20.0,
                    clock=lambda: NOW,
                    sleep_fn=lambda _s: None,
                )
                res_b = keeper_b.run_cycle(now_ts=NOW, force=False, bookmakers=("Tipos",))
                self.assertEqual(res_b["Tipos"]["outcome"], "deferred_busy")
                self.assertEqual(res_b["Tipos"]["detail"], "bookmaker_operation_busy")
                self.assertEqual(busy_cli.checks, ["Tipos"])
                self.assertEqual(bridge.calls, [])
                sess = store.get_session("Tipos")
                self.assertTrue(sess.logged_in)
                self.assertFalse(sess.manual_vnc_required)
            finally:
                store.close()

    def test_is_deferred_treats_active_browser_lock_as_deferred_busy(self) -> None:
        raw = {
            "ok": True,
            "bookmaker": "Tipos",
            "status": "needs_attention",
            "logged_in": False,
            "needs_attention": True,
            "attention_reason": "active_browser_lock",
            "guest_detected": False,
            "gate_kind": "none",
        }
        self.assertEqual(PilotSessionKeeper._is_deferred(raw), (True, "deferred_busy", "active_browser_lock"))
        raw_gate = dict(raw, gate="captcha")
        self.assertEqual(PilotSessionKeeper._is_deferred(raw_gate), (False, "", ""))

        with tempfile.TemporaryDirectory() as td:
            store = self._make_store(Path(td))
            try:
                store.update_session_state(
                    "Tipos",
                    {
                        "status": "logged_in",
                        "logged_in": True,
                        "needs_attention": False,
                        "attention_reason": None,
                        "last_checked_at": NOW - 1000.0,
                        "keepalive_status": "ok",
                        "manual_vnc_required": False,
                    },
                    now_ts=NOW - 1000.0,
                )

                class _LockBridge(_FakeKeeperBridge):
                    def check(self, bookmaker: str) -> dict[str, Any]:
                        self.calls.append(("check", bookmaker))
                        return dict(raw)

                bridge = _LockBridge()
                keeper = PilotSessionKeeper(
                    store,
                    bridge,
                    exec_client=_FakeWarmExecClient(tipos_state="off"),
                    stagger_sec=20.0,
                    clock=lambda: NOW,
                    sleep_fn=lambda _s: None,
                )
                res = keeper.run_cycle(now_ts=NOW, force=False, bookmakers=("Tipos",))
                self.assertEqual(res["Tipos"]["outcome"], "deferred_busy")
                self.assertEqual(res["Tipos"]["detail"], "active_browser_lock")
                sess = store.get_session("Tipos")
                self.assertTrue(sess.logged_in)
                self.assertFalse(sess.manual_vnc_required)
                self.assertEqual(sess.keepalive_status, "deferred_busy")
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
