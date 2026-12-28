"""R35: autofill gesture click, cold-probe pause, MonacoBet cold confirm. Offline, deterministic."""
from __future__ import annotations

from contextlib import ExitStack
import itertools
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from surebet.execution.adapters import relogin
from surebet.execution.pilot_session_keeper import (
    MAX_INCONCLUSIVE_CHECKS,
    MIN_PERIODIC_STAGGER_SEC,
    SITE_DOWN_RETRY_SEC,
    PilotSessionKeeper,
    _Recheck,
)
from surebet.execution.pilot_store import PilotStore
from surebet.execution.tests_r34c import GUEST, IN, NOW, _Bridge, unclear

EMPTY = relogin.AutofillState(True, False, False)
READY = relogin.AutofillState(True, True, True)
PSEUDO_ONLY = relogin.AutofillState(True, False, False, True)


class FieldClickTests(unittest.TestCase):
    """The page is scripted per poll; time only moves through wait_ms."""

    def run_login(self, *, clicks=(None,), submits=(None,), field=((None, "h1"),),
                 forms, gates=((None, "ok"),), any_visible=False, verify=(True,)):
        clock = SimpleNamespace(t=0.0)
        url = relogin.DEFAULT_BOOKMAKER_SESSION_URLS["Synottip"]
        driver = SimpleNamespace(url=url, wait_ms=lambda ms: setattr(clock, "t", clock.t + ms / 1000.0))
        seen = []

        def step(script):
            items = list(script)
            return lambda *_a, **_k: items.pop(0) if len(items) > 1 else items[0]

        reveal_fn, submit_fn, field_fn, verify_fn = step(clicks), step(submits), step(field), step(verify)

        def click(_driver, _book, _origin, *, submit, prior_handle=None):
            if submit and prior_handle is not None and not verify_fn():
                return "login_target_changed"
            seen.append("submit" if submit else "reveal")
            return submit_fn() if submit else reveal_fn()

        def field_click_fn(_driver, _book, _origin):
            seen.append("field")
            return field_fn()

        guest = {"logged_in": False, "gate_blocked": False, "gate_kind": "none", "status": "logged_out",
                 "attention_reason": None, "reason": "guest"}
        authed = {"logged_in": True, "gate_blocked": False, "gate_kind": "none", "status": "logged_in",
                  "needs_attention": False, "attention_reason": None, "checked_at": 0.0, "observed_at": 0.0,
                  "balance_minor": None, "balance_eur": None, "balance_display": None}
        with ExitStack() as stack:
            for name, value in (
                ("_initial_session", lambda *_a: guest),
                ("_disable_network_capture_fail_closed", lambda _d: True),
                ("_any_visible", lambda *_a, **_k: any_visible),
                ("_guarded_click", click),
                ("_guarded_field_click", field_click_fn),
                ("_field_target_unchanged", verify_fn),
                ("check_autofill_booleans", step(forms)),
                ("detect_blocking_gate", step(gates)),
                ("inspect_session_dom", lambda *_a, **_k: authed),
                ("_has_visible_login_error", lambda _d: False),
            ):
                stack.enter_context(patch.object(relogin, name, value))
            stack.enter_context(patch.object(relogin.time, "monotonic", lambda: clock.t))
            return relogin.run_autofill_relogin(driver, "Synottip", autofill_wait_sec=5.0), seen, clock.t

    def test_gesture_then_values_reach_exactly_one_submit(self):
        got, seen, _ = self.run_login(forms=(EMPTY,) * 7 + (READY,))
        self.assertEqual(seen, ["reveal", "field", "submit"])
        self.assertEqual(got["submit_clicks"], 1)
        self.assertTrue(got["logged_in"])
        self.assertTrue(got["autofill_field_click_done"])
        self.assertTrue(got["autofill_has_form"])
        self.assertTrue(got["autofill_user_filled"])
        self.assertTrue(got["autofill_pass_filled"])

    def test_form_already_visible_still_gets_the_gesture(self):
        # The reveal click is skipped, so without the field click the page would get no gesture at all.
        got, seen, _ = self.run_login(any_visible=True, forms=(EMPTY,) * 7 + (READY,))
        self.assertEqual(seen, ["field", "submit"])
        self.assertEqual(got["submit_clicks"], 1)
        self.assertTrue(got["logged_in"])

    def test_values_that_never_appear_keep_zero_submits(self):
        got, seen, waited = self.run_login(forms=(EMPTY,))
        self.assertEqual(seen, ["reveal", "field"])
        self.assertEqual(got["auto_relogin_reason"], "autofill_empty")
        self.assertEqual(got["submit_clicks"], 0)
        self.assertNotIn("submit", seen)
        self.assertTrue(got["autofill_field_click_done"])
        self.assertFalse(got["autofill_user_filled"])
        self.assertFalse(got["autofill_pass_filled"])
        self.assertLess(waited, 6.0)

    def test_autofill_pseudo_alone_never_authorises_submit(self):
        # MOCKED boolean read only: PSEUDO_ONLY is injected through the patched
        # check_autofill_booleans, so this does NOT prove a real page matching
        # :-webkit-autofill in Chrome. Real-Chrome evidence that values which never
        # appear keep 0 submits is the Fortuna fortuna_empty_autofill E2E in
        # tests_pilot_session_resilience.py (no local page here triggers real autofill).
        got, seen, _ = self.run_login(forms=(PSEUDO_ONLY,))
        self.assertEqual(got["auto_relogin_reason"], "autofill_empty")
        self.assertEqual(got["submit_clicks"], 0)
        self.assertNotIn("submit", seen)
        self.assertTrue(got["autofill_pass_pseudo"])

    def test_form_that_fills_itself_gets_no_field_click(self):
        got, seen, _ = self.run_login(forms=(EMPTY, EMPTY, READY))  # Ready after 0.5 s.
        self.assertEqual(seen, ["reveal", "submit"])
        self.assertFalse(got["autofill_field_click_done"])

    def test_briefly_covered_field_is_pressed_once_when_free(self):
        got, seen, _ = self.run_login(field=(("blocked_login_target", None), (None, "h1")), forms=(EMPTY,) * 9 + (READY,))
        self.assertEqual(seen, ["reveal", "field", "field", "submit"])
        self.assertTrue(got["autofill_field_click_done"])

    def test_field_covered_until_the_deadline_stays_a_hard_stop(self):
        got, seen, waited = self.run_login(field=(("blocked_login_target", None),), forms=(EMPTY,))
        self.assertLess(waited, 6.0)
        self.assertEqual(got["auto_relogin_reason"], "autofill_empty")
        self.assertEqual(got["submit_clicks"], 0)
        self.assertTrue(got["relogin_attempted"])
        self.assertNotIn("submit", seen)

    def test_field_click_dispatch_uncertain_fails_closed(self):
        got, seen, _ = self.run_login(field=(("dispatch_uncertain", None),), forms=(EMPTY,) * 7 + (READY,))
        self.assertEqual(got["auto_relogin_reason"], "dispatch_uncertain")
        self.assertTrue(got["relogin_attempted"])
        self.assertEqual(got["submit_clicks"], 0)
        self.assertNotIn("submit", seen)

    def test_form_replaced_before_submit_is_never_submitted(self):
        # Late READY on a replacement form: the pinned identity from the gesture refuses it.
        got, seen, _ = self.run_login(forms=(EMPTY,) * 7 + (READY,), verify=(False,))
        self.assertEqual(seen, ["reveal", "field"])
        self.assertEqual(got["auto_relogin_reason"], "login_target_changed")
        self.assertEqual(got["submit_clicks"], 0)
        self.assertNotIn("submit", seen)

    def test_diagnostics_are_boolean_only(self):
        got, _, _ = self.run_login(forms=(EMPTY,) * 7 + (READY,))
        keys = {k for k in got if k.startswith("autofill_")}
        self.assertEqual(keys, {"autofill_has_form", "autofill_user_filled", "autofill_pass_filled",
                                "autofill_pass_pseudo", "autofill_field_click_done"})
        for key in keys:
            self.assertIs(type(got[key]), bool, key)


class GuardedFieldClickCdpTests(unittest.TestCase):
    """Direct CDP-sequence tests of the one guarded username-field click."""

    ORIGIN = "https://sport.synottip.sk"

    def _driver(self, replies):
        sent = []

        class _D:
            url = "https://sport.synottip.sk/"

            def _send(self, method, params=None):
                sent.append((method, params))
                return replies.pop(0) if replies else {}

        return _D(), sent

    def test_clean_press_sequence_keeps_the_pinned_handle(self):
        driver, sent = self._driver([
            {"result": {"type": "function", "objectId": "h1"}},
            {"result": {"value": {"x": 10, "y": 20}}},
            {},
            {"result": {"value": {"x": 10, "y": 20}}},
            {},
            {},
        ])
        refusal, handle = relogin._guarded_field_click(driver, "Synottip", self.ORIGIN)
        self.assertEqual((refusal, handle), (None, "h1"))
        methods = [m for m, _ in sent]
        self.assertEqual(methods, ["Runtime.evaluate", "Runtime.callFunctionOn", "Input.dispatchMouseEvent",
                                   "Runtime.callFunctionOn", "Input.dispatchMouseEvent", "Input.dispatchMouseEvent"])
        moves = [p for m, p in sent if m == "Input.dispatchMouseEvent"]
        self.assertEqual([p["type"] for p in moves], ["mouseMoved", "mousePressed", "mouseReleased"])
        for params in moves:
            self.assertEqual((params["x"], params["y"]), (10, 20))
        for params in moves[1:]:
            self.assertEqual((params["button"], params["clickCount"]), ("left", 1))
        self.assertNotIn("Runtime.releaseObject", methods)

    def test_covered_field_refuses_before_any_press(self):
        driver, sent = self._driver([
            {"result": {"type": "function", "objectId": "h1"}},
            {"result": {"value": None}},
        ])
        refusal, handle = relogin._guarded_field_click(driver, "Synottip", self.ORIGIN)
        self.assertEqual((refusal, handle), ("blocked_login_target", None))
        self.assertFalse(any(m == "Input.dispatchMouseEvent" for m, _ in sent))

    def test_target_changed_between_move_and_press_is_never_pressed(self):
        driver, sent = self._driver([
            {"result": {"type": "function", "objectId": "h1"}},
            {"result": {"value": {"x": 10, "y": 20}}},
            {},
            {"result": {"value": {"x": 99, "y": 99}}},
        ])
        refusal, handle = relogin._guarded_field_click(driver, "Synottip", self.ORIGIN)
        self.assertEqual((refusal, handle), ("login_target_changed", None))
        dispatches = [p for m, p in sent if m == "Input.dispatchMouseEvent"]
        self.assertEqual([p["type"] for p in dispatches], ["mouseMoved"])

    def test_unverified_target_refuses_before_any_press(self):
        driver, sent = self._driver([{"result": {"type": "object", "subtype": "null", "value": None}}])
        refusal, handle = relogin._guarded_field_click(driver, "Synottip", self.ORIGIN)
        self.assertEqual((refusal, handle), ("unverified_login_target", None))
        self.assertFalse(any(m == "Input.dispatchMouseEvent" for m, _ in sent))

    def test_field_click_js_can_never_target_a_submit_control(self):
        js = relogin._GUARDED_FIELD_TARGET_JS
        self.assertIn("return point(pinned.user)", js)
        self.assertIn("elementFromPoint", js)
        self.assertIn("el.contains(hit)", js)
        self.assertIn("includes(user.type)", js)
        self.assertNotIn("pinned.button", js)

    def test_pre_submit_verify_is_fail_closed_and_releases(self):
        driver, sent = self._driver([{"exceptionDetails": {"text": "context gone"}}])
        self.assertFalse(relogin._field_target_unchanged(driver, "h1"))
        self.assertIn("Runtime.releaseObject", [m for m, _ in sent])

    def test_origin_change_refuses_before_press(self):
        driver, sent = self._driver([
            {"result": {"type": "function", "objectId": "h1"}},
            {"result": {"value": {"x": 10, "y": 20}}},
            {},
        ])
        driver.url = "https://evil.example/"
        refusal, handle = relogin._guarded_field_click(driver, "Synottip", self.ORIGIN)
        self.assertEqual((refusal, handle), ("unexpected_origin", None))
        dispatches = [p for m, p in sent if m == "Input.dispatchMouseEvent"]
        self.assertEqual([p["type"] for p in dispatches], ["mouseMoved"])

    def test_missing_handle_is_invalid_runtime(self):
        driver, sent = self._driver([{"result": {"type": "function"}}])
        refusal, handle = relogin._guarded_field_click(driver, "Synottip", self.ORIGIN)
        self.assertEqual((refusal, handle), ("invalid_runtime", None))
        self.assertFalse(any(m == "Input.dispatchMouseEvent" for m, _ in sent))

    def test_error_after_press_is_dispatch_uncertain(self):
        class _Flaky:
            url = "https://sport.synottip.sk/"

            def __init__(self):
                self.sent = []

            def _send(self, method, params=None):
                self.sent.append((method, params))
                if method == "Input.dispatchMouseEvent" and params.get("type") == "mousePressed":
                    raise RuntimeError("cdp gone")
                return {
                    "Runtime.evaluate": {"result": {"type": "function", "objectId": "h1"}},
                    "Runtime.callFunctionOn": {"result": {"value": {"x": 10, "y": 20}}},
                }.get(method, {})

        driver = _Flaky()
        refusal, handle = relogin._guarded_field_click(driver, "Synottip", self.ORIGIN)
        self.assertEqual((refusal, handle), ("dispatch_uncertain", None))

    def test_submit_guard_reverifies_the_gesture_form_before_press(self):
        driver, sent = self._driver([
            {"result": {"type": "function", "objectId": "h2"}},
            {"result": {"value": {"x": 30, "y": 40}}},
            {},
            {"result": {"value": {"x": 30, "y": 40}}},
            {"result": {"value": None}},
        ])
        with patch.object(relogin, "inspect_session_dom",
                          lambda *_a, **_k: {"guest_detected": True, "attention_reason": None}):
            refusal = relogin._guarded_click(driver, "Synottip", self.ORIGIN, submit=True, prior_handle="h1")
        self.assertEqual(refusal, "login_target_changed")
        dispatches = [p for m, p in sent if m == "Input.dispatchMouseEvent"]
        self.assertEqual([p["type"] for p in dispatches], ["mouseMoved"])
        self.assertIn("Runtime.releaseObject", [m for m, _ in sent])

    def test_submit_guard_presses_when_the_gesture_form_is_unchanged(self):
        driver, sent = self._driver([
            {"result": {"type": "function", "objectId": "h2"}},
            {"result": {"value": {"x": 30, "y": 40}}},
            {},
            {"result": {"value": {"x": 30, "y": 40}}},
            {"result": {"value": {"x": 10, "y": 20}}},
        ])
        with patch.object(relogin, "inspect_session_dom",
                          lambda *_a, **_k: {"guest_detected": True, "attention_reason": None}):
            refusal = relogin._guarded_click(driver, "Synottip", self.ORIGIN, submit=True, prior_handle="h1")
        self.assertIsNone(refusal)
        dispatches = [p for m, p in sent if m == "Input.dispatchMouseEvent"]
        self.assertEqual([p["type"] for p in dispatches], ["mouseMoved", "mousePressed", "mouseReleased"])


UNCLEAR_WARM = {"ok": True, "bookmaker": "Synottip", "status": "needs_attention", "logged_in": False,
                "healthy": False, "needs_attention": True, "attention_reason": "logged_in_indicator_missing"}


class _WarmExec:
    def __init__(self, health):
        self.health = health
        self.checks = []

    def warm_status(self, *, timeout_sec=2.0):
        del timeout_sec
        return {"ok": True, "warm_pool": {"browsers": {
            self.health["bookmaker"]: {"state": "ready", "browser_mode": "warm"}}}}

    def check_session_health(self, bookmaker):
        self.checks.append(bookmaker)
        return {"ok": True, "browser_mode": "warm", "health": self.health}


class _ColdProbeTestCase(unittest.TestCase):
    def setUp(self):
        self.now = NOW
        self.store = PilotStore(":memory:", clock=lambda: self.now)
        self.addCleanup(self.store.close)
        self.store.update_config({"dry_run": True, "auto_keepalive_enabled": True,
                                  "auto_relogin_enabled": True}, now_ts=NOW)

    def seed(self, book, **state):
        self.store.update_session_state(
            book, {**IN, "last_checked_at": NOW - 9000, "last_keepalive_at": NOW - 9000, **state},
            now_ts=NOW - 9000)

    def keeper(self, bridge, **kw):
        return PilotSessionKeeper(self.store, bridge, clock=lambda: self.now,
                                  sleep_fn=lambda _s: None, **kw)


class KeeperColdProbeTests(_ColdProbeTestCase):
    def test_cold_inconclusive_waits_out_the_pause(self):
        self.seed("TipsportSK")
        bridge = _Bridge(unclear("probe_inconclusive"), IN)
        keeper = self.keeper(bridge)
        out = keeper.run_cycle(bookmakers=("TipsportSK",))
        self.assertEqual(out["TipsportSK"]["outcome"], "deferred_busy")
        self.assertEqual(bridge.seen, 1)
        self.now += 61
        keeper.run_cycle(bookmakers=("TipsportSK",))
        self.assertEqual(bridge.seen, 1, "no cold re-probe inside the site-down pause")
        self.now += SITE_DOWN_RETRY_SEC
        keeper.run_cycle(bookmakers=("TipsportSK",))
        self.assertEqual(bridge.seen, 2)
        self.assertTrue(self.store.get_session("TipsportSK").logged_in)

    def test_warm_inconclusive_keeps_its_cadence(self):
        self.seed("Synottip")
        bridge = _Bridge(IN)
        keeper = self.keeper(bridge, exec_client=_WarmExec(UNCLEAR_WARM))
        keeper.run_cycle(bookmakers=("Synottip",))
        self.now += 61
        keeper.run_cycle(bookmakers=("Synottip",))
        self.assertEqual(keeper._inconclusive["Synottip"][0], 2)
        self.assertEqual(bridge.seen, 0, "warm checks never touch the cold bridge")

    def test_waf_is_a_permanent_stop_without_any_reprobe(self):
        self.seed("Synottip")
        waf = {"status": "needs_attention", "needs_attention": True, "gate_kind": "cloudflare_waf",
               "gate_blocked": True, "attention_reason": "cloudflare_waf"}
        bridge = _Bridge(waf, IN)
        keeper = self.keeper(bridge)
        out = keeper.run_cycle(bookmakers=("Synottip",))
        self.assertEqual(out["Synottip"]["outcome"], "manual_vnc_required")
        for step in (30, 300, 1200, 1200):
            self.now += step
            keeper.run_cycle(bookmakers=("Synottip",))
        self.assertEqual(bridge.seen, 1, "a WAF is never re-probed")
        self.assertTrue(self.store.get_session("Synottip").manual_vnc_required)

    def test_gate_in_autofill_response_overrides_success_even_before_submission(self):
        self.seed("TipsportSK")
        reason = "relogin_not_submitted:cloudflare_waf"
        bridge = _Bridge(GUEST, relogin=[{**IN, "relogin_attempted": False, "auto_relogin_reason": reason}])
        keeper = self.keeper(bridge)
        keeper.run_cycle(bookmakers=("TipsportSK",))
        sess = self.store.get_session("TipsportSK")
        self.assertFalse(sess.logged_in)
        self.assertTrue(sess.manual_vnc_required)
        self.assertEqual(sess.keepalive_status, "needs_attention")
        self.assertEqual(sess.attention_reason, reason)
        self.now += 3600
        self.keeper(bridge).run_cycle(bookmakers=("TipsportSK",))
        self.assertEqual((bridge.seen, bridge.relogins), (1, 1))

    def test_gate_from_manual_check_blocks_forced_and_preflight_relogin(self):
        for reason in ("logout_rg", "access_gate_blocked:logout_rg",
                       "relogin_not_submitted:access_gate_blocked:logout_rg",
                       "access_gate_blocked:cloudflare_waf", "access_gate_blocked:captcha",
                       "access_gate_blocked:challenge_2fa", "http_403_forbidden", "http_403", "http_429",
                       "http_redirect_302", "access_denied_waf", "unexpected_html", "login_required",
                       "relogin_not_submitted:proxy_error", "relogin_not_submitted:something_new",
                       "never_seen_before", None):
            with self.subTest(reason=reason):
                self.seed("Tipos", status="needs_attention", logged_in=False, needs_attention=True,
                          attention_reason=reason)
                bridge = _Bridge(GUEST, relogin=[IN])
                keeper = self.keeper(bridge)
                keeper.run_cycle(bookmakers=("Tipos",))
                keeper.attempt_preexec_relogin("Tipos", now_ts=self.now)
                for _ in range(2):
                    keeper.run_cycle(bookmakers=("Tipos",), force=True)
                    self.now += 7200
                    keeper.attempt_preexec_relogin("Tipos", now_ts=self.now)
                self.assertEqual(bridge.relogins, 0)
                self.assertTrue(self.store.get_session("Tipos").manual_vnc_required)

    def test_known_harmless_reasons_still_allow_one_login(self):
        for reason in ("probe_inconclusive", "http_503", "access_gate_blocked:main_document_load_failed",
                       "active_browser_lock", "session_logged_out"):
            with self.subTest(reason=reason):
                self.setUp()
                self.seed("Tipos", status="needs_attention", logged_in=False, needs_attention=True,
                          attention_reason=reason)
                bridge = _Bridge(GUEST, relogin=[IN])
                self.keeper(bridge).run_cycle(bookmakers=("Tipos",), force=True)
                self.assertEqual(bridge.relogins, 1)

    def test_owner_logout_survives_forced_checks_without_relogin(self):
        self.seed("Tipos", status="logged_out", logged_in=False, detail="logout")
        bridge = _Bridge(GUEST, relogin=[IN])
        keeper = self.keeper(bridge)
        for _ in range(2):
            keeper.run_cycle(bookmakers=("Tipos",), force=True)
            self.now += 7200
        self.assertEqual(bridge.relogins, 0)
        self.assertFalse(self.store.get_session("Tipos").manual_vnc_required)

    def test_two_books_never_probed_cold_at_the_same_moment(self):
        self.seed("Synottip")
        self.seed("TipsportSK")
        bridge = _Bridge(IN)
        clock = SimpleNamespace(t=NOW)
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            clock.t += seconds

        keeper = PilotSessionKeeper(self.store, bridge, clock=lambda: clock.t,
                                    sleep_fn=sleep, stagger_sec=25.0)
        self.assertGreaterEqual(keeper.stagger_sec, MIN_PERIODIC_STAGGER_SEC)
        calls = []
        orig_check = bridge.check

        def check(bookmaker):
            calls.append((bookmaker, clock.t))
            return orig_check(bookmaker)

        bridge.check = check
        keeper.run_cycle(bookmakers=("Synottip", "TipsportSK"))
        self.assertEqual([bm for bm, _ in calls], ["Synottip", "TipsportSK"])
        self.assertEqual(sleeps, [25.0])
        self.assertGreaterEqual(calls[1][1] - calls[0][1], keeper.stagger_sec)


HOLD_TEST_EVENTS = 2


class AutoLoginHoldTests(_ColdProbeTestCase):
    def test_no_order_of_checks_ever_lifts_a_hold(self):
        """Every order of events after each start: only a proven login or no hold at all permits a login."""
        gate = unclear("access_gate_blocked:cloudflare_waf", gate_blocked=True, gate_kind="cloudflare_waf")
        events = {
            "guest": (GUEST, False), "guest_forced": (GUEST, True),
            "unclear": (unclear("probe_inconclusive"), False), "unclear_forced": (unclear("probe_inconclusive"), True),
            "gate_forced": (gate, True),
            "manual_unclear": ("probe_inconclusive", None), "manual_5xx": ("http_503", None),
        }
        starts = [dict(status="needs_attention", logged_in=False, needs_attention=True, attention_reason=reason, **extra)
                  for reason in ("cloudflare_waf:cloudflare_title:x", "logout_rg", "probe_failed", "unexpected_html",
                                 "never_seen_before", "relogin_not_submitted:relogin_error", None)
                  for extra in ({}, {"manual_vnc_required": True})]
        starts.append(dict(status="logged_out", logged_in=False, detail="logout"))
        for book in ("Tipos", "FortunaSK"):
            for start in starts:
                for order in itertools.product(events, repeat=HOLD_TEST_EVENTS):
                    self.now = NOW
                    self.seed(book, status="logged_in", logged_in=True)
                    self.seed(book, **start)
                    bridge = _Bridge(GUEST, relogin=[IN])
                    for name in order + ("guest", "guest_forced"):
                        reply, force = events[name]
                        self.now += 4000
                        if force is None:
                            self.store.update_session_state(book, {
                                "status": "needs_attention", "logged_in": False, "needs_attention": True,
                                "attention_reason": reply, "last_checked_at": self.now}, now_ts=self.now)
                            continue
                        bridge.checks = [reply]
                        keeper = self.keeper(bridge)
                        keeper.run_cycle(bookmakers=(book,), force=force)
                        keeper.attempt_preexec_relogin(book, now_ts=self.now)
                    self.assertEqual(bridge.relogins, 0, (book, start, order))
                    self.assertTrue(self.store.get_session(book).auto_login_hold)
                    self.assertFalse(self.store.reserve_auto_login(book, now_ts=self.now))

    def test_hold_is_backfilled_and_only_a_proven_login_lifts_it(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "pilot.sqlite3"
        self.store = PilotStore(path, clock=lambda: self.now)
        self.seed("Tipos", status="needs_attention", logged_in=False, needs_attention=True, attention_reason="captcha")
        self.store.close()
        conn = sqlite3.connect(path)
        conn.execute("ALTER TABLE pilot_sessions DROP COLUMN auto_login_hold")
        conn.commit()
        conn.close()
        self.store = PilotStore(path, clock=lambda: self.now)
        self.addCleanup(self.store.close)
        self.assertEqual(self.store.get_session("Tipos").auto_login_hold, "captcha")
        self.store.update_session_state("Tipos", {"status": "logged_out", "logged_in": False}, now_ts=NOW)
        self.assertEqual(self.store.get_session("Tipos").auto_login_hold, "captcha")
        self.store.update_session_state("Tipos", {**IN, "last_checked_at": NOW}, now_ts=NOW)
        self.assertIsNone(self.store.get_session("Tipos").auto_login_hold)
        self.assertFalse(self.store.reserve_auto_login("Tipos", now_ts=NOW))
        self.store.update_config({"auto_relogin_enabled": True})
        self.assertTrue(self.store.reserve_auto_login("Tipos", now_ts=NOW))


class MonacoBetColdConfirmTests(_ColdProbeTestCase):
    def test_stop_overrides_pending_confirmation_even_with_warm_slot(self):
        self.seed("MonacoBetSK")
        bridge = _Bridge(IN)
        keeper = self.keeper(bridge, exec_client=_WarmExec({**UNCLEAR_WARM, "bookmaker": "MonacoBetSK"}))
        pending = _Recheck.after_inconclusive(
            "MonacoBetSK", MAX_INCONCLUSIVE_CHECKS - 1, NOW - 121, warm=True, gate_blocked=False)
        self.assertEqual(pending, _Recheck(2, NOW - 1, True))
        keeper._inconclusive["MonacoBetSK"] = pending
        self.assertEqual(keeper.run_cycle(bookmakers=("MonacoBetSK",)), {})
        self.assertEqual((keeper._exec_client.checks, bridge.seen, bridge.relogins), ([], 0, 0))
        for n, warm, gate in ((1, True, False), (2, False, False), (2, True, True)):
            self.assertFalse(_Recheck.after_inconclusive(
                "MonacoBetSK", n, NOW, warm=warm, gate_blocked=gate).confirm_cold)

    def _cycle_to_parking_point(self, keeper, bridge):
        # Exercise the cold-confirm state machine on an admitted session. The
        # Monaco-specific scheduling decision is checked separately above.
        keeper.run_cycle(bookmakers=("Synottip",))
        self.assertEqual(bridge.seen, 0)
        self.now += 61
        keeper.run_cycle(bookmakers=("Synottip",))
        pending = keeper._inconclusive["Synottip"]
        self.assertEqual(pending, _Recheck(2, self.now + 120, False))
        keeper._inconclusive["Synottip"] = pending._replace(confirm_cold=True)
        self.now += 121
        return keeper.run_cycle(bookmakers=("Synottip",))

    def test_positive_cold_proof_prevents_parking(self):
        self.seed("Synottip")
        bridge = _Bridge(IN)
        keeper = self.keeper(bridge, exec_client=_WarmExec(UNCLEAR_WARM))
        out = self._cycle_to_parking_point(keeper, bridge)
        self.assertEqual(bridge.seen, 1, "exactly one cold read-only confirmation")
        self.assertEqual(keeper._exec_client.checks, ["Synottip"] * 2)
        self.assertEqual(bridge.relogins, 0)
        self.assertEqual(out["Synottip"]["outcome"], "ok")
        sess = self.store.get_session("Synottip")
        self.assertTrue(sess.logged_in)
        self.assertFalse(sess.manual_vnc_required)

    def test_unclear_or_failed_cold_check_parks_as_today(self):
        for cold_reply in (unclear("probe_inconclusive"), GUEST,
                           {"status": "logged_in", "logged_in": True, "needs_attention": True},
                           {**IN, "bookmaker": "Tipos"}, {**IN, "healthy": False}, {**IN, "gate_kind": "cloudflare_waf"}):
            with self.subTest(reply=cold_reply):
                self.setUp()
                self.seed("Synottip")
                bridge = _Bridge(cold_reply)
                keeper = self.keeper(bridge, exec_client=_WarmExec(UNCLEAR_WARM))
                out = self._cycle_to_parking_point(keeper, bridge)
                self.assertEqual(bridge.seen, 1)
                self.assertEqual(out["Synottip"]["outcome"], "manual_vnc_required")
                self.assertTrue(self.store.get_session("Synottip").manual_vnc_required)

    def test_confirmation_exception_cannot_leave_an_expired_session_logged_in(self):
        self.seed("Synottip")
        bridge = _Bridge(IN)
        keeper = self.keeper(bridge, exec_client=_WarmExec(UNCLEAR_WARM))
        with patch.object(bridge, "check", side_effect=RuntimeError("probe failed")) as check:
            out = self._cycle_to_parking_point(keeper, bridge)
        check.assert_called_once_with("Synottip")
        self.assertEqual(out["Synottip"]["outcome"], "manual_vnc_required")
        self.assertFalse(self.store.get_session("Synottip").logged_in)
        self.assertEqual(bridge.relogins, 0)

    def test_challenge_outranks_conflicting_success_and_busy(self):
        self.seed("TipsportSK")
        bridge = _Bridge({**IN, "deferred": True, "gate": "none",
                          "attention_reason": "access_gate_blocked:cloudflare_waf"})
        keeper = self.keeper(bridge)
        keeper.run_cycle(bookmakers=("TipsportSK",))
        sess = self.store.get_session("TipsportSK")
        self.assertFalse(sess.logged_in)
        self.assertEqual(sess.attention_reason, "access_gate_blocked:cloudflare_waf")
        self.assertEqual(bridge.relogins, 0)

    def test_confirmation_waits_out_the_pause_then_confirms_once(self):
        for cold_reply, parked in ((IN, False), (unclear("probe_inconclusive"), True)):
            with self.subTest(parked=parked):
                self.setUp()
                self.seed("Synottip")
                bridge = _Bridge(cold_reply)
                keeper = self.keeper(bridge, exec_client=_WarmExec(UNCLEAR_WARM))
                keeper._last_cold_probe_at["Synottip"] = NOW - 100
                out = self._cycle_to_parking_point(keeper, bridge)
                self.assertEqual(bridge.seen, 0, "no cold call inside the pause between cold probes")
                self.assertEqual(out["Synottip"]["outcome"], "deferred_busy")
                self.assertFalse(self.store.get_session("Synottip").manual_vnc_required)
                self.now += SITE_DOWN_RETRY_SEC
                out = keeper.run_cycle(bookmakers=("Synottip",))
                self.assertEqual(bridge.seen, 1, "exactly one confirm once the pause has expired")
                sess = self.store.get_session("Synottip")
                self.assertEqual(sess.manual_vnc_required, parked)
                self.assertEqual(sess.logged_in, not parked)

    def test_cold_gate_replaces_ambiguity_and_survives_restart(self):
        self.seed("Synottip")
        bridge = _Bridge({**IN, "gate": {"kind": "cloudflare_waf", "blocked": True}})
        keeper = self.keeper(bridge, exec_client=_WarmExec(UNCLEAR_WARM))
        self._cycle_to_parking_point(keeper, bridge)
        sess = self.store.get_session("Synottip")
        self.assertEqual(sess.attention_reason, "cloudflare_waf")
        self.assertEqual(sess.keepalive_status, "needs_attention")
        self.assertIsNone(sess.auto_relogin_attempted_at)
        self.assertFalse(sess.logged_in)
        self.now += 3600
        self.keeper(bridge).run_cycle(bookmakers=("Synottip",))
        self.assertEqual((bridge.seen, bridge.relogins), (1, 0))

    def test_confirmation_never_happens_after_a_gate(self):
        self.seed("Synottip")
        bridge = _Bridge(IN)
        gated = {**UNCLEAR_WARM, "gate": "cloudflare_waf", "gate_blocked": True,
                 "attention_reason": "cloudflare_waf"}
        keeper = self.keeper(bridge, exec_client=_WarmExec(gated))
        out = keeper.run_cycle(bookmakers=("Synottip",))
        self.assertEqual(bridge.seen, 0)
        self.assertEqual(out["Synottip"]["outcome"], "manual_vnc_required")
        self.assertEqual(self.store.get_session("Synottip").attention_reason, "cloudflare_waf")


if __name__ == "__main__":
    unittest.main()
