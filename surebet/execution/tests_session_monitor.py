"""Offline session boundaries: real state, scripted read-only transport."""
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest

from .pilot_contracts import login_safe_reason
from .pilot_session_keeper import PilotSessionKeeper
from .pilot_store import PilotStore
from .tests_r34c import GUEST, IN, NOW, _Bridge, unclear


class SessionMonitorTests(unittest.TestCase):
    def inactive_vnc(self, book):
        return {
            "schema": "surebet.phase_b.vnc_login_status.v1", "ok": True, "bookmaker": book, "dry_run": False,
            "status": "inactive", "active": False, "active_units": [], "vnc_service_active": False,
            "started_at": None, "checked_at": self.now,
            "last_checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.now)),
        }

    def test_r2_recovery_requires_current_inactive_status_after_interruption(self):
        from .pilot_contracts import PilotConflictError
        self.store.update_session_state(self.book, {"status": "login_in_progress", "login_active": True})
        old = self.inactive_vnc(self.book)
        self.now += 1
        self.restart()
        bridge = _Bridge(IN)
        keeper = self.keeper(bridge)
        with self.assertRaises(PilotConflictError):
            keeper.finish_vnc(self.book)
        for reply in (old, {**self.inactive_vnc(self.book), "checked_at": None},
                      {**self.inactive_vnc(self.book), "dry_run": True}):
            bridge.login_status = lambda bk: reply
            keeper.run_cycle(bookmakers=(self.book,))
            self.assertTrue(self.store.get_session(self.book).login_active)
            self.assertEqual(bridge.seen, 0)
        bridge.login_status = self.inactive_vnc
        keeper.run_cycle(bookmakers=(self.book,))
        self.assertEqual(bridge.seen, 1)
        self.assertFalse(self.store.get_session(self.book).login_active)
        self.assertTrue(self.store.get_session(self.book).logged_in)

    def test_r2_rpc_preflight_storage_and_session_notifications_bound_diagnostics(self):
        from unittest.mock import patch
        from .pilot_contracts import PilotAdapterAnomalyError, PilotAnomalyCode, PilotSessionStatus, SessionHealthResult
        from .pilot_engine import PilotEngine
        from .pilot_exec_bridge import UnixSocketBookmakerAdapter, PilotDeferError
        from .pilot_telegram import PilotTelegramNotifier
        from .readers.models import AccessGateKind

        marker, book = "boundary_canary", self.book
        wire = {"ok": True, "health": {"bookmaker": book, "status": "needs_attention",
                "attention_reason": marker, "gate": "captcha", "gate_reason": marker, "detail": marker}}
        adapter = UnixSocketBookmakerAdapter(book, SimpleNamespace(call=lambda *a, **kw: wire))
        with patch("surebet.execution.pilot_exec_bridge.time.time", return_value=NOW):
            decoded = adapter.check_session_health()
        self.assertEqual(decoded.gate, AccessGateKind.CAPTCHA)
        with self.subTest(stage="decoded"):
            self.assertNotIn(marker, repr(decoded))
        direct = SessionHealthResult(bookmaker=book, status=PilotSessionStatus.NEEDS_ATTENTION,
                                     logged_in=False, gate=AccessGateKind.CAPTCHA, detail=marker, checked_at=NOW)
        notifier = PilotTelegramNotifier(transport=lambda _: True)
        for stage, value in (("rpc", decoded), ("direct", direct),
                             ("exception", PilotAdapterAnomalyError(PilotAnomalyCode.CHALLENGE_2FA_CAPTCHA, marker)),
                             ("defer", PilotDeferError("mem_guard", marker))):
            def read():
                if isinstance(value, Exception):
                    raise value
                return value

            engine = PilotEngine.__new__(PilotEngine)
            engine.adapters = {book: SimpleNamespace(check_session_health=read)}
            engine.store, engine.session_keeper = self.store, None
            if stage == "defer":
                with self.subTest(stage=stage), self.assertRaises(PilotDeferError) as raised:
                    engine._preflight_live_sessions(NOW, (book,))
                with self.subTest(stage="defer_detail"):
                    self.assertEqual(raised.exception.code, "mem_guard")
                    self.assertNotIn(marker, raised.exception.detail)
                continue
            ok, anomaly, _, message, _ = engine._preflight_live_sessions(NOW, (book,))
            self.assertFalse(ok)
            self.assertEqual(anomaly, PilotAnomalyCode.CHALLENGE_2FA_CAPTCHA)
            row = self.store._conn.execute("SELECT * FROM pilot_sessions WHERE bookmaker=?", (book,)).fetchone()
            for boundary, output in (
                ("preflight", message), ("store", dict(row)),
                ("stop", notifier.notify_anomaly_stop(anomaly.value, message, bookmaker=book).text),
                ("vnc", notifier.notify_session_vnc_required(book, marker).text),
                ("session_stop", notifier.notify_anomaly_stop(anomaly.value, marker, bookmaker=book).text),
            ):
                with self.subTest(stage=stage, boundary=boundary):
                    self.assertNotIn(marker, str(output))

    def test_unknown_success_detail_keeps_live_blocked(self):
        book = "FortunaSK"
        session, _ = self.store.update_session_state(book, {
            **IN, "bookmaker": book, "healthy": True, "checked_at": NOW, "detail": "test_logged_in",
        })
        self.assertEqual((session.status.value, session.attention_reason), ("needs_attention", "session_unconfirmed"))
        self.assertFalse(session.logged_in)
        status = self.store.build_status()
        self.assertIn(f"session_{book}_not_logged_in", status["enable_live_blockers"])
        self.assertFalse(status["live_enabled"])

    def test_session_producer_success_contract(self):
        from .pilot_contracts import SESSION_BOOKMAKERS
        from .pilot_exec_bridge import _deserialize_session_health
        from ..inspector.pilot_routes import normalize_check_session_payload

        shell = {
            "Synottip": ("synottip_shell_ok", "synottip_shell_account"),
            "Stake": ("stake_shell_ok",),
            "TipsportSK": ("tipsport_shell_ok",),
        }
        self.assertIn("Tipos", SESSION_BOOKMAKERS)
        for book in SESSION_BOOKMAKERS:
            base = {**IN, "ok": True, "bookmaker": book, "healthy": True, "checked_at": NOW}
            for evidence in (
                {"detail": "ok"},  # base adapter, including Tipos
                *({"detail": detail} for detail in shell.get(book, ())),
                {"reason": "probe_authenticated"},
                {"reason": "probe_authenticated",
                 "detail": f"Probe verified authenticated session evidence for {book}."},
                {"reason": "authenticated"}, {"reason": "already_logged_in"},
                {"reason": "auto_relogin_succeeded"}, {"detail": "keepalive_ok"},
                {"detail": "vnc_verified"}, {"detail": "prepare_leg_verified"},
            ):
                with self.subTest(book=book, evidence=evidence):
                    raw = {**base, **evidence}
                    decoded = _deserialize_session_health(book, raw, now_ts=NOW)
                    self.assertTrue(decoded.logged_in)
                    self.assertTrue(normalize_check_session_payload(book, raw, now_ts=NOW)["logged_in"])
                    self.assertTrue(self.store.update_session_state(book, decoded)[0].logged_in)

    def test_r2_positive_session_cannot_hide_a_contradictory_reason(self):
        from .pilot_contracts import _session_verdict
        from .pilot_exec_bridge import _deserialize_session_health
        from ..inspector.pilot_routes import normalize_check_session_payload
        base = {**IN, "ok": True, "bookmaker": self.book, "healthy": True, "checked_at": NOW}
        for bad in ({"reason": "session_expired_or_logged_out"},
                    {"attention_reason": "", "reason": "boundary_canary"},
                    {"reason": "authenticated", "detail": "boundary_canary"},
                    {"detail": "ok", "gate_reason": "session_expired_or_logged_out"},
                    {"attention_reason": "boundary_canary", "reason": "authenticated"},
                    {"detail": False}, {"reason": []}, {"attention_reason": 0},
                    {"gate": {"kind": "none", "reason": "captcha"}},
                    {"metadata": {"gate_reason": "boundary_canary"}},
                    {"session": {"detail": "captcha"}}, {"gate": {"detail": "captcha"}},
                    {"gate": {"signals": {"detail": "captcha"}}}, {"transient": True},
                    {"metadata": {"transient": True}}, {"error": "transport_error"},
                    {"metadata": {"status": "logged_out"}}, {"session": {"http_status": 403}},
                    {"session": {"anomaly_code": "waf_blocked"}}, {"loading_failed": True},
                    {"session_state": "logged_out"}, {"healthy": "true"}, {"dry_run": True}):
            raw = {**base, **bad}
            for boundary, read in (
                ("verdict", lambda: _session_verdict(raw)[0].value),
                ("rpc", lambda: _deserialize_session_health(self.book, raw, now_ts=NOW).status.value),
                ("api", lambda: normalize_check_session_payload(self.book, raw, now_ts=NOW)["status"]),
                ("store", lambda: self.store.update_session_state(self.book, raw)[0].status.value),
            ):
                with self.subTest(fields=tuple(bad), boundary=boundary):
                    self.assertEqual(read(), "needs_attention")
        for good in ({"reason": "probe_authenticated",
                      "detail": f"Probe verified authenticated session evidence for {self.book}."},
                     {"detail": "ok", "gate_reason": "ok"}, {"reason": "authenticated"},
                     {"detail": "synottip_shell_account"}, {"detail": "keepalive_ok"},
                     {"reason": "already_logged_in"}, {"reason": "auto_relogin_succeeded"}):
            with self.subTest(success=good):
                decoded = _deserialize_session_health(self.book, {**base, **good}, now_ts=NOW)
                self.assertTrue(decoded.logged_in)
                self.assertTrue(self.store.update_session_state(self.book, decoded)[0].logged_in)

    def test_r2_stop_codes_outrank_untrusted_annotations_across_session_boundaries(self):
        from .pilot_contracts import _session_verdict
        from .pilot_exec_bridge import _deserialize_session_health
        from .pilot_session_keeper import _blocking_reason
        from ..inspector.pilot_routes import normalize_check_session_payload

        for field in ("detail", "reason", "gate_reason"):
            raw = {**IN, "attention_reason": "boundary_canary", field: "captcha"}
            for name, read in (
                ("verdict", lambda: _session_verdict(raw)[2]),
                ("rpc", lambda: _deserialize_session_health(self.book, raw, now_ts=NOW).attention_reason),
                ("route", lambda: normalize_check_session_payload(self.book, raw, now_ts=NOW)["attention_reason"]),
                ("keeper", lambda: _blocking_reason(raw)),
            ):
                with self.subTest(field=field, boundary=name):
                    self.assertEqual(read(), "captcha")
        gated = {**IN, "gate": "captcha", "attention_reason": "captcha:boundary_canary"}
        self.assertEqual(_deserialize_session_health(self.book, gated, now_ts=NOW).attention_reason, "captcha")

    def test_r2_contradictions_cannot_refresh_hold_preflight_or_keeper(self):
        from .pilot_contracts import PilotSessionStatus, SessionHealthResult
        from .pilot_engine import PilotEngine
        raw = {**IN, "healthy": True, "reason": "session_expired_or_logged_out"}
        health = SessionHealthResult(bookmaker=self.book, status=PilotSessionStatus.LOGGED_IN,
                                     logged_in=True, detail="boundary_canary", checked_at=NOW)
        engine = SimpleNamespace(adapters={self.book: SimpleNamespace(check_session_health=lambda: health)},
                                 session_keeper=None, store=self.store)
        for stage in ("prepare", "typed", "preflight", "keeper"):
            self.store.update_session_state(self.book, unclear("captcha"))
            with self.subTest(stage=stage):
                if stage == "prepare":
                    prep = SimpleNamespace(metadata={"session_health": raw})
                    PilotEngine._refresh_session_from_prepare_meta(engine, self.book, prep, NOW)
                elif stage == "typed":
                    self.store.update_session_state(self.book, health)
                elif stage == "preflight":
                    self.assertFalse(PilotEngine._preflight_live_sessions(engine, NOW, (self.book,))[0])
                else:
                    bridge = _Bridge(raw)
                    self.keeper(bridge).run_cycle(force=True, bookmakers=(self.book,))
                    self.assertEqual(bridge.seen, 1)
                session = self.store.get_session(self.book)
                self.assertFalse(session.logged_in)
                self.assertTrue(session.auto_login_hold)

    def test_r1_released_io_guard_preserves_unknown_outcome_for_manual_recovery(self):
        from .pilot_contracts import PilotConflictError
        with PilotStore(self.path, clock=lambda: self.now) as peer:
            with self.store.session_io():
                self.store._conn.execute(
                    "UPDATE pilot_sessions SET auto_login_hold='auto_relogin_outcome_unknown' WHERE bookmaker=?",
                    (self.book,))
                with self.assertRaises(PilotConflictError), peer.session_action():
                    self.fail("overlapping manual action")
                with self.assertRaises(PilotConflictError), peer.session_io():
                    self.fail("overlapping keeper")
            with peer.session_action():
                self.assertEqual(peer.get_session(self.book).auto_login_hold, "auto_relogin_outcome_unknown")
                self.assertFalse(peer.get_config().auto_relogin_enabled)

    def test_r1_hold_history_and_session_reasons_are_bounded_on_read_and_write(self):
        marker = "boundary_canary"
        self.store.update_session_state(self.book, {
            "status": "needs_attention", "attention_reason": marker, "detail": marker,
            "keepalive_reason": marker, "auto_relogin_reason": marker,
        })
        def verify_clean():
            row = self.store._conn.execute("SELECT * FROM pilot_sessions WHERE bookmaker=?", (self.book,)).fetchone()
            self.assertNotIn(marker, str(dict(row)))
            self.assertTrue(row["auto_login_hold"])
            self.assertFalse(login_safe_reason(row["auto_login_hold"]))
        with self.subTest(stage="new"):
            verify_clean()
        self.store._conn.execute(
            "UPDATE pilot_sessions SET attention_reason=?,auto_login_hold=?,keepalive_reason=?,auto_relogin_reason=? "
            "WHERE bookmaker=?", (marker, marker, marker, marker, self.book))
        with self.subTest(stage="legacy"):
            self.assertNotIn(marker, str(self.store.build_status()))
            self.assertEqual(self.store.get_session(self.book).auto_login_hold, "session_unconfirmed")
        self.store.update_session_state(self.book, unclear("captcha"))
        with self.subTest(stage="previous"):
            self.assertEqual(self.store.get_session(self.book).auto_login_hold, "captcha")
            events = self.store._conn.execute("SELECT details_json FROM pilot_config_events WHERE event_type='auto_login_hold'")
            self.assertNotIn(marker, str([r[0] for r in events]))
        self.store.record_keepalive_defer(self.book, status="deferred_busy", reason=marker)
        with self.subTest(stage="defer"):
            verify_clean()
        self.store.record_relogin_failure(self.book, reason=marker, auto_relogin_attempted=False)
        with self.subTest(stage="park"):
            verify_clean()
            rows = self.store._conn.execute("SELECT details_json FROM pilot_config_events")
            self.assertNotIn(marker, str([r[0] for r in rows]))

    def test_r1_keeper_io_excludes_peer_action_without_holding_a_transaction(self):
        from .pilot_contracts import PilotConflictError
        with PilotStore(self.path, clock=lambda: self.now) as peer:
            observations = []

            def observe(book):
                self.assertFalse(self.store._conn.in_transaction)
                peer._conn.execute("BEGIN IMMEDIATE")
                peer._conn.execute("ROLLBACK")
                try:
                    with peer.session_action():
                        observations.append("admitted")
                except PilotConflictError as exc:
                    observations.append(exc.code)
                return {"bookmaker": book, "ok": True, **IN}

            keeper = self.keeper(SimpleNamespace(check=observe, keepalive=observe))
            keeper.run_cycle(bookmakers=(self.book,), force=True)
            self.assertEqual(observations, ["execution_in_progress"])
            with peer.session_action():
                keeper.run_cycle(bookmakers=(self.book,), force=True)
            self.assertEqual(len(observations), 1)

    def test_r1_late_logout_cannot_consume_another_vnc_claim(self):
        from .pilot_contracts import PilotConflictError
        with PilotStore(self.path, clock=lambda: self.now) as peer:
            with self.store.session_action() as owner:
                self.store.update_session_state(self.book, {"status": "login_in_progress", "login_active": True},
                                                session_action_owner=owner)
            late = {"status": "logged_out", "logged_in": False, "login_active": False}
            with self.assertRaises(PilotConflictError):
                peer.update_session_state(self.book, late)
            self.assertTrue(peer.get_session(self.book).login_active)
            peer.update_session_state(self.book, late, confirmed_vnc_stop=True)
            self.assertFalse(self.store.get_session(self.book).login_active)
            with self.assertRaises(PilotConflictError):
                peer.update_session_state(self.book, late, confirmed_vnc_stop=True)

    def test_r1_rpc_timestamp_never_refreshes_bad_evidence_or_lifts_hold(self):
        from .pilot_exec_bridge import _deserialize_session_health
        self.store.update_session_state(self.book, unclear("captcha"))
        for bad in (None, 0, -1, True, "bad", float("inf"), float("nan"), NOW - 901, NOW + 61):
            with self.subTest(value=bad):
                health = _deserialize_session_health(self.book, {**IN, "healthy": True, "checked_at": bad}, now_ts=NOW)
                self.assertFalse(health.logged_in)
                self.assertIsNone(health.checked_at)
                result, _ = self.store.update_session_state(self.book, health)
                self.assertTrue(result.auto_login_hold)
        for times in ({"mode": "report"}, {"observed_at": 0}, {"checked_at": NOW, "observed_at": NOW - 1},
                      {"checked_at": NOW, "last_checked_at": "bad"}):
            with self.subTest(times=times):
                health = _deserialize_session_health(self.book, {**IN, **times}, now_ts=NOW)
                self.assertFalse(health.logged_in)
                result, _ = self.store.update_session_state(self.book, {**IN, **times})
                self.assertFalse(result.logged_in)
                self.assertTrue(result.auto_login_hold)
        for times, expected in (({}, NOW), ({"checked_at": NOW - 2}, NOW - 2)):
            health = _deserialize_session_health(self.book, {**IN, **times}, now_ts=NOW)
            self.assertEqual((health.logged_in, health.checked_at), (True, expected))

    def test_r1_store_rejects_future_write_and_stale_report_without_lifting_hold(self):
        from .pilot_contracts import PilotValidationError
        self.store.update_session_state(self.book, unclear("captcha"))
        with self.subTest(case="future"):
            with self.assertRaises(PilotValidationError) as error:
                self.store.update_session_state(self.book, {**IN, "checked_at": NOW + 120})
            self.assertEqual(error.exception.code, "invalid_timestamp")
        with self.subTest(case="stale report"):
            session, _ = self.store.update_session_state(
                self.book, {**IN, "mode": "report", "observed_at": NOW - 901})
            self.assertFalse(session.logged_in)
            self.assertTrue(session.auto_login_hold)
        session, _ = self.store.update_session_state(self.book, {**IN, "mode": "report", "observed_at": NOW - 2})
        self.assertTrue(session.logged_in)
        self.assertIsNone(session.auto_login_hold)

    def test_alert_claim_bounds_input_and_existing_rows_independently_of_keeper(self):
        self.store.update_session_state(self.book, unclear("captcha"))
        raw = "access_gate_blocked:boundary_canary"
        alert = self.store.claim_session_alert(self.book, now=NOW, reason=raw)
        self.assertEqual(alert["reason"], "session_unconfirmed")
        with self.store._conn:
            self.store._conn.execute("UPDATE pilot_session_alert SET reason=?", (raw,))
        self.restart()
        retry = self.store.claim_session_alert(self.book, now=NOW + 61)
        self.assertEqual(retry["reason"], "session_unconfirmed")
        self.assertEqual(retry["id"], alert["id"])

    def test_r1_exhausted_alert_only_reopens_for_halt_or_a_new_episode(self):
        self.store.update_session_state(self.book, unclear("captcha"))
        for offset in (0, 60, 360):
            alert = self.store.claim_session_alert(self.book, now=NOW + offset, reason="captcha")
            self.assertIsNotNone(alert)
        self.restart()
        self.assertIsNone(self.store.claim_session_alert(self.book, now=NOW + 900, reason="challenge_2fa"))
        halt = self.store.claim_session_alert(self.book, now=NOW + 900, reason="captcha", halted=True)
        self.assertTrue(halt["halted"])
        self.assertNotEqual(halt["id"], alert["id"])
        self.store.confirm_session_alert(halt["id"])
        self.assertIsNone(self.store.claim_session_alert(self.book, now=NOW + 1800, reason="captcha", halted=True))
        for recovery in (IN, {**GUEST, "detail": "logout"}):
            self.now += 3600
            self.store.update_session_state(self.book, recovery)
            self.assertIsNone(self.store.claim_session_alert(self.book, now=self.now, reason="captcha"))
            self.assertFalse(self.store._conn.execute("SELECT 1 FROM pilot_session_alert").fetchone())
            self.store.update_session_state(self.book, IN)
            self.store.update_session_state(self.book, unclear("captcha"))
            self.assertIsNotNone(self.store.claim_session_alert(self.book, now=self.now, reason="captcha"))

    def test_expired_vnc_never_persists_or_notifies_untrusted_reason(self):
        marker = "boundary_canary"
        self.store.update_session_state(self.book, {"status": "login_in_progress", "login_active": True})
        bridge = _Bridge(unclear(marker, detail=marker))
        bridge.login_status = self.inactive_vnc
        sent = []
        notifier = SimpleNamespace(notify_session_vnc_required=lambda **kw: sent.append(kw["reason"]))
        with self.assertNoLogs("surebet.execution.pilot_session_keeper", level="WARNING"):
            self.keeper(bridge, telegram_notifier=notifier).run_cycle(bookmakers=(self.book,))
        session = self.store.get_session(self.book)
        self.assertTrue(session.manual_vnc_required and session.auto_login_hold)
        self.assertFalse(session.logged_in or session.login_active)
        self.assertFalse(marker in repr(session))
        self.assertEqual(sent, ["session_unconfirmed"])

    def test_bad_evidence_never_reaches_log_or_alert_and_old_rows_are_recoded(self):
        marker = "boundary_canary"
        calls = []

        def send(**kw):
            calls.append(kw["reason"])
            return SimpleNamespace(ok=len(calls) > 1)

        notifier = SimpleNamespace(notify_session_vnc_required=send)
        bridge = _Bridge(unclear(marker, gate_kind=marker, gate_blocked=True, http_status=600))
        with self.assertLogs("surebet.execution.pilot_session_keeper", level="WARNING") as logs:
            self.keeper(bridge, telegram_notifier=notifier).run_cycle(bookmakers=(self.book,), force=True)
        self.assertFalse(any(marker in line or "http_status=600" in line for line in logs.output))
        row = self.store._conn.execute("SELECT reason FROM pilot_session_alert").fetchone()
        self.assertEqual(row["reason"], "session_unconfirmed")
        self.assertFalse(marker in repr(self.store.get_session(self.book)))
        with self.store._conn:
            self.store._conn.execute("UPDATE pilot_session_alert SET reason=?", ("access_gate_blocked:" + marker,))
        self.restart()
        self.now += 61
        self.keeper(bridge, telegram_notifier=notifier).run_cycle(bookmakers=(self.book,))
        self.assertEqual(calls, ["session_unconfirmed", "session_unconfirmed"])
        row = self.store._conn.execute("SELECT reason,delivered FROM pilot_session_alert").fetchone()
        self.assertEqual((row["reason"], row["delivered"]), ("session_unconfirmed", 1))

    def test_notification_rejects_unknown_prefixed_codes_even_outside_keeper(self):
        from .pilot_telegram import PilotTelegramNotifier

        sent = []
        notifier = PilotTelegramNotifier(transport=lambda text: sent.append(text) or True)
        for reason in ("boundary_canary", "relogin_not_submitted:boundary_canary",
                       "access_gate_blocked:boundary_canary", "http_600"):
            result = notifier.notify_session_vnc_required(self.book, reason)
            self.assertTrue(result.ok)
            self.assertFalse(reason in sent[-1] or "boundary_canary" in result.text)
            self.assertTrue("session_unconfirmed" in sent[-1])

    def test_fallback_transport_rechecks_reason_after_claim(self):
        sent = []
        notifier = SimpleNamespace(notify_anomaly_stop=lambda **kw: sent.append(kw["reason"]))
        keeper = self.keeper(_Bridge(IN), telegram_notifier=notifier)
        self.store.claim_session_alert = lambda *a, **kw: {
            "id": 1, "attempted": False, "halted": False,
            "reason": "relogin_not_submitted:access_gate_blocked:boundary_canary",
        }
        keeper._send_pending_alert(self.book)
        self.assertFalse("boundary_canary" in sent[0])
        self.assertIn("session_unconfirmed", sent[0])

    def test_deferred_and_exception_reasons_are_bounded_without_refreshing_session(self):
        marker = "boundary_canary"
        bridge = _Bridge({"deferred": True, "defer_reason": marker})
        keeper = self.keeper(bridge)
        before = self.store.get_session(self.book).checked_at
        error = RuntimeError(marker)
        error.code = marker

        def fail(_):
            raise error

        for check in (bridge.check, fail):
            bridge.check = check
            result = keeper.run_cycle(bookmakers=(self.book,), force=True)
            session = self.store.get_session(self.book)
            self.assertFalse(marker in repr((result, session)))
            self.assertEqual(session.checked_at, before)

    def test_preflight_never_relogs_through_gate_or_accepts_conflicting_success(self):
        from .pilot_contracts import SessionHealthResult, PilotSessionStatus
        from .pilot_engine import PilotEngine
        from .readers.models import AccessGateKind
        bk = "NikeSK"
        def unexpected(*args, **kwargs):
            self.fail("attempted login through a gate")
        for logged_in in (False, True):
            health = SessionHealthResult(
                bookmaker=bk, status=PilotSessionStatus.LOGGED_IN if logged_in else PilotSessionStatus.LOGGED_OUT,
                logged_in=logged_in, gate=AccessGateKind.CAPTCHA, checked_at=NOW,
            )
            engine = SimpleNamespace(adapters={bk: SimpleNamespace(check_session_health=lambda: health)},
                                     session_keeper=SimpleNamespace(attempt_preexec_relogin=unexpected),
                                     store=self.store)
            self.assertFalse(PilotEngine._preflight_live_sessions(engine, NOW, (bk,))[0])
            self.assertFalse(self.store.get_session(bk).logged_in)

    def test_disabled_during_probe_cannot_dispatch_login(self):
        self.store.update_config({"auto_relogin_enabled": True})
        bridge = _Bridge(GUEST)
        original = bridge.check
        def disable(bookmaker):
            self.store.update_config({"auto_relogin_enabled": False})
            return original(bookmaker)
        bridge.check = disable
        self.keeper(bridge).run_cycle(force=True, bookmakers=(self.book,))
        self.assertEqual((bridge.seen, bridge.relogins), (1, 0))
        self.assertFalse(self.store.get_config().auto_relogin_enabled)

    def test_foreign_response_never_refunds_attempt_or_releases_hold(self):
        self.store.update_config({"auto_relogin_enabled": True})
        bridge = _Bridge(GUEST, relogin=[{"bookmaker": "NikeSK", "relogin_attempted": False, "deferred": True}])
        self.keeper(bridge).run_cycle(force=True, bookmakers=(self.book,))
        self.assertEqual(bridge.relogins, 1)
        self.assertIsNotNone(self.store.get_session(self.book).auto_login_hold)
        self.assertEqual(self.store.count_auto_logins(self.book, since=NOW - 10), 1)

    def test_conflicting_rpc_fields_never_authorize_preflight_or_release_hold(self):
        from .pilot_contracts import _session_verdict
        from .pilot_exec_bridge import _deserialize_session_health
        for conflict in ({"gate": {"blocked": True, "kind": "captcha"}},
                         {"gate": "cloudflare_waf", "gate_kind": "none"},
                         {"gate_kind": "http_403_forbidden"}, {"upstream_http_status": 418},
                         {"guest_detected": True}, {"session_expired": True}, {"ok": False},
                         {"gate_blocked": True}, {"status": "logged_out"}, {"logged_in": "true"},
                         {"attention_reason": "challenge_2fa"}, {"reason": "access_gate_blocked:captcha"}):
            raw = {**IN, "healthy": True, **conflict}
            self.assertEqual(_session_verdict(raw)[0].value, "needs_attention")
            self.assertEqual(_deserialize_session_health(self.book, raw).status.value, "needs_attention")
        for bad in ({"status": "logged_out", "gate": "login_required"},
                    {"status": "logged_out", "detail": "logout_rg"}, {}, {"logged_in": False}):
            self.assertEqual(_deserialize_session_health(self.book, bad).status.value, "needs_attention")

    def finish_inactive_vnc(self, reply):
        bridge = _Bridge(reply)
        bridge.login_status = self.inactive_vnc
        with self.store.session_io():
            return self.keeper(bridge).finish_vnc(self.book)

    def test_failed_vnc_recheck_cannot_downgrade_a_stronger_stop(self):
        self.store.record_relogin_failure(self.book, reason="captcha", auto_relogin_attempted=False)
        self.store.update_session_state(self.book, {"status": "login_in_progress", "login_active": True})
        self.assertFalse(self.finish_inactive_vnc({**IN, "upstream_http_status": 403}).logged_in)
        self.store.update_session_state(self.book, {"status": "login_in_progress", "login_active": True})
        self.finish_inactive_vnc({})
        self.now += 7200
        bridge = _Bridge(IN)
        self.keeper(bridge).run_cycle(bookmakers=(self.book,))
        self.assertEqual(bridge.seen, 0)

    def test_denial_in_failed_vnc_reply_blocks_later_reads(self):
        self.store.update_session_state(self.book, {"status": "login_in_progress", "login_active": True})
        denied = {"ok": False, "gate": {"kind": "captcha", "blocked": True}}
        self.finish_inactive_vnc(denied)
        self.now += 7200
        self.restart()
        bridge = _Bridge(IN)
        self.keeper(bridge).run_cycle(bookmakers=(self.book,))
        self.assertEqual(bridge.seen, 0)
        self.assertEqual(self.store.get_session(self.book).auto_login_hold, "captcha")

    def test_stale_guest_after_vnc_is_unverified(self):
        self.store.update_session_state(self.book, {"status": "login_in_progress", "login_active": True})
        self.assertIsNone(self.finish_inactive_vnc({**GUEST, "checked_at": NOW - 7200}))
        session = self.store.get_session(self.book)
        self.assertTrue(session.needs_attention)
        self.assertEqual(session.auto_login_hold, "vnc_unverified")
        self.store.update_session_state(self.book, {"status": "login_in_progress", "login_active": True})
        self.assertIsNone(self.finish_inactive_vnc({**IN, "dry_run": True}))
        session = self.store.get_session(self.book)
        self.assertFalse(session.logged_in or session.login_active)
        self.assertTrue(session.auto_login_hold)

    def test_stale_success_does_not_clear_a_possible_submit(self):
        self.store.update_config({"auto_relogin_enabled": True})
        bridge = _Bridge(GUEST, relogin=[{**IN, "checked_at": NOW - 7200, "relogin_attempted": True}])
        self.keeper(bridge).run_cycle(force=True, bookmakers=(self.book,))
        self.assertEqual(bridge.relogins, 1)
        self.assertFalse(self.store.get_session(self.book).logged_in)
        self.assertIsNotNone(self.store.get_session(self.book).auto_login_hold)

    def test_preflight_cannot_refresh_an_old_observation(self):
        from .pilot_contracts import PilotSessionStatus, SessionHealthResult
        from .pilot_engine import PilotEngine
        bk = "FortunaSK"
        health = SessionHealthResult(bookmaker=bk, status=PilotSessionStatus.LOGGED_IN,
                                     logged_in=True, checked_at=NOW - 7200)
        engine = SimpleNamespace(adapters={bk: SimpleNamespace(check_session_health=lambda: health)},
                                 session_keeper=None, store=self.store)
        ok, _, book, reason, _ = PilotEngine._preflight_live_sessions(engine, NOW, (bk,))
        self.assertEqual((ok, book, reason), (False, bk, "stale_session_observation"))
        self.assertFalse(self.store.get_session(bk).logged_in)

    def setUp(self):
        self.now = NOW
        self.book = "Synottip"
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "pilot.sqlite3"
        self.restart()
        self.store.update_session_state(self.book, {**IN, "last_checked_at": NOW - 8000})

    def restart(self):
        self.store = PilotStore(self.path, clock=lambda: self.now)
        self.addCleanup(self.store.close)

    def keeper(self, bridge, **kw):
        return PilotSessionKeeper(self.store, bridge, clock=lambda: self.now, sleep_fn=lambda _: None, **kw)

    def test_outage_without_submission_does_not_latch_a_permanent_hold(self):
        for token in ("http_5xx", "http_503", "transport_error", "cdp_transport_broken", "probe_timeout",
                      "main_document_load_failed", "fork_limit_busy", "broker_thread_exhausted"):
            self.assertTrue(login_safe_reason("relogin_not_submitted:" + token), token)
        for token in ("unknown", "captcha", "http_429", "logout_rg", "http_503:challenge"):
            self.assertFalse(login_safe_reason("relogin_not_submitted:" + token), token)
        self.store.record_relogin_failure(self.book, reason="relogin_not_submitted:http_5xx",
                                          auto_relogin_attempted=False)
        self.assertIsNone(self.store.get_session(self.book).auto_login_hold)

    def test_crash_and_cancelled_vnc_never_refund_a_possible_submit(self):
        self.store.update_config({"auto_relogin_enabled": True})
        self.assertTrue(self.store.reserve_auto_login(self.book))
        self.restart()
        self.assertIsNotNone(self.store.get_session(self.book).auto_login_hold)
        self.assertFalse(self.store.reserve_auto_login(self.book))
        self.store.record_relogin_failure(self.book, reason="probe_inconclusive", auto_relogin_attempted=True)
        self.store.update_session_state(self.book, {"status": "login_in_progress", "login_active": True})
        self.store.update_session_state(self.book, {"status": "logged_out", "login_active": False,
                                                   "auto_relogin_attempted_at": None, "manual_vnc_required": False},
                                        confirmed_vnc_stop=True)
        self.now += 90000
        bridge = _Bridge(GUEST)
        self.keeper(bridge).run_cycle(force=True, bookmakers=(self.book,))
        self.assertEqual(bridge.relogins, 0)
        self.assertTrue(self.store.build_status()["sessions"][self.book]["auto_login_hold"])

    def test_release_is_bound_to_matching_reservation(self):
        self.store.update_config({"auto_relogin_enabled": True})
        self.assertTrue(self.store.reserve_auto_login(self.book))
        self.store.release_auto_login(self.book, reserved_at=NOW - 1, previous=None)
        self.assertEqual(self.store.count_auto_logins(self.book, since=0), 1)
        self.assertFalse(self.store.reserve_auto_login(self.book))
        self.store.release_auto_login(self.book, reserved_at=NOW, previous=None)
        self.assertEqual(self.store.count_auto_logins(self.book, since=0), 0)
        self.assertIsNone(self.store.get_session(self.book).auto_login_hold)

    def test_manual_action_blocks_periodic_forced_and_preflight(self):
        self.store.update_config({"auto_relogin_enabled": True})
        with self.store.session_action():
            self.restart()
            bridge = _Bridge(GUEST)
            keeper = self.keeper(bridge)
            for force in (False, True):
                keeper.run_cycle(bookmakers=(self.book,), force=force)
            keeper.attempt_preexec_relogin(self.book)
            self.assertFalse(self.store.reserve_auto_login(self.book))
            self.assertEqual((bridge.seen, bridge.relogins), (0, 0))

    def test_stopped_read_only_cadence_survives_restart_and_recovers(self):
        self.store.record_relogin_failure(self.book, reason="login_failed")
        self.assertFalse(self.store.get_config().auto_relogin_enabled)
        bridge = _Bridge(GUEST, IN)
        for offset, seen in ((3599, 0), (3600, 1), (3601, 1), (7199, 1), (7200, 2)):
            self.now = NOW + offset
            self.restart()
            self.keeper(bridge).run_cycle(bookmakers=(self.book,))
            self.assertEqual(bridge.seen, seen, offset)
            self.assertFalse(self.store.get_config().auto_relogin_enabled)
            self.assertFalse(self.store.get_config().live_enabled)
            if seen < 2:
                self.assertTrue(self.store.get_session(self.book).auto_login_hold)
        self.assertEqual(bridge.relogins, 0)
        self.assertTrue(self.store.get_session(self.book).logged_in)
        self.assertFalse(self.store.get_session(self.book).manual_vnc_required)
        self.assertIsNone(self.store.get_session(self.book).auto_login_hold)

    def test_deferred_or_stale_stopped_probe_never_bursts_or_releases_hold(self):
        self.store.record_relogin_failure(self.book, reason="login_failed")
        bridge = _Bridge({"deferred": True, "defer_reason": "lock_busy"},
                         {**IN, "last_checked_at": NOW}, IN)
        for offset, seen in ((3600, 1), (3601, 1), (7200, 2), (7201, 2), (10800, 3)):
            self.now = NOW + offset
            self.restart()
            self.keeper(bridge).run_cycle(bookmakers=(self.book,))
            self.assertEqual(bridge.seen, seen)
            self.assertEqual(self.store.get_session(self.book).logged_in, seen == 3)
        self.assertEqual(bridge.relogins, 0)

    def test_transport_defer_cannot_hide_a_stop_in_sibling_evidence(self):
        from .pilot_session_keeper import _blocking_reason

        transient = unclear("transport_error", transient=True)
        for extra, expected in (
            ({"detail": "HTTP 403 denied"}, "http_403"), ({"error": "captcha"}, "captcha"),
            ({"detail": "captcha:boundary_canary"}, "captcha"),
            ({"error": "cloudflare_waf:boundary_canary"}, "cloudflare_waf"),
            ({"gate": {"kind": "main_document_load_failed", "signals": {"has_challenge": True}}}, "cloudflare_waf"),
            ({"gate": {"http_status": 429}}, "http_429"), ({"metadata": {"detail": "geo_block"}}, "geo_block"),
            ({"session": {"reason": "maintenance"}}, "maintenance"),
            ({"anomaly_code": "challenge_2fa_captcha"}, "challenge_2fa_captcha"),
            ({"status": "waf_blocked"}, "waf_blocked"),
        ):
            for deferred in (False, True):
                with self.subTest(fields=tuple(extra), deferred=deferred):
                    raw = {**transient, **extra, "deferred": deferred}
                    self.assertFalse(PilotSessionKeeper._is_deferred(raw)[0])
                    self.assertEqual(_blocking_reason(raw), expected)
        for detail in ("timeout", "HTTP 503", "read failed after 4030 ms"):
            raw = {**transient, "detail": detail}
            self.assertTrue(PilotSessionKeeper._is_deferred(raw)[0])
            self.assertIsNone(_blocking_reason(raw))
        previous = self.store.get_session(self.book)
        outcome = self.keeper(_Bridge(transient)).run_cycle(bookmakers=(self.book,), force=True)[self.book]
        self.assertEqual((outcome["outcome"], outcome["logged_in"]), ("deferred_busy", False))
        self.assertEqual(self.store.get_session(self.book).checked_at, previous.checked_at)
        bridge = _Bridge({**transient, "metadata": {"detail": "captcha"}})
        self.keeper(bridge).run_cycle(bookmakers=(self.book,), force=True)
        sess = self.store.get_session(self.book)
        self.assertFalse(sess.logged_in)
        self.assertEqual(sess.auto_login_hold, "captcha")
        self.assertEqual(bridge.relogins, 0)

    def test_explicit_gate_survives_later_benign_outage_and_restart(self):
        self.store.record_relogin_failure(self.book, reason="captcha", auto_relogin_attempted=False)
        for reason in ("main_document_load_failed", "probe_failed", "unexpected_html"):
            self.store.update_session_state(self.book, unclear(reason))
            self.restart()
            bridge = _Bridge(IN)
            self.keeper(bridge).run_cycle(bookmakers=(self.book,))
            self.assertEqual(bridge.seen, 0)
            self.assertEqual(self.store.get_session(self.book).auto_login_hold, "captcha")

    def test_no_periodic_browser_after_provider_denial_or_operator_logout(self):
        for reason in ("cloudflare_waf", "challenge_2fa", "captcha", "http_403", "http_429", "logout_rg", "logout"):
            self.store.update_session_state(self.book, IN)
            self.store.record_relogin_failure(self.book, reason=reason, auto_relogin_attempted=False)
            self.now += 90000
            bridge = _Bridge(IN)
            self.keeper(bridge).run_cycle(bookmakers=(self.book,))
            self.assertEqual(bridge.seen, 0, reason)

    def test_access_stop_prevents_even_forced_warm_or_cold_work_and_alerts(self):
        from .pilot_engine import _logged_in_warm_bookmakers
        book = "MonacoBetSK"
        self.store.update_session_state(book, {**IN, "last_checked_at": NOW - 8000})
        bridge = _Bridge(unclear("logged_in_indicator_missing"))
        notices = []
        keeper = self.keeper(bridge, access_stopped=lambda bk: bk == book,
                             telegram_notifier=SimpleNamespace(notify_session_vnc_required=lambda **kw: notices.append(kw)))
        self.assertNotIn(book, _logged_in_warm_bookmakers(self.store.build_status(), keeper))
        for _ in range(10):
            self.now += 3600
            keeper.run_cycle(bookmakers=(book,), force=True)
            keeper.run_cycle(bookmakers=(book,))
        self.assertEqual((bridge.seen, bridge.relogins, notices), (0, 0, []))
        self.assertEqual(self.store.get_session(book).checked_at, NOW - 8000)

    def test_telegram_failure_retried_after_restart_then_deduplicated(self):
        calls = []

        def send(**kwargs):
            calls.append(kwargs["reason"])
            return SimpleNamespace(ok=len(calls) > 1)

        bridge = _Bridge(unclear("captcha", gate_kind="captcha", gate_blocked=True))
        for offset in (0, 59, 60, 300, 3600):
            self.now = NOW + offset
            self.restart()
            self.keeper(bridge, telegram_notifier=SimpleNamespace(notify_session_vnc_required=send)).run_cycle(
                bookmakers=(self.book,))
            self.assertEqual(len(calls), 1 if offset < 60 else 2, offset)
        self.assertEqual((bridge.seen, bridge.relogins), (1, 0))
        self.assertEqual(calls, ["captcha", "captcha"])

    def test_failed_alert_is_bounded_and_cancelled_by_verified_recovery(self):
        calls = []

        def send(**kwargs):
            calls.append(kwargs["bookmaker"])
            raise TimeoutError

        bridge = _Bridge(unclear("captcha", gate_kind="captcha", gate_blocked=True))
        keeper = self.keeper(bridge, telegram_notifier=SimpleNamespace(notify_session_vnc_required=send))
        for offset in (0, 60, 359, 360, 720, 1800):
            self.now = NOW + offset
            keeper.run_cycle(bookmakers=(self.book,))
        self.assertEqual(len(calls), 3)
        self.store.update_session_state(self.book, IN)
        keeper.run_cycle(bookmakers=(self.book,), force=True)
        self.store.update_session_state(self.book, IN)
        self.now += 300
        keeper.run_cycle(bookmakers=(self.book,))
        self.assertEqual(len(calls), 4)

    def test_vnc_expiry_runs_one_check_without_login_or_implicit_success(self):
        self.book = "FortunaSK"
        for reply, confirmed in ((IN, True), (GUEST, False), (unclear("cloudflare_waf"), False)):
            self.store.update_session_state(self.book, {"status": "login_in_progress", "login_active": True})
            bridge = _Bridge(reply)
            bridge.login_status = self.inactive_vnc
            self.keeper(bridge).run_cycle(bookmakers=(self.book,))
            self.assertEqual((bridge.seen, bridge.relogins), (1, 0))
            session = self.store.get_session(self.book)
            self.assertEqual((session.login_active, session.logged_in), (False, confirmed))
            self.assertFalse(self.store.get_config().auto_relogin_enabled)
