"""Account STOP is independent of collection, saved logins and both optional sockets."""
import json
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from .. import bookmaker_registry as registry
from ..inspector import pilot_routes
from ..inspector.server import RouteRegistry
from ..inspector.tests_pilot_routes import GET_CREDS, ORIGIN, POST_CREDS, _write_auth
from . import chrome_routes
from . import tests_pilot_bounded_dry as dry
from .tests_r30_dynamic_warm_pool import _FakeDriver

STOP = "MonacoBetSK"
NOW = dry.NOW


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
