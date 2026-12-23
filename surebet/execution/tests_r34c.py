"""R34c: inconclusive sessions, relogin accounting, outcome taxonomy, durable DRY-RUN slip ownership. Offline."""
from __future__ import annotations

from contextlib import nullcontext
from decimal import Decimal
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from surebet.execution.adapters import relogin
from surebet.execution.adapters.base import AdapterPrepareStatus, PrepareLegResult, _LegMark
from surebet.execution.adapters.driver import ActiveCdpClient
from surebet.execution.adapters.monacobet import MonacoBetDryRunAdapter
from surebet.execution.pilot_outcome import classify_attempt, summarize_outcomes
from surebet.execution.pilot_session_keeper import (
    MAX_INCONCLUSIVE_CHECKS,
    MAX_PARKED_CHECKS,
    MAX_SITE_DOWN_RETRIES,
    SITE_DOWN_RETRY_SEC,
    PilotSessionKeeper,
)
from surebet.execution.pilot_store import PilotStore
from surebet.inspector.pilot_routes import PilotApiError, _sanitize_payload

NOW = 1_797_900_000.0
BROKER = Path(__file__).resolve().parents[2] / "deploy/phase-b/pilot-broker/phaseb-exec-broker"
SESSION_BROKER = BROKER.with_name("phaseb-pilot-broker")


class _Bridge:
    """Session broker double: scripted checks, counted logins."""

    def __init__(self, *checks, relogin=None):
        self.checks, self.relogin_reply, self.relogins, self.seen = list(checks), relogin, 0, 0
        self.books = []

    def check(self, bookmaker):
        self.seen += 1
        self.books.append(bookmaker)
        reply = self.checks.pop(0) if len(self.checks) > 1 else self.checks[0]
        return {"ok": True, "bookmaker": bookmaker, "logged_in": False, **reply}

    keepalive = check

    def relogin(self, bookmaker):
        self.relogins += 1
        if isinstance(self.relogin_reply, Exception):
            raise self.relogin_reply
        if self.relogin_reply:
            return {"bookmaker": bookmaker, **self.relogin_reply.pop(0)}
        return {"ok": True, "bookmaker": bookmaker, "status": "logged_in", "logged_in": True, "relogin_attempted": True}


IN = {"status": "logged_in", "logged_in": True}
GUEST = {"status": "logged_out", "guest_detected": True}


def unclear(reason, **extra):
    return {"status": "needs_attention", "needs_attention": True, "attention_reason": reason, **extra}


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.now = NOW
        self.store = PilotStore(":memory:", clock=lambda: self.now)
        self.addCleanup(self.store.close)
        self.store.update_config({"dry_run": True, "auto_keepalive_enabled": True, "auto_relogin_enabled": True}, now_ts=NOW)
        self.alerts = []

    def keeper(self, bridge, book="Synottip"):
        self.store.update_session_state(book, {**IN, "last_checked_at": NOW - 700, "last_keepalive_at": NOW - 700}, now_ts=NOW - 700)
        keeper = PilotSessionKeeper(self.store, bridge, clock=lambda: self.now, sleep_fn=lambda _s: None,
                                    telegram_notifier=SimpleNamespace(notify_session_vnc_required=lambda **k: self.alerts.append(k)))
        keeper._startup_reconciled_non_live.update(("Stake", "Tipos", "TipsportSK", "Synottip", "MonacoBetSK"))
        return keeper

    def test_one_unclear_check_is_not_a_logout(self):
        for reason in ("probe_inconclusive", "logged_in_indicator_missing"):
            bridge = _Bridge(unclear(reason), IN)
            keeper = self.keeper(bridge)
            keeper.run_cycle()
            sess = self.store.get_session("Synottip")
            self.assertTrue(sess.logged_in)
            self.assertFalse(sess.manual_vnc_required)
            self.assertEqual(sess.checked_at, NOW - 700)  # An unclear check never renews freshness.
            keeper.run_cycle()
            self.assertEqual(bridge.seen, 1)  # Not hammered on the next 30 s poll.
            self.now += 61
            keeper.run_cycle()
            self.assertEqual(bridge.seen, 1)  # No cold re-probe before the pause ends.
            self.now += SITE_DOWN_RETRY_SEC
            keeper.run_cycle()
            self.assertEqual(self.store.get_session("Synottip").checked_at, self.now)
            self.assertEqual((bridge.relogins, self.alerts), (0, []))
            self.now = NOW

    def test_persistent_uncertainty_parks_then_recovers_without_login(self):
        bridge = _Bridge(*[unclear("probe_inconclusive")] * MAX_INCONCLUSIVE_CHECKS, IN)
        keeper = self.keeper(bridge)
        for _ in range(MAX_INCONCLUSIVE_CHECKS):
            keeper.run_cycle()
            self.now += SITE_DOWN_RETRY_SEC
        sess = self.store.get_session("Synottip")
        self.assertTrue(sess.manual_vnc_required)
        self.assertEqual(len(self.alerts), 1)
        keeper.run_cycle()
        self.assertEqual(bridge.seen, MAX_INCONCLUSIVE_CHECKS)  # Cooldown holds.
        self.now += 1200
        keeper.run_cycle()
        self.assertTrue(self.store.get_session("Synottip").logged_in)
        self.assertEqual(bridge.relogins, 0)

    def test_guest_after_uncertainty_gets_exactly_one_login(self):
        bridge = _Bridge(*[unclear("logged_in_indicator_missing")] * MAX_INCONCLUSIVE_CHECKS, GUEST,
                         relogin=RuntimeError("submit result unknown"))
        keeper = self.keeper(bridge, "MonacoBetSK")
        for _ in range(MAX_INCONCLUSIVE_CHECKS):
            keeper.run_cycle()
            self.now += 130
        for _ in range(6):
            self.now += 1300
            keeper.run_cycle()
        self.assertEqual(bridge.relogins, 1)
        self.assertTrue(self.store.get_session("MonacoBetSK").manual_vnc_required)

    def test_gates_stop_at_once_and_are_never_rechecked(self):
        for gate in ("captcha", "challenge_2fa", "cloudflare_waf", "http_403_forbidden"):
            with self.subTest(gate=gate):
                bridge = _Bridge(unclear(f"access_gate_blocked:{gate}", gate_blocked=True, gate_kind=gate))
                keeper = self.keeper(bridge, "TipsportSK")
                keeper.run_cycle()
                self.assertTrue(self.store.get_session("TipsportSK").manual_vnc_required)
                self.now += 90_000
                keeper.run_cycle()
                self.assertEqual((bridge.seen, bridge.relogins), (1, 0))
                self.now = NOW

    def test_crash_before_submit_is_not_an_attempt_but_unknown_is(self):
        for code, expected in (("relogin_not_submitted:cdp_timeout", 3), ("relogin_failed:cdp_timeout", 1), ("vnc_helper_timeout", 1)):
            with self.subTest(code=code):
                self.setUp()  # Login records are durable, so each case needs its own store.
                error = RuntimeError("helper")
                error.code = code
                bridge = _Bridge(GUEST, relogin=error)
                keeper = self.keeper(bridge, "Tipos")
                for _ in range(3):
                    keeper.run_cycle()
                    self.now += 1300
                self.assertEqual(bridge.relogins, expected)
                self.assertEqual(self.store.get_session("Tipos").attention_reason, code)

    def test_parked_rechecks_are_bounded(self):
        error = RuntimeError("helper")
        error.code = "relogin_not_submitted:cdp_timeout"
        for bridge, book in ((_Bridge(unclear("site_error_page", gate_kind="site_error_page")), "TipsportSK"), (_Bridge(GUEST, relogin=error), "Tipos")):
            keeper = self.keeper(bridge, book)
            for _ in range(MAX_INCONCLUSIVE_CHECKS + MAX_PARKED_CHECKS + 10):
                keeper.run_cycle()
                self.now += 1300
            first = MAX_INCONCLUSIVE_CHECKS if book == "TipsportSK" else 1
            self.assertEqual(bridge.books.count(book), first + MAX_PARKED_CHECKS)
            self.now = NOW

    def test_site_down_during_login_is_retried_later_not_parked(self):
        # 2026-12-22 12:21:33: Synottip answered HTTP 500 to the login page and stayed logged out for good.
        for reason, book in (("http_5xx", "Synottip"), ("cpu_psi_high", "MonacoBetSK")):
            with self.subTest(reason=reason):
                bridge = _Bridge(GUEST, relogin=[{"ok": True, "deferred": True, "defer_reason": reason, "relogin_attempted": False}])
                keeper = self.keeper(bridge, book)
                keeper.run_cycle()
                sess = self.store.get_session(book)
                self.assertEqual((sess.logged_in, sess.manual_vnc_required, sess.auto_relogin_attempted_at), (False, False, None))
                if reason == "http_5xx":
                    self.now += 60
                    keeper.run_cycle()
                    self.assertEqual(bridge.relogins, 1)  # A failing site is not polled every minute.
                self.now += 301
                keeper.run_cycle()
                self.assertTrue(self.store.get_session(book).logged_in)
                self.assertEqual((bridge.relogins, self.alerts), (2, []))
                self.now = NOW

    def test_busy_host_during_parked_recovery_does_not_strand_the_session(self):
        busy = {"ok": True, "deferred": True, "defer_reason": "cpu_psi_high", "relogin_attempted": False}
        bridge = _Bridge(*[unclear("probe_inconclusive")] * MAX_INCONCLUSIVE_CHECKS, GUEST, relogin=[busy])
        keeper = self.keeper(bridge)
        for _ in range(MAX_INCONCLUSIVE_CHECKS + 2):
            keeper.run_cycle()
            self.now += 1300
        self.assertTrue(self.store.get_session("Synottip").logged_in)
        self.assertEqual(bridge.relogins, 2)

    def test_long_outage_is_bounded_and_ends_visible(self):
        down = {"ok": True, "deferred": True, "defer_reason": "http_5xx", "relogin_attempted": False}
        for book, bridge in (("Synottip", _Bridge(GUEST, relogin=[dict(down) for _ in range(99)])),
                             ("MonacoBetSK", _Bridge(GUEST, unclear("http_5xx", transient=True), relogin=[dict(down)]))):
            with self.subTest(book=book):
                keeper = self.keeper(bridge, book)
                for _ in range(200):
                    keeper.run_cycle()
                    self.now += 301
                self.assertLessEqual(bridge.books.count(book), 1 + MAX_SITE_DOWN_RETRIES + 1 + MAX_PARKED_CHECKS)
                self.assertGreater(bridge.books.count(book), MAX_SITE_DOWN_RETRIES)
                self.assertTrue(self.store.get_session(book).needs_attention)
                self.now = NOW

    def test_deferral_after_or_without_certainty_about_submit_is_never_repeated(self):
        for n, reply in enumerate(({"deferred": True, "defer_reason": "http_5xx", "relogin_attempted": True},
                                   {"deferred": True, "defer_reason": "http_5xx", "submit_clicks": 1})):
            book = ("Synottip", "MonacoBetSK")[n]
            bridge = _Bridge(GUEST, relogin=[{"ok": True, **reply}])
            keeper = self.keeper(bridge, book)
            for _ in range(8):
                keeper.run_cycle()
                self.now += 1300
            self.assertEqual(bridge.relogins, 1, reply)
            self.assertTrue(self.store.get_session(book).manual_vnc_required)
            self.now = NOW

    def test_fork_or_transport_failure_without_submit_proof_is_never_repeated(self):
        error = RuntimeError("helper")
        for code in ("fork_limit_busy", "transport_error"):
            error.code = code
            for reply in (error, [{"ok": True, "deferred": True, "defer_reason": "fork_limit_busy"}],
                          [{"ok": True, "deferred": True, "defer_reason": "cpu_psi_high", "keepalive_status": "deferred_cpu_psi"}],
                          [{"ok": True, "deferred": True, "defer_reason": "lock_busy", "submit_started": True}]):
                with self.subTest(code=code, reply=reply), PilotStore(":memory:", clock=lambda: self.now) as self.store:
                    self.store.update_config({"dry_run": True, "auto_keepalive_enabled": True, "auto_relogin_enabled": True}, now_ts=NOW)
                    bridge = _Bridge(GUEST, relogin=reply)
                    keeper = self.keeper(bridge)
                    for _ in range(5):
                        keeper.run_cycle()
                        self.now += 1300
                    self.assertEqual(bridge.relogins, 1)
                    self.assertTrue(self.store.get_session("Synottip").manual_vnc_required)
                    self.now = NOW

    def test_real_broker_and_keeper_send_at_most_one_login(self):
        loader = SourceFileLoader("_session_broker_r34c", str(SESSION_BROKER))
        broker = module_from_spec(spec_from_loader(loader.name, loader))
        loader.exec_module(broker)
        tmp = Path(self.enterContext(TemporaryDirectory()))
        (tmp / "psi").write_text("some avg10=1.00 avg60=1.00 avg300=1.00 total=1\n")
        (tmp / "mem").write_text("MemAvailable: 20000000 kB\n")
        fork, other = "RuntimeError: can't start new thread", "RuntimeError: other"

        def out(submit):
            return json.dumps({"ok": False, "error": "relogin_error", "detail": "RuntimeError", "submit_started": submit})

        for book in ("Synottip", "FortunaSK"):
            for name, rc, stdout, stderr, once in (
                ("sent, fork text", 12, out(True), fork, True), ("sent, other text", 12, out(True), other, True),
                ("sent, lock code", 14, out(True), "", True), ("sent, headroom code", 11, out(True), "", True),
                ("no JSON", 1, "", fork, True), ("broken JSON", 12, "{broken", fork, True),
                ("flag missing", 12, '{"ok": false, "error": "relogin_error"}', fork, True),
                ("flag not a boolean", 12, out(0), fork, True), ("not sent, fork text", 12, out(False), fork, False),
                ("not sent, lock busy", 14, out(False), "", False),
            ):
                with self.subTest(book=book, case=name), PilotStore(":memory:", clock=lambda: self.now) as self.store:
                    self.store.update_config({"dry_run": True, "auto_keepalive_enabled": True, "auto_relogin_enabled": True}, now_ts=NOW)
                    runs = []

                    def run(cmd, **_kw):
                        runs.append(cmd)
                        return subprocess.CompletedProcess(cmd, rc, stdout, stderr)

                    handler = broker.SessionBrokerHandler(
                        run_fn=run, use_systemd_run_for_probe=False, exec_broker_socket="", python_bin=sys.executable,
                        cpu_psi_path=str(tmp / "psi"), meminfo_path=str(tmp / "mem"))
                    bridge = _Bridge(GUEST)

                    def login(bookmaker):
                        reply = handler.handle({"action": "relogin", "bookmaker": bookmaker})
                        if reply["http_status"] != 200:
                            raise PilotApiError(reply["http_status"], reply["error"], reply.get("detail"))
                        return _sanitize_payload(reply)

                    bridge.relogin = login
                    keeper = self.keeper(bridge, book)
                    with patch("sys.stderr"):
                        for _ in range(5):
                            keeper.run_cycle(bookmakers=(book,))
                            self.now += 300  # The pause after a busy host
                    sess = self.store.get_session(book)
                    self.assertEqual((len(runs), sess.manual_vnc_required), (1, True) if once else (5, False))
                    self.assertEqual(sess.auto_relogin_attempted_at is not None, once)
                    self.assertEqual(self.store.count_auto_logins(book, since=0), int(once))
                    self.now = NOW

    def test_real_broker_deferral_gives_the_login_back(self):
        loader = SourceFileLoader("_session_broker_r34d", str(SESSION_BROKER))
        broker = module_from_spec(spec_from_loader(loader.name, loader))
        loader.exec_module(broker)
        tmp = Path(self.enterContext(TemporaryDirectory()))
        (tmp / "mem").write_text("MemAvailable: 20000000 kB\n")
        not_sent = json.dumps({"ok": False, "error": "lock_busy", "submit_started": False})
        denied = patch("socket.socket", side_effect=PermissionError(13, "denied"))  # The warm browser may still be open.
        for book in ("Synottip", "FortunaSK"):
            for name, psi, rc, sock, block in (("busy host", 90, 0, "", None), ("helper lock", 1, 14, "", None),
                                               ("helper headroom", 1, 11, "", None), ("warm browser kept", 1, 0, "/x", denied),
                                               ("conflict before start", 1, 0, "", PilotApiError(409, "session_conflict", "busy"))):
                with self.subTest(book=book, case=name), PilotStore(":memory:", clock=lambda: self.now) as self.store:
                    self.now = NOW
                    self.store.update_config({"dry_run": True, "auto_keepalive_enabled": True, "auto_relogin_enabled": True}, now_ts=NOW)
                    (tmp / "psi").write_text(f"some avg10={psi}.00 avg60=1.00 avg300=1.00 total=1\n")
                    runs = []

                    def run(cmd, **_kw):
                        runs.append(cmd)
                        return subprocess.CompletedProcess(cmd, rc, not_sent, "")

                    handler = broker.SessionBrokerHandler(
                        run_fn=run, use_systemd_run_for_probe=False, exec_broker_socket=sock, python_bin=sys.executable,
                        cpu_psi_path=str(tmp / "psi"), meminfo_path=str(tmp / "mem"))
                    bridge = _Bridge(GUEST)

                    def login(bookmaker):
                        if isinstance(block, Exception):
                            raise block
                        reply = handler.handle({"action": "relogin", "bookmaker": bookmaker})
                        self.assertEqual((reply["deferred"], reply["submit_started"]), (True, False))
                        return _sanitize_payload(reply)

                    works, bridge.relogin = bridge.relogin, login
                    keeper = self.keeper(bridge, book)
                    with block if block is denied else nullcontext():
                        keeper.run_cycle(bookmakers=(book,))
                    sess = self.store.get_session(book)
                    self.assertEqual(len(runs), 1 if rc else 0)
                    self.assertEqual((sess.manual_vnc_required, sess.auto_relogin_attempted_at), (False, None))
                    self.assertEqual(self.store.count_auto_logins(book, since=0), 0)
                    bridge.relogin = works
                    self.now += 700
                    keeper.run_cycle(bookmakers=(book,))
                    self.assertTrue(self.store.get_session(book).logged_in)
                    self.assertEqual((bridge.relogins, self.store.count_auto_logins(book, since=0)), (1, 1))

    def test_challenge_served_with_a_server_error_is_a_hard_stop(self):
        snap = {"logged_in": False, "gate_blocked": True, "gate_kind": "unexpected_html", "reason": "http_503",
                "attention_reason": "unexpected_html", "status": "needs_attention"}
        for gate in ("waf_blocked", "captcha", "challenge_2fa", "maintenance", "invalid_runtime"):
            with patch.object(relogin, "_initial_session", return_value=snap), patch.object(relogin, "detect_blocking_gate", return_value=(gate, gate)):
                got = relogin.run_autofill_relogin(None, "Synottip")
            self.assertEqual((got["manual_vnc_required"], got["attention_reason"], got["submit_clicks"]), (True, gate, 0))

    def test_relogin_helper_defers_only_when_the_site_failed(self):
        def initial(reason, kind="unexpected_html"):
            return {"logged_in": False, "gate_blocked": True, "gate_kind": kind, "reason": reason, "attention_reason": kind, "status": "needs_attention"}

        for snap, deferred in ((initial("http_500"), True), (initial("main_document_load_failed"), True), (initial("http_404"), False),
                               (initial("missing_http_status"), False), (initial("http_403", "http_403_forbidden"), False), (initial("captcha", "captcha"), False)):
            with patch.object(relogin, "_initial_session", return_value=snap), patch.object(relogin, "detect_blocking_gate", return_value=(None, "ok")):
                got = relogin.run_autofill_relogin(None, "Synottip")
            self.assertEqual((got.get("deferred", False), got.get("manual_vnc_required", False)), (deferred, not deferred), snap)
            self.assertEqual((got["submit_clicks"], got["relogin_attempted"]), (0, False))

    def test_live_keeps_the_immediate_halt(self):
        self.store._conn.execute("UPDATE pilot_config SET live_enabled=1, dry_run=0")
        keeper = self.keeper(_Bridge(unclear("probe_inconclusive")), "FortunaSK")
        keeper._keepalive_one("FortunaSK", now=NOW, force=True)
        self.assertTrue(self.store.get_config().halted)


class DialogTests(unittest.TestCase):
    def client(self, *incoming):
        client = ActiveCdpClient.__new__(ActiveCdpClient)
        sent, queue = [], [json.dumps(m) for m in incoming]
        client._ws = SimpleNamespace(send_text=lambda raw: sent.append(json.loads(raw)),
                                     recv_text=lambda timeout=None: queue.pop(0) if queue else (_ for _ in ()).throw(TimeoutError()),
                                     close=lambda: None)
        client._next_id, client._events, client._default_timeout, client._broken = 1, [], 1.0, False
        return client, sent

    @staticmethod
    def dialog(kind="alert", message="Boli ste odhlásený."):
        return {"method": "Page.javascriptDialogOpening", "sessionId": "s", "params": {"type": kind, "message": message}}

    def test_only_opted_in_expiry_alert_is_closed(self):
        client, sent = self.client(self.dialog(), {"id": 2, "result": {}}, {"id": 1, "result": {"ok": 1}})
        client.expiry_alerts_to_close = 1
        self.assertEqual(client.send("Runtime.evaluate"), {"ok": 1})
        self.assertEqual(sent[1], {"id": 2, "method": "Page.handleJavaScriptDialog", "params": {"accept": False}, "sessionId": "s"})
        for allowed, event in ((0, self.dialog()), (3, self.dialog("confirm")), (3, self.dialog(message="Povinná prestávka v hre")),
                               (3, self.dialog(message="Dosiahli ste denný limit, boli ste odhlásený."))):
            client, sent = self.client(event)
            client.expiry_alerts_to_close = allowed
            with self.assertRaises(TimeoutError):
                client.send("Runtime.evaluate")
            self.assertEqual(len(sent), 1)


class OutcomeTests(unittest.TestCase):
    def test_every_production_reason_has_its_category(self):
        # All distinct reasons stored on proxmox2 up to 2026-12-22, numbers replaced.
        for reason, category, code in (
            ("selection_not_found", "technical", "selection_not_found"),
            ("Iný pokus alebo teardown práve beží v exec-brokeri.", "guard", "exec_broker_busy"),
            ("betslip_has_existing_legs:1", "guard", "betslip_not_empty"),
            ("betslip_leg_selection_mismatch", "technical", "betslip_leg_selection_mismatch"),
            ("stake_input_unclickable:hit_target_blocked:Hit-target validation failed at center (429,403): occluded", "technical", "hit_target_blocked"),
            ("selection_unclickable:hit_target_blocked:Click target changed", "technical", "hit_target_blocked"),
            ("CPU PSI some avg10=41.2 >= ceiling 40.0", "guard", "cpu_psi_guard"),
            ("leg1_live_odds_shift_non_positive", "market", "odds_dropped"),
            ("barrier_combined_live_odds_non_positive", "market", "odds_dropped"),
            ("insufficient_balance:1<2", "guard", "insufficient_balance"),
            ("unexpected_betslip_leg_count:0", "technical", "unexpected_leg_count"),
            ("session_unhealthy:logged_out:nike_guest_marker:button", "guard", "session_logged_out"),
            ("betslip_live_odds_missing", "technical", "odds_unreadable"),
            ("betslip_selection_suspended", "market", "selection_suspended"),
            ("betslip_leg_unverified", "technical", "betslip_leg_unverified"),
            ("potential_payout_mismatch:observed=576,expected~=585", "technical", "payout_mismatch"),
            ("oo_frame_invalidated", "technical", "oo_frame_invalidated"),
            ("market_not_found", "technical", "market_not_found"),
            ("dry_run_cleanup_incomplete:broker_clear_unverified", "technical", "clear_betslip_failed"),
            ("kickoff_too_close", "market", "kickoff_too_close"),
            ("session_unhealthy:needs_attention:captcha_selector:iframe", "access", "captcha"),
            ("session_unhealthy:needs_attention:http_403_forbidden:http_403", "access", "access_denied"),
            ("navigation_failed:cdp_transport_broken", "technical", "cdp_timeout"),
            ("something nobody has seen yet", "technical", "unknown_failure"),
            ("", "technical", "unknown_failure"),
        ):
            with self.subTest(reason=reason):
                got = classify_attempt({"status": "ABORTED", "reason": reason})
                self.assertEqual((got["category"], got["code"]), (category, code))

    def test_failing_leg_and_metrics(self):
        row = {"status": "ABORTED", "reason": "betslip_has_existing_legs:1", "leg1_bookmaker": "Tipos", "leg2_bookmaker": "TipsportSK"}
        legs = {"legs": {"Tipos": {"outcome": "READY"}, "TipsportSK": {"outcome": "REJECTED"}}}
        self.assertEqual([classify_attempt(row, legs)[k] for k in ("leg", "bookmaker")], [2, "TipsportSK"])
        both = {"legs": {"Tipos": {"outcome": "REJECTED", "reason": "market_not_found"},
                         "TipsportSK": {"outcome": "REJECTED", "reason": "betslip_has_existing_legs:1"}}}
        self.assertEqual(classify_attempt(row, both)["leg"], 2)
        moved = {"legs": {"Tipos": {"outcome": "ODDS_SHIFTED"}, "TipsportSK": {"outcome": "REJECTED"}}}
        for reason, leg in (("betslip_selection_suspended", 2), ("barrier_combined_live_odds_non_positive", 1)):
            self.assertEqual(classify_attempt({**row, "reason": reason}, moved)["leg"], leg)
        kinds = ["success"] * 2 + ["market"] * 2 + ["technical", "running", "guard", "access"]
        summary = summarize_outcomes({"category": k} for k in kinds)
        self.assertEqual((summary["total"], summary["completion_pct"]), (7, 28.6))
        self.assertEqual((summary["reliability_eligible"], summary["technical_reliability_pct"]), (3, 66.7))
        self.assertIsNone(summarize_outcomes([])["completion_pct"])
        self.assertIsNone(summarize_outcomes([{"category": "guard"}])["technical_reliability_pct"])

    def test_store_overview_filters_history_and_hides_balance(self):
        with PilotStore(":memory:", clock=lambda: NOW) as store:
            for n, (status, reason, books) in enumerate((
                ("DRY_RUN_COMPLETE", "dry_run_stop_before_submit", ("NikeSK", "Tipos")),
                ("ABORTED", "insufficient_balance:123<700", ("FortunaSK", "Tipos")),
                ("ABORTED", "selection_not_found", ("NikeSK", "MonacoBetSK")),
            )):
                store._conn.execute(
                    "INSERT INTO pilot_attempts(attempt_id, execution_id, mode, status, started_at, bratislava_date, match_name, "
                    "sport, market, leg1_bookmaker, leg2_bookmaker, unverified_pilot_override, anomaly_code, halt_triggered, "
                    "counts_toward_daily_cap, reason, meta_json) VALUES (?,?,'DRY_RUN',?,?,'2026-12-22','A - B','soccer','h2h',?,?,0,'none',0,0,?,'{}')",
                    (f"a{n}", f"e{n}", status, NOW + n, *books, reason))
            res = store.attempts_overview()
            self.assertEqual([i["attempt_id"] for i in res["items"]], ["a2", "a1", "a0"])
            self.assertNotIn("123", json.dumps(res["items"][1]))
            tipos = store.attempts_overview(bookmaker="Tipos", category="guard")
            self.assertEqual(([i["attempt_id"] for i in tipos["items"]], tipos["summary"]["total"]), (["a1"], 2))
            self.assertEqual(store.attempts_overview(since=NOW + 2)["total"], 1)


def _prep(status, **extra):
    return PrepareLegResult(ready=False, status=status, bookmaker="TipsportSK", match_url="https://www.tipsport.sk/",
                            market="m", selection="s", stake_eur=5, min_acceptable_odds=Decimal("2"), prepared_at=1.0, **extra)


class DrySlipTests(unittest.TestCase):
    """The broker around a crash: the first process dies between the click and the cleanup."""

    @classmethod
    def setUpClass(cls):
        loader = SourceFileLoader("_broker_r34c", str(BROKER))
        cls.mod = module_from_spec(spec_from_loader(loader.name, loader))
        loader.exec_module(cls.mod)

    def setUp(self):
        self.tmp = self.enterContext(TemporaryDirectory())
        self.events = []

    def broker(self, *results, env=None, dry=True):
        test = self

        class Adapter:
            queue = list(results)

            def prepare_leg(self, *args, **kwargs):
                step = self.queue.pop(0)
                test.events.append("prepare")
                if callable(step):
                    step = step(self)
                return step

            def clear_owned_leg(self, mark, *, audit=None):
                test.events.append(("clear", mark))
                return True

        adapter = Adapter()
        pool = SimpleNamespace(
            has_unconfirmed_close=False, desired_warm=True, warm_status=lambda **k: {}, mark_slot_dirty=lambda bk: None,
            acquire_slot_adapter=lambda bk, pilot_guard=None: (adapter, object(), "warm", 0.0), slot_tab_count=lambda bk: 1)
        handler = self.mod.ExecBrokerHandler(audit_dir=self.tmp, browser_manager=pool, lock_file=f"{self.tmp}/x.lock",
                                             env=env or {"PHASE_B_LIVE_EXECUTION": "0"})
        handler._active_audit_session = object()
        handler._active_dry_run = dry
        handler._pair = ("Tipos", "TipsportSK")
        return handler

    def run_leg(self, handler, attempt):
        handler._active_attempt_id = attempt
        return handler._execute_prepare_one(
            "TipsportSK", {"stake_eur": 5, "min_acceptable_odds": "2", "selection_id": "789", "market_id": "4567890"},
            handler._active_audit_session)

    MARK = _LegMark(("alpha - beta", "výsledok: alpha"), "[]")

    def crash_after_click(self):
        def click_and_die(adapter):
            adapter._pick_journal(None)
            adapter._pick_journal(self.MARK)
            raise SystemExit("broker killed")

        with self.assertRaises(SystemExit):
            self.run_leg(self.broker(click_and_die), "a1")
        self.events.clear()

    def test_restart_heals_once_then_prepares_fresh(self):
        self.crash_after_click()
        handler = self.broker(_prep(AdapterPrepareStatus.BETSLIP_NOT_EMPTY), _prep(AdapterPrepareStatus.ODDS_DROPPED))
        reply = self.run_leg(handler, "a2")
        self.assertEqual(self.events, ["prepare", ("clear", self.MARK), "prepare"])
        self.assertEqual(reply["result"]["status"], "ODDS_DROPPED")
        self.assertEqual(json.loads(Path(self.tmp, "phaseb-dry-slips.json").read_text()), {})
        self.assertEqual(Path(self.tmp, "phaseb-dry-slips.json").stat().st_mode & 0o777, 0o600)

    def test_monacobet_leg_of_an_earlier_attempt_is_never_cleared(self):
        self.crash_after_click()
        handler = self.broker(_prep(AdapterPrepareStatus.BETSLIP_NOT_EMPTY))
        adapter = handler._browsers.acquire_slot_adapter("TipsportSK")[0]
        adapter.clear_owned_leg = MonacoBetDryRunAdapter.clear_owned_leg
        reply = self.run_leg(handler, "a2")
        self.assertEqual(self.events, ["prepare"])
        self.assertEqual(reply["result"]["status"], "BETSLIP_NOT_EMPTY")

    def test_unknown_leg_and_live_are_never_cleared(self):
        stale = _prep(AdapterPrepareStatus.BETSLIP_NOT_EMPTY)
        self.run_leg(self.broker(stale), "a2")
        self.assertEqual(self.events, ["prepare"])
        for env, dry in (({"PHASE_B_LIVE_EXECUTION": "1"}, True), ({"PHASE_B_LIVE_EXECUTION": "0"}, False)):
            self.crash_after_click()
            handler = self.broker(stale, env=env, dry=dry)
            self.run_leg(handler, "a3")
            self.assertEqual(self.events, ["prepare"])
            # A LIVE preparation also retires the record, so it can never vouch for a LIVE leg later.
            self.assertIsNone(handler._dry_slips.left_by_other("TipsportSK", "a4"))
            self.events.clear()

    def test_own_click_and_foreign_leg_stay_with_normal_cleanup(self):
        def own(adapter):
            adapter._pick_journal(self.MARK)
            return _prep(AdapterPrepareStatus.BETSLIP_NOT_EMPTY, _leg_mark=self.MARK)

        handler = self.broker(own)
        self.run_leg(handler, "a1")
        self.assertEqual(self.events, ["prepare"])
        handler._dry_slips.record("TipsportSK", "a1", None)  # What appeared was not our pick.
        self.assertIsNone(handler._dry_slips.left_by_other("TipsportSK", "a2"))

    def test_crash_before_the_leg_is_observed_leaves_no_ownership(self):
        self.crash_after_click()  # An older leg is on record.

        def click_and_die(adapter):
            adapter._pick_journal(None)
            raise SystemExit("broker killed")

        with self.assertRaises(SystemExit):
            self.run_leg(self.broker(click_and_die), "a2")
        self.events.clear()
        self.run_leg(self.broker(_prep(AdapterPrepareStatus.BETSLIP_NOT_EMPTY)), "a3")
        self.assertEqual(self.events, ["prepare"])

    def test_record_of_the_older_release_matches_no_leg(self):
        # Production held one such row, TipsportSK of 2026-12-21: IDs only, no event.
        Path(self.tmp, "phaseb-dry-slips.json").write_text(json.dumps({"TipsportSK": {
            "attempt_id": "a1", "at": 1.0, "market_id": "4567890", "selection_id": "789", "lines": [], "native": None}}))
        mark = self.broker()._dry_slips.left_by_other("TipsportSK", "a2")
        for key in (None, '[[["789", null]], ["789", "4567890", "123"]]'):
            self.assertFalse(mark.matches({"raw_text": "Alpha - Beta\nVýsledok: Alpha\n2.10"}, key))

    def test_corrupt_journal_means_no_ownership(self):
        Path(self.tmp, "phaseb-dry-slips.json").write_text("{broken")
        self.assertIsNone(self.broker()._dry_slips.left_by_other("TipsportSK", "a2"))


if __name__ == "__main__":
    unittest.main()
