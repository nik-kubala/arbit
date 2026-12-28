"""Account STOP is independent of collection, saved logins and both optional sockets."""
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import io
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urljoin

from .. import bookmaker_registry as registry
from ..inspector import pilot_routes
from ..inspector.server import RouteRegistry
from ..inspector.tests_pilot_routes import GET_CREDS, ORIGIN, POST_CREDS, _write_auth
from . import chrome_routes, pilot_engine
from . import tests_pilot_bounded_dry as dry
from .adapters import relogin
from .adapters.driver import ActiveCdpPageDriver
from .pilot_contracts import PilotAdapterAnomalyError, PilotAnomalyCode, PilotPreconditionError
from .readers import cli as readonly_cli
from .tests_r30_dynamic_warm_pool import _FakeCdpClient, _FakeDriver

STOP = "MonacoBetSK"
NOW = dry.NOW


class DirectAccountAccessStop(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(registry, "ACCOUNT_STOP_DIR", self.root))
        self.env = {"PHASE_B_LIVE_EXECUTION": "0", "PHASE_B_READONLY_ONLY": "1"}
        self.enterContext(patch.dict(os.environ, self.env, clear=True))

    def load(self, relative):
        path = Path(__file__).resolve().parents[2] / "deploy/phase-b" / relative
        loader = SourceFileLoader("stop_" + path.name, str(path))
        module = module_from_spec(spec_from_loader(loader.name, loader))
        self.enterContext(patch.dict(sys.modules, {loader.name: module}))
        loader.exec_module(module)
        return module

    def test_vnc_start_runner_and_probe_stop_before_profile(self):
        vnc = self.load("readonly-pilot/bin/vnc-login-profile")
        for fn, argv in (
            (vnc._cmd_start, ["start", STOP]),
            (vnc._cmd_run_session, ["_run-session", "--bookmaker", STOP]),
            (vnc._cmd_check_session, ["check-session", STOP, "--mode", "probe"]),
            (vnc._cmd_run_session, ["_run-session", "--bookmaker", "TipsportSK",
                                    "--url", registry.LOGIN_URLS[STOP]]),
        ):
            args = vnc._build_parser(self.env).parse_args(argv)
            with self.subTest(operation=fn.__name__, book=args.bookmaker), \
                    patch.object(vnc.os, "geteuid", return_value=65534), \
                    patch.object(vnc, "resolve_persistent_profile_dir", side_effect=AssertionError("profile")), \
                    patch.object(vnc, "_resolve_profile_strictly_inside_root", side_effect=AssertionError("profile")), \
                    self.assertRaisesRegex(vnc.VncLoginFailure, "access_stop"):
                fn(args, self.env)

    def test_direct_cli_rejects_stopped_book_or_destination_before_profile(self):
        for path, opts in (
            ("readonly-pilot/bin/phaseb-session-probe", []),
            ("pilot-broker/phaseb-session-relogin", ["--action", "keepalive"]),
            ("pilot-broker/phaseb-session-relogin", ["--action", "relogin"]),
        ):
            cli = self.load(path)
            for args in ([STOP], ["TipsportSK", "--url", registry.LOGIN_URLS[STOP]]):
                out = io.StringIO()
                with self.subTest(helper=path, book=args[0], action=opts), \
                        patch.object(cli, "_resolve_profile_dir", side_effect=AssertionError("profile")) as profile, \
                        redirect_stdout(out), redirect_stderr(out):
                    rc = cli.main([*opts, "--bookmaker", *args])
                    self.assertFalse(profile.called)
                    self.assertNotEqual(rc, 0)
                    self.assertIn("access_stop", out.getvalue())

    def test_direct_adapter_stops_before_navigation_or_dom(self):
        driver = SimpleNamespace(goto=lambda *a, **kw: self.fail("navigated"))
        for run in (relogin.run_session_keepalive, relogin.run_autofill_relogin):
            with self.subTest(run=run.__name__), self.assertRaisesRegex(RuntimeError, "access_stop"):
                run(driver, STOP)
            with self.subTest(run=run.__name__, destination=True), self.assertRaisesRegex(RuntimeError, "access_stop"):
                run(driver, "NikeSK", target_url=registry.LOGIN_URLS[STOP])

    def test_readonly_smoke_probe_cannot_open_an_account_profile(self):
        wrapper = self.load("readonly-pilot/bin/phaseb-ro-probe")
        # Verify the original default targets without handing the stopped account to a child.
        self.assertEqual(wrapper.DEFAULT_BOOKMAKER_URLS[STOP], "https://kurzy.monacobet.sk/kurzy")
        self.assertEqual(wrapper.DEFAULT_ALLOWED_FRAME_ORIGINS[STOP], ("https://ibet-monaco.dualsoft.bet",))
        self.assertTrue(registry.account_destination_stopped(wrapper.DEFAULT_ALLOWED_FRAME_ORIGINS[STOP][0]))
        for cli in (wrapper, readonly_cli):
            for args in ([STOP], ["FortunaSK", "--url", registry.BROKER_URLS[STOP]]):
                out = io.StringIO()
                with self.subTest(helper=cli.__name__, book=args[0]), \
                        patch.object(cli, "resolve_profile_dir", side_effect=AssertionError("profile")), \
                        redirect_stderr(out):
                    rc = cli.main(["--bookmaker", *args])
                    self.assertNotEqual(rc, 0)
                    self.assertIn("access_stop", out.getvalue())

    def test_readonly_probe_rechecks_after_browser_acquisition(self):
        marker = self.root / registry.BOOK_KEYS["NikeSK"]

        @contextmanager
        def acquire(**kwargs):
            marker.touch()
            yield SimpleNamespace(goto=lambda *a, **kw: self.fail("navigated"))

        with patch.object(readonly_cli, "launch_readonly_cdp_browser", acquire), \
                self.assertRaisesRegex(readonly_cli.ReadOnlyLockViolationError, "access_stop"):
            readonly_cli._run_cdp_probe(bookmaker="NikeSK", url="https://localhost/", chrome_bin=None,
                                        cdp_port=0, user_data_dir=None, headless=True, extra_args=(),
                                        timeout_ms=100, ticket_id=None, allowed_frame_origins=None,
                                        screenshot_out=None)
        self.assertTrue(marker.exists())

    def test_stop_during_final_login_target_check_prevents_press(self):
        marker = self.root / registry.BOOK_KEYS["NikeSK"]
        events = []

        def send(method, params):
            if method == "Runtime.evaluate":
                return {"result": {"type": "function", "objectId": "guard"}}
            if method == "Runtime.callFunctionOn":
                if events:
                    marker.touch()
                return {"result": {"value": {"x": 1, "y": 2}}}
            if method == "Input.dispatchMouseEvent":
                events.append(params["type"])
            return {}

        driver = SimpleNamespace(_send=send, url=relogin.DEFAULT_BOOKMAKER_SESSION_URLS["NikeSK"])
        origin = relogin._origin(driver.url)
        for field in (False, True):
            marker.unlink(missing_ok=True)
            events.clear()
            with self.subTest(field=field), patch.object(relogin, "inspect_session_dom",
                                                        return_value={"guest_detected": True}):
                if field:
                    refusal, _ = relogin._guarded_field_click(driver, "NikeSK", origin)
                else:
                    refusal = relogin._guarded_click(driver, "NikeSK", origin, submit=True)
                self.assertTrue(marker.exists())
                self.assertEqual(events, ["mouseMoved"])
                self.assertEqual(refusal, "access_stop")

    def test_absent_optional_directory_and_marker_symlinks(self):
        directory = self.root / "stops"
        with patch.object(registry, "ACCOUNT_STOP_DIR", directory):
            self.assertFalse(registry.account_access_stopped("Tipos"))
            directory.mkdir()
            self.assertFalse(registry.account_access_stopped("Tipos"))
            (directory / registry.BOOK_KEYS["Tipos"]).symlink_to(self.root / "missing")
            self.assertTrue(registry.account_access_stopped("Tipos"))

    def test_marker_directory_link_is_unsafe_even_when_target_is_missing(self):
        directory = self.root / "stops"
        for target in (self.root / "missing", self.root):
            directory.unlink(missing_ok=True)
            directory.symlink_to(target, target_is_directory=True)
            with self.subTest(dangling=not target.exists()), patch.object(registry, "ACCOUNT_STOP_DIR", directory):
                self.assertTrue(registry.account_access_stopped("Tipos"))

    def test_marker_directory_replacement_cannot_prove_absence(self):
        directory = self.root / "stops"
        directory.mkdir()
        stat = os.stat

        def replace_before_stat(path, *args, **kwargs):
            if path == registry.BOOK_KEYS["Tipos"] and kwargs.get("dir_fd") is not None:
                directory.rename(self.root / "old")
                directory.mkdir()
                (directory / path).touch()
            return stat(path, *args, **kwargs)

        with patch.object(registry, "ACCOUNT_STOP_DIR", directory), patch.object(os, "stat", replace_before_stat):
            self.assertTrue(registry.account_access_stopped("Tipos"))
        self.assertTrue((directory / registry.BOOK_KEYS["Tipos"]).exists())

    def test_marker_read_failure_logs_only_a_bounded_code_and_does_not_cache_access(self):
        registry._warn_stop_directory.cache_clear()
        self.addCleanup(registry._warn_stop_directory.cache_clear)
        with self.assertLogs(registry.__name__, "WARNING") as warnings, \
                patch.object(os, "open", side_effect=PermissionError("private-path")):
            for _ in range(3):
                self.assertTrue(registry.account_access_stopped("Tipos"))
        self.assertEqual([r.getMessage() for r in warnings.records], ["account_stop_directory_unavailable"])
        self.assertFalse(registry.account_access_stopped("Tipos"))

    def test_domain_normalization_and_non_http_targets(self):
        for target in ("file:///local", "javascript:void(0)", "data:,", "ftp://localhost/", "about:srcdoc"):
            self.assertTrue(registry.account_destination_stopped(target))
        self.assertFalse(registry.account_destination_stopped("about:blank"))
        self.assertFalse(registry.account_destination_stopped(None))
        self.assertEqual(registry._account_host("BÜCHER.Example."), "xn--bcher-kva.example")

    def test_warm_shell_rejects_observed_stop_even_between_trusted_pages(self):
        broker = dry.warm.EXEC_BROKER
        book = "FortunaSK"
        shell = broker.WARM_SHELL_URLS[book]
        stopped = registry.LOGIN_URLS[STOP]
        for hops, allowed in (((shell + "?ok",), True), ((stopped,), False), ((stopped, shell), False)):
            with self.subTest(hops=len(hops), allowed=allowed):
                order = []

                class FollowingClient(_FakeCdpClient):
                    def send(self, method, params=None, **kwargs):
                        result = super().send(method, params, **kwargs)
                        if method == "Page.navigate":
                            order.append("navigate")
                        return result

                    def pump_events(self, duration=0.025):
                        events = super().pump_events(duration)
                        if self.url != shell:
                            return events
                        redirects = []
                        for target in hops:
                            order.append("observed")
                            redirects.append({"method": "Network.requestWillBeSent", "params": {
                                "frameId": "f1", "type": "Document", "redirectResponse": {
                                    "url": self.url, "status": 302, "headers": {"Location": target}}}})
                            self.url = target
                        return redirects + [{"method": "Network.responseReceived", "params": {
                            "frameId": "f1", "type": "Document", "response": {"status": 200}}}] + events

                client = FollowingClient(eval_handler=lambda _: True)
                driver = ActiveCdpPageDriver(client, session_id="s1")
                parked = broker._park_warm_shell(driver, book, super_goto=driver.goto,
                                                  env={"PHASEB_WARM_SPA_SHELL": "1"})
                self.assertEqual(order, ["navigate"] + ["observed"] * len(hops))
                self.assertEqual(parked, shell if allowed else "about:blank")
                self.assertEqual(client.url, hops[-1] if allowed else "about:blank")
                self.assertEqual([m for m, _ in client.sent].count("Runtime.evaluate"), int(allowed))

    def test_spa_cannot_replace_observed_stop_with_requested_match(self):
        broker = dry.warm.EXEC_BROKER
        shell = broker.WARM_SHELL_URLS["FortunaSK"]
        target = urljoin(shell, "/stavkovanie/test")

        class Redirected(_FakeDriver):
            def evaluate(self, js):
                value = super().evaluate(js)
                if len(self.eval_calls) == 3:
                    self._url = registry.LOGIN_URLS[STOP]
                return value

        for ready in (True, False):
            with self.subTest(ready=ready):
                driver = Redirected(shell, eval_results=["[]", True, ready])
                nav = broker._try_spa_goto(driver, "FortunaSK", target, timeout_s=0.1,
                                           env={"PHASEB_WARM_SPA_SHELL": "1"})
                self.assertEqual(len(driver.eval_calls), 3)
                self.assertIsNotNone(nav)  # None would cause a second navigation.
                self.assertEqual(nav.error_text, "access_stop")
                self.assertEqual(driver.url, registry.LOGIN_URLS[STOP])

    def test_shell_changed_during_readiness_must_park_blank(self):
        broker = dry.warm.EXEC_BROKER

        class Redirected(_FakeDriver):
            def evaluate(self, js):
                self._url = registry.LOGIN_URLS[STOP]
                return True

        driver = Redirected(broker.WARM_SHELL_URLS["FortunaSK"])
        parked = broker._park_warm_shell(driver, "FortunaSK", super_goto=driver.goto,
                                          env={"PHASEB_WARM_SPA_SHELL": "1"})
        self.assertEqual(parked, "about:blank")
        self.assertEqual(driver.park_blank_calls, 1)
        self.assertFalse(driver.goto_calls)

    def test_readonly_probe_stops_before_reading_after_automatic_follow(self):
        target = registry.PROBE_URLS["FortunaSK"]
        stopped = registry.LOGIN_URLS[STOP]
        for final, chain in ((stopped, []), (target, [{"url": target, "location": stopped}]),
                             (target, [{"url": stopped, "location": target}])):
            calls = []

            @contextmanager
            def acquire(**kwargs):
                def goto(url, **kw):
                    calls.append(url)
                    return {"url": final, "status": 200, "redirect_chain": chain}
                yield SimpleNamespace(url=final, goto=goto)

            with self.subTest(final_stopped=final == stopped), \
                    patch.object(readonly_cli, "launch_readonly_cdp_browser", acquire), \
                    patch.object(readonly_cli, "probe_readonly_page", side_effect=AssertionError("read page")), \
                    self.assertRaisesRegex(readonly_cli.ReadOnlyLockViolationError, "access_stop"):
                readonly_cli._run_cdp_probe(bookmaker="FortunaSK", url=target, chrome_bin=None,
                                            cdp_port=0, user_data_dir=None, headless=True, extra_args=(),
                                            timeout_ms=100, ticket_id=None, allowed_frame_origins=None,
                                            screenshot_out=None)
            self.assertEqual(calls, [target])


class AccountAccessStop(unittest.TestCase):
    def setUp(self):
        self.payloads = []
        self.x = x = SimpleNamespace(**dry.TestBoundedOneShotDryRunWhenOff._build_env(
            self, on_call=lambda op, data, reply: self.payloads.append(data)))
        self.addCleanup(self.drain)
        self.drivers = {}
        launch = x.pool._slot_launcher

        def capture(book, **kwargs):
            slot = launch(book, **kwargs)
            self.drivers[book] = slot["driver"] = _FakeDriver()
            return slot

        x.pool._slot_launcher = capture
        self.routes = RouteRegistry()
        auth = x.root / "owner.sha256"
        _write_auth(auth)
        pilot_routes.register_pilot_routes(
            self.routes, x.engine, ORIGIN, auth, exec_client=x.client, clock=lambda: NOW)

    def login(self, age=0):
        self.x.store.update_session_state(STOP, dict(status="logged_in", logged_in=True, checked_at=NOW-age),
                                          now_ts=NOW-age)
        self.assertTrue(self.x.store.get_session(STOP).logged_in)

    def arm_dry(self):
        self.x.store.update_config({"mode": "dry_run"}, now_ts=NOW)

    def drain(self):
        for thread in threading.enumerate():
            if thread.name in ("pilot-routes-warm-sync", "pilot-warm-sync"):
                thread.join(3)
                self.assertFalse(thread.is_alive())
        if self.x.pool._warm_thread:
            self.x.pool._warm_thread.join(3)
            self.assertFalse(self.x.pool._warm_thread.is_alive())

    def request(self, path, body=None):
        path = pilot_routes.PREFIX + path
        if body is None:
            status, raw, *_ = self.routes.get_handler(path)({}, GET_CREDS)
        else:
            status, raw, *_ = self.routes.post_handler(path)[0](json.dumps(body).encode(), {}, POST_CREDS)
        self.drain()
        return status, json.loads(raw)

    def assert_filtered(self):
        self.drain()
        syncs = [p for p in self.payloads if p["op"] == "warm_sync" and p["desired_warm"]]
        self.assertTrue(syncs)
        for payload in syncs:
            self.assertNotIn(STOP, payload["logged_in_bookmakers"])
        self.assertNotIn(STOP, self.drivers)
        self.assertIn("FortunaSK", self.drivers)

    def test_status_without_keeper_never_warms_stale_login(self):
        self.login(86400)
        self.arm_dry()
        status, data = self.request("/status")
        self.assertEqual(status, 200)
        self.assert_filtered()
        self.assertTrue(data["sessions"][STOP]["access_stopped"])
        self.assertFalse(data["sessions"][STOP]["logged_in"])

    def test_fresh_stopped_and_unrelated_sessions_cannot_complete_policy_pair(self):
        self.login()
        store = self.x.store
        policy = store.live_policy()
        books = policy["books"]
        books["NikeSK"], books[STOP] = books[STOP], books["NikeSK"]
        store.set_live_policy(policy)
        self.assertFalse(store.get_config().live_enabled)
        self.assertTrue(store.get_session("NikeSK").logged_in)  # fresh but outside the policy
        raw = store.build_status(now_ts=NOW)
        self.assertTrue(raw["sessions"][STOP]["logged_in"])
        isolated = dict(raw, enabled_books=[STOP, "FortunaSK"], enable_live_blockers=[])
        for source, status in (
            ("store", raw), ("engine", self.x.engine.get_status(now_ts=NOW)),
            ("inspector", self.request("/status")[1]),
            ("raw", pilot_routes._normalize_status_response(isolated, now_ts=NOW)),
        ):
            with self.subTest(source=source):
                self.assertIn("master_env_disabled", status["enable_live_blockers"])
                self.assertIn("insufficient_live_books", status["enable_live_blockers"])
                self.assertFalse(status["can_enable_live"])

    def test_stop_after_status_is_counted_by_writer_predicate(self):
        store = self.x.store
        marker = self.marker("NikeSK")
        self.assertNotIn("insufficient_live_books", store.build_status(now_ts=NOW)["enable_live_blockers"])
        # Exercise the exact arming predicate with a write snapshot and master OFF.
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                cfg = store._read_config_tx()
                sessions = {b: store._read_session_tx(b) for b in registry.SESSION_BOOKS}
                self.assertFalse(cfg.live_enabled)
                self.assertTrue(sessions["NikeSK"].logged_in)
                marker.touch()
                allowed, blocks, _ = store._compute_live_blockers_tx(
                    cfg, sessions, 0, now_ts=NOW, session_action_active=False)
                self.assertFalse(allowed)
                self.assertIn("master_env_disabled", blocks)
                self.assertIn("insufficient_live_books", blocks)
            finally:
                store._conn.rollback()

    def test_keeper_veto_counts_before_status_overlay(self):
        self.x.engine.session_keeper = SimpleNamespace(access_stopped=lambda book: book == "NikeSK")
        status = self.x.engine.get_status(now_ts=NOW)
        self.assertIn("insufficient_live_books", status["enable_live_blockers"])

    def test_precommit_guard_rejects_marker_created_during_transaction(self):
        store = self.x.store
        marker = self.marker("NikeSK")
        with self.assertRaises(PilotPreconditionError) as caught, store._lock, store._conn:
            store._conn.execute("BEGIN IMMEDIATE")
            self.assertFalse(store._read_config_tx().live_enabled)
            store._require_live_pair_tx()
            marker.touch()
            store._require_live_pair_tx()
        self.assertIn("insufficient_live_books", caught.exception.reasons)
        self.assertFalse(store._conn.in_transaction)
        self.assertFalse(store.get_config().live_enabled)

    def test_stop_does_not_remove_existing_stale_session_blocker(self):
        self.marker("NikeSK").touch()
        self.x.store.update_session_state("NikeSK", dict(status="logged_in", logged_in=True, checked_at=NOW-86400),
                                          now_ts=NOW-86400)
        blocks = self.x.store.build_status(now_ts=NOW)["enable_live_blockers"]
        self.assertIn("session_NikeSK_stale", blocks)
        self.assertIn("insufficient_live_books", blocks)

    def test_config_without_keeper_filters_before_sending(self):
        self.login()
        self.assertEqual(self.request("/config", {"mode": "dry_run"})[0], 200)
        self.assert_filtered()

    def test_idle_without_keeper_filters_before_sending(self):
        self.login(86400)
        self.arm_dry()
        worker = self.x.dispatcher
        sync = self.x.engine.sync_warm_pool

        def one_round(**kwargs):
            worker._stop = True
            return sync(**kwargs)

        with patch.object(worker._cond, "wait", return_value=False), \
                patch.object(self.x.engine, "sync_warm_pool", side_effect=one_round):
            worker._worker_loop()
        self.assert_filtered()

    def seed_stale_slot(self):
        # State left by an earlier admission, without authorizing a new one.
        pool = self.x.pool
        slot = pool._slots[STOP]
        previous = pool._slot_launcher(STOP)
        slot.adapter, slot.driver = previous["adapter"], previous["driver"]
        slot.custom_alive_fn, slot.custom_close_fn = previous["alive_fn"], previous["close_fn"]
        slot.browser_mode, slot.state = "warm", "ready"
        pool._logged_in_warm_bks = (STOP,)
        return slot.driver

    def test_no_keeper_check_does_not_dispatch_even_with_ready_slot(self):
        driver = self.seed_stale_slot()
        status, data = self.request(f"/session/{STOP}/check", {})
        self.assertEqual((status, data.get("error")), (409, "access_stop"))
        self.assertNotIn("check_session_health", self.x.client.ops)
        self.assertFalse(driver.goto_calls)

    def test_stop_while_connecting_prevents_session_dispatch(self):
        bridge = pilot_routes.UnixSocketSessionBridge(self.x.root / "unused")
        marker = self.marker("Tipos")
        with patch.object(pilot_routes.socket, "socket") as socket:
            client = socket.return_value.__enter__.return_value
            client.connect.side_effect = lambda _: marker.touch()
            client.makefile.return_value.__enter__.return_value.readline.return_value = b'{"ok":true}\n'
            with self.assertRaises(pilot_routes.PilotApiError) as err:
                bridge.check("Tipos")
            self.assertEqual(err.exception.code, "access_stop")
            client.sendall.assert_not_called()

    def test_preflight_and_keeper_cannot_delegate_stop_away(self):
        driver = self.seed_stale_slot()
        engine = self.x.engine
        self.assertEqual(engine._preflight_live_sessions(NOW, (STOP,))[3], "access_stop")
        first = engine.adapters["FortunaSK"]
        with patch.object(first, "check_session_health", wraps=first.check_session_health) as check:
            self.assertEqual(engine._preflight_live_sessions(NOW, ("FortunaSK", STOP))[3], "access_stop")
            check.assert_not_called()
        keeper = dry.PilotSessionKeeper(self.x.store, object(), access_stopped=lambda _: False)
        self.assertTrue(keeper.access_stopped(STOP))
        self.assertFalse(driver.goto_calls)

    def test_auto_dry_with_fresh_login_stops_before_dispatch(self):
        self.arm_dry()
        self.login()
        x = self.x
        x.engine.session_keeper = dry.PilotSessionKeeper(x.store, object())
        raw = dry._make_raw_opp(NOW, "FortunaSK", STOP)
        worker = x.dispatcher
        worker.notify_opportunities([raw], snapshot_seq=1, is_current=lambda _: True)
        self.assertFalse(worker._pending)
        with patch.object(x.engine, "execute_opportunity", wraps=x.engine.execute_opportunity) as execute:
            worker.process_batch([raw], now_ts=NOW, is_current=lambda _: True)
            self.assertEqual(execute.call_count, 0)
        self.assertEqual(x.store.get_recent_skips()[0]["reason_code"], "access_stop")
        self.assertNotIn("start_attempt", x.client.ops)
        self.assertNotIn("prepare_parallel", x.client.ops)
        self.assertFalse(x.launch_log)

    def test_direct_engine_one_shot_cannot_reserve(self):
        self.login()
        x = self.x
        opp = dry.arb_opp_to_pilot_opportunity(dry._make_raw_opp(NOW, "FortunaSK", STOP), now_ts=NOW)
        with patch.object(x.store, "reserve_attempt", wraps=x.store.reserve_attempt) as reserve:
            result = x.engine.execute_opportunity(opp, now_ts=NOW, allow_single_dry_run_when_off=True)
            self.assertEqual(reserve.call_count, 0)
        self.assertEqual(result.blocks, ("access_stop",))
        self.assertFalse(x.launch_log)

    def test_exec_check_and_park_reject_old_slot_but_teardown_works(self):
        handle = self.x.handler.handle
        self.assertEqual(handle(dict(op="check_session_health", bookmaker=STOP)).get("error"), "access_stop")
        driver = self.seed_stale_slot()
        for op in ("health", "warm_status"):
            self.assertTrue(handle(dict(op=op))["ok"])
        result = handle(dict(op="check_session_health", bookmaker=STOP))
        self.assertEqual(result.get("error"), "access_stop")
        self.assertFalse(self.x.pool.is_slot_warm_ready(STOP))
        self.assertTrue(handle(dict(op="warm_teardown", bookmaker=STOP))["ok"])
        self.assertFalse(driver.goto_calls or driver.park_shell_calls or driver.enable_net_calls)
        self.assertFalse(self.x.pool.has_active_slot(STOP))

    def test_exec_admission_blocks_direct_and_stale_pairs(self):
        handle = self.x.handler.handle
        pair = ["FortunaSK", STOP]
        result = handle(dict(op="start_attempt", pair=pair, dry_run=True, attempt_id="stopped"))
        self.assertEqual(result.get("error"), "access_stop")
        self.assertIsNone(self.x.handler._active_attempt_id)
        self.assertTrue(handle(dict(op="start_attempt", dry_run=True, attempt_id="previous"))["ok"])
        self.x.handler._pair = tuple(pair)
        legs = {bk: dict(stake_eur=1, min_acceptable_odds="2") for bk in pair}
        result = handle(dict(op="prepare_parallel", attempt_id="previous", legs=legs))
        self.assertEqual(result.get("error"), "access_stop")
        self.assertTrue(handle(dict(op="finish_attempt", attempt_id="previous"))["ok"])
        self.assertFalse(self.x.launch_log)

    def test_allowed_slot_cannot_be_pointed_at_stopped_account(self):
        handle = self.x.handler.handle
        url = registry.BROKER_URLS[STOP]
        for target in (url, "https://www.monacobet.sk/", "https://ibet-monaco.dualsoft.bet/offer/",
                       "https://kurzy%2emonacobet.sk./"):
            check = handle(dict(op="check_session_health", bookmaker="FortunaSK", url=target))
            self.assertEqual(check.get("error"), "access_stop")
        self.assertTrue(handle(dict(op="start_attempt", attempt_id="misdirected", dry_run=True))["ok"])
        legs = {bk: dict(stake_eur=1, min_acceptable_odds="2", match_url=url) for bk in ("FortunaSK", "NikeSK")}
        result = handle(dict(op="prepare_parallel", attempt_id="misdirected", legs=legs))
        self.assertEqual(result.get("error"), "access_stop")
        self.assertFalse(self.x.launch_log)

    def test_manual_dry_and_stop_during_auto_probe_do_not_dispatch(self):
        x = self.x
        self.arm_dry()
        self.login()
        with patch.object(x.engine, "execute_opportunity", wraps=x.engine.execute_opportunity) as execute:
            result = x.dispatcher.trigger_dry_run_for_opportunity(
                dry._make_raw_opp(NOW, "FortunaSK", STOP), now_ts=NOW)
            self.assertEqual(result.blocks, ("access_stop",))
            self.assertEqual(execute.call_count, 0)
            marker = self.marker("Tipos")
            with patch.object(x.engine, "broker_dispatch_block_reason", side_effect=marker.touch):
                x.dispatcher.process_batch([dry._make_raw_opp(NOW, "FortunaSK", "Tipos")], now_ts=NOW)
            self.assertTrue(marker.exists())
            self.assertEqual(execute.call_count, 0)
        self.assertNotIn("start_attempt", x.client.ops)

    def test_keeper_stop_after_reservation_prevents_broker_start(self):
        x = self.x
        self.arm_dry()
        stopped = set()
        x.engine.session_keeper = dry.PilotSessionKeeper(x.store, object(), access_stopped=stopped.__contains__)
        reserve = x.store.reserve_attempt

        def reserve_then_stop(**kwargs):
            result = reserve(**kwargs)
            stopped.add("Tipos")
            return result

        with patch.object(x.store, "reserve_attempt", side_effect=reserve_then_stop):
            result = x.dispatcher.trigger_dry_run_for_opportunity(
                dry._make_raw_opp(NOW, "FortunaSK", "Tipos"), now_ts=NOW)
        self.assertEqual(result.blocks, ("access_stop",))
        self.assertNotIn("start_attempt", x.client.ops)
        self.assertIsNone(x.store.get_config().active_attempt_id)

    def test_broker_veto_at_start_releases_reservation_without_an_attempt(self):
        x = self.x
        marker = self.marker("Tipos")
        handle = x.handler.handle

        def stop_in_transit(payload):
            if payload["op"] == "start_attempt":
                marker.touch()
            return handle(payload)

        with patch.object(x.handler, "handle", side_effect=stop_in_transit):
            result = x.dispatcher.trigger_dry_run_for_opportunity(
                dry._make_raw_opp(NOW, "FortunaSK", "Tipos"), now_ts=NOW, allow_when_off=True)
        self.assertEqual(result.blocks, ("access_stop",))
        self.assertIsNone(x.handler._active_attempt_id)
        self.assertIsNone(x.store.get_config().active_attempt_id)
        self.assertFalse(x.launch_log)
        self.assertNotIn("prepare_parallel", x.client.ops)

    def test_stop_after_parallel_preparation_is_seen_at_existing_barrier(self):
        x = self.x
        marker = self.marker("Tipos")
        prepare = x.client.prepare_parallel

        def finish_then_stop(*args, **kwargs):
            reply = prepare(*args, **kwargs)
            marker.touch()
            return reply

        with patch.object(x.client, "prepare_parallel", side_effect=finish_then_stop):
            result = x.dispatcher.trigger_dry_run_for_opportunity(
                dry._make_raw_opp(NOW, "FortunaSK", "Tipos"), now_ts=NOW, allow_when_off=True)
        self.assertTrue(marker.exists())
        self.assertEqual((result.status.value, result.reason), ("ABORTED", "access_stop"))
        self.assertNotIn("submit_leg", x.client.ops)
        self.assertIsNone(x.store.get_config().active_attempt_id)
        self.assertFalse(x.pool.has_active_slot("Tipos"))

    def check_late_broker_stop(self, op, stopped):
        x = self.x
        handle = x.handler.handle
        marker = self.marker(stopped)
        first = "FortunaSK"
        self.assertTrue(handle(dict(op="start_attempt", attempt_id="race", dry_run=True))["ok"])
        req = dict(bookmaker=first, attempt_id="race", dry_run=True,
                   request=dict(stake_eur=1, min_acceptable_odds="2"))
        if op != "prepare_leg":
            res = handle(dict(req, op="prepare_leg"))
            self.assertTrue(res["ok"] and res["result"]["ready"])
        acquire = x.handler._acquire_bookmaker

        def revoke(*args, **kwargs):
            slot = acquire(*args, **kwargs)
            marker.touch()
            return slot

        with patch.object(x.handler, "_acquire_bookmaker", side_effect=revoke):
            result = handle(dict(req, op=op))
        self.assertTrue(marker.exists())
        self.assertTrue(handle(dict(op="finish_attempt", attempt_id="race"))["ok"])
        calls = {"submit_leg": x.ads[first].submit_calls, "recheck_prepared_leg": x.ads[first].recheck_calls,
                 "prepare_leg": x.ads[first].prepare_calls}
        self.assertFalse(calls[op])
        self.assertEqual(result.get("error"), "access_stop")

    def test_submit_rechecks_after_acquisition(self):
        self.check_late_broker_stop("submit_leg", "FortunaSK")

    def test_stop_after_claim_does_not_supply_a_provider_rejection(self):
        self.assertFalse(self.x.store.get_config().live_enabled)
        marker = self.marker("NikeSK")

        def stopped():
            return any(registry.account_access_stopped(b) for b in ("FortunaSK", "NikeSK"))

        self.assertFalse(stopped())
        marker.touch()
        with self.assertRaises(PilotAdapterAnomalyError) as caught:
            pilot_engine._require_access_after_claim(stopped)
        self.assertEqual(caught.exception.anomaly_code, PilotAnomalyCode.UNCERTAIN)
        self.assertEqual(caught.exception.detail, "access_stop")

    def test_recheck_rechecks_after_acquisition(self):
        self.check_late_broker_stop("recheck_prepared_leg", "FortunaSK")

    def test_prepare_rechecks_partner_after_acquisition(self):
        self.check_late_broker_stop("prepare_leg", "NikeSK")

    def check_dry_handoff(self, completed):
        marker = self.marker("NikeSK")

        def revoke(op, payload, reply):
            step = payload.get("step", {})
            if completed == 0 and step.get("action") == "pre_submit_barrier" and step["outcome"] == "passed":
                marker.touch()
            elif completed == 1 and op == "submit_leg":
                marker.touch()

        self.x.client._on_call = revoke
        result = self.x.dispatcher.trigger_dry_run_for_opportunity(
            dry._make_raw_opp(NOW, "FortunaSK", "NikeSK"), now_ts=NOW, allow_when_off=True)
        self.assertTrue(marker.exists())
        self.assertEqual(self.x.client.ops.count("submit_leg"), completed)
        self.assertEqual((result.status.value, result.reason), ("ABORTED", "access_stop"))
        self.assertIsNone(self.x.store.get_config().active_attempt_id)
        self.assertFalse(self.x.pool.has_active_slot("NikeSK"))

    def test_stop_during_barrier_audit_prevents_dry_submit(self):
        self.check_dry_handoff(0)

    def test_stop_between_dry_legs_prevents_second_rpc(self):
        self.check_dry_handoff(1)

    def test_old_warm_list_and_explicit_readd_cannot_reopen(self):
        driver = self.seed_stale_slot()
        pool = self.x.pool
        for extra in ({}, {"logged_in_bookmakers": [STOP, "Tipos"]}):
            result = self.x.handler.handle(dict(op="warm_sync", desired_warm=True, blocking=True, **extra))
            self.assertTrue(result["ok"])
            self.assertNotIn(STOP, pool.eligible_warm_bookmakers())
            self.assertFalse(pool.has_active_slot(STOP))
        self.assertEqual(sum(b == STOP for b, _ in self.x.launch_log), 1)
        self.assertFalse(driver.park_shell_calls)
        self.assertTrue(pool.is_slot_warm_ready("Tipos"))

    def test_finish_closes_stopped_primary_even_when_pool_stays_warm(self):
        x = self.x
        marker = self.marker("NikeSK")
        x.pool.warm_sync(True, blocking=True)
        handle = x.handler.handle
        self.assertTrue(handle(dict(op="start_attempt", attempt_id="warm", dry_run=True))["ok"])
        legs = {b: dict(stake_eur=1, min_acceptable_odds="2") for b in ("FortunaSK", "NikeSK")}
        reply = handle(dict(op="prepare_parallel", attempt_id="warm", legs=legs))
        self.assertEqual(set(reply["results"]), set(legs))
        self.drivers["NikeSK"].park_shell_calls.clear()
        marker.touch()
        self.assertTrue(handle(dict(op="finish_attempt", attempt_id="warm"))["ok"])
        self.assertFalse(x.pool.has_active_slot("NikeSK"))
        self.assertFalse(self.drivers["NikeSK"].park_shell_calls)
        self.assertTrue(x.pool.desired_warm)

    def test_stop_during_shell_url_read_prevents_spa_navigation(self):
        marker = self.marker("FortunaSK")

        class StoppedDuringRead(_FakeDriver):
            @property
            def url(self):
                marker.touch()
                return "https://www.ifortuna.sk/other"

        driver = StoppedDuringRead()
        parked = dry.warm.EXEC_BROKER._park_warm_shell(
            driver, "FortunaSK", super_goto=driver.goto, env={"PHASEB_WARM_SPA_SHELL": "1"})
        self.assertTrue(marker.exists())
        self.assertEqual(parked, "about:blank")
        self.assertFalse(driver.eval_calls or driver.goto_calls)

    def test_observed_stopped_page_cannot_be_handed_out_as_warm(self):
        pool = self.x.pool
        pool.warm_sync(True, blocking=True)
        self.assertTrue(pool.is_slot_warm_ready("FortunaSK"))
        driver = self.drivers["FortunaSK"]
        driver._url = registry.LOGIN_URLS[STOP]
        with self.assertRaisesRegex(RuntimeError, "access_stop"):
            pool.acquire_slot_adapter("FortunaSK")
        self.assertFalse(pool.has_active_slot("FortunaSK"))
        self.assertFalse(driver.goto_calls)

    def marker(self, book):
        self.enterContext(patch.object(registry, "ACCOUNT_STOP_DIR", self.x.root))
        return self.x.root / registry.BOOK_KEYS[book]

    def test_runtime_stop_overrides_ready_slot_and_unreadable_policy_fails_closed(self):
        marker = self.marker("Tipos")
        handle = self.x.handler.handle
        handle(dict(op="warm_sync", desired_warm=True, blocking=True, logged_in_bookmakers=["Tipos"]))
        self.assertTrue(self.x.pool.is_slot_warm_ready("Tipos"))
        marker.touch()
        self.assertTrue(registry.account_access_stopped(STOP))
        self.assertFalse(self.x.pool.is_slot_warm_ready("Tipos"))
        self.assertEqual(handle(dict(op="check_session_health", bookmaker="Tipos"))["error"], "access_stop")
        self.assertFalse(self.drivers["Tipos"].goto_calls)
        handle(dict(op="warm_sync", desired_warm=True, blocking=True))
        self.assertFalse(self.x.pool.has_active_slot("Tipos"))
        self.assertTrue(self.x.pool.is_slot_warm_ready("FortunaSK"))
        with patch.object(registry, "ACCOUNT_STOP_DIR", marker):  # ENOTDIR, not a missing file.
            self.assertTrue(registry.account_access_stopped("FortunaSK"))
        self.assertTrue(registry.account_access_stopped("FortunaSK", lambda _: None))
        def unavailable(_):
            raise OSError
        self.assertTrue(registry.account_access_stopped("FortunaSK", unavailable))

    def test_stop_added_during_warmup_prevents_shell_and_reuse(self):
        pool = self.x.pool
        launch = pool._slot_launcher
        marker = self.marker("Tipos")

        def stop_after_launch(book, **kwargs):
            slot = launch(book, **kwargs)
            if book == "Tipos":
                marker.touch()
            return slot

        pool._slot_launcher = stop_after_launch
        pool.warm_sync(True, blocking=True, logged_in_bookmakers=["Tipos"])
        self.assertFalse(self.drivers["Tipos"].park_shell_calls)
        self.assertFalse(pool.has_active_slot("Tipos"))
        with self.assertRaises(RuntimeError):
            pool.acquire_slot_adapter("Tipos")
        self.assertTrue(pool.is_slot_warm_ready("FortunaSK"))

    def test_stop_during_cold_launch_retires_slot_before_handoff(self):
        pool = self.x.pool
        launch = pool._slot_launcher
        marker = self.marker("Tipos")

        def stop_after_launch(book, **kwargs):
            slot = launch(book, **kwargs)
            marker.touch()
            return slot

        pool._slot_launcher = stop_after_launch
        with self.assertRaisesRegex(RuntimeError, "access_stop"):
            pool.acquire_slot_adapter("Tipos")
        self.assertFalse(pool.has_active_slot("Tipos"))
        self.assertFalse(self.drivers["Tipos"].goto_calls)

    def test_route_validate_is_safe_but_save_and_recycle_are_refused_before_dispatch(self):
        self.arm_dry()
        self.install_routes()
        data = dict(book=STOP, affected=[STOP], revision="test")
        self.assertEqual(self.request("/chrome-proxy", dict(data, action="validate"))[0], 200)
        self.x.client.ops.clear()
        for action in ("recycle", "save"):
            status, response = self.request("/chrome-proxy", dict(data, action=action))
            self.assertEqual((status, response.get("error")), (409, "access_stop"))
        self.assertNotIn("chrome_proxy", self.x.client.ops)
        self.assertFalse(self.x.launch_log)

    def install_routes(self):
        x = self.x
        routes = x.handler._routes = chrome_routes.Routes(x.root / "unused", x.root / "history", None)
        candidate = {"mode": "proxy", "scheme": "https"}
        routes._snapshot = lambda: ("test", [], {STOP: candidate, "FortunaSK": candidate}, {})
        routes._public = lambda: ""
        routes._open = lambda *args: candidate
        self.enterContext(patch.object(chrome_routes, "validate"))
        return self.enterContext(patch.object(chrome_routes, "write"))

    def test_direct_broker_rejects_shared_route_before_mutating_any_book(self):
        write = self.install_routes()
        handler = self.x.handler
        for action in ("save", "recycle"):
            for book, shared in ((STOP, False), ("FortunaSK", True)):
                data = dict(book=book, affected=["FortunaSK", STOP] if shared else [STOP],
                            shared=shared, revision="test", blocked=[])
                if action == "save":
                    data["sealed"] = "fixture"
                result = handler.handle(dict(op="chrome_proxy", action=action, data=data))
                self.assertFalse(result["ok"])
                self.assertEqual(handler._routes._states(), ({}, []))
        self.assertFalse(handler._reopen_route(STOP))
        write.assert_not_called()
        self.assertFalse(self.x.launch_log)

    def test_stop_during_validation_prevents_route_commit(self):
        write = self.install_routes()
        marker = self.marker("FortunaSK")
        chrome_routes.validate.side_effect = lambda *_: marker.touch()
        data = dict(book="FortunaSK", affected=["FortunaSK"], revision="test", sealed="fixture")
        reply = self.x.handler.handle(dict(op="chrome_proxy", action="save", data=data))
        self.assertTrue(marker.exists())
        self.assertFalse(reply["ok"])
        self.assertEqual(self.x.handler._routes._states(), ({}, []))
        write.assert_not_called()
        self.assertFalse(self.x.launch_log)
