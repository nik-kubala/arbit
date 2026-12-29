"""R32e Track A unit tests: auto-relogin bridge/store allowlists for all 6 SK books & Tipos guest detection."""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from surebet.execution.adapters.base import AnomalyCode, SessionHealthStatus
from surebet.execution.adapters.driver import ActiveCdpPageDriver
from surebet.execution.adapters.tipos import TIPOS_ACTIVE_SELECTORS, TiposDryRunAdapter
from surebet.execution.journal import LiveExecutionForbiddenError
from surebet.execution.pilot_contracts import (
    AUTO_RELOGIN_BOOKMAKERS,
    PILOT_BOOKMAKERS,
    PilotValidationError,
    SESSION_BOOKMAKERS,
)
from surebet.execution.pilot_session_keeper import PilotSessionKeeper
from surebet.execution.pilot_store import PilotStore
from surebet.inspector.pilot_routes import (
    ALLOWED_BOOKMAKERS,
    ALLOWED_BOOKMAKER_SET,
    PilotApiError,
    UnixSocketSessionBridge,
)


class _EchoUnixBroker:
    """Minimal loopback AF_UNIX JSON-lines broker for testing UnixSocketSessionBridge."""

    def __init__(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(dir="/tmp", prefix="r32e-")
        self.socket_path = os.path.join(self._tmpdir.name, "broker.sock")
        self.received: list[dict] = []
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(self.socket_path)
        self._sock.listen(8)
        self._sock.settimeout(0.1)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                try:
                    with conn.makefile("rb") as reader:
                        line = reader.readline(4096)
                    if not line:
                        continue
                    req = json.loads(line.decode("utf-8"))
                    self.received.append(req)
                    reply = {
                        "http_status": 200,
                        "ok": True,
                        "action": req.get("action"),
                        "bookmaker": req.get("bookmaker"),
                        "status": "logged_in",
                        "logged_in": True,
                    }
                    conn.sendall((json.dumps(reply) + "\n").encode("utf-8"))
                except OSError:
                    continue

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)
        self._tmpdir.cleanup()


class _FakeEl:
    def __init__(self, *, visible: bool = True, text: str = "", attrs: dict[str, str] | None = None) -> None:
        self._visible = visible
        self._text = text
        self._attrs = attrs or {}

    def get_attribute(self, name: str) -> str | None:
        return self._attrs.get(name)

    def is_visible(self) -> bool:
        return self._visible

    def inner_text(self) -> str:
        return self._text


class _FakeTiposDriver(ActiveCdpPageDriver):
    """Minimal ActiveCdpPageDriver stand-in (no real browser/network)."""

    def __init__(self, url: str, elements: dict[str, list[_FakeEl]] | None = None, body_text: str = "") -> None:
        self._fake_url = url
        self._elements = dict(elements or {})
        self._body_text = body_text

    @property
    def url(self) -> str:
        return self._fake_url

    def query_all(self, selector: str):
        if selector == "body":
            return [_FakeEl(visible=True, text=self._body_text)]
        if selector in self._elements:
            return list(self._elements[selector])
        # Support joined CSS selectors produced by _joined_css_query.
        if "," in selector:
            found = []
            for part in selector.split(","):
                p = part.strip()
                if p in self._elements:
                    found.extend(self._elements[p])
            return found
        return []

    def eval_json_readonly(self, expression: str):
        return None


class _FakeAudit:
    def __init__(self) -> None:
        self.steps: list[dict] = []

    def record_step(self, **kwargs):
        seq = len(self.steps) + 1
        entry = dict(kwargs)
        entry["seq"] = seq
        self.steps.append(entry)
        return seq


class TestR32eBridgeAllowlists(unittest.TestCase):
    def test_keepalive_and_relogin_obey_access_stop_and_reject_stake(self) -> None:
        # Live allowlist stays strictly FortunaSK & NikeSK.
        self.assertEqual(ALLOWED_BOOKMAKERS, ("FortunaSK", "NikeSK"))
        self.assertEqual(ALLOWED_BOOKMAKER_SET, frozenset(("FortunaSK", "NikeSK")))
        self.assertEqual(
            AUTO_RELOGIN_BOOKMAKERS,
            ("FortunaSK", "NikeSK", "Tipos", "TipsportSK", "Synottip", "MonacoBetSK"),
        )
        self.assertIn("Stake", SESSION_BOOKMAKERS)

        broker = _EchoUnixBroker()
        try:
            bridge = UnixSocketSessionBridge(broker.socket_path, timeout_sec=5.0)
            for action in ("relogin", "keepalive"):
                for bm in AUTO_RELOGIN_BOOKMAKERS:
                    with self.subTest(action=action, bookmaker=bm):
                        if bm == "MonacoBetSK":
                            with self.assertRaises(PilotApiError) as ctx:
                                bridge._call(action, bm)
                            self.assertEqual(ctx.exception.code, "access_stop")
                            continue
                        res = bridge._call(action, bm)
                        self.assertTrue(res["ok"])
                        self.assertEqual(res["bookmaker"], bm)
                        self.assertEqual(res["action"], action)

                with self.subTest(action=action, bookmaker="Stake"):
                    with self.assertRaises(PilotApiError) as ctx:
                        bridge._call(action, "Stake")
                    self.assertEqual(ctx.exception.status, 400)
                    self.assertEqual(ctx.exception.code, "invalid_bookmaker")
                    self.assertEqual(ctx.exception.extra.get("allowed"), list(AUTO_RELOGIN_BOOKMAKERS))

            # Stake remains allowed for manual session actions.
            res_check = bridge._call("check", "Stake", extra={"mode": "probe"})
            self.assertTrue(res_check["ok"])
            self.assertEqual(res_check["bookmaker"], "Stake")

            # Verify Stake was never sent on the wire for relogin/keepalive.
            for sent in broker.received:
                if sent.get("action") in ("relogin", "keepalive"):
                    self.assertNotIn(sent.get("bookmaker"), ("Stake", "MonacoBetSK"))
        finally:
            broker.close()


class TestR32eStoreReloginFailure(unittest.TestCase):
    def _make_armed_live_store(self, tmpdir: str) -> PilotStore:
        store = PilotStore(Path(tmpdir) / "pilot.sqlite3")
        conn = store._conn
        conn.execute(
            "UPDATE pilot_config SET live_enabled = 1, dry_run = 0, halted = 0 WHERE id = 1"
        )
        conn.commit()
        return store

    def test_tipos_and_monacobet_record_failure_without_halt_and_stake_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = self._make_armed_live_store(td)
            try:
                now = 1_800_000_000.0
                for bm in ("Tipos", "MonacoBetSK"):
                    with self.subTest(bookmaker=bm):
                        sess, halted = store.record_relogin_failure(
                            bm,
                            reason="login_failed",
                            attempted_at=now,
                            auto_relogin_attempted=True,
                            now_ts=now,
                        )
                        self.assertFalse(halted)
                        self.assertTrue(sess.manual_vnc_required)
                        self.assertFalse(sess.logged_in)
                        self.assertEqual(sess.status.value, "needs_attention")
                        self.assertEqual(sess.auto_relogin_status, "manual_vnc_required")
                        self.assertIsNotNone(sess.auto_relogin_cooldown_until)
                        self.assertGreater(sess.auto_relogin_cooldown_until, now)
                        cfg = store.get_config()
                        self.assertTrue(cfg.live_enabled)
                        self.assertFalse(cfg.halted)

                # Stake is strictly rejected for attempted auto-relogin.
                with self.assertRaises(PilotValidationError):
                    store.record_relogin_failure(
                        "Stake",
                        reason="login_failed",
                        attempted_at=now,
                        auto_relogin_attempted=True,
                        now_ts=now,
                    )

                # Stake remains allowed for read-only check failure (auto_relogin_attempted=False).
                sess_stake, halted_stake = store.record_relogin_failure(
                    "Stake",
                    reason="session_logged_out",
                    auto_relogin_attempted=False,
                    now_ts=now,
                )
                self.assertFalse(halted_stake)
                self.assertTrue(sess_stake.manual_vnc_required)

                # Pilot bookmaker (FortunaSK) still triggers live HALT when live_enabled=1.
                self.assertIn("FortunaSK", PILOT_BOOKMAKERS)
                sess_f, halted_f = store.record_relogin_failure(
                    "FortunaSK",
                    reason="challenge_2fa",
                    attempted_at=now,
                    auto_relogin_attempted=True,
                    now_ts=now,
                )
                self.assertTrue(halted_f)
                self.assertTrue(sess_f.manual_vnc_required)
                cfg_after = store.get_config()
                self.assertTrue(cfg_after.halted)
                self.assertFalse(cfg_after.live_enabled)
            finally:
                store.close()


class TestR32eTiposDryRunSessionHealth(unittest.TestCase):
    def test_selectors_include_live_guest_login_links(self) -> None:
        self.assertIn(
            'a.top-row__login-btn[data-target="header__login-form__container"]',
            TIPOS_ACTIVE_SELECTORS.logged_out_indicators,
        )
        self.assertIn(
            'a[data-target="header__login-form__container"]',
            TIPOS_ACTIVE_SELECTORS.logged_out_indicators,
        )

    def test_wrapper_false_returns_logged_out_tipos_guest_detected(self) -> None:
        drv = _FakeTiposDriver("https://tipkurz.etipos.sk/")
        adapter = TiposDryRunAdapter(drv)
        adapter._wrapper = lambda: [False, False, []]
        res = adapter.check_session_health(record_audit=False, observed_at=1_800_000_010.0)
        self.assertEqual(res.status, SessionHealthStatus.LOGGED_OUT)
        self.assertFalse(res.logged_in)
        self.assertFalse(res.healthy)
        self.assertFalse(res.needs_attention)
        self.assertIsNone(res.attention_reason)
        self.assertEqual(res.detail, "tipos_guest_detected")
        self.assertEqual(res.checked_at, 1_800_000_010.0)

    def test_logout_rg_url_requires_attention_with_its_own_detail(self) -> None:
        drv = _FakeTiposDriver("https://tipkurz.etipos.sk/logout-rg")
        adapter = TiposDryRunAdapter(drv)
        adapter._wrapper = lambda: None
        audit = _FakeAudit()
        res = adapter.check_session_health(record_audit=True, audit=audit, observed_at=1_800_000_020.0)
        self.assertEqual(res.status, SessionHealthStatus.NEEDS_ATTENTION)
        self.assertTrue(res.needs_attention)
        self.assertEqual(res.attention_reason, "logout_rg")
        self.assertEqual(res.detail, "logout_rg")
        self.assertEqual(res.audit_step_seq, 1)
        self.assertEqual(len(audit.steps), 1)
        self.assertEqual(audit.steps[0]["outcome"], "needs_attention")
        self.assertFalse(audit.steps[0]["meta"]["balance_present"])

    def test_only_a_clean_final_login_page_proves_logout(self) -> None:
        url = "https://tipkurz.etipos.sk/"
        for location, status in (
            ("/prihlasenie", SessionHealthStatus.LOGGED_OUT),
            ("/cdn-cgi/challenge-platform/x", SessionHealthStatus.NEEDS_ATTENTION),
            ("/maintenance", SessionHealthStatus.NEEDS_ATTENTION),
        ):
            with self.subTest(location=location):
                final = url.rstrip("/") + location
                adapter = TiposDryRunAdapter(_FakeTiposDriver(final))
                adapter._wrapper = lambda: None
                res = adapter.check_session_health(
                    record_audit=False,
                    response_meta={"status": 200, "url": final,
                                   "redirect_chain": [{"url": url, "location": location, "status": 302}]},
                )
                self.assertEqual(res.status, status)
                self.assertEqual(res.needs_attention, status == SessionHealthStatus.NEEDS_ATTENTION)
                if status == SessionHealthStatus.LOGGED_OUT:
                    self.assertEqual(res.gate.value, "none")

    def test_login_redirect_never_masks_challenge_foreign_page_or_conflict(self):
        url = "https://tipkurz.etipos.sk/"
        for final, markers, code in (
            (url, {}, 200), (url + "prihlasenie", {"#challenge-form": [_FakeEl()]}, 200),
            (url + "prihlasenie", {'input[autocomplete="one-time-code"]': [_FakeEl()]}, 200),
            (url + "logout-rg", {}, 200), (url + "prihlasenie", {}, 418),
            ("https://other.invalid/prihlasenie", {}, 200),
        ):
            adapter = TiposDryRunAdapter(_FakeTiposDriver(final, markers))
            adapter._wrapper = lambda: None
            res = adapter.check_session_health(record_audit=False, response_meta={
                "status": code, "url": final, "redirect_chain": [{"url": url, "location": "/prihlasenie"}],
            })
            self.assertEqual(res.status, SessionHealthStatus.NEEDS_ATTENTION)
            self.assertFalse(res.logged_in)

    def test_visible_guest_login_link_returns_logged_out(self) -> None:
        for sel in (
            'a.top-row__login-btn[data-target="header__login-form__container"]',
            'a[data-target="header__login-form__container"]',
        ):
            with self.subTest(selector=sel):
                drv = _FakeTiposDriver(
                    "https://tipkurz.etipos.sk/",
                    elements={sel: [_FakeEl(visible=True, text="Prihlásiť sa")]},
                )
                adapter = TiposDryRunAdapter(drv)
                adapter._wrapper = lambda: None
                res = adapter.check_session_health(record_audit=False, observed_at=1_800_000_030.0)
                self.assertEqual(res.status, SessionHealthStatus.LOGGED_OUT)
                self.assertFalse(res.needs_attention)
                self.assertIsNone(res.attention_reason)
                self.assertEqual(res.detail, "tipos_guest_detected")

    def test_unknown_dom_stays_fail_closed_needs_attention(self) -> None:
        drv = _FakeTiposDriver("https://tipkurz.etipos.sk/")
        adapter = TiposDryRunAdapter(drv)
        adapter._wrapper = lambda: None
        res = adapter.check_session_health(record_audit=False)
        self.assertEqual(res.status, SessionHealthStatus.NEEDS_ATTENTION)
        self.assertTrue(res.needs_attention)
        self.assertEqual(res.detail, "logged_in_indicator_missing")

    def test_conflicting_session_fails_closed(self) -> None:
        sel = 'a.top-row__login-btn[data-target="header__login-form__container"]'
        drv = _FakeTiposDriver(
            "https://tipkurz.etipos.sk/",
            elements={sel: [_FakeEl(visible=True, text="Prihlásiť sa")]},
        )
        adapter = TiposDryRunAdapter(drv)
        adapter._wrapper = lambda: [True, False, []]
        res = adapter.check_session_health(record_audit=False, observed_at=1_800_000_040.0)
        self.assertEqual(res.status, SessionHealthStatus.NEEDS_ATTENTION)
        self.assertFalse(res.logged_in)
        self.assertFalse(res.healthy)
        self.assertTrue(res.needs_attention)
        self.assertEqual(res.attention_reason, "conflicting_session")
        self.assertEqual(res.detail, "conflicting_session")
        self.assertIsNone(res.balance_minor)

    def test_logged_in_without_guest_marker_is_healthy(self) -> None:
        drv = _FakeTiposDriver(
            "https://tipkurz.etipos.sk/",
            elements={'header.header [data-test-role="user-balance"]': [_FakeEl(visible=True, text="12,50 €")]},
        )
        adapter = TiposDryRunAdapter(drv)
        adapter._wrapper = lambda: [True, False, []]
        audit = _FakeAudit()
        res = adapter.check_session_health(record_audit=True, audit=audit, observed_at=1_800_000_050.0)
        self.assertEqual(res.status, SessionHealthStatus.LOGGED_IN)
        self.assertTrue(res.logged_in)
        self.assertTrue(res.healthy)
        self.assertFalse(res.needs_attention)
        self.assertEqual(res.balance_minor, 1250)
        self.assertEqual(res.audit_step_seq, 1)
        # Never expose raw balance value in audit metadata.
        self.assertNotIn("1250", json.dumps(audit.steps[0]["meta"]))
        self.assertNotIn("12,50", json.dumps(audit.steps[0]["meta"]))

    def test_denied_or_unreadable_header_overrides_authenticated_wrapper(self) -> None:
        header = _FakeEl(attrs={"data-logged-in": "false"})
        adapter = TiposDryRunAdapter(_FakeTiposDriver("https://tipkurz.etipos.sk/", {"header": [header]}))
        adapter._wrapper = lambda: [True, False, []]
        denied = adapter.check_session_health(record_audit=False)
        with patch.object(header, "get_attribute", side_effect=RuntimeError):
            unreadable = adapter.check_session_health(record_audit=False)
        for health in (denied, unreadable):
            self.assertEqual(health.status, SessionHealthStatus.NEEDS_ATTENTION)
            self.assertEqual(health.attention_reason, "conflicting_session")
            self.assertFalse(health.logged_in or health.healthy)
            self.assertTrue(health.balance_minor is None)

    def test_unreadable_amount_does_not_invalidate_independent_login(self) -> None:
        field = _FakeEl()
        drv = _FakeTiposDriver("https://tipkurz.etipos.sk/", {'header.header [data-test-role="user-balance"]': [field]})
        adapter = TiposDryRunAdapter(drv)
        adapter._wrapper = lambda: [True, False, []]
        with patch.object(field, "inner_text", side_effect=RuntimeError):
            health = adapter.check_session_health(record_audit=False)
        self.assertTrue(health.logged_in and health.healthy)
        self.assertTrue(health.balance_minor is None and health.balance_text is None)

    def test_access_gates_stay_fail_closed_needs_attention(self) -> None:
        cases = [
            ("http_403", "https://tipkurz.etipos.sk/", {"status": 403, "url": "https://tipkurz.etipos.sk/"}, "", None),
            ("captcha", "https://tipkurz.etipos.sk/", {"status": 200, "url": "https://tipkurz.etipos.sk/"}, "", {".cf-turnstile": [_FakeEl(visible=True)]}),
            ("unexpected_origin", "https://evil.example/login", {"status": 200, "url": "https://evil.example/login"}, "", None),
        ]
        for label, url, meta, body, els in cases:
            with self.subTest(case=label):
                drv = _FakeTiposDriver(url, elements=els, body_text=body)
                adapter = TiposDryRunAdapter(drv)
                adapter._wrapper = lambda: [False, False, []]
                audit = _FakeAudit()
                res = adapter.check_session_health(
                    response_meta=meta, record_audit=True, audit=audit, observed_at=1_800_000_060.0
                )
                self.assertEqual(res.status, SessionHealthStatus.NEEDS_ATTENTION)
                self.assertFalse(res.healthy)
                self.assertTrue(res.needs_attention)
                self.assertNotEqual(res.anomaly_code, AnomalyCode.DOM_SELECTOR_MISSING)
                self.assertEqual(res.audit_step_seq, 1)
                self.assertEqual(len(audit.steps), 1)

    def test_submit_and_cancel_remain_forbidden(self) -> None:
        drv = _FakeTiposDriver("https://tipkurz.etipos.sk/")
        adapter = TiposDryRunAdapter(drv)
        with self.assertRaises(LiveExecutionForbiddenError):
            adapter.submit_leg()
        with self.assertRaises(LiveExecutionForbiddenError):
            adapter.cancel_leg_online()


class _FakeExecClient:
    def __init__(self, warm_health: dict[str, dict]) -> None:
        self._warm_health = warm_health
        self.checks: list[str] = []

    def warm_status(self, *, timeout_sec: float = 2.0) -> dict:
        return {
            "ok": True,
            "warm_pool": {
                "browsers": {
                    bm: {"state": "ready", "browser_mode": "warm"}
                    for bm in self._warm_health
                }
            },
        }

    def check_session_health(self, bookmaker: str) -> dict:
        self.checks.append(bookmaker)
        return {
            "ok": True,
            "browser_mode": "warm",
            "health": dict(self._warm_health[bookmaker]),
        }


class TestR32eSessionKeeperWarmLoggedOutRelogin(unittest.TestCase):
    def test_warm_logged_out_triggers_relogin_recovery_and_failure_cooldown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = PilotStore(Path(td) / "pilot.sqlite3")
            try:
                now = 1_800_001_000.0
                store.update_config({"auto_keepalive_enabled": True, "auto_relogin_enabled": True}, now_ts=now)
                for bm in ("Tipos", "MonacoBetSK", "Synottip"):
                    store.update_session_state(
                        bm,
                        {
                            "status": "logged_in",
                            "logged_in": True,
                            "needs_attention": False,
                            "last_checked_at": now - 1500.0,
                            "last_keepalive_at": now - 1500.0,
                            "keepalive_status": "ok",
                            "manual_vnc_required": False,
                        },
                        now_ts=now - 1500.0,
                    )

                exec_client = _FakeExecClient(
                    {
                        "Tipos": {
                            "bookmaker": "Tipos",
                            "status": "logged_out",
                            "logged_in": False,
                            "healthy": False,
                            "detail": "tipos_guest_detected",
                        },
                        "Synottip": {
                            "bookmaker": "Synottip",
                            "status": "logged_out",
                            "logged_in": False,
                            "healthy": False,
                            "detail": "guest_detected",
                        },
                    }
                )
                bridge = Mock(spec=["relogin", "check", "keepalive"])
                bridge.relogin.side_effect = lambda bm: (
                    {
                        "ok": True,
                        "bookmaker": bm,
                        "status": "logged_in",
                        "logged_in": True,
                        "relogin_attempted": True,
                        "checked_at": now,
                    }
                    if bm == "Tipos"
                    else {
                        "ok": True,
                        "bookmaker": bm,
                        "status": "needs_attention",
                        "logged_in": False,
                        "needs_attention": True,
                        "manual_vnc_required": True,
                        "relogin_attempted": True,
                        "auto_relogin_reason": "password_rejected",
                    }
                )
                keeper = PilotSessionKeeper(
                    store,
                    bridge,
                    exec_client=exec_client,
                    manual_stagger_sec=0.0,
                    clock=lambda: now,
                    sleep_fn=lambda _s: None,
                )

                res_t, _ran_t = keeper._keepalive_one("Tipos", now=now, force=True)
                self.assertTrue(_ran_t)
                self.assertEqual(res_t["outcome"], "relogin_ok")
                self.assertTrue(res_t["logged_in"])
                self.assertTrue(res_t["relogin_attempted"])
                self.assertTrue(store.get_all_sessions()["Tipos"].logged_in)

                self.assertEqual(keeper._keepalive_one("MonacoBetSK", now=now, force=True), (None, False))
                res_m, _ran_m = keeper._keepalive_one("Synottip", now=now, force=True)
                self.assertTrue(_ran_m)
                self.assertEqual(res_m["outcome"], "manual_vnc_required")
                self.assertFalse(res_m["logged_in"])
                self.assertTrue(res_m["relogin_attempted"])
                self.assertTrue(res_m["manual_vnc_required"])
                m_sess = store.get_all_sessions()["Synottip"]
                self.assertTrue(m_sess.manual_vnc_required)
                self.assertIsNotNone(m_sess.auto_relogin_cooldown_until)
                self.assertGreater(m_sess.auto_relogin_cooldown_until, now)
                self.assertFalse(store.get_config().halted)

                self.assertEqual(bridge.relogin.call_count, 2)
                self.assertEqual(
                    [c.args[0] for c in bridge.relogin.call_args_list],
                    ["Tipos", "Synottip"],
                )
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
