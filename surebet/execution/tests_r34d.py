"""R34d: session recovery after a restart, patient login form, unproven warm pages, LIVE storno evidence. Offline."""
from __future__ import annotations

from contextlib import ExitStack
import json
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from surebet.execution.adapters import relogin
from surebet.execution.adapters.base import AdapterPrepareStatus, SessionHealthStatus
from surebet.execution.adapters.driver import ElementClickInterceptedError
from surebet.execution.adapters.fortuna import FortunaSKAdapter
from surebet.execution.adapters.tests_adapters import _build_fortuna_match_driver
from surebet.execution.pilot_session_keeper import PilotSessionKeeper
from surebet.execution.pilot_store import PilotStore
from surebet.execution.tests_r30_dynamic_warm_pool import _StubShellDriver, _load_broker_module
from surebet.execution.tests_r34c import GUEST, IN, NOW, _Bridge, unclear

BUSY = {"ok": True, "deferred": True, "defer_reason": "cpu_psi_high", "relogin_attempted": False}


FAILED = {"ok": True, "status": "needs_attention", "needs_attention": True, "manual_vnc_required": True,
          "attention_reason": "unexpected_html", "relogin_attempted": True}


class RestartTests(unittest.TestCase):
    def setUp(self):
        self.now = NOW
        self.store = PilotStore(":memory:", clock=lambda: self.now)
        self.addCleanup(self.store.close)
        self.store.update_config({"dry_run": True, "auto_keepalive_enabled": True, "auto_relogin_enabled": True}, now_ts=NOW)

    def seed(self, book, **state):
        self.store.update_session_state(book, {**IN, "last_checked_at": NOW - 9000, "last_keepalive_at": NOW - 9000}, now_ts=NOW - 9000)
        self.store.update_session_state(book, {**IN, "last_checked_at": NOW - 7000, **state}, now_ts=NOW - 7000)

    def restart(self, bridge):
        return PilotSessionKeeper(self.store, bridge, clock=lambda: self.now, sleep_fn=lambda _s: None,
                                  telegram_notifier=SimpleNamespace(notify_session_vnc_required=lambda **_k: None))

    def test_guest_after_restart_gets_one_login_and_no_more(self):
        for book in ("Synottip", "MonacoBetSK", "Tipos", "TipsportSK"):
            with self.subTest(book=book):
                self.now = NOW
                self.seed(book, status="logged_out", logged_in=False)
                bridge = _Bridge(GUEST, relogin=[dict(FAILED) for _ in range(9)])
                for _ in range(4):  # Every restart forgets the in-memory counters.
                    keeper = self.restart(bridge)
                    for _ in range(3):
                        keeper.run_cycle(bookmakers=(book,))
                        self.now += 1300
                if book == "MonacoBetSK":
                    self.assertEqual((bridge.seen, bridge.relogins), (0, 0))
                    self.assertFalse(self.store.get_session(book).logged_in)
                    continue
                self.assertEqual(bridge.relogins, 1)
                sess = self.store.get_session(book)
                self.assertEqual((sess.manual_vnc_required, sess.logged_in), (True, False))

    def test_restart_recovers_a_plain_guest(self):
        self.seed("Synottip", status="logged_out", logged_in=False)
        bridge = _Bridge(GUEST)
        self.restart(bridge).run_cycle(bookmakers=("Synottip",))
        self.assertTrue(self.store.get_session("Synottip").logged_in)
        self.assertEqual(bridge.relogins, 1)

    def test_session_lost_right_after_a_successful_login_is_recovered(self):
        # Production 22.12. 21:29: login ok, no good check in between, page unclear three times.
        self.seed("Tipos")
        bridge = _Bridge(GUEST, *[unclear("logged_in_indicator_missing")] * 3, GUEST, relogin=[dict(IN), dict(FAILED), dict(IN)])
        keeper = self.restart(bridge)
        keeper.run_cycle(bookmakers=("Tipos",))
        sess = self.store.get_session("Tipos")
        self.assertEqual((sess.logged_in, sess.auto_relogin_attempted_at), (True, sess.last_keepalive_at))
        self.now += 700
        for _ in range(3):
            keeper.run_cycle(bookmakers=("Tipos",))
            self.now += 130
        self.assertTrue(self.store.get_session("Tipos").manual_vnc_required)
        for _ in range(5):  # The second login fails, so there must be no third one.
            self.now += 1300
            keeper.run_cycle(bookmakers=("Tipos",))
        self.assertEqual(bridge.relogins, 2)
        self.assertTrue(self.store.get_session("Tipos").manual_vnc_required)

    def test_bookmaker_that_keeps_ending_sessions_gets_a_bounded_number_of_logins(self):
        for book, checks in (("Tipos", (GUEST,)), ("Tipos", (unclear("logged_in_indicator_missing"),) * 3 + (GUEST,)), ("FortunaSK", (GUEST,))):
            with self.subTest(book=book, checks=len(checks)):
                self.setUp()
                self.seed(book)
                bridge, logins = _Bridge(*checks), []
                scripted = bridge.check
                bridge.check = bridge.keepalive = lambda b: scripted(b) if b == book else {"ok": True, "bookmaker": b, **GUEST}
                keeper = self.restart(bridge)
                while self.now < NOW + 80000:
                    before = bridge.relogins
                    keeper.run_cycle()  # As the service loop does: the keeper itself picks the books.
                    if bridge.relogins > before:
                        logins.append(self.now)
                        bridge.checks = list(checks)
                        keeper = self.restart(bridge)  # A restart must not reset the limit.
                    self.now += 30
                self.assertEqual(len(logins), 12)
                self.assertGreaterEqual(min(b - a for a, b in zip(logins, logins[1:])), 1200)
                sess = self.store.get_session(book)
                self.assertEqual((sess.manual_vnc_required, sess.attention_reason), (True, "auto_relogin_daily_limit"))

    def test_login_interrupted_by_a_crash_is_counted_and_never_repeated(self):
        class Killed(BaseException):
            pass

        for book, was_in in (("FortunaSK", True), ("Synottip", True), ("Synottip", False), ("Tipos", False)):
            with self.subTest(book=book, was_in=was_in):
                self.setUp()
                self.seed(book, **({} if was_in else {"status": "logged_out", "logged_in": False}))
                bridge = _Bridge(GUEST)
                submit = bridge.relogin

                def crash(bookmaker):
                    submit(bookmaker)
                    raise Killed

                bridge.relogin = crash
                with self.assertRaises(Killed):
                    self.restart(bridge).run_cycle(bookmakers=(book,))
                self.assertEqual((self.store.count_auto_logins(book, since=NOW - 1), self.submitted()), (1, []))
                bridge.relogin = submit
                for _ in range(3):
                    keeper = self.restart(bridge)
                    for _ in range(4):
                        keeper.run_cycle(bookmakers=(book,))
                        self.now += 1300
                self.assertEqual(bridge.relogins, 1)
                sess = self.store.get_session(book)
                self.assertEqual((sess.manual_vnc_required, sess.attention_reason), (True, "auto_relogin_outcome_unknown"))

    def test_login_stop_before_an_attempt_is_recorded_and_reported_once(self):
        for reason in ("auto_relogin_daily_limit", "auto_relogin_outcome_unknown"):
            with self.subTest(reason=reason):
                self.setUp()
                for book in ("FortunaSK", "NikeSK"):
                    self.store.update_session_state(book, {**IN, "balance_minor": 5000, "last_checked_at": NOW,
                                                           "last_keepalive_at": NOW - 70000, "last_login_at": NOW - 70000}, now_ts=NOW)
                if reason == "auto_relogin_daily_limit":
                    for i in range(12):
                        at = NOW - 60000 + i * 1201
                        self.assertTrue(self.store.reserve_auto_login("FortunaSK", now_ts=at))
                        self.store.update_session_state("FortunaSK", {**IN, "last_checked_at": at}, now_ts=at)
                    self.store.update_session_state("FortunaSK", {**IN, "last_checked_at": NOW, "last_keepalive_at": NOW}, now_ts=NOW)
                alerts = []
                def delivered(**kwargs):
                    alerts.append((kwargs["reason"], kwargs["pilot_halted"]))
                    return SimpleNamespace(ok=True)
                tg = SimpleNamespace(notify_session_vnc_required=delivered)
                bridge = _Bridge(GUEST)
                # Only the in-memory simulator is armed. The process master stays off.
                with patch.object(self.store, "_env", {"PHASE_B_LIVE_EXECUTION": "1"}):
                    self.store.update_config({"dry_run": False, "live_enabled": True}, now_ts=NOW)
                    if reason == "auto_relogin_outcome_unknown":
                        # The interruption happens after arming. A pending attempt blocks re-arming.
                        self.assertTrue(self.store.reserve_auto_login("FortunaSK", now_ts=NOW))
                    keeper = PilotSessionKeeper(self.store, bridge, clock=lambda: self.now, sleep_fn=lambda _s: None, telegram_notifier=tg)
                    sess, sent = keeper.attempt_preexec_relogin("FortunaSK")
                    self.assertEqual((sess.manual_vnc_required, sess.logged_in, sess.attention_reason, sent), (True, False, reason, True))
                    self.assertTrue(self.store.get_config().halted)
                    self.now += 100000  # The day passing by does not lift the stop.
                    self.assertEqual(keeper.attempt_preexec_relogin("FortunaSK"), (None, False))
                    for _ in range(3):
                        keeper.run_cycle(bookmakers=("FortunaSK",))
                        self.now += 1300
                self.assertEqual((alerts, bridge.relogins), ([(reason, True)], 0))
                self.assertTrue(self.store.get_session("FortunaSK").manual_vnc_required)

    def submitted(self):
        return [json.loads(row[0]) for row in self.store._conn.execute(
            "SELECT details_json FROM pilot_config_events WHERE event_type = 'auto_login_submitted' ORDER BY rowid")]

    def test_each_submitted_login_leaves_one_event_saved_with_its_outcome(self):
        for reply, logged_in in ((IN, True), (FAILED, False)):
            with self.subTest(logged_in=logged_in):
                self.setUp()
                self.seed("Synottip")
                append = self.store._append_event_tx

                def broken(event, *args):
                    if event == "auto_login_submitted":
                        raise sqlite3.OperationalError("disk I/O error")
                    return append(event, *args)

                self.store._append_event_tx = broken
                with self.assertRaises(sqlite3.OperationalError):
                    self.restart(_Bridge(GUEST, relogin=[dict(reply)])).run_cycle(bookmakers=("Synottip",))
                sess = self.store.get_session("Synottip")  # The outcome is rolled back, the reservation is not.
                self.assertNotEqual((sess.logged_in, sess.last_login_at), (True, self.now))
                self.assertFalse(sess.manual_vnc_required)
                self.assertEqual(self.store.count_auto_logins("Synottip", since=0), 1)

                self.setUp()
                self.seed("Synottip")
                self.restart(_Bridge(GUEST, relogin=[dict(reply)])).run_cycle(bookmakers=("Synottip",))
                self.assertEqual(self.submitted(), [{"bookmaker": "Synottip", "logged_in": logged_in}])
                self.assertEqual(self.store.count_auto_logins("Synottip", since=0), 1)

    def test_login_that_was_never_sent_costs_nothing(self):
        for reply in ({"status": "needs_attention", "needs_attention": True, "relogin_attempted": False,
                       "auto_relogin_reason": "relogin_not_submitted:login_form_not_found"},
                      {**IN, "relogin_attempted": False}):
            with self.subTest(reply=reply["status"]):
                self.setUp()
                self.seed("Synottip")
                self.restart(_Bridge(GUEST, relogin=[reply])).run_cycle(bookmakers=("Synottip",))
                self.assertEqual((self.store.count_auto_logins("Synottip", since=0), self.submitted()), (0, []))
                self.assertIsNone(self.store.get_session("Synottip").auto_relogin_attempted_at)

    def test_unclear_page_gets_a_cold_read_as_soon_as_the_last_login_is_old_enough(self):
        for login_age, wait in ((5000, 0), (0, 1200)):
            with self.subTest(login_age=login_age):
                self.now = NOW
                self.seed("Tipos")
                self.store.update_session_state("Tipos", {**IN, "last_checked_at": NOW, "last_keepalive_at": NOW,
                                                                "auto_relogin_attempted_at": NOW - login_age}, now_ts=NOW)
                bridge = _Bridge(*[unclear("logged_in_indicator_missing")] * 3, GUEST)
                keeper = self.restart(bridge)
                self.now += 700
                while not self.store.get_session("Tipos").manual_vnc_required:
                    keeper.run_cycle(bookmakers=("Tipos",))
                    self.now += 30
                    self.assertLess(self.now, NOW + 2000)
                parked = self.now
                while not bridge.relogins:
                    keeper.run_cycle(bookmakers=("Tipos",))
                    self.now += 30
                    self.assertLess(self.now, NOW + 2000)
                login = self.now - 30
                self.assertGreaterEqual(login - (NOW - login_age), 1200)
                self.assertLessEqual(login - max(parked, NOW - login_age + wait), 60)
                self.assertTrue(self.store.get_session("Tipos").logged_in)

    def test_operator_logout_is_not_undone(self):
        self.seed("Tipos", status="logged_out", logged_in=False, detail="logout")
        bridge = _Bridge(GUEST)
        keeper = self.restart(bridge)
        for _ in range(3):
            keeper.run_cycle(bookmakers=("Tipos",))
            self.now += 1300
        self.assertEqual(bridge.relogins, 0)

    def test_busy_host_pauses_a_parked_session_and_keeps_its_stop(self):
        self.seed("Synottip", status="needs_attention", logged_in=False, needs_attention=True, manual_vnc_required=True,
                  attention_reason="probe_inconclusive")
        bridge = _Bridge(GUEST, relogin=[dict(BUSY) for _ in range(99)])
        keeper = self.restart(bridge)
        keeper._startup_reconciled_non_live.add("Synottip")
        keeper.run_cycle(bookmakers=("Synottip",))
        self.assertEqual((bridge.seen, bridge.relogins), (1, 1))
        self.now += 30
        keeper.run_cycle(bookmakers=("Synottip",))
        self.assertEqual(bridge.seen, 1, "no new browser on the next 30 s poll")
        sess = self.store.get_session("Synottip")
        self.assertEqual((sess.manual_vnc_required, sess.attention_reason), (True, "probe_inconclusive"))

    def test_unclear_page_without_a_stop_is_looked_at_again(self):
        self.seed("Tipos", status="needs_attention", logged_in=False, needs_attention=True,
                  attention_reason="logged_in_indicator_missing")
        bridge = _Bridge(unclear("logged_in_indicator_missing"), IN)
        keeper = self.restart(bridge)
        for _ in range(4):
            keeper.run_cycle(bookmakers=("Tipos",))
            self.now += 700
        self.assertTrue(self.store.get_session("Tipos").logged_in)
        self.assertEqual(bridge.relogins, 0)


class LoginFormTests(unittest.TestCase):
    """The page is scripted per 250 ms poll; time only moves through wait_ms."""

    def run_login(self, *, clicks=(None,), forms, gates=((None, "ok"),)):
        clock = SimpleNamespace(t=0.0)
        bookmaker = "Synottip"
        url = relogin.DEFAULT_BOOKMAKER_SESSION_URLS[bookmaker]
        driver = SimpleNamespace(url=url, wait_ms=lambda ms: setattr(clock, "t", clock.t + ms / 1000.0))
        seen = []

        def step(script):
            items = list(script)
            return lambda *_a, **_k: items.pop(0) if len(items) > 1 else items[0]

        reveal = step(clicks)

        def click(_driver, _book, _origin, *, submit, prior_handle=None):
            seen.append("submit" if submit else "reveal")
            return "dispatch_uncertain" if submit else reveal()

        guest = {"logged_in": False, "gate_blocked": False, "gate_kind": None, "status": "logged_out",
                 "attention_reason": None, "reason": "guest"}
        with ExitStack() as stack:
            for name, value in (("_initial_session", lambda *_a: guest), ("_disable_network_capture_fail_closed", lambda _d: True),
                                ("_any_visible", lambda *_a, **_k: False), ("_guarded_click", click),
                                ("_guarded_field_click", lambda *_a, **_k: (None, None)),
                                ("check_autofill_booleans", step(forms)), ("detect_blocking_gate", step(gates))):
                stack.enter_context(patch.object(relogin, name, value))
            stack.enter_context(patch.object(relogin.time, "monotonic", lambda: clock.t))
            return relogin.run_autofill_relogin(driver, bookmaker, autofill_wait_sec=5.0), seen, clock.t

    NONE = relogin.AutofillState(False, False, False)
    EMPTY = relogin.AutofillState(True, False, False)
    READY = relogin.AutofillState(True, True, True)

    def test_late_form_and_late_autofill_reach_the_single_submit(self):
        got, seen, _ = self.run_login(clicks=("unverified_login_target",) * 3 + (None,),
                                      forms=(self.NONE,) * 8 + (self.EMPTY,) * 15 + (self.READY,))
        self.assertEqual(seen, ["reveal"] * 4 + ["submit"])
        self.assertTrue(got["relogin_attempted"])

    def test_nothing_submitted_is_reported_as_no_attempt(self):
        for clicks, reason in (((None,), "login_form_not_found"), (("unverified_login_target",), "unverified_login_target")):
            got, seen, waited = self.run_login(clicks=clicks, forms=(self.NONE,))
            self.assertEqual((got["attention_reason"], got["relogin_attempted"], got["submit_clicks"]),
                             (f"relogin_not_submitted:{reason}", False, 0))
            self.assertNotIn("submit", seen)
            self.assertLess(waited, 6.0)

    def test_uncertain_reveal_press_is_never_repeated(self):
        got, seen, _ = self.run_login(clicks=("dispatch_uncertain",), forms=(self.READY,))
        self.assertEqual((seen, got["attention_reason"], got["relogin_attempted"]), (["reveal"], "dispatch_uncertain", True))

    def test_gate_while_waiting_stops_at_once(self):
        for clicks in (("unverified_login_target",), (None,)):
            got, seen, waited = self.run_login(clicks=clicks, forms=(self.NONE,), gates=(("captcha", "captcha"),))
            self.assertEqual((seen, got["attention_reason"], got["relogin_attempted"]), (["reveal"], "captcha", True))
            self.assertLess(waited, 1.0)

    def test_empty_autofill_stays_a_hard_stop(self):
        got, seen, _ = self.run_login(forms=(self.EMPTY,))
        self.assertEqual((seen, got["attention_reason"], got["relogin_attempted"]), (["reveal"], "autofill_empty", True))


class WarmPageTests(unittest.TestCase):
    def test_page_without_any_login_evidence_is_unclear_not_logged_out(self):
        broker = _load_broker_module()
        adapter = SimpleNamespace(_event_id=None, _wrapper=lambda: None)
        for book, url in (("Synottip", "https://sport.synottip.sk/"), ("TipsportSK", "https://www.tipsport.sk/kurzy")):
            with self.subTest(book=book), patch.object(broker.time, "sleep", lambda _s: None):
                health = broker._check_tier23_shell_session_health(book, _StubShellDriver(url), adapter, {"status": 200})
                self.assertEqual((health.status, health.logged_in), (SessionHealthStatus.NEEDS_ATTENTION, False))
                self.assertIn("logged_in_indicator_missing", (health.detail, getattr(health, "attention_reason", None)))


class FortunaCoverTests(unittest.TestCase):
    def test_slip_whose_empty_state_renders_late_is_used(self):
        real, reads = FortunaSKAdapter._is_betslip_clean_empty, []

        def read(adapter):
            reads.append(1)
            return (False, "betslip_empty_state_unverified") if len(reads) <= 2 else real(adapter)

        with patch.object(FortunaSKAdapter, "_is_betslip_clean_empty", read):
            result, state = self.prepare(0)
        self.assertTrue(result.ready, result.reason)
        self.assertEqual((state["selection_clicks"], state["submit_clicks"]), (1, 0))

    def test_slip_that_never_reads_empty_stops_before_the_pick(self):
        with patch.object(FortunaSKAdapter, "_is_betslip_clean_empty", return_value=(False, "unverified")):
            result, state = self.prepare(0)
        self.assertEqual((result.status, state["selection_clicks"]), (AdapterPrepareStatus.BETSLIP_NOT_EMPTY, 0))

    def prepare(self, covered):
        driver, state = _build_fortuna_match_driver()
        button = state["pick_btn"]
        button.attrs["class"] = "odds-button f-button-reset-styles"  # Production markup carries no data-test.
        button.attrs.pop("data-test", None)
        checks = []

        def hit():
            checks.append(1)
            if len(checks) <= covered:
                raise ElementClickInterceptedError("occluded", reason="occluded", cx=230.0, cy=434.0)

        button.assert_hit_target = hit
        result = FortunaSKAdapter(driver).prepare_leg(
            driver.url, "Zápas", "Slovan", 5, "2.10", selection_id="ufo:opt:m1-k1-1", market_id="ufo:mkt:m1-k1",
            event_name="Slovan - Trnava")
        return result, state

    def test_price_uncovered_within_half_a_second_is_picked_once(self):
        result, state = self.prepare(3)
        self.assertTrue(result.ready, result.reason)
        self.assertEqual((state["selection_clicks"], state["submit_clicks"]), (1, 0))

    def test_price_that_stays_covered_is_never_pressed(self):
        result, state = self.prepare(999)
        self.assertEqual((result.ready, state["selection_clicks"], state["submit_clicks"]), (False, 0, 0))
        self.assertNotEqual(result.status, AdapterPrepareStatus.READY)


if __name__ == "__main__":
    unittest.main()
