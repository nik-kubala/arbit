"""R31c Track B offline unit tests: exec-broker thread-exhaustion resilience, RAM thresholds, and SPA hydration wait."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import fcntl
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import signal
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from surebet.execution.adapters.base import SessionHealthStatus
from surebet.execution.adapters.stake import StakeDryRunAdapter
from surebet.execution.adapters.synottip import SynottipDryRunAdapter
from surebet.execution.adapters.tests_adapters import FakeElement
from surebet.execution.adapters.tipsport import TipsportDryRunAdapter
from surebet.execution.pilot_exec_bridge import UnixSocketExecClient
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

    def _make_handler_env(
        self,
        root: Path,
        *,
        mem_gib: float = 10.5,
        on_close=None,
    ):
        profiles_dir = root / "profiles"
        audit_dir = root / "audit"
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

            def _close(_bk: str = bk) -> None:
                if on_close is not None:
                    on_close(_bk)
                alive[_bk] = False
                close_log.append(_bk)

            return {
                "adapter": _FakeAdapter(bk),
                "driver": _FakeDriver(self.mod.WARM_ALL_SHELL_URLS[bk]),
                "profile_path": prof,
                "tab_count": 1,
                "parked_url": self.mod.WARM_ALL_SHELL_URLS[bk],
                "rss_mib": 250.0,
                "alive_fn": lambda _bk=bk: bool(alive.get(_bk, False)),
                "close_fn": _close,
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
            audit_dir=audit_dir,
            profiles_dir=profiles_dir,
            proxy_config="/nonexistent/proxy.json",
            lock_file=None,
            cpu_psi_path=str(psi_p),
            meminfo_path=str(mem_p),
            warm_stagger_sec=0.0,
            env={"PHASE_B_LIVE_EXECUTION": "0"},
            browser_manager=pool,
        )
        return pool, handler, mem_p, alive, launch_log, close_log

    def _wait_until(self, predicate, *, timeout: float = 2.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.01)
        return bool(predicate())

    def test_stopped_guard_allows_cold_launch_only_for_committed_v2_operation(self):
        from .tests_pilot_limits_v2 import PAIR, plan_v2
        with tempfile.TemporaryDirectory() as td:
            pool, handler, mem, _, launched, _ = self._make_handler_env(Path(td))
            try:
                reply = handler.handle(dict(op="start_attempt", attempt_id="dry_cold", dry_run=True,
                                            pair=list(PAIR), pilot_plan=plan_v2()))
                self.assertTrue(reply["ok"], reply.get("error"))
                handler._stopping = lambda: True
                handler._emergency = lambda: False
                handler.drain_active()
                self._set_mem(mem, 7.0)
                with self.assertRaises(RuntimeError):
                    handler._acquire_bookmaker(PAIR[0])
                handler._bookmaker_op_in_flight.update(PAIR)
                with self.assertRaises(RuntimeError):
                    handler._acquire_bookmaker("Tipos")
                with self.assertRaises(RuntimeError):
                    pool._launch_slot_locked(pool._slots[PAIR[0]])
                with patch.object(handler, "_emergency", return_value=True), self.assertRaises(RuntimeError):
                    handler._acquire_bookmaker(PAIR[0])
                for bk in PAIR:
                    self.assertEqual(handler._acquire_bookmaker(bk)[2], "cold_fallback")
                self.assertEqual(launched, list(PAIR))
            finally:
                handler._bookmaker_op_in_flight.clear()
                handler.cleanup_all()

    def test_deferred_warm_unlock_after_confirmed_ram_shed(self) -> None:
        closing, release = threading.Event(), threading.Event()

        def closing_tipos(book):
            if book == "Tipos":
                closing.set()
                release.wait(5)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pool, handler, mem, *_ = self._make_handler_env(root, on_close=closing_tipos)
            handler._lock_file = root / "broker.lock"
            try:
                pool.warm_sync(True, blocking=True, logged_in_bookmakers=["FortunaSK", "NikeSK", "Tipos"])
                pool._slots["Tipos"].proc = MagicMock()
                pool._slots["Tipos"].proc.poll.return_value = 0
                self.assertTrue(handler._acquire_warm_lock("warm-NikeSK"))
                self._set_mem(mem, 9.4)
                handler.handle({"op": "health"})
                self.assertTrue(closing.wait(2))
                worker = pool._maint_thread
                handler._release_warm_lock()
                with handler._lock_file.open("r+") as other:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    release.set()
                    worker.join(3)
                    self.assertFalse(worker.is_alive())
                    self.assertFalse(pool.has_unconfirmed_close)
                    started = handler.handle({"op": "start_attempt", "attempt_id": "att_after_shed", "dry_run": True})
                    self.assertTrue(started["ok"], started.get("error"))
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                release.set()
                handler.cleanup_all(reason="test_end")

    def test_listener_serves_health_during_idle_expiry(self) -> None:
        closing, release = threading.Event(), threading.Event()

        def slow_close(_):
            closing.set()
            release.wait(5)

        with tempfile.TemporaryDirectory() as td, socket.socket(socket.AF_UNIX) as listener:
            root = Path(td)
            pool, handler, *_ = self._make_handler_env(root, on_close=slow_close)
            pool.warm_sync(True, blocking=True, logged_in_bookmakers=["FortunaSK", "NikeSK"])
            self.assertTrue(handler.handle({"op": "start_attempt", "attempt_id": "att_socket_idle", "dry_run": True})["ok"])
            handler._last_activity_ts -= self.mod.DEFAULT_ATTEMPT_IDLE_SEC + 1
            path = root / "exec.sock"
            listener.bind(str(path))
            listener.listen(4)
            signals = {}
            with patch.object(self.mod.signal, "signal", side_effect=signals.__setitem__), \
                    ThreadPoolExecutor(max_workers=1) as server:
                serving = server.submit(self.mod.serve_forever, listener, handler, {os.geteuid()})
                try:
                    self.assertTrue(closing.wait(2))
                    reply = UnixSocketExecClient(path).health(timeout_sec=0.8)
                    self.assertTrue(reply["ok"], reply.get("error"))
                    self.assertFalse(handler.handle({"op": "start_attempt", "attempt_id": "att_too_early", "dry_run": True})["ok"])
                finally:
                    release.set()
                    signals[signal.SIGTERM](signal.SIGTERM, None)
                    self.assertEqual(serving.result(timeout=5), 0)
            self.assertIsNone(handler._active_attempt_id)

    def test_health_handler_does_not_block_on_slow_ram_shed_and_preserves_protection(self) -> None:
        close_started = threading.Event()
        release_close = threading.Event()

        def _slow_close(bk: str) -> None:
            del bk
            close_started.set()
            release_close.wait(timeout=3.0)

        with tempfile.TemporaryDirectory() as td:
            pool, handler, mem_p, _alive, _launch_log, close_log = self._make_handler_env(
                Path(td), mem_gib=10.5, on_close=_slow_close
            )
            sock_path = Path("/tmp") / f"sb_r31c_h_{os.getpid()}.sock"
            if sock_path.exists():
                sock_path.unlink()
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            stop_ev = threading.Event()
            srv_thread: threading.Thread | None = None
            try:
                pool.warm_sync(True, blocking=True, logged_in_bookmakers=list(ALL_7))
                self._set_mem(mem_p, 9.4)

                listener.bind(str(sock_path))
                os.chmod(str(sock_path), 0o600)
                listener.listen(4)
                listener.settimeout(0.1)

                def _serve_sock() -> None:
                    allowed = {os.geteuid()}
                    with ThreadPoolExecutor(max_workers=4, thread_name_prefix="test-exec-rpc") as rpc_pool:
                        while not stop_ev.is_set():
                            try:
                                conn, _ = listener.accept()
                            except socket.timeout:
                                continue
                            except OSError:
                                break
                            rpc_pool.submit(
                                self.mod._handle_client_conn,
                                conn,
                                handler,
                                allowed,
                                stop_ev.is_set,
                            )

                srv_thread = threading.Thread(target=_serve_sock, daemon=True)
                srv_thread.start()

                t0 = time.monotonic()
                res_health = handler.handle({"op": "health"})
                elapsed_health = time.monotonic() - t0
                self.assertTrue(res_health["ok"])
                self.assertLess(elapsed_health, 0.5, f"health blocked for {elapsed_health:.2f}s during low-RAM shed")

                t1 = time.monotonic()
                res_ws = handler.handle({"op": "warm_status"})
                elapsed_ws = time.monotonic() - t1
                self.assertTrue(res_ws["ok"])
                self.assertLess(elapsed_ws, 0.5, f"warm_status blocked for {elapsed_ws:.2f}s during low-RAM shed")

                ec = UnixSocketExecClient(sock_path)
                t2 = time.monotonic()
                res_rpc = ec.health(timeout_sec=0.8)
                elapsed_rpc = time.monotonic() - t2
                self.assertTrue(res_rpc["ok"], res_rpc)
                self.assertLess(elapsed_rpc, 0.8)

                self.assertTrue(close_started.wait(timeout=1.0), "background RAM shed did not start")

                maint_starts: list[str] = []
                real_start = threading.Thread.start

                def _spy_start(thread_self: threading.Thread) -> None:
                    if thread_self.name.startswith("exec-warm-maint"):
                        maint_starts.append(thread_self.name)
                    real_start(thread_self)

                t3 = time.monotonic()
                with patch.object(threading.Thread, "start", _spy_start):
                    for _ in range(15):
                        r = handler.handle({"op": "health"})
                        self.assertTrue(r["ok"])
                elapsed_burst = time.monotonic() - t3
                self.assertLess(elapsed_burst, 0.5, f"health burst blocked for {elapsed_burst:.2f}s")
                self.assertLessEqual(len(maint_starts), 1, maint_starts)

                release_close.set()
                expected_shed = ["TipsportSK", "Stake", "Synottip", "Tipos"]
                self.assertTrue(
                    self._wait_until(lambda: close_log == expected_shed, timeout=2.0),
                    f"expected shed {expected_shed}, got {close_log}",
                )
                self.assertTrue(
                    self._wait_until(
                        lambda: handler.handle({"op": "health"})["warm_pool"]["state"] == "ready",
                        timeout=2.0,
                    )
                )
                snap = handler.handle({"op": "health"})["warm_pool"]
                for kept in ("FortunaSK", "NikeSK"):
                    self.assertEqual(snap["browsers"][kept]["state"], "ready", kept)
                for shed_bk in expected_shed:
                    self.assertEqual(snap["browsers"][shed_bk]["state"], "off", shed_bk)

                maint_starts.clear()
                with patch.object(threading.Thread, "start", _spy_start):
                    r_after = handler.handle({"op": "health"})
                self.assertTrue(r_after["ok"])
                self.assertEqual(maint_starts, [])
            finally:
                release_close.set()
                stop_ev.set()
                try:
                    listener.close()
                except OSError:
                    pass
                if srv_thread is not None:
                    srv_thread.join(timeout=3.0)
                if sock_path.exists():
                    try:
                        sock_path.unlink()
                    except OSError:
                        pass
                handler.cleanup_all(reason="test_end")

    def test_health_handler_does_not_block_on_dead_slot_liveness_close(self) -> None:
        close_started = threading.Event()
        release_close = threading.Event()

        def _slow_close(bk: str) -> None:
            if bk == "Synottip":
                close_started.set()
                release_close.wait(timeout=3.0)

        with tempfile.TemporaryDirectory() as td:
            pool, handler, _mem_p, alive, _launch_log, close_log = self._make_handler_env(
                Path(td), mem_gib=10.5, on_close=_slow_close
            )
            try:
                pool.warm_sync(True, blocking=True, logged_in_bookmakers=["FortunaSK", "NikeSK", "Synottip"])
                alive["Synottip"] = False

                t0 = time.monotonic()
                res = handler.handle({"op": "health"})
                elapsed = time.monotonic() - t0
                self.assertTrue(res["ok"])
                self.assertLess(elapsed, 0.5, f"health blocked for {elapsed:.2f}s on dead slot close")
                wp = res["warm_pool"]
                self.assertEqual(wp["state"], "degraded")
                self.assertEqual(wp["browsers"]["Synottip"]["state"], "error")
                self.assertEqual(wp["browsers"]["Synottip"]["last_error"], "browser_process_exited")
                self.assertEqual(wp["browsers"]["FortunaSK"]["state"], "ready")
                self.assertEqual(wp["browsers"]["NikeSK"]["state"], "ready")

                self.assertTrue(close_started.wait(timeout=1.0), "background dead-slot reap did not start")

                maint_starts: list[str] = []
                real_start = threading.Thread.start

                def _spy_start(thread_self: threading.Thread) -> None:
                    if thread_self.name.startswith("exec-warm-maint"):
                        maint_starts.append(thread_self.name)
                    real_start(thread_self)

                t1 = time.monotonic()
                with patch.object(threading.Thread, "start", _spy_start):
                    res2 = handler.handle({"op": "health"})
                elapsed2 = time.monotonic() - t1
                self.assertTrue(res2["ok"])
                self.assertLess(elapsed2, 0.5)
                self.assertEqual(maint_starts, [])
                self.assertEqual(res2["warm_pool"]["browsers"]["Synottip"]["state"], "error")
                self.assertEqual(res2["warm_pool"]["browsers"]["Synottip"]["last_error"], "browser_process_exited")

                release_close.set()
                self.assertTrue(self._wait_until(lambda: "Synottip" in close_log, timeout=2.0))
                self.assertTrue(
                    self._wait_until(lambda: pool._slots["Synottip"].adapter is None, timeout=2.0)
                )
                self.assertEqual(pool._slots["Synottip"].state, "error")
            finally:
                release_close.set()
                handler.cleanup_all(reason="test_end")

    def test_health_handler_does_not_block_during_teardown_or_idle_expiry(self) -> None:
        with self.subTest(scenario="concurrent_warm_teardown"):
            close_started = threading.Event()
            release_close = threading.Event()

            def _slow_close(bk: str) -> None:
                del bk
                close_started.set()
                release_close.wait(timeout=3.0)

            with tempfile.TemporaryDirectory() as td:
                pool, handler, _mem_p, _alive, _launch_log, _close_log = self._make_handler_env(
                    Path(td), mem_gib=10.5, on_close=_slow_close
                )
                td_res: dict[str, object] = {}
                td_thread: threading.Thread | None = None
                try:
                    pool.warm_sync(True, blocking=True, logged_in_bookmakers=["FortunaSK", "NikeSK"])
                    td_thread = threading.Thread(
                        target=lambda: td_res.update(
                            handler.handle({"op": "warm_teardown", "reason": "test_teardown"})
                        ),
                        daemon=True,
                    )
                    td_thread.start()
                    self.assertTrue(close_started.wait(timeout=1.0))

                    maint_starts: list[str] = []
                    real_start = threading.Thread.start

                    def _spy_start(thread_self: threading.Thread) -> None:
                        if thread_self.name.startswith("exec-warm-maint"):
                            maint_starts.append(thread_self.name)
                        real_start(thread_self)

                    t0 = time.monotonic()
                    with patch.object(threading.Thread, "start", _spy_start):
                        res = handler.handle({"op": "health"})
                    elapsed = time.monotonic() - t0
                    self.assertTrue(res["ok"])
                    self.assertLess(elapsed, 0.5)
                    self.assertEqual(res["warm_pool"]["state"], "tearing_down")
                    self.assertEqual(maint_starts, [])

                    release_close.set()
                    td_thread.join(timeout=3.0)
                    self.assertFalse(td_thread.is_alive())
                    self.assertTrue(td_res.get("ok"), td_res)
                    self.assertEqual(handler.handle({"op": "health"})["warm_pool"]["state"], "off")
                finally:
                    release_close.set()
                    if td_thread is not None:
                        td_thread.join(timeout=3.0)
                    handler.cleanup_all(reason="test_end")

        with self.subTest(scenario="idle_active_attempt"):
            close_started = threading.Event()
            release_close = threading.Event()

            def _slow_close(bk: str) -> None:
                del bk
                close_started.set()
                release_close.wait(timeout=3.0)

            with tempfile.TemporaryDirectory() as td:
                pool, handler, _mem_p, _alive, _launch_log, _close_log = self._make_handler_env(
                    Path(td), mem_gib=10.5, on_close=_slow_close
                )
                try:
                    pool.warm_sync(True, blocking=True, logged_in_bookmakers=["FortunaSK", "NikeSK"])
                    started = handler.handle(
                        {"op": "start_attempt", "attempt_id": "att_r31c_idle_health", "dry_run": True}
                    )
                    self.assertTrue(started["ok"], started)
                    with handler._state_lock:
                        handler._last_activity_ts = time.monotonic() - (self.mod.DEFAULT_ATTEMPT_IDLE_SEC + 10.0)

                    t0 = time.monotonic()
                    res = handler.handle({"op": "health"})
                    elapsed = time.monotonic() - t0
                    self.assertTrue(res["ok"])
                    self.assertLess(elapsed, 0.5, f"health blocked for {elapsed:.2f}s on idle expiry")
                    self.assertFalse(close_started.is_set(), "health triggered synchronous idle-expiry teardown")
                finally:
                    release_close.set()
                    handler.cleanup_all(reason="test_end")

    def test_health_handler_survives_maintenance_thread_exhaustion_and_recovers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pool, handler, mem_p, _alive, _launch_log, close_log = self._make_handler_env(
                Path(td), mem_gib=10.5
            )
            try:
                pool.warm_sync(True, blocking=True, logged_in_bookmakers=["FortunaSK", "NikeSK", "Tipos"])
                self._set_mem(mem_p, 9.4)

                with patch.object(threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
                    res = handler.handle({"op": "health"})

                self.assertTrue(res["ok"])
                self.assertFalse(pool._maint_active)
                self.assertIsNone(pool._maint_thread)
                self.assertEqual(close_log, [])

                res2 = handler.handle({"op": "health"})
                self.assertTrue(res2["ok"])
                self.assertTrue(self._wait_until(lambda: close_log == ["Tipos"], timeout=2.0), close_log)
                self.assertTrue(pool.has_active_slot("FortunaSK"))
                self.assertTrue(pool.has_active_slot("NikeSK"))
                self.assertFalse(pool.has_active_slot("Tipos"))
            finally:
                handler.cleanup_all(reason="test_end")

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
