"""R31c Track B offline unit tests: exec-broker thread-exhaustion resilience, RAM thresholds, and SPA hydration wait."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
from pathlib import Path
import signal
import socket
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

from surebet.execution.adapters.base import SessionHealthStatus
from surebet.execution.adapters.stake import StakeDryRunAdapter
from surebet.execution.adapters.synottip import SynottipDryRunAdapter
from surebet.execution.adapters.tests_adapters import FakeElement
from surebet.execution.adapters.tipsport import TipsportDryRunAdapter
from surebet.execution.readers.models import AccessGateKind

REPO_ROOT = Path(__file__).resolve().parents[2]
BROKER_PATH = REPO_ROOT / "deploy" / "phase-b" / "pilot-broker" / "phaseb-exec-broker"
ALL_7: tuple[str, ...] = (
    "FortunaSK",
    "NikeSK",
    "Tipos",
    "Synottip",
    "MonacoBetSK",
    "Stake",
    "TipsportSK",
)


def _load_broker_module(name: str = "_exec_broker_r31c_test"):
    loader = importlib.machinery.SourceFileLoader(name, str(BROKER_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class _FakeDriver:
    def __init__(self, url: str = "about:blank") -> None:
        self._url = url

    @property
    def url(self) -> str:
        return self._url

    def park_shell(self, bookmaker: str) -> str:
        del bookmaker
        return self._url

    def park_blank(self) -> str:
        self._url = "about:blank"
        return "about:blank"


class _FakeAdapter:
    def __init__(self, bookmaker: str) -> None:
        self.bookmaker = bookmaker


class _StubROView:
    def __init__(self, url: str = "", title: str = "", *, body_text: str = "", selectors: dict[str, int] | None = None) -> None:
        self.url = url
        self._title = title
        self._body_text = body_text
        self._selectors = dict(selectors or {})

    def title(self) -> str:
        return self._title

    def locator(self, sel: str):
        selectors = self._selectors
        body_text = self._body_text

        class _Loc:
            def count(self) -> int:
                if sel == "body":
                    return 1
                return selectors.get(sel, 0)

            def inner_text(self) -> str:
                return body_text if sel == "body" else ""

            @property
            def first(self):
                return self

            def is_visible(self) -> bool:
                return self.count() > 0

        return _Loc()


class _HydratingShellDriver:
    """Scripted read-only shell driver that changes DOM/title/URL on each wait_ms step."""

    def __init__(self, steps: list[dict], *, has_wait_ms: bool = True) -> None:
        self._steps = list(steps)
        self._idx = 0
        self.wait_calls: list[int] = []
        if has_wait_ms:
            self.wait_ms = self._wait_ms  # type: ignore[assignment]

    def _cur(self) -> dict:
        return self._steps[min(self._idx, len(self._steps) - 1)]

    def _wait_ms(self, ms: int) -> None:
        self.wait_calls.append(ms)
        if self._idx < len(self._steps) - 1:
            self._idx += 1

    @property
    def url(self) -> str:
        return str(self._cur().get("url", ""))

    def title(self) -> str:
        return str(self._cur().get("title", ""))

    def query_all(self, selector: str):
        cur = self._cur()
        vis = set(cur.get("vis", ()))
        texts = dict(cur.get("texts", {}))
        attrs = cur.get("attrs", {})
        parts = [selector] + [p.strip() for p in selector.split(",") if p.strip()]
        for p in parts:
            if p in texts:
                return [FakeElement(text=texts[p], attrs=attrs.get(p))]
        for p in parts:
            if p in vis:
                return [FakeElement(attrs=attrs.get(p))]
        return []

    def readonly_page_view(self):
        cur = self._cur()
        return _StubROView(
            self.url,
            self.title(),
            body_text=str(cur.get("body_text", "")),
            selectors=cur.get("ro_selectors"),
        )


def _make_gate_verdict(
    *,
    blocked: bool = False,
    kind: AccessGateKind = AccessGateKind.NONE,
    has_login_input: bool = False,
):
    signals = MagicMock(has_login_input=has_login_input)
    return MagicMock(blocked=blocked, kind=kind, signals=signals)


class _ScriptedListenSock:
    """In-memory accept() queue for exercising serve_forever() without real listening sockets."""

    def __init__(self, server_conns: list[socket.socket], *, on_exhausted=None) -> None:
        self._queue = list(server_conns)
        self._on_exhausted = on_exhausted
        self.closed = False

    def settimeout(self, _timeout: float) -> None:
        return None

    def accept(self):
        if self._queue:
            return self._queue.pop(0), ("", 0)
        if self._on_exhausted is not None:
            self._on_exhausted()
        raise socket.timeout("done")

    def close(self) -> None:
        self.closed = True


class _FlakySubmitPool:
    """Mimics ThreadPoolExecutor raising RuntimeError on selected submit() calls."""

    def __init__(self, real_pool, fail_indices: set[int]) -> None:
        self._real = real_pool
        self._fail_indices = set(fail_indices)
        self._calls = 0

    def submit(self, fn, *args, **kwargs):
        idx = self._calls
        self._calls += 1
        if idx in self._fail_indices:
            raise RuntimeError("can't start new thread")
        return self._real.submit(fn, *args, **kwargs)

    def shutdown(self, wait: bool = True) -> None:
        self._real.shutdown(wait=wait)


class TestR31cExecBrokerResilience(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_broker_module()

    def _set_mem(self, mem_p: Path, gib: float) -> None:
        mem_p.write_text(f"MemAvailable:   {int(gib * 1024 * 1024)} kB\n", encoding="utf-8")

    def _make_pool_env(self, root: Path, *, mem_gib: float = 10.5):
        profiles_dir = root / "profiles"
        psi_p = root / "psi"
        mem_p = root / "mem"
        psi_p.write_text("some avg10=4.00 avg60=3.50 avg300=3.00 total=1\n", encoding="utf-8")
        self._set_mem(mem_p, mem_gib)

        alive: dict[str, bool] = {}
        launch_log: list[str] = []
        close_log: list[str] = []

        def _launcher(bk: str, *, pilot_guard=None):
            del pilot_guard
            prof = profiles_dir / bk
            prof.mkdir(parents=True, exist_ok=True)
            launch_log.append(bk)
            alive[bk] = True
            return {
                "adapter": _FakeAdapter(bk),
                "driver": _FakeDriver(self.mod.WARM_ALL_SHELL_URLS[bk]),
                "profile_path": prof,
                "tab_count": 1,
                "parked_url": self.mod.WARM_ALL_SHELL_URLS[bk],
                "rss_mib": 250.0,
                "alive_fn": lambda _bk=bk: bool(alive.get(_bk, False)),
                "close_fn": lambda _bk=bk: (alive.__setitem__(_bk, False), close_log.append(_bk)),
            }

        pool = self.mod._WarmBrowserPoolManager(
            profiles_dir=profiles_dir,
            proxy_config="/nonexistent/proxy.json",
            cpu_psi_path=str(psi_p),
            meminfo_path=str(mem_p),
            warm_stagger_sec=0.0,
            slot_launcher=_launcher,
        )
        return pool, mem_p, launch_log, close_log

    def test_warm_status_does_not_wait_for_unrelated_launch(self):
        with tempfile.TemporaryDirectory() as td:
            pool, _, _, _ = self._make_pool_env(Path(td), mem_gib=13)
            held, release, completed = threading.Event(), threading.Event(), threading.Event()
            state = {}
            def launch():
                with pool._slots["Synottip"].lock:
                    held.set()
                    release.wait(5)
            def observe():
                state.update(pool.warm_status(include_bookmakers=("Synottip",)))
                completed.set()
            pool.warm_sync(True, blocking=True, logged_in_bookmakers=["FortunaSK", "NikeSK"])
            holder, observer = threading.Thread(target=launch), threading.Thread(target=observe)
            holder.start()
            try:
                self.assertTrue(held.wait(2))
                observer.start()
                self.assertTrue(completed.wait(1), "health waited for a bookmaker's launch lock")
                self.assertEqual(state["browsers"]["FortunaSK"]["state"], "ready")
                self.assertEqual(state["browsers"]["Synottip"]["state"], "warming")
                self.assertIsNone(state["browsers"]["Synottip"]["parked_url"])
            finally:
                release.set()
                holder.join(3)
                if observer.ident is not None:
                    observer.join(3)
                pool.warm_teardown(reason="test_end")

    def test_ram_thresholds_10_2_admit_9_5_shed_and_9_hard_floor(self) -> None:
        self.assertEqual(self.mod.WARM_ADMIT_MIN_MEM_GIB, 10.2)
        self.assertEqual(self.mod.WARM_SLOT3_MIN_MEM_GIB, 10.2)
        self.assertEqual(self.mod.WARM_SHED_MIN_MEM_GIB, 9.5)
        self.assertEqual(self.mod.HARD_MIN_MEM_GIB, 9)

        with tempfile.TemporaryDirectory() as td:
            pool, mem_p, launch_log, close_log = self._make_pool_env(Path(td), mem_gib=10.5)
            try:
                # 1) 10.5 GiB admits all eligible logged-in slots in priority order.
                st = pool.warm_sync(True, blocking=True, logged_in_bookmakers=list(ALL_7))
                eligible = [b for b in ALL_7 if b != "MonacoBetSK"]
                self.assertEqual(launch_log, eligible)
                self.assertNotIn("MonacoBetSK", st["browsers"])
                for bk in eligible:
                    self.assertEqual(st["browsers"][bk]["state"], "ready", bk)

                # 2) At 9.5 GiB exactly, nothing is shed.
                self._set_mem(mem_p, 9.5)
                self.assertEqual(pool._maybe_shed_warm_slots(), [])
                self.assertEqual(close_log, [])

                # 3) Below 9.5 GiB sheds in reverse priority while preserving FortunaSK/NikeSK.
                self._set_mem(mem_p, 9.4)
                shed = pool._maybe_shed_warm_slots()
                self.assertEqual(shed, ["TipsportSK", "Stake", "Synottip", "Tipos"])
                self.assertEqual(close_log, ["TipsportSK", "Stake", "Synottip", "Tipos"])
                self.assertTrue(pool.has_active_slot("FortunaSK"))
                self.assertTrue(pool.has_active_slot("NikeSK"))

                # 4) 10.1 GiB denies non-primary admissions while keeping primary pair ready.
                pool.warm_sync(False, reason="reset", blocking=True)
                launch_log.clear()
                self._set_mem(mem_p, 10.1)
                st2 = pool.warm_sync(True, blocking=True, logged_in_bookmakers=list(ALL_7))
                self.assertEqual(launch_log, ["FortunaSK", "NikeSK"])
                self.assertEqual(st2["browsers"]["FortunaSK"]["state"], "ready")
                self.assertEqual(st2["browsers"]["NikeSK"]["state"], "ready")
                self.assertNotIn("MonacoBetSK", st2["browsers"])
                for bk in eligible[2:]:
                    self.assertEqual(st2["browsers"][bk]["state"], "off", bk)

                # 5) HARD_MIN_MEM_GIB == 9 allows check_host_guard at 9.5 GiB and denies at 8.9 GiB.
                self._set_mem(mem_p, 9.5)
                self.assertEqual(pool.check_host_guard(for_warm=False)[0], True)
                self.assertEqual(pool.check_host_guard(for_warm=True)[0], True)

                self._set_mem(mem_p, 8.9)
                ok_cold, code_cold, _ = pool.check_host_guard(for_warm=False)
                ok_warm, code_warm, _ = pool.check_host_guard(for_warm=True)
                self.assertFalse(ok_cold)
                self.assertEqual(code_cold, "mem_guard")
                self.assertFalse(ok_warm)
                self.assertEqual(code_warm, "mem_guard")
            finally:
                pool.close_browser()

    def test_serve_forever_survives_thread_exhaustion_and_serves_next_request(self) -> None:
        s1, c1 = socket.socketpair()
        s2, c2 = socket.socketpair()
        try:
            c2.sendall(b'{"op":"health"}\n')
            captured_sig = {}

            def _fake_signal(signum, handler):
                captured_sig[signum] = handler
                return signal.SIG_DFL

            handled = threading.Event()

            def _fake_handle(req):
                handled.set()
                return {"ok": True, "op": req.get("op")}

            def _stop_after_queue():
                handled.wait(timeout=2.0)
                captured_sig[signal.SIGTERM](signal.SIGTERM, None)

            listen_sock = _ScriptedListenSock([s1, s2], on_exhausted=_stop_after_queue)
            handler = MagicMock()
            handler.handle.side_effect = _fake_handle
            real_pool_cls = self.mod.ThreadPoolExecutor

            def _flaky_pool_factory(*args, **kwargs):
                return _FlakySubmitPool(real_pool_cls(*args, **kwargs), fail_indices={0})

            with (
                patch.object(self.mod.signal, "signal", side_effect=_fake_signal),
                patch.object(self.mod, "ThreadPoolExecutor", side_effect=_flaky_pool_factory),
                patch.object(self.mod, "_check_peer_cred", return_value=(True, "ok")),
            ):
                rc = self.mod.serve_forever(listen_sock, handler, {0})

            self.assertEqual(rc, 0)
            reply1 = json.loads(c1.recv(4096).decode("utf-8"))
            self.assertFalse(reply1["ok"])
            self.assertEqual(reply1["http_status"], 503)
            self.assertEqual(reply1["error"], "broker_thread_exhausted")

            reply2 = json.loads(c2.recv(4096).decode("utf-8"))
            self.assertTrue(reply2["ok"])
            self.assertEqual(reply2["op"], "health")
            handler.handle.assert_called_once_with({"op": "health"})
            handler.cleanup_all.assert_called_once_with(reason="broker_exit")
        finally:
            for sock in (c1, c2, s1, s2):
                try:
                    sock.close()
                except OSError:
                    pass

    def test_serve_forever_survives_oserror_on_503_send_and_close(self) -> None:
        s1 = MagicMock(spec=socket.socket)
        s1.close.side_effect = OSError("bad fd")
        s2, c2 = socket.socketpair()
        try:
            c2.sendall(b'{"op":"health"}\n')
            captured_sig = {}

            def _fake_signal(signum, handler):
                captured_sig[signum] = handler
                return signal.SIG_DFL

            handled = threading.Event()

            def _fake_handle(req):
                handled.set()
                return {"ok": True, "op": req.get("op")}

            def _stop_after_queue():
                handled.wait(timeout=2.0)
                captured_sig[signal.SIGTERM](signal.SIGTERM, None)

            listen_sock = _ScriptedListenSock([s1, s2], on_exhausted=_stop_after_queue)
            handler = MagicMock()
            handler.handle.side_effect = _fake_handle
            real_pool_cls = self.mod.ThreadPoolExecutor

            with (
                patch.object(self.mod.signal, "signal", side_effect=_fake_signal),
                patch.object(self.mod, "ThreadPoolExecutor", side_effect=lambda *a, **kw: _FlakySubmitPool(real_pool_cls(*a, **kw), fail_indices={0})),
                patch.object(self.mod, "_sendall_bounded", side_effect=[OSError("broken pipe"), True]) as mock_send,
                patch.object(self.mod, "_check_peer_cred", return_value=(True, "ok")),
            ):
                rc = self.mod.serve_forever(listen_sock, handler, {0})

            self.assertEqual(rc, 0)
            self.assertEqual(mock_send.call_count, 2)
            s1.close.assert_called_once()
            handler.handle.assert_called_once_with({"op": "health"})
        finally:
            for sock in (c2, s2):
                try:
                    sock.close()
                except OSError:
                    pass

    def test_warm_sync_survives_thread_start_runtime_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pool, _mem_p, launch_log, _close_log = self._make_pool_env(Path(td), mem_gib=12.0)
            try:
                with patch.object(threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
                    st = pool.warm_sync(True, blocking=False, logged_in_bookmakers=list(ALL_7))

                self.assertFalse(pool._warming_active)
                self.assertIsNone(pool._warm_thread)
                self.assertEqual(launch_log, [])
                self.assertNotEqual(st["state"], "warming")
                self.assertEqual(st["state"], "degraded")

                # Next warm_sync recovers cleanly once thread creation works again.
                st2 = pool.warm_sync(True, blocking=True, logged_in_bookmakers=["FortunaSK", "NikeSK"])
                self.assertEqual(launch_log, ["FortunaSK", "NikeSK"])
                self.assertEqual(st2["browsers"]["FortunaSK"]["state"], "ready")
                self.assertEqual(st2["browsers"]["NikeSK"]["state"], "ready")
            finally:
                pool.close_browser()

    def test_sendall_bounded_handles_settimeout_oserror(self) -> None:
        bad_sock = MagicMock(spec=socket.socket)
        bad_sock.settimeout.side_effect = OSError("bad file descriptor")
        self.assertFalse(self.mod._sendall_bounded(bad_sock, b"hello\n"))

    def test_tier23_hydration_delayed_auth_guest_and_timeout(self) -> None:
        cases = [
            (
                "Synottip",
                SynottipDryRunAdapter,
                "https://sport.synottip.sk/",
                {
                    "vis": {'a[data-test-role="menu__toggle menu__toggle--player"]', 'a[data-test-role="header--deposit"]'},
                    "texts": {'header .info-panel__i-konto span[data-test-role~="player-account__balance--money"]': "123,45 €"},
                },
                {"vis": {'[data-test-role="login"]'}},
                12345,
            ),
            (
                "TipsportSK",
                TipsportDryRunAdapter,
                "https://www.tipsport.sk/",
                {
                    "vis": {'div[class*="ClientMenu-styled__Avatar"]', 'a[href="/moj-ucet/vlozit-peniaze"]'},
                    "texts": {'span[class*="ClientMenu-styled__AccountState"]': "67,89 €"},
                },
                {"vis": {"button#loginBtn"}},
                6789,
            ),
            (
                "Stake",
                StakeDryRunAdapter,
                "https://stake.com/",
                {
                    "vis": {'[data-testid="wallet-button"]'},
                    "texts": {'[data-testid="wallet-button"]': "EUR 42.50"},
                },
                {"vis": {'[data-testid="login-link"]'}},
                4250,
            ),
        ]

        clear_gate = _make_gate_verdict()
        for bk, ad_cls, url, auth_step, guest_step, exp_balance in cases:
            ad = object.__new__(ad_cls)
            ad._event_id = None
            if bk == "Synottip":
                ad._wrapper = lambda: None

            with self.subTest(bookmaker=bk, scenario="delayed_auth"):
                drv = _HydratingShellDriver([{"url": url}, {"url": url}, {"url": url, **auth_step}])
                with patch("surebet.execution.readers.waf.detect_access_gate", return_value=clear_gate):
                    res = self.mod._check_tier23_shell_session_health(bk, drv, ad, {"status": 200})
                self.assertEqual(res.status, SessionHealthStatus.LOGGED_IN)
                self.assertTrue(res.logged_in)
                self.assertEqual(res.balance_minor, exp_balance)
                self.assertEqual(drv.wait_calls, [150, 150])

            with self.subTest(bookmaker=bk, scenario="conflicting_currency"):
                (selector,) = auth_step["texts"]
                step = {"url": url, **auth_step, "attrs": {selector: {"data-currency": "USD"}}}
                drv = _HydratingShellDriver([{"url": url}, step])
                with patch("surebet.execution.readers.waf.detect_access_gate", return_value=clear_gate):
                    res = self.mod._check_tier23_shell_session_health(bk, drv, ad, {"status": 200})
                self.assertEqual(res.status, SessionHealthStatus.LOGGED_IN)
                self.assertTrue(res.logged_in)
                self.assertTrue(res.balance_minor is None)

            with self.subTest(bookmaker=bk, scenario="delayed_guest"):
                drv = _HydratingShellDriver([{"url": url}, {"url": url, **guest_step}])
                with (
                    patch("surebet.execution.readers.waf.detect_access_gate", return_value=clear_gate),
                    patch.object(self.mod, "_extract_shell_balance_minor") as mock_bal,
                ):
                    res = self.mod._check_tier23_shell_session_health(bk, drv, ad, {"status": 200})
                self.assertEqual(res.status, SessionHealthStatus.LOGGED_OUT)
                self.assertFalse(res.logged_in)
                self.assertIsNone(res.balance_minor)
                mock_bal.assert_not_called()
                self.assertEqual(drv.wait_calls, [150])

            with self.subTest(bookmaker=bk, scenario="never_hydrates_wait_ms"):
                drv = _HydratingShellDriver([{"url": url}])
                with (
                    patch("surebet.execution.readers.waf.detect_access_gate", return_value=clear_gate),
                    patch.object(self.mod, "_extract_shell_balance_minor") as mock_bal,
                ):
                    res = self.mod._check_tier23_shell_session_health(bk, drv, ad, {"status": 200})
                # Neither account nor login link: proof of nothing, so no auto-login may follow.
                self.assertEqual(res.status, SessionHealthStatus.NEEDS_ATTENTION)
                self.assertFalse(res.logged_in)
                self.assertIsNone(res.balance_minor)
                mock_bal.assert_not_called()
                self.assertEqual(len(drv.wait_calls), 26)
                self.assertTrue(all(ms == 150 for ms in drv.wait_calls))

        # Verify fallback to time.sleep(0.15) when drv.wait_ms is not callable.
        ad_stake = object.__new__(StakeDryRunAdapter)
        ad_stake._event_id = None
        drv_no_wait = _HydratingShellDriver([{"url": "https://stake.com/"}], has_wait_ms=False)
        with (
            patch("surebet.execution.readers.waf.detect_access_gate", return_value=clear_gate),
            patch.object(self.mod.time, "sleep") as mock_sleep,
        ):
            res = self.mod._check_tier23_shell_session_health("Stake", drv_no_wait, ad_stake, {"status": 200})
        self.assertEqual(res.status, SessionHealthStatus.NEEDS_ATTENTION)
        self.assertEqual(mock_sleep.call_count, 26)
        self.assertTrue(all(c.args == (0.15,) for c in mock_sleep.call_args_list))

        # Verify Synottip delayed wrapper hydration.
        ad_syn = object.__new__(SynottipDryRunAdapter)
        ad_syn._event_id = None
        wrapper_seq = iter([None, None, [True]])
        ad_syn._wrapper = lambda: next(wrapper_seq, [True])
        drv_syn = _HydratingShellDriver(
            [
                {"url": "https://sport.synottip.sk/"},
                {"url": "https://sport.synottip.sk/"},
                {"url": "https://sport.synottip.sk/", "texts": {'header .info-panel__i-konto span[data-test-role~="player-account__balance--money"]': "10,00 €"}},
            ]
        )
        with patch("surebet.execution.readers.waf.detect_access_gate", return_value=clear_gate):
            res_syn = self.mod._check_tier23_shell_session_health("Synottip", drv_syn, ad_syn, {"status": 200})
        self.assertEqual(res_syn.status, SessionHealthStatus.LOGGED_IN)
        self.assertEqual(res_syn.balance_minor, 1000)
        self.assertEqual(drv_syn.wait_calls, [150, 150])

    def test_tier23_hydration_delayed_waf_login_chyba_and_origin_fail_closed(self) -> None:
        clear_gate = _make_gate_verdict()
        waf_gate = _make_gate_verdict(blocked=True, kind=AccessGateKind.CLOUDFLARE_WAF)
        login_gate = _make_gate_verdict(has_login_input=True)

        # Delayed WAF appearing alongside an auth marker MUST return NEEDS_ATTENTION.
        ad_stake = object.__new__(StakeDryRunAdapter)
        ad_stake._event_id = None
        drv_waf = _HydratingShellDriver(
            [
                {"url": "https://stake.com/"},
                {"url": "https://stake.com/", "vis": {'[data-testid="wallet-button"]'}},
            ]
        )
        with patch("surebet.execution.readers.waf.detect_access_gate", side_effect=[clear_gate, waf_gate]):
            res_waf = self.mod._check_tier23_shell_session_health("Stake", drv_waf, ad_stake, {"status": 200})
        self.assertEqual(res_waf.status, SessionHealthStatus.NEEDS_ATTENTION)
        self.assertFalse(res_waf.logged_in)
        self.assertEqual(res_waf.gate, AccessGateKind.CLOUDFLARE_WAF)
        self.assertIsNone(res_waf.balance_minor)
        self.assertEqual(drv_waf.wait_calls, [150])

        # A late login input alongside the account marker cannot authorize a login.
        ad_syn = object.__new__(SynottipDryRunAdapter)
        ad_syn._event_id = None
        ad_syn._wrapper = lambda: None
        drv_login = _HydratingShellDriver(
            [
                {"url": "https://sport.synottip.sk/"},
                {"url": "https://sport.synottip.sk/", "vis": {'a[data-test-role="menu__toggle menu__toggle--player"]', 'a[data-test-role="header--deposit"]'}},
            ]
        )
        with patch("surebet.execution.readers.waf.detect_access_gate", side_effect=[clear_gate, login_gate]):
            res_login = self.mod._check_tier23_shell_session_health("Synottip", drv_login, ad_syn, {"status": 200})
        self.assertEqual(res_login.status, SessionHealthStatus.NEEDS_ATTENTION)
        self.assertEqual(res_login.attention_reason, "conflicting_session")
        self.assertFalse(res_login.logged_in)
        self.assertIsNone(res_login.balance_minor)
        self.assertEqual(drv_login.wait_calls, [150])

        # Initial Tipsport 'chyba' title skips hydration wait completely.
        ad_tip = object.__new__(TipsportDryRunAdapter)
        ad_tip._event_id = None
        drv_chyba_now = _HydratingShellDriver([{"url": "https://www.tipsport.sk/", "title": "Tipsport | Chyba"}])
        with patch("surebet.execution.readers.waf.detect_access_gate", return_value=clear_gate):
            res_chyba_now = self.mod._check_tier23_shell_session_health("TipsportSK", drv_chyba_now, ad_tip, {"status": 200})
        self.assertEqual(res_chyba_now.status, SessionHealthStatus.NEEDS_ATTENTION)
        self.assertEqual(drv_chyba_now.wait_calls, [])

        # Delayed Tipsport 'chyba' title fails closed to NEEDS_ATTENTION.
        drv_chyba_later = _HydratingShellDriver(
            [
                {"url": "https://www.tipsport.sk/"},
                {"url": "https://www.tipsport.sk/", "title": "Tipsport | Chyba"},
            ]
        )
        with patch("surebet.execution.readers.waf.detect_access_gate", return_value=clear_gate):
            res_chyba_later = self.mod._check_tier23_shell_session_health("TipsportSK", drv_chyba_later, ad_tip, {"status": 200})
        self.assertEqual(res_chyba_later.status, SessionHealthStatus.NEEDS_ATTENTION)
        self.assertEqual(res_chyba_later.attention_reason, "tipsport_error_page")
        self.assertEqual(drv_chyba_later.wait_calls, [150])

        # Delayed logout-rg redirect fails closed to LOGGED_OUT; unexpected origin to NEEDS_ATTENTION.
        drv_logout_rg = _HydratingShellDriver(
            [
                {"url": "https://www.tipsport.sk/"},
                {"url": "https://www.tipsport.sk/logout-rg", "vis": {'[data-atid*="logout" i]'}},
            ]
        )
        with patch("surebet.execution.readers.waf.detect_access_gate", return_value=clear_gate):
            res_rg = self.mod._check_tier23_shell_session_health("TipsportSK", drv_logout_rg, ad_tip, {"status": 200})
        self.assertEqual(res_rg.status, SessionHealthStatus.LOGGED_OUT)
        self.assertEqual(res_rg.detail, "logout_rg")

        drv_bad_origin = _HydratingShellDriver(
            [
                {"url": "https://stake.com/"},
                {"url": "https://evil.example/", "vis": {'[data-testid="wallet-button"]'}},
            ]
        )
        with patch("surebet.execution.readers.waf.detect_access_gate", return_value=clear_gate):
            res_bad = self.mod._check_tier23_shell_session_health("Stake", drv_bad_origin, ad_stake, {"status": 200})
        self.assertEqual(res_bad.status, SessionHealthStatus.NEEDS_ATTENTION)
        self.assertEqual(res_bad.attention_reason, "unexpected_origin")

        # Initial HTTP >= 400 / navigation error / logout-rg / blocked gate / login input do NOT wait.
        for meta, gate_v, url in (
            ({"status": 403}, clear_gate, "https://stake.com/"),
            ({"status": 200, "error_text": "timeout"}, clear_gate, "https://stake.com/"),
            ({"status": 200}, clear_gate, "https://stake.com/logout-rg"),
            ({"status": 200}, waf_gate, "https://stake.com/"),
            ({"status": 200}, login_gate, "https://stake.com/"),
        ):
            drv_now = _HydratingShellDriver([{"url": url}])
            with patch("surebet.execution.readers.waf.detect_access_gate", return_value=gate_v):
                self.mod._check_tier23_shell_session_health("Stake", drv_now, ad_stake, meta)
            self.assertEqual(drv_now.wait_calls, [], (meta, url))


if __name__ == "__main__":
    unittest.main()
