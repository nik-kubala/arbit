"""Offline HTTP security, contract & integration tests for `/api/pilot/*` (`pilot_routes.py`).

Spins up real `surebet.inspector.server.make_server` + `RouteRegistry` on loopback
(`127.0.0.1:0`) with real `PilotStore` (SQLite WAL) and both `FilesystemAuditReader`
and real `PilotAuditStore`, plus a loopback `AF_UNIX` mock session broker.

100% offline: ZERO live bookmaker, Telegram, SSH, or network calls.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
import hashlib
from http.client import HTTPConnection
import json
import logging
import os
from pathlib import Path
import socket
import tempfile
import threading
from threading import Thread
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from ..execution.pilot_audit import PilotAuditStore
from ..execution.pilot_contracts import (
    PILOT_LATENCY_WATERFALL_SCHEMA, SESSION_BOOKMAKERS, PilotAttemptStatus, PilotConflictError,
)
from ..execution.pilot_exec_bridge import PilotDeferError
from ..execution.pilot_store import PilotStore
from . import pilot_routes as pilot_routes_mod
from . import server as srv_mod
from .__main__ import _setup_pilot
from .pilot_routes import (
    FilesystemAuditReader,
    PNG_MAGIC,
    PilotApiError,
    UnixSocketAuditReader,
    UnixSocketSessionBridge,
    _normalize_status_response,
    _normalize_timeline_row,
    normalize_check_session_payload,
    normalize_logout_payload,
    normalize_vnc_info,
    register_pilot_routes,
)
from .server import RouteRegistry, make_server

KEY = "a1" * 32
KEY_ALT = "b2" * 32
ORIGIN = "http://127.0.0.1:18790"
NETLOC = "127.0.0.1:18790"
GET_CREDS = {"Host": NETLOC, "Authorization": f"Bearer {KEY}"}
POST_CREDS = {
    "Host": NETLOC,
    "Origin": ORIGIN,
    "Authorization": f"Bearer {KEY}",
    "Content-Type": "application/json",
}
VALID_PNG = PNG_MAGIC + b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"


def _tmp_dir():
    base = "/private/tmp" if Path("/private/tmp").is_dir() else None
    return tempfile.TemporaryDirectory(dir=base)


def _write_auth(path: Path, key: str = KEY) -> None:
    path.write_text(hashlib.sha256(key.encode("ascii")).hexdigest() + "\n", encoding="ascii")
    os.chmod(path, 0o600)


def _call(port: int, method: str, path: str, body=None, headers=None, raw: bytes | None = None):
    conn = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        payload = raw if raw is not None else (json.dumps(body).encode("utf-8") if body is not None else None)
        conn.request(method, path, payload, headers or {})
        resp = conn.getresponse()
        data = resp.read()
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, hdrs, data
    finally:
        conn.close()


def _call_raw(port: int, method: str, path: str, header_pairs: list[tuple[str, str]], body: bytes = b""):
    conn = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        for k, v in header_pairs:
            conn.putheader(k, v)
        if method == "POST" and not any(k.lower() == "content-length" for k, _ in header_pairs):
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)
        resp = conn.getresponse()
        data = resp.read()
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, hdrs, data
    finally:
        conn.close()


@contextmanager
def _running_server(routes: RouteRegistry):
    hub = SimpleNamespace(books=lambda: [{"name": "FortunaSK"}])
    arb = SimpleNamespace()
    server = make_server(hub, arb, "127.0.0.1", 0, routes=routes, operator_origin=ORIGIN, bettracker_enabled=True)
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _vnc_receipt(book, now, *, stopped):
    kind = "stop" if stopped else "status"
    return {
        "ok": True, "bookmaker": book, "schema": f"surebet.phase_b.vnc_login_{kind}.v1",
        "status": "stopped" if stopped else "inactive", "active": False, "started_at": None,
        "dry_run": False, "checked_at": now,
        "last_checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        **({} if stopped else {"active_units": [], "vnc_service_active": False}),
    }


class _FakeSessionBridge:
    """Offline mock session bridge returning configurable CLI/VNC payloads."""

    def __init__(self, clock=time.time) -> None:
        self.clock = clock
        self.calls: list[tuple[str, str]] = []
        self.vnc_response: dict = {
            "bind": "127.0.0.1:5999",
            "port": 5999,
            "vnc_url": "vnc://127.0.0.1:5999",
            "ssh_tunnel_cmd": "ssh -N -L 127.0.0.1:5999:127.0.0.1:5999 proxmox2",
            "vnc_password": "SUPER_SECRET_VNC_PASSWORD",
            "proxy_url": "http://proxyuser:proxypass@1.2.3.4:8080",
        }
        self.check_responses: dict[str, dict] = {
            "FortunaSK": {
                "schema": "surebet.phase_b.check_session.v1",
                "logged_in": True,
                "status": "logged_in",
                "permissions_ok": True,
                "last_checked_at": "2026-12-16T12:30:00Z",
                "currency": "EUR",
                "balance_eur": "124.50",
                "balance_display": "124.50 €",
                "vnc_login_active": False,
                "active_browser_lock": False,
                "gate_blocked": False,
                "cookie": "SECRET-COOKIE-FORTUNA",
            },
            "NikeSK": {
                "schema": "surebet.phase_b.check_session.v1",
                "logged_in": True,
                "status": "logged_in",
                "perms_ok": True,
                "checked_at": 1797424200.0,
                "currency": "EUR",
                "balance_eur": "85.00",
                "vnc_login_active": False,
                "active_browser_lock": False,
                "gate_blocked": False,
                "token": "Bearer SECRET-NIKE-TOKEN",
            },
        }
        _extra_books = ("Tipos", "TipsportSK", "Synottip", "Stake", "MonacoBetSK")
        self.check_responses.update(
            {
                bk: {
                    "schema": "surebet.phase_b.check_session.v1",
                    "logged_in": True,
                    "status": "logged_in",
                    "permissions_ok": True,
                    "last_checked_at": "2026-12-16T12:30:00Z",
                    "currency": "EUR",
                    "balance_eur": "50.00",
                    "balance_display": "50.00 €",
                    "vnc_login_active": False,
                    "active_browser_lock": False,
                    "gate_blocked": False,
                    "cookie": f"SECRET-COOKIE-{bk.upper()}",
                }
                for bk in _extra_books
            }
        )
        self.logout_responses: dict[str, dict] = {
            "FortunaSK": {"schema": "surebet.phase_b.logout_profile.v1", "status": "logged_out"},
            "NikeSK": {"schema": "surebet.phase_b.logout_profile.v1", "status": "already_clean"},
        }
        self.logout_responses.update({bk: {"schema": "surebet.phase_b.logout_profile.v1", "status": "logged_out"} for bk in _extra_books})
        self.on_before_call = None

    def _hook(self, action: str, bookmaker: str) -> None:
        if callable(self.on_before_call):
            fn, self.on_before_call = self.on_before_call, None
            fn(action, bookmaker)
        self.calls.append((action, bookmaker))

    def login_start(self, bookmaker: str) -> dict:
        self._hook("login-start", bookmaker)
        return dict(self.vnc_response)

    def login_stop(self, bookmaker: str) -> dict:
        self._hook("login-stop", bookmaker)
        return _vnc_receipt(bookmaker, self.clock(), stopped=True)

    def login_status(self, bookmaker: str) -> dict:
        self._hook("login-status", bookmaker)
        return _vnc_receipt(bookmaker, self.clock(), stopped=False)

    def check(self, bookmaker: str) -> dict:
        self._hook("check", bookmaker)
        return dict(self.check_responses[bookmaker])

    def logout(self, bookmaker: str) -> dict:
        self._hook("logout", bookmaker)
        return dict(self.logout_responses[bookmaker])


def _adapter_health(owner: str, minor: int) -> dict:
    """Synthetic serialized adapter health. The source clock is independent of the test server."""
    return {
        "bookmaker": owner, "checked_at": 1797424200.0, "currency": "EUR", "balance_minor": minor,
        "status": "logged_in", "logged_in": True, "healthy": True, "needs_attention": False,
        "attention_reason": None, "gate": "none", "gate_reason": "ok", "http_status": None,
        "transient": False, "anomaly_code": "none", "detail": "ok",
    }


def _health_samples() -> dict[str, dict]:
    # Each source identifies itself before any request is made.
    observations = (
        _adapter_health("FortunaSK", 12450),
        _adapter_health("NikeSK", 8500),
        _adapter_health("Tipos", 5000),
        _adapter_health("TipsportSK", 5000),
        _adapter_health("Synottip", 5000),
        _adapter_health("Stake", 5000),
        _adapter_health("MonacoBetSK", 5000),
    )
    return {sample["bookmaker"]: sample for sample in observations}


def _adapter_checks(bridge: _FakeSessionBridge) -> dict[str, dict]:
    """Keep the original redaction probes on the positive checks only."""
    samples = _health_samples()
    for book, sample in samples.items():
        original = bridge.check_responses[book]
        sample.update({k: original[k] for k in ("cookie", "token") if k in original})
    return samples


class _RevokingPilotServiceWrapper:
    """Wraps a real PilotStore to trigger mid-request key rotation right before commit."""

    def __init__(self, store: PilotStore, rotate_once=None) -> None:
        self.store = store
        self.rotate_once = rotate_once
        self.config_writes = 0
        self.stop_writes = 0

    def get_status(self) -> dict:
        return self.store.build_status()

    def update_config(self, patch: dict, *, authorize=None) -> dict:
        if self.rotate_once is not None:
            fn, self.rotate_once = self.rotate_once, None
            fn()
        res = self.store.update_config(patch, authorize=authorize)
        self.config_writes += 1
        return res

    def emergency_stop(self, reason: str | None = None, *, authorize=None) -> dict:
        if self.rotate_once is not None:
            fn, self.rotate_once = self.rotate_once, None
            fn()
        res = self.store.latch_halt(
            code="OPERATOR_EMERGENCY_STOP",
            reason=reason or "Manuálny STOP operátorom",
            preserve_existing_if_more_severe=True,
            authorize=authorize,
        )
        self.stop_writes += 1
        return res

    def force_pilot_off(self, reason: str) -> None:
        self.store.force_pilot_off(reason)

    def update_session_state(self, bookmaker: str, session_snapshot: dict, **kwargs) -> None:
        self.store.update_session_state(bookmaker, session_snapshot, **kwargs)


def _create_sample_audit(audit_root: Path, attempt_id: str, *, started_at: float, mode: str, status: str, date_sk: str) -> Path:
    adir = audit_root / attempt_id
    adir.mkdir(parents=True, exist_ok=True)
    summary = {
        "attempt_id": attempt_id,
        "started_at": started_at,
        "finished_at": started_at + 4.2,
        "duration_ms": 4200,
        "date_bratislava": date_sk,
        "mode": mode,
        "status": status,
        "execution_state": "ABORTED" if mode == "DRY_RUN" else "HEDGED",
        "match": "Slovan Bratislava – Spartak Trnava",
        "sport": "soccer",
        "market": "Víťaz zápasu (1X2)",
        "roi_pct": 3.45,
        "unverified_pilot_override": True,
        "total_stake_eur": 15,
        "guaranteed_net_profit_eur": "0.52",
        "leg1": {
            "bookmaker": "FortunaSK",
            "selection": "Slovan",
            "expected_odds": "2.15",
            "observed_odds": "2.15",
            "stake_cents": 700,
            "stake_eur": 7,
            "ticket_id": "FT-1001",
            "outcome": "ACCEPTED",
        },
        "leg2": {
            "bookmaker": "NikeSK",
            "selection": "X2",
            "expected_odds": "2.00",
            "observed_odds": "2.00",
            "stake_eur": 8,
            "ticket_id": "NK-2002" if mode == "LIVE" else None,
            "outcome": "ACCEPTED" if mode == "LIVE" else "DRY_RUN_STOPPED_BEFORE_SUBMIT",
        },
        "storno": {"triggered": False, "status": None, "dual_proof_confirmed": False, "ticket_id": None},
        "error_code": None,
        "error_message": None,
        # Planted synthetic secrets to assert zero leakage:
        "cookies": "SHOULD_BE_STRIPPED_COOKIE=1",
        "password": "SHOULD_BE_STRIPPED_PASSWORD",
        "proxy_url": "http://u:p@9.9.9.9:8080",
    }
    (adir / "attempt.json").write_text(json.dumps(summary), encoding="utf-8")
    (adir / "0001_prepare_before.png").write_bytes(VALID_PNG)
    (adir / "0001_prepare_after.png").write_bytes(VALID_PNG)
    (adir / "0001_prepare_marked.png").write_bytes(VALID_PNG)
    (adir / "0001_prepare_dom.html").write_text("<html><body>secret dom</body></html>", encoding="utf-8")
    (adir / "fake_not_png.png").write_bytes(b"NOT_A_REAL_PNG_HEADER")

    tl_rows = [
        {
            "step_seq": 1,
            "ts_utc": "2026-12-16T12:30:01.000Z",
            "elapsed_ms": 120,
            "bookmaker": "FortunaSK",
            "leg": "LEG1",
            "state": "PLANNED",
            "action": "prepare_leg",
            "selector": "[data-testid='odd']",
            "frame_url": "https://www.ifortuna.sk/stavkovanie/futbal?token=SECRET_URL_TOK&sid=99",
            "element_text": "2.15 Bearer SECRET_BEARER_IN_TEXT",
            "click_xy": [412, 288],
            "expected_odds": "2.15",
            "observed_odds": "2.15",
            "stake_cents": 700,
            "stake_eur": 7,
            "ticket_id": None,
            "outcome": "ok",
            "before_screenshot": "0001_prepare_before.png",
            "after_screenshot": "0001_prepare_after.png",
            "marked_screenshot": "0001_prepare_marked.png",
            "dom_snapshot": "0001_prepare_dom.html",
            "authorization": "Bearer MUST_BE_STRIPPED_HDR",
            "meta": {"session_cookie": "MUST_BE_STRIPPED_META", "safe_note": "ok"},
        }
    ]
    (adir / "timeline.jsonl").write_text("\n".join(json.dumps(r) for r in tl_rows) + "\n", encoding="utf-8")
    return adir


class PilotRoutesTest(unittest.TestCase):
    def test_stop_rejects_receipts_outside_the_call_and_keeps_vnc_active(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        book, now = "FortunaSK", 1_800_000_000.125
        _, store, _, bridge, _, routes = self._make_stack(root, clock=lambda: now)
        store.update_session_state(book, {"status": "login_in_progress", "login_active": True})
        post = routes.post_handler(f"/api/pilot/session/{book}/login-stop")[0]
        for offset in (-60, 60):
            with self.subTest(offset=offset):
                bridge.clock = lambda: now + offset
                code, wire, *_ = post(b"{}", {}, POST_CREDS)
                self.assertEqual(code, 503)
                self.assertIn("error", json.loads(wire))
                self.assertTrue(store.get_session(book).login_active)
                self.assertFalse(store.get_session(book).logged_in)

    def test_r2_stop_requires_two_fresh_matching_receipts_under_one_lock(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        book, now = "FortunaSK", 1_800_000_000.125
        _, store, _, bridge, _, routes = self._make_stack(root, clock=lambda: now)
        peer = self.enterContext(PilotStore(root / "pilot_dir" / "pilot.sqlite3", clock=lambda: now))
        post = routes.post_handler(f"/api/pilot/session/{book}/login-stop")[0]
        stop = _vnc_receipt(book, now, stopped=True)
        inactive = _vnc_receipt(book, now, stopped=False)
        calls = []

        def respond(action, reply):
            calls.append(action)
            self.assertFalse(store._conn.in_transaction)
            peer._conn.execute("BEGIN IMMEDIATE")
            peer._conn.execute("ROLLBACK")
            with self.assertRaises(PilotConflictError), peer.session_io():
                self.fail("overlapping I/O")
            return reply

        bridge.login_stop = lambda bk: respond("stop", first)
        bridge.login_status = lambda bk: respond("status", second)
        bridge.check = lambda bk: respond("check", {"ok": True, "bookmaker": bk, "status": "logged_in",
                                                    "logged_in": True, "reason": "session_expired_or_logged_out"})
        for stage, sample in (("stop", stop), ("status", inactive)):
            invalid = [dict(sample, **{key: value}) for key, value in (
                ("ok", 1), ("schema", "other"), ("bookmaker", "NikeSK"), ("active", True), ("dry_run", True),
                ("status", "active"), ("checked_at", False), ("checked_at", float("nan")),
                ("last_checked_at", "invalid"), ("started_at", now), ("deferred", True),
                ("active_units", ["other"]), ("vnc_service_active", True), ("http_status", 503))]
            invalid += [{k: v for k, v in sample.items() if k != missing} for missing in sample]
            invalid += [_vnc_receipt(book, now + offset, stopped=stage == "stop") for offset in (-1, 1)]
            invalid += [{"ok": True, "stopped": True}, {"ok": True, "status": "stopped"}]
            for idx, bad in enumerate(invalid):
                with self.subTest(stage=stage, idx=idx):
                    if not store.get_session(book).login_active:
                        store.update_session_state(book, {"status": "login_in_progress", "login_active": True})
                    calls.clear()
                    first, second = (bad, inactive) if stage == "stop" else (stop, bad)
                    code, wire, *_ = post(b"{}", {}, POST_CREDS)
                    self.assertEqual(code, 503)
                    self.assertNotIn("stopped", json.loads(wire))
                    self.assertTrue(peer.get_session(book).login_active)
                    self.assertEqual(calls, ["stop"] if stage == "stop" else ["stop", "status"])
        first, second = stop, inactive
        calls.clear()
        code, wire, *_ = post(b"{}", {}, POST_CREDS)
        self.assertEqual(code, 200)
        self.assertEqual(calls, ["stop", "status", "check"])
        self.assertTrue(json.loads(wire)["stopped"])
        self.assertFalse(json.loads(wire)["session"]["logged_in"])
        self.assertFalse(peer.get_session(book).login_active)
        self.assertTrue(peer.get_session(book).auto_login_hold)

    def test_r2_status_failure_survives_reopen_and_access_stop_skips_account(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        book = "FortunaSK"
        _, store, _, bridge, _, routes = self._make_stack(root)
        post = routes.post_handler(f"/api/pilot/session/{book}/login-stop")[0]
        store.update_session_state(book, {"status": "login_in_progress", "login_active": True})
        bridge.access_stopped = lambda _: True
        with patch.object(bridge, "login_status", side_effect=RuntimeError("boundary_canary")):
            code, wire, *_ = post(b"{}", {}, POST_CREDS)
        with self.subTest(stage="interrupted"):
            self.assertEqual(code, 503)
            self.assertNotIn(b"boundary_canary", wire)
            with PilotStore(root / "pilot_dir" / "pilot.sqlite3") as peer:
                self.assertTrue(peer.get_session(book).login_active)
        bridge.calls.clear()
        code, wire, *_ = post(b"{}", {}, POST_CREDS)
        self.assertEqual(code, 200)
        self.assertEqual(bridge.calls, [("login-stop", book), ("login-status", book)])
        self.assertFalse(store.get_session(book).login_active)
        result = json.loads(wire)
        self.assertTrue(result["stopped"] and result["session"]["access_stopped"])
        self.assertFalse(result["check_completed"] or result["session"]["logged_in"])

    def test_r2_proven_shutdown_is_independent_of_failing_or_successful_check(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _, store, _, bridge, _, routes = self._make_stack(root)
        book = "FortunaSK"
        post = routes.post_handler(f"/api/pilot/session/{book}/login-stop")[0]
        for success in (False, True):
            store.update_session_state(book, {"status": "login_in_progress", "login_active": True})
            bridge.calls.clear()
            bridge.check_responses[book] = {"ok": True, "bookmaker": book, "status": "logged_in", "logged_in": True}
            with patch.object(bridge, "check", side_effect=bridge.check if success else RuntimeError("boundary_canary")):
                code, wire, *_ = post(b"{}", {}, POST_CREDS)
            with self.subTest(success=success):
                self.assertEqual(code, 200)
                self.assertEqual(bridge.calls[:2], [("login-stop", book), ("login-status", book)])
                self.assertNotIn(b"boundary_canary", wire)
                body = json.loads(wire)
                self.assertTrue(body["stopped"])
                self.assertEqual(body["check_completed"], success)
                self.assertFalse(store.get_session(book).login_active)
                self.assertEqual(store.get_session(book).logged_in, success)
                self.assertEqual(bool(store.get_session(book).auto_login_hold), not success)

    def test_r1_stop_needs_a_matching_non_deferred_reply_for_a_completed_check(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        _, store, _, bridge, _, routes = self._make_stack(Path(root))
        book = "FortunaSK"
        with _running_server(routes) as port:
            for result in ({"bookmaker": "NikeSK", "status": "logged_in", "logged_in": True},
                           {"deferred": True}, {"ok": False}, {}, {"status": "logged_in", "logged_in": True,
                                                                   "observed_at": 0}):
                with self.subTest(result=result):
                    store.update_session_state(book, {"status": "login_in_progress", "login_active": True})
                    bridge.check_responses[book] = {"ok": True, "bookmaker": book, **result}
                    code, _, wire = _call(port, "POST", f"/api/pilot/session/{book}/login-stop", {}, headers=POST_CREDS)
                    self.assertEqual(code, 200)
                    body = json.loads(wire)
                    self.assertFalse(body["check_completed"])
                    self.assertTrue(body["stopped"] and body["session"]["needs_attention"])
                    self.assertFalse(store.get_session(book).logged_in)
                    self.assertTrue(store.get_session(book).auto_login_hold)

    def test_r1_manual_check_preserves_observation_clock_and_rejects_bad_reports(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        now = 1797424230.
        _, store, _, bridge, _, routes = self._make_stack(Path(root), clock=lambda: now)
        book = "FortunaSK"
        with _running_server(routes) as port:
            for times, expected in (({"observed_at": now - 60}, now - 60),
                                    ({"mode": "report", "observed_at": now + 5}, None),
                                    ({"checked_at": "invalid"}, None), ({}, now)):
                with self.subTest(times=times):
                    bridge.check_responses[book] = {"ok": True, "bookmaker": book, "status": "logged_in",
                                                    "logged_in": True, **times}
                    code, _, wire = _call(port, "POST", f"/api/pilot/session/{book}/check", {}, headers=POST_CREDS)
                    self.assertEqual(code, 200)
                    self.assertEqual(json.loads(wire)["session"]["last_checked_at"], expected)
                    session = store.get_session(book)
                    self.assertEqual((session.logged_in, session.checked_at), (expected is not None, expected))

    def test_r1_stop_without_claim_or_during_access_stop_has_no_fresh_verdict(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        _, store, _, bridge, _, routes = self._make_stack(Path(root))
        book = "FortunaSK"
        store.update_session_state(book, {"status": "logged_in", "logged_in": True})
        with _running_server(routes) as port:
            for stopped in (False, True):
                with self.subTest(access_stopped=stopped):
                    if stopped:
                        store.update_session_state(book, {"status": "login_in_progress", "login_active": True})
                        bridge.access_stopped = lambda _: True
                    bridge.calls.clear()
                    code, _, wire = _call(port, "POST", f"/api/pilot/session/{book}/login-stop", {}, headers=POST_CREDS)
                    self.assertEqual(code, 200)
                    body = json.loads(wire)
                    self.assertTrue(body["stopped"])
                    self.assertFalse(body["check_completed"])
                    self.assertFalse(body["session"]["logged_in"])
                    self.assertTrue(body["session"]["needs_attention"])
                    self.assertEqual(bridge.calls, [("login-stop", book), ("login-status", book)])
                    self.assertFalse(store.get_session(book).login_active)

    def test_r1_manual_check_and_status_never_echo_unknown_reasons(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        _, store, _, bridge, _, routes = self._make_stack(Path(root))
        book = "FortunaSK"
        marker = "boundary_canary"
        with _running_server(routes) as port:
            for value, expected in ((marker, "session_unconfirmed"), ("captcha", "captcha")):
                bridge.check_responses[book] = {"ok": True, "bookmaker": book, "status": "needs_attention",
                                                "logged_in": False, "attention_reason": value}
                code, _, wire = _call(port, "POST", f"/api/pilot/session/{book}/check", {}, headers=POST_CREDS)
                self.assertEqual(code, 200)
                self.assertNotIn(marker.encode(), wire)
                sess = store.get_session(book)
                self.assertEqual((sess.attention_reason, sess.keepalive_reason, sess.auto_login_hold),
                                 (expected, expected, expected))
            store._conn.execute("UPDATE pilot_sessions SET attention_reason=?, keepalive_reason=?, auto_relogin_reason=? "
                                "WHERE bookmaker=?", (marker, marker, marker, book))
            code, _, wire = _call(port, "GET", "/api/pilot/status", headers=GET_CREDS)
            self.assertEqual(code, 200)
            self.assertNotIn(marker.encode(), wire)
            self.assertTrue(json.loads(wire)["sessions"][book]["auto_login_hold"])

    def test_vnc_stop_wire_contains_only_the_checked_session_verdict(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        _, store, service, bridge, _, routes = self._make_stack(Path(root))
        bk = "FortunaSK"
        marker = "boundary_canary"
        original = service.get_status

        def marked_status():
            state = original()
            state["sessions"]["NikeSK"]["attention_reason"] = marker
            return state

        service.get_status = marked_status
        allowed = {"bookmaker", "status", "logged_in", "login_active", "auto_login_hold",
                   "needs_attention", "manual_vnc_required", "access_stopped", "vnc"}
        with _running_server(routes) as port:
            for positive, detail, confirmed in ((True, "ok", True), (True, marker, False), (False, marker, False)):
                store.update_session_state(bk, {"status": "login_in_progress", "login_active": True})
                bridge.check_responses[bk] = {
                    "ok": True, "bookmaker": bk, "logged_in": positive,
                    "status": "logged_in" if positive else "needs_attention",
                    "attention_reason": None if positive else marker,
                    "detail": detail, "metadata": {"nested": marker},
                }
                code, _, wire = _call(port, "POST", f"/api/pilot/session/{bk}/login-stop", {}, headers=POST_CREDS)
                self.assertEqual(code, 200)
                self.assertFalse(marker.encode() in wire)
                body = json.loads(wire)
                self.assertEqual(set(body), {"ok", "bookmaker", "action", "check_completed", "stopped", "session", "status"})
                self.assertTrue(body["stopped"] and body["check_completed"])
                self.assertEqual(body["session"]["logged_in"], confirmed)
                self.assertTrue(set(body["session"]) <= allowed)
                self.assertEqual(body["status"], {"vnc_active_bookmaker": None, "dry_run": store.get_config().dry_run})
                self.assertTrue(body["session"]["vnc"] == {
                    "active": False, "started_at": None, "vnc_url": None, "ssh_tunnel_cmd": None,
                })
                self.assertEqual(store.get_session(bk).logged_in, confirmed)

    def test_vnc_stop_error_does_not_forward_helper_diagnostics(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        _, store, _, bridge, _, routes = self._make_stack(Path(root))
        bk = "FortunaSK"
        store.update_session_state(bk, {"status": "login_in_progress", "login_active": True})
        marker = "boundary_canary"
        error = RuntimeError(marker)
        error.http_status, error.code = 503, marker
        error.to_error_dict = lambda: {"nested": {"note": marker}}
        with _running_server(routes) as port:
            path = f"/api/pilot/session/{bk}/login-stop"
            code, _, wire = _call(port, "POST", path, {marker: {"note": marker}}, headers=POST_CREDS)
            self.assertEqual(code, 400)
            self.assertFalse(marker.encode() in wire)
            self.assertFalse(bridge.calls)
            for exc in (PilotApiError(503, marker, marker, {"nested": {"note": marker}}), error):
                with patch.object(bridge, "login_stop", side_effect=exc):
                    code, _, wire = _call(port, "POST", path, {}, headers=POST_CREDS)
                self.assertEqual(code, 503)
                self.assertFalse(marker.encode() in wire)
                self.assertTrue(store.get_session(bk).login_active)

    def test_manual_check_rejects_stale_or_invalid_login_evidence(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        now = 1797424230.
        _, store, _, bridge, _, routes = self._make_stack(Path(root), clock=lambda: now)
        bk = "FortunaSK"
        store.record_relogin_failure(bk, reason="captcha", auto_relogin_attempted=False)
        with _running_server(routes) as port:
            for timestamp in (now - 7200, "invalid"):
                bridge.check_responses[bk] = {"ok": True, "bookmaker": bk, "status": "logged_in",
                                              "logged_in": True, "checked_at": timestamp}
                st, _, raw = _call(port, "POST", f"/api/pilot/session/{bk}/check", {}, headers=POST_CREDS)
                self.assertEqual(st, 200)
                self.assertFalse(json.loads(raw)["session"]["logged_in"])
                self.assertEqual(store.get_session(bk).auto_login_hold, "captcha")

    def test_stop_confirms_session_server_side_or_leaves_it_unverified(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        _, store, _, bridge, _, routes = self._make_stack(Path(root))
        bk = "FortunaSK"
        with _running_server(routes) as port:
            def post(action):
                return _call(port, "POST", f"/api/pilot/session/{bk}/{action}", {}, headers=POST_CREDS)

            for result, completed, confirmed in (
                ({"status": "logged_in", "logged_in": True}, True, True),
                ({"status": "logged_in", "logged_in": True, "gate": "captcha"}, True, False),
                ({"status": "logged_in", "logged_in": True, "bookmaker": "NikeSK"}, False, False),
                ({"deferred": True}, False, False),
            ):
                bridge.check_responses[bk] = {"ok": True, "bookmaker": bk, **result}
                self.assertEqual(post("login-start")[0], 200)
                st, _, raw = post("login-stop")
                self.assertEqual(st, 200)
                body = json.loads(raw)
                self.assertIs(body["check_completed"], completed)
                self.assertEqual(body["session"]["logged_in"], confirmed)
                self.assertEqual(body["session"]["auto_login_hold"], not confirmed)
                self.assertEqual(bridge.calls[-3:], [("login-stop", bk), ("login-status", bk), ("check", bk)])
                self.assertFalse(store.get_config().auto_relogin_enabled or store.get_config().live_enabled)
                self.assertFalse(store.get_session(bk).login_active)

    def test_session_stop_is_independent_of_active_collection_or_previous_login(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        _, store, _, bridge, _, routes = self._make_stack(Path(root))
        bk = "MonacoBetSK"
        store.update_session_state(bk, {"status": "logged_in", "logged_in": True})
        bridge.access_stopped = UnixSocketSessionBridge.access_stopped
        with _running_server(routes) as port:
            for action in ("login-start", "check"):
                st, _, raw = _call(port, "POST", f"/api/pilot/session/{bk}/{action}", {}, headers=POST_CREDS)
                self.assertEqual((st, json.loads(raw)["error"]), (409, "access_stop"))
            state = json.loads(_call(port, "GET", "/api/pilot/status", headers=GET_CREDS)[2])["sessions"][bk]
            self.assertTrue(state["access_stopped"])
            self.assertFalse(state["logged_in"])
            self.assertFalse(bridge.calls)

    def test_recovery_requires_authorized_exact_confirmed_orphan_and_preserves_stop(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        _, store, _, _, _, routes = self._make_stack(Path(root))
        url = "/api/pilot/sessions/recover-action"
        with _running_server(routes) as port:
            with store.session_action():
                row = store._conn.execute("SELECT * FROM pilot_session_action").fetchone()
                store.latch_halt(code="operator_emergency_stop", reason="STOP")
                body = {"operator_confirmed": True, "expected_started_at": row["started_at"]}
                self.assertEqual(_call(port, "POST", url, body)[0], 403)
                self.assertEqual(_call(port, "POST", url, body, headers=POST_CREDS)[0], 409)
            store._conn.execute("INSERT INTO pilot_session_action VALUES (?,?,?)", tuple(row))
            state = json.loads(_call(port, "GET", "/api/pilot/status", headers=GET_CREDS)[2])
            self.assertEqual(state["session_action_started_at"], row["started_at"])
            for bad in ({"operator_confirmed": 1}, {"expected_started_at": row["started_at"] + 1},
                        {"boundary_canary": {"nested": "boundary_canary"}}):
                code, _, wire = _call(port, "POST", url, body | bad, headers=POST_CREDS)
                self.assertIn(code, (409, 400))
                self.assertFalse(b"boundary_canary" in wire)
                self.assertTrue(store.session_action_active())
            code, _, wire = _call(port, "POST", url, body, headers=POST_CREDS)
            self.assertEqual(code, 200)
            self.assertTrue(json.loads(wire) == {"ok": True})
            self.assertFalse(store.session_action_active())
            cfg = store.get_config()
            self.assertTrue(cfg.halted)
            self.assertFalse(cfg.live_enabled or cfg.dry_run or cfg.auto_relogin_enabled)

    def _make_stack(
        self,
        root: Path,
        *,
        env_live: str = "0",
        use_pilot_audit_store: bool = False,
        exec_client=None,
        clock=None,
    ):
        auth_file = root / "owner.sha256"
        _write_auth(auth_file)
        pilot_db = root / "pilot_dir" / "pilot.sqlite3"
        audit_dir = root / "audits"
        audit_dir.mkdir(mode=0o700, exist_ok=True)
        # Default test clock aligned with 2026-12-16T12:30:30Z (1797424230.0) so fresh checks are 30s old
        eff_clock = clock if clock is not None else (lambda: 1797424230.0)
        store = PilotStore(
            pilot_db,
            reset_live_on_boot=True,
            env={"PHASE_B_LIVE_EXECUTION": env_live},
            clock=eff_clock,
        )
        self.addCleanup(store.close)
        wrapper = _RevokingPilotServiceWrapper(store)
        bridge = _FakeSessionBridge(eff_clock)
        routes = RouteRegistry()
        audit_reader = PilotAuditStore(audit_dir) if use_pilot_audit_store else FilesystemAuditReader(audit_dir)
        register_pilot_routes(
            routes,
            wrapper,
            ORIGIN,
            auth_file,
            session_bridge=bridge,
            audit_reader=audit_reader,
            clock=eff_clock,
            exec_client=exec_client,
        )
        return auth_file, store, wrapper, bridge, audit_dir, routes

    def test_analytics_auth_window_and_redaction(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        _, store, _, _, _, routes = self._make_stack(Path(root))
        now = 1797424230.
        for reason in ("outside_active_hours", "outside_active_hours", "PRIVATE_DETAIL"):
            store.decision("private", now, "AUTO", "SKIP", reason, now, "PRIVATE_MATCH", "", [])
        store.decision("older", now, "AUTO", "ENDED", "", now - 90000, "", "", [])
        with _running_server(routes) as port:
            url = "/api/pilot/analytics"
            self.assertEqual(_call(port, "GET", url)[0], 403)
            for q in ("?window=2d", "?window=", "?window=24h&window=7d", "?raw=1"):
                self.assertEqual(_call(port, "GET", url + q, headers=GET_CREDS)[0], 400)
            status, _, raw = _call(port, "GET", url, headers=GET_CREDS)
            self.assertEqual(status, 200)
            self.assertNotIn(b"PRIVATE", raw)
            data = json.loads(raw)
            self.assertTrue(data["available"])
            self.assertEqual(data["skipped"], 2)
            self.assertEqual(data["ended_before_submit"], 0)
            self.assertEqual(json.loads(_call(port, "GET", url+"?window=7d", headers=GET_CREDS)[2])[
                "ended_before_submit"], 1)
            status, _, raw = _call(port, "GET", "/api/pilot/status", headers=GET_CREDS)
            roles = json.loads(raw)["leg_roles"]
            self.assertEqual(roles["Synottip"], "LEG2_ONLY")
            self.assertNotIn("Stake", roles)
        self.assertFalse(store.build_status()["live_enabled"])

    def test_history_keeps_late_refresh_on_original_episode_without_raw_errors(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        _, store, _, _, _, routes = self._make_stack(Path(root))
        now = 1797424230.
        legs = [{"bookmaker": "Tipos"}, {"bookmaker": "Synottip"}]
        for since in (now, now + 3):
            store.decision("same", since, "AUTO", "DETECTED", "", since, "", "h2h", legs)
        job = dict(opp_key="same", episode_since=now, generation=1, requested_at=now + 1)
        store.record_revalidation(dict(job, status="invalidated", reason="Tipos:timeout",
                                       timings={"total_ms": 4000, "completed_at": now + 5},
                                       legs=[dict(legs[0], status="timeout", error="gateway_deadline_exceeded"),
                                             dict(legs[1], status="error", error="Exception: PRIVATE_DETAIL")]))
        store.record_revalidation(dict(job, status="refreshing"))
        with _running_server(routes) as port:
            url = "/api/pilot/history?status=DETECTED"
            for suffix in ("", "&include_revalidations=0"):
                status, _, raw = _call(port, "GET", url + suffix, headers=GET_CREDS)
                self.assertEqual(status, 200)
                self.assertNotIn(b"revalidations", raw)
            self.assertEqual(_call(port, "GET", url + "&include_revalidations=2", headers=GET_CREDS)[0], 400)
            status, _, raw = _call(port, "GET", url + "&include_revalidations=1", headers=GET_CREDS)
        self.assertEqual(status, 200)
        self.assertNotIn(b"PRIVATE_DETAIL", raw)
        new, old = json.loads(raw)["rows"]
        self.assertEqual(new["revalidations"], [])
        result, = old["revalidations"]
        self.assertEqual((result["reason"], result["timings"]["total_ms"]), ("Tipos:timeout", 4000))
        self.assertEqual(result["legs"][0]["error"], "gateway_deadline_exceeded")

    def test_authorized_sync_on_clean_boot_stops_before_proxy_and_ledger(self):
        from unittest.mock import Mock

        root = self.enterContext(tempfile.TemporaryDirectory())
        client = Mock()
        _, store, service, _, _, routes = self._make_stack(Path(root), exec_client=client)
        service.ledger_bridge = Mock()
        cfg = store.get_config()
        self.assertFalse(cfg.dry_run or cfg.live_enabled or cfg.auto_relogin_enabled)
        self.assertFalse(store.pending_submits())
        with _running_server(routes) as port:
            for body in ({}, {"book": "NikeSK"}):
                status, _, raw = _call(port, "POST", "/api/pilot/sync-accounts", body, headers=POST_CREDS)
                self.assertEqual(status, 409)
                self.assertEqual(json.loads(raw)["error"], "live_armed")
        self.assertFalse(client.call.called)
        self.assertFalse(service.ledger_bridge.sync_live_account.called)

    def test_route_maintenance_and_sync(self):
        from ..execution.tests_r46_sync import verified_check
        from unittest.mock import Mock
        client = Mock()
        client.call.return_value = dict(ok=True, routes={'NikeSK':dict(slot='ready',stopped=False, observed_after=0)})
        with tempfile.TemporaryDirectory() as root:
            now = [1797424220.]
            _, store, service, _, _, routes = self._make_stack(Path(root), exec_client=client, clock=lambda:now[0])
            now[0] += 10
            store.update_config({"mode": "dry_run"})
            service.ledger_bridge = Mock()
            with _running_server(routes) as port:
                def post(path, body, auth=POST_CREDS):
                    st, _, raw = _call(port, 'POST', '/api/pilot/'+path, body, headers=auth)
                    return st, json.loads(raw)
                self.assertEqual(post('chrome-proxy', {}, {})[0], 403)
                self.assertEqual(post('sync-accounts', {}, {})[0], 403)
                self.assertEqual(post('chrome-proxy', {'action':'save','password':'invalid'})[0], 400)
                self.assertFalse(client.call.called)
                with patch.object(client, 'call', return_value=dict(ok=False, error='proxy_auth_required_407',
                                                                    detail='secret.invalid')):
                    st, reply = post('chrome-proxy', dict(action='validate',book='NikeSK'))
                    self.assertEqual((st, reply['error']), (409, 'proxy_auth_required_407'))
                    self.assertNotIn('secret.invalid', json.dumps(reply))
                st, reply = post('chrome-proxy', dict(action='validate',book='NikeSK'))
                self.assertEqual(st, 200)
                self.assertFalse(reply['routes']['NikeSK']['ready'])
                store.update_session_state('NikeSK',dict(status='logged_in',logged_in=True,
                    currency='EUR',checked_at=store.sync_epoch-1,balance_minor=1))
                self.assertEqual(post('sync-accounts', {'book':'NikeSK'}), (200, {'results':{'NikeSK':'skipped'}}))
                def seed(book, raw):
                    verified_check(store, book, dict(raw, bookmaker=book), lambda: raw['checked_at'])
                seed('NikeSK',dict(status='logged_in',logged_in=True,
                    currency='EUR',checked_at=1797424229.,balance_minor=1))
                route = client.call.return_value['routes']['NikeSK']
                for stopped, cutoff in [(True,0), (False,1797424230.)]:
                    route.update(stopped=stopped, observed_after=cutoff)
                    self.assertEqual(post('sync-accounts', {'book':'NikeSK'}), (200, {'results':{'NikeSK':'skipped'}}))
                service.ledger_bridge.sync_live_account.assert_not_called()
                route.update(stopped=False, observed_after=1797424228.)
                self.assertEqual(post('sync-accounts', {'book':'NikeSK'}), (200, {'results':{'NikeSK':'active'}}))
                service.ledger_bridge.sync_live_account.assert_called_once()
                store.reserve_attempt(attempt_id='20261216-151000_inflight', execution_id='exec-1',
                    mode='DRY_RUN', started_at=1797424230., match_name='A - B', sport='soccer',
                    market='1X2', unverified_pilot_override=False)
                self.assertEqual(post('sync-accounts', {})[0], 409)
                self.assertEqual(post('chrome-proxy', dict(action='recycle'))[0], 409)
                store.record_route('20261216-151000_inflight', 'b'*32)
                row, = store.history(bookmaker='NikeSK')['rows']
                self.assertEqual((row['proxy_revision'],row['journal_id']), ('b'*32,'exec-1'))

    def test_unregistered_pilot_returns_404_and_setup_fails_closed_without_bt_auth(self):
        with _running_server(RouteRegistry()) as port:
            st, _, _ = _call(port, "GET", "/api/pilot/status", headers=GET_CREDS)
            self.assertEqual(st, 404)
            st, _, _ = _call(port, "POST", "/api/pilot/config", {"mode": "dry_run"}, headers=POST_CREDS)
            self.assertEqual(st, 404)

        # _setup_pilot without BetTracker auth: implicit -> None; explicit --pilot-* -> ValueError
        log = logging.getLogger("surebet.test.pilot_setup")
        routes = RouteRegistry()
        args_none = SimpleNamespace(
            pilot_state_db=None,
            pilot_audit_dir=None,
            pilot_session_socket=None,
            bettracker_auth_file=None,
            history_dir="/tmp",
        )
        self.assertIsNone(_setup_pilot(args_none, routes, ORIGIN, "127.0.0.1", log, False))
        args_explicit = SimpleNamespace(
            pilot_state_db="/tmp/x.sqlite3",
            pilot_audit_dir=None,
            pilot_session_socket=None,
            bettracker_auth_file=None,
            history_dir="/tmp",
        )
        with self.assertRaises(ValueError):
            _setup_pilot(args_explicit, routes, ORIGIN, "127.0.0.1", log, False)

    def test_strict_auth_csrf_origin_forwarded_revocation_on_all_endpoints(self):
        with _tmp_dir() as tmp:
            root = Path(tmp).resolve()
            os.chmod(root, 0o700)
            auth_file, _store, wrapper, bridge, audit_dir, routes = self._make_stack(root, env_live="1")
            _create_sample_audit(
                audit_dir, "20261216-123000_att01", started_at=1765888200.0, mode="DRY_RUN", status="DRY_RUN_COMPLETE", date_sk="2026-12-16"
            )

            get_paths = (
                "/api/pilot/status",
                "/api/pilot/audits",
                "/api/pilot/attempts",
                "/api/pilot/audits/20261216-123000_att01",
                "/api/pilot/audits/20261216-123000_att01/screenshot/0001_prepare_before.png",
                # Invalid / traversal paths MUST still fail closed with 403 when locked!
                "/api/pilot/audits/..%2fetc/screenshot/passwd.png",
                "/api/pilot/status?token=" + KEY,
            )
            post_paths = (
                "/api/pilot/config",
                "/api/pilot/emergency-stop",
                "/api/pilot/session/FortunaSK/login-start",
                "/api/pilot/session/FortunaSK/login-stop",
                "/api/pilot/session/FortunaSK/check",
                "/api/pilot/session/FortunaSK/logout",
                "/api/pilot/session/TipsportSK/login-start",
            )

            with _running_server(routes) as port:
                for p in get_paths:
                    for bad_hdrs in (
                        {"Host": NETLOC},
                        {"Host": NETLOC, "Authorization": "Bearer " + "00" * 32},
                        {"Host": NETLOC, "Authorization": "Bearer not-hex"},
                        {"Host": "127.0.0.1:9999", "Authorization": f"Bearer {KEY}"},
                        {**GET_CREDS, "Origin": "http://127.0.0.1:9999"},
                        {**GET_CREDS, "X-Forwarded-For": "1.2.3.4"},
                        {**GET_CREDS, "X-Forwarded-Host": NETLOC},
                        {**GET_CREDS, "Forwarded": "for=1.2.3.4"},
                    ):
                        st, hdrs, raw = _call(port, "GET", p, headers=bad_hdrs)
                        self.assertEqual(st, 403, (p, bad_hdrs, st, raw))
                        self.assertEqual(json.loads(raw), {"error": "forbidden"}, (p, raw))
                        self.assertNotIn("access-control-allow-origin", hdrs)
                        self.assertEqual(hdrs.get("cache-control"), "no-store")
                        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
                        self.assertEqual(hdrs.get("referrer-policy"), "no-referrer")

                # Duplicate Authorization header on GET -> 403
                st, _, raw = _call_raw(
                    port,
                    "GET",
                    "/api/pilot/status",
                    [("Host", NETLOC), ("Authorization", f"Bearer {KEY}"), ("Authorization", f"Bearer {KEY}")],
                )
                self.assertEqual(st, 403)
                self.assertEqual(json.loads(raw), {"error": "forbidden"})

                for p in post_paths:
                    for bad_hdrs in (
                        {"Host": NETLOC, "Origin": ORIGIN, "Content-Type": "application/json"},
                        {**GET_CREDS, "Content-Type": "application/json"},  # missing Origin!
                        {**POST_CREDS, "Origin": "http://localhost:18790"},
                        {**POST_CREDS, "Authorization": "Bearer " + "ff" * 32},
                        {**POST_CREDS, "X-Forwarded-Proto": "https"},
                    ):
                        st, hdrs, raw = _call(port, "POST", p, {}, headers=bad_hdrs)
                        self.assertEqual(st, 403, (p, bad_hdrs, st, raw))
                        self.assertNotIn("access-control-allow-origin", hdrs)
                        self.assertEqual(set(json.loads(raw).keys()), {"error"})

                # Bad auth file permissions (0644) and symlink -> 403
                os.chmod(auth_file, 0o644)
                st, _, raw = _call(port, "GET", "/api/pilot/status", headers=GET_CREDS)
                self.assertEqual((st, json.loads(raw)), (403, {"error": "forbidden"}))
                os.chmod(auth_file, 0o600)

                real_auth = root / "real.sha256"
                _write_auth(real_auth)
                auth_file.unlink()
                auth_file.symlink_to(real_auth)
                st, _, raw = _call(port, "GET", "/api/pilot/status", headers=GET_CREDS)
                self.assertEqual((st, json.loads(raw)), (403, {"error": "forbidden"}))
                auth_file.unlink()
                _write_auth(auth_file)

                # Double-auth: key revoked mid-request before config write -> 403, 0 writes
                wrapper.rotate_once = lambda: _write_auth(auth_file, KEY_ALT)
                st, _, raw = _call(port, "POST", "/api/pilot/config", {"dry_run": True}, headers=POST_CREDS)
                self.assertEqual((st, json.loads(raw)), (403, {"error": "forbidden"}))
                self.assertEqual(wrapper.config_writes, 0)
                _write_auth(auth_file, KEY)

                # Double-auth: key revoked mid-request before emergency-stop -> 403, 0 writes
                wrapper.rotate_once = lambda: _write_auth(auth_file, KEY_ALT)
                st, _, raw = _call(port, "POST", "/api/pilot/emergency-stop", {"reason": "test"}, headers=POST_CREDS)
                self.assertEqual((st, json.loads(raw)), (403, {"error": "forbidden"}))
                self.assertEqual(wrapper.stop_writes, 0)
                _write_auth(auth_file, KEY)

                # Verify no bridge actions occurred during any denied request
                self.assertEqual(bridge.calls, [])

    def test_v2_status_preserves_unrelated_stop_but_requires_one_fresh_costed_pair(self):
        now = time.time()
        sessions = {b: dict(status="logged_in", logged_in=True, healthy=True, last_checked_at=now)
                    for b in ("FortunaSK", "NikeSK")}
        raw = dict(pilot_policy="pilot_policy/v2", master_env_live_allowed=True, sessions=sessions,
                   enabled_books=["FortunaSK", "NikeSK", "Tipos"], pilot_live_pairs=[["FortunaSK", "NikeSK"]])
        def status():
            return _normalize_status_response(raw, now_ts=now, access_check=lambda b: b == "Tipos")
        self.assertTrue(status()["can_enable_live"])
        self.assertTrue(status()["sessions"]["Tipos"]["access_stopped"])
        raw["pilot_live_pairs"] = [["FortunaSK", "Tipos"]]
        self.assertFalse(status()["can_enable_live"])
        raw.pop("pilot_live_pairs")
        self.assertFalse(status()["can_enable_live"])

    def test_policy_switch_projects_effective_limits_without_changing_legacy_or_arming(self):
        with _tmp_dir() as tmp:
            root = Path(tmp).resolve()
            os.chmod(root, 0o700)
            _, store, _, _, _, routes = self._make_stack(root, env_live="0")
            original = store.live_policy()
            original["books"]["NikeSK"].update(daily=1, max_eur=10)
            original["books"]["Tipos"].update(daily=5, max_eur=45)
            store.set_live_policy(original)
            with _running_server(routes) as port:
                for version in ("pilot_policy/v2", "legacy_micro/v1"):
                    code, _, raw = _call(port, "POST", "/api/pilot/config", {"pilot_policy": version},
                                         headers=POST_CREDS)
                    self.assertEqual(code, 200)
                    response = json.loads(raw)["status"]
                    self.assertEqual(response["pilot_policy"], version)
                    self.assertFalse(response["live_enabled"])
                    self.assertEqual(store.live_policy(), original)
                    self.assertEqual(response["live_policy"]["books"]["NikeSK"], original["books"]["NikeSK"])
                    if version == "pilot_policy/v2":
                        row = response["live_policy"]["books"]["Tipos"]
                        self.assertEqual((row["daily"], row["max_eur"]), (3, 25))
                        self.assertEqual(response["pilot_tickets_today"]["Tipos"], 0)
                    else:
                        self.assertEqual(response["live_policy"], original)

    def test_status_config_caps_interlocks_and_emergency_stop(self):
        with _tmp_dir() as tmp:
            root = Path(tmp).resolve()
            os.chmod(root, 0o700)
            _auth, _store, _wrapper, _bridge, _audit_dir, routes = self._make_stack(root, env_live="0")

            with _running_server(routes) as port:
                # Passive GET /api/pilot/status default state (env PHASE_B_LIVE_EXECUTION=0)
                st, hdrs, raw = _call(port, "GET", "/api/pilot/status", headers=GET_CREDS)
                self.assertEqual(st, 200, raw)
                self.assertEqual(hdrs.get("cache-control"), "no-store")
                data = json.loads(raw)
                self.assertEqual(data["schema"], "surebet.pilot.status.v1")
                self.assertEqual(data["mode"], "off")
                self.assertEqual(data["mode_label_sk"], "VYPNUTÝ")
                self.assertFalse(data["live_enabled"])
                self.assertFalse(data["dry_run"])
                self.assertFalse(data["master_env_live_allowed"])
                self.assertEqual(data["max_stake_eur"], 15)
                self.assertEqual(data["hard_max_stake_eur"], 15)
                self.assertEqual(data["live_policy"]["books"]["Tipos"]["daily"], 5)
                self.assertTrue(data["whole_euro_only"])
                self.assertEqual(data["allowed_pair"], ["FortunaSK", "NikeSK"])
                # Execution pair stays pair-only; session status covers all 7 canonical books.
                self.assertEqual(list(data["sessions"].keys()), ["FortunaSK", "NikeSK", "Tipos", "TipsportSK", "Synottip", "Stake", "MonacoBetSK"])
                self.assertIn("balance_display", data["sessions"]["FortunaSK"])
                self.assertIn("master_env_disabled", data["enable_live_blockers"])

                # Query params rejected on status
                self.assertEqual(_call(port, "GET", "/api/pilot/status?foo=1", headers=GET_CREDS)[0], 400)
                self.assertEqual(_call(port, "GET", "/api/pilot/status?foo=", headers=GET_CREDS)[0], 400)

                # Malformed / oversized / duplicate-key / NaN / wrong Content-Type / query POSTs
                self.assertEqual(
                    _call(port, "POST", "/api/pilot/config?x=1", {"dry_run": True}, headers=POST_CREDS)[0], 400
                )
                self.assertEqual(
                    _call(
                        port,
                        "POST",
                        "/api/pilot/config",
                        {"dry_run": True},
                        headers={**POST_CREDS, "Content-Type": "text/plain"},
                    )[0],
                    400,
                )
                self.assertEqual(_call(port, "POST", "/api/pilot/config", {}, headers=POST_CREDS)[0], 400)
                self.assertEqual(
                    _call(port, "POST", "/api/pilot/config", headers=POST_CREDS, raw=b'{"dry_run":true,"dry_run":false}')[0],
                    400,
                )
                self.assertEqual(
                    _call(port, "POST", "/api/pilot/config", headers=POST_CREDS, raw=b'{"max_stake_eur":NaN}')[0],
                    400,
                )
                self.assertEqual(
                    _call(
                        port,
                        "POST",
                        "/api/pilot/config",
                        headers=POST_CREDS,
                        raw=b'{"acknowledge_reason":"' + (b"x" * 9000) + b'"}',
                    )[0],
                    413,
                )

                # Secret & immutable cap & unknown field rejection
                st, _, raw = _call(port, "POST", "/api/pilot/config", {"password": "abc"}, headers=POST_CREDS)
                self.assertEqual((st, json.loads(raw)["error"]), (400, "secret_field_disallowed"))

                for imm in ("daily_limit", "hard_max_stake_eur", "allowed_pair", "leg_order", "whole_euro_only"):
                    st, _, raw = _call(port, "POST", "/api/pilot/config", {imm: 99}, headers=POST_CREDS)
                    self.assertEqual((st, json.loads(raw)["error"]), (400, "immutable_cap_field"), imm)

                st, _, raw = _call(port, "POST", "/api/pilot/config", {"bogus_key": 1}, headers=POST_CREDS)
                self.assertEqual((st, json.loads(raw)["error"]), (400, "unknown_field"))

                # max_stake_eur configurable downwards (2..15); >15 -> 422 cap_exceeded; <2/non-int -> 400 invalid_field
                st, _, raw = _call(port, "POST", "/api/pilot/config", {"max_stake_eur": 16}, headers=POST_CREDS)
                self.assertEqual((st, json.loads(raw)["error"]), (422, "cap_exceeded"))
                for bad_stake in (1, 0, -5, 10.5, "10", True, None):
                    st, _, raw = _call(port, "POST", "/api/pilot/config", {"max_stake_eur": bad_stake}, headers=POST_CREDS)
                    self.assertEqual((st, json.loads(raw)["error"]), (400, "invalid_field"), bad_stake)
                st, _, raw = _call(port, "POST", "/api/pilot/config", {"max_stake_eur": 10}, headers=POST_CREDS)
                self.assertEqual(st, 200)
                self.assertEqual(json.loads(raw)["status"]["max_stake_eur"], 10)
                self.assertEqual(json.loads(raw)["status"]["hard_max_stake_eur"], 15)

                # Uppercase legacy mode rejected; lowercase off/dry_run/live accepted
                self.assertEqual(_call(port, "POST", "/api/pilot/config", {"mode": "DRY_RUN"}, headers=POST_CREDS)[0], 400)
                self.assertEqual(_call(port, "POST", "/api/pilot/config", {"mode": "halted"}, headers=POST_CREDS)[0], 400)

                # Conflicting booleans / mode
                st, _, raw = _call(
                    port, "POST", "/api/pilot/config", {"live_enabled": True, "dry_run": True}, headers=POST_CREDS
                )
                self.assertEqual((st, json.loads(raw)["error"]), (400, "conflicting_fields"))

                # Trying to arm live while PHASE_B_LIVE_EXECUTION=0 -> 422 live_locked_by_env
                st, _, raw = _call(port, "POST", "/api/pilot/config", {"mode": "live"}, headers=POST_CREDS)
                self.assertEqual((st, json.loads(raw)["error"]), (422, "live_locked_by_env"))

                # Switch to dry_run + allow_unverified_pilot
                st, _, raw = _call(
                    port,
                    "POST",
                    "/api/pilot/config",
                    {"mode": "dry_run", "allow_unverified_pilot": True},
                    headers=POST_CREDS,
                )
                self.assertEqual(st, 200, raw)
                d = json.loads(raw)["status"]
                self.assertEqual((d["mode"], d["mode_label_sk"], d["dry_run"], d["allow_unverified_pilot"]), ("dry_run", "DRY-RUN", True, True))

                # Emergency stop latches HALTED & disables dry_run/live
                st, _, raw = _call(
                    port, "POST", "/api/pilot/emergency-stop", {"reason": "Ručný test stop"}, headers=POST_CREDS
                )
                self.assertEqual(st, 200, raw)
                sd = json.loads(raw)
                self.assertTrue(sd["ok"] and sd["halted"])
                self.assertEqual(sd["status"]["mode"], "halted")
                self.assertEqual(sd["status"]["mode_label_sk"], "ZASTAVENÝ CHYBOU")
                self.assertEqual(sd["status"]["halted_code"], "OPERATOR_EMERGENCY_STOP")
                self.assertFalse(sd["status"]["dry_run"])

                # Cannot unhalt and arm live in one single request (2-step safety interlock)
                st, _, raw = _call(
                    port,
                    "POST",
                    "/api/pilot/config",
                    {"acknowledge_halt": True, "live_enabled": True},
                    headers=POST_CREDS,
                )
                self.assertEqual((st, json.loads(raw)["error"]), (400, "cannot_resume_and_enable_together"))

                # Step 1: acknowledge_halt clears halt into mode="off"
                st, _, raw = _call(
                    port,
                    "POST",
                    "/api/pilot/config",
                    {"acknowledge_halt": True, "acknowledge_reason": "Skontrolované operátorom"},
                    headers=POST_CREDS,
                )
                self.assertEqual(st, 200, raw)
                ad = json.loads(raw)["status"]
                self.assertFalse(ad["halted"])
                self.assertEqual(ad["mode"], "off")

    def test_session_lifecycle_allowlist_vnc_loopback_and_live_arming(self):
        with _tmp_dir() as tmp:
            root = Path(tmp).resolve()
            os.chmod(root, 0o700)
            _auth, _store, _wrapper, bridge, _audit_dir, routes = self._make_stack(root, env_live="1")

            with _running_server(routes) as port:
                # Strict bookmaker allowlist: all seven canonical session books
                for bad_bk in ("fortuna", "nike", "fortunask", "nikesk", "Bet365", "bet365"):
                    st, _, raw = _call(port, "POST", f"/api/pilot/session/{bad_bk}/check", {}, headers=POST_CREDS)
                    self.assertEqual(st, 400, (bad_bk, st, raw))
                    self.assertEqual(json.loads(raw)["error"], "invalid_bookmaker")
                    self.assertIn("SYNOTtip", json.loads(raw)["detail"])
                    self.assertEqual(json.loads(raw)["allowed"], ["FortunaSK", "NikeSK", "Tipos", "TipsportSK", "Synottip", "Stake", "MonacoBetSK"])

                # Unknown action -> 404
                self.assertEqual(_call(port, "POST", "/api/pilot/session/FortunaSK/delete", {}, headers=POST_CREDS)[0], 404)

                # 7-book sessions default to logged_out; pair-only enable-live blockers
                st_g, _, raw_g = _call(port, "GET", "/api/pilot/status", headers=GET_CREDS)
                self.assertEqual(st_g, 200, raw_g)
                gd = json.loads(raw_g)
                self.assertEqual(list(gd["sessions"].keys()), ["FortunaSK", "NikeSK", "Tipos", "TipsportSK", "Synottip", "Stake", "MonacoBetSK"])
                self.assertTrue(all(not gd["sessions"][bk]["logged_in"] for bk in gd["sessions"]))
                self.assertIsNone(gd["vnc_active_bookmaker"])

                # Arming live before pair sessions logged in -> 422 precondition_failed
                st, _, raw = _call(port, "POST", "/api/pilot/config", {"live_enabled": True}, headers=POST_CREDS)
                self.assertEqual(st, 422, raw)
                self.assertEqual(json.loads(raw)["error"], "precondition_failed")
                self.assertIn("session_FortunaSK_not_logged_in", json.loads(raw)["reasons"])
                self.assertIn("session_NikeSK_not_logged_in", json.loads(raw)["reasons"])
                self.assertTrue(all(f"session_{bk}_not_logged_in" not in json.loads(raw)["reasons"] for bk in ("Tipos", "TipsportSK", "Synottip", "Stake", "MonacoBetSK")))

                # VNC login-start on FortunaSK
                st, _, raw = _call(port, "POST", "/api/pilot/session/FortunaSK/login-start", {}, headers=POST_CREDS)
                self.assertEqual(st, 200, raw)
                self.assertNotIn(b"SUPER_SECRET_VNC_PASSWORD", raw)
                self.assertNotIn(b"proxypass", raw)
                d = json.loads(raw)
                self.assertEqual(d["vnc"]["vnc_url"], "vnc://127.0.0.1:5999")
                self.assertEqual(d["vnc"]["bind"], "127.0.0.1:5999")
                self.assertEqual(d["session"]["status"], "login_in_progress")
                self.assertEqual(d["status"]["vnc_active_bookmaker"], "FortunaSK")

                # Second bookmaker login-start while FortunaSK VNC active -> 409 collision
                st, _, raw = _call(port, "POST", "/api/pilot/session/NikeSK/login-start", {}, headers=POST_CREDS)
                self.assertEqual(st, 409, raw)
                self.assertEqual(json.loads(raw)["error"], "vnc_session_already_active")
                self.assertEqual(json.loads(raw)["active_bookmaker"], "FortunaSK")

                # VNC also blocks check and logout for its owner.
                st, _, raw = _call(port, "POST", "/api/pilot/session/FortunaSK/check", {}, headers=POST_CREDS)
                self.assertEqual((st, json.loads(raw)["error"]), (409, "vnc_login_active"))

                # Step 1 of "Hotovo / Skontrolovat": login-stop
                st, _, raw = _call(port, "POST", "/api/pilot/session/FortunaSK/login-stop", {}, headers=POST_CREDS)
                self.assertEqual(st, 200, raw)
                self.assertTrue(json.loads(raw)["stopped"])
                self.assertIsNone(json.loads(raw)["status"]["vnc_active_bookmaker"])

                # Step 2 of "Hotovo / Skontrolovat": check (normalizes check-session v1 schema, strips secrets)
                with patch.dict(bridge.check_responses, _adapter_checks(bridge)):
                    st, _, raw = _call(port, "POST", "/api/pilot/session/FortunaSK/check", {}, headers=POST_CREDS)
                self.assertEqual(st, 200, raw)
                self.assertNotIn(b"SECRET-COOKIE-FORTUNA", raw)
                fc = json.loads(raw)["session"]
                self.assertEqual((fc["status"], fc["status_label_sk"], fc["logged_in"]), ("logged_in", "Prihlásený", True))
                self.assertEqual((fc["balance_minor"], fc["balance_eur"], fc["balance_display"]), (12450, "124.50", "124.50 €"))

                # Check NikeSK too
                with patch.dict(bridge.check_responses, _adapter_checks(bridge)):
                    st, _, raw = _call(port, "POST", "/api/pilot/session/NikeSK/check", {}, headers=POST_CREDS)
                self.assertEqual(st, 200, raw)
                self.assertNotIn(b"SECRET-NIKE-TOKEN", raw)
                nc = json.loads(raw)["session"]
                self.assertEqual((nc["balance_minor"], nc["balance_eur"], nc["balance_display"]), (8500, "85.00", "85.00 €"))

                # Now all preconditions met -> arming live SUCCEEDS!
                st, _, raw = _call(port, "POST", "/api/pilot/config", {"mode": "live"}, headers=POST_CREDS)
                self.assertEqual(st, 200, raw)
                ls = json.loads(raw)["status"]
                self.assertEqual((ls["mode"], ls["mode_label_sk"], ls["live_enabled"]), ("live", "AKTÍVNY", True))

                # Logout MUST cleanly wipe cookies, clear last_login_at (P2-1), AND force pilot OFF!
                st, _, raw = _call(port, "POST", "/api/pilot/session/FortunaSK/logout", {}, headers=POST_CREDS)
                self.assertEqual(st, 200, raw)
                lo = json.loads(raw)
                self.assertTrue(lo["cookies_wiped"] and lo["pilot_disabled"])
                self.assertFalse(lo["status"]["live_enabled"])
                self.assertEqual(lo["status"]["mode"], "off")
                self.assertEqual(lo["session"]["status"], "logged_out")
                self.assertIsNone(lo["session"]["last_login_at"])
                self.assertIsNone(lo["session"]["balance_minor"])
                self.assertIsNone(lo["session"]["balance_display"])

                # Logout when profile locked (exit_code=14) -> 409 profile_locked
                bridge.logout_responses["NikeSK"] = {"status": "error", "exit_code": 14, "error": "profile_locked"}
                st, _, raw = _call(port, "POST", "/api/pilot/session/NikeSK/logout", {}, headers=POST_CREDS)
                self.assertEqual((st, json.loads(raw)["error"]), (409, "profile_locked"))

                # Non-loopback VNC bind from rogue helper -> 503 vnc_unsafe_bind
                bridge.vnc_response = {"bind": "0.0.0.0:5999", "port": 5999, "vnc_url": "vnc://0.0.0.0:5999"}
                st, _, raw = _call(port, "POST", "/api/pilot/session/FortunaSK/login-start", {}, headers=POST_CREDS)
                self.assertEqual((st, json.loads(raw)["error"]), (503, "vnc_unsafe_bind"))
                self.assertEqual(_call(port, "POST", "/api/pilot/session/FortunaSK/login-stop", {}, headers=POST_CREDS)[0], 200)

                # Unexpected 2FA/CAPTCHA during check while armed -> needs_attention + auto HALT!
                bridge.vnc_response = {"bind": "127.0.0.1:5999", "port": 5999}
                bridge.check_responses["FortunaSK"] = {"logged_in": True, "status": "logged_in", "balance_eur": "50.00"}
                self.assertEqual(_call(port, "POST", "/api/pilot/session/FortunaSK/check", {}, headers=POST_CREDS)[0], 200)
                self.assertEqual(_call(port, "POST", "/api/pilot/config", {"live_enabled": True}, headers=POST_CREDS)[0], 200)
                bridge.check_responses["NikeSK"] = {
                    "schema": "surebet.phase_b.check_session.v1",
                    "logged_in": False,
                    "status": "CHALLENGE_2FA",
                    "gate_blocked": True,
                    "gate_kind": "CAPTCHA",
                    "reason": "captcha_required",
                }
                st, _, raw = _call(port, "POST", "/api/pilot/session/NikeSK/check", {}, headers=POST_CREDS)
                self.assertEqual(st, 200, raw)
                chk = json.loads(raw)
                self.assertEqual(chk["session"]["status"], "needs_attention")
                self.assertEqual(chk["session"]["status_label_sk"], "Vyžaduje kontrolu")
                self.assertTrue(chk["status"]["halted"])
                self.assertFalse(chk["status"]["live_enabled"])

    def test_attempts_are_classified_filtered_and_strictly_validated(self):
        with _tmp_dir() as tmp:
            root = Path(tmp).resolve()
            os.chmod(root, 0o700)
            _auth, store, _wrapper, _bridge, _audit_dir, routes = self._make_stack(root)
            wf = {"legs": {"NikeSK": {"browser_mode": "warm", "total_prep_ms": 1790, "outcome": "READY", "cookie": "SECRET"}},
                  "leg1_bookmaker": "NikeSK", "leg2_bookmaker": "Tipos"}
            for n, (status, reason) in enumerate((("DRY_RUN_COMPLETE", "dry_run_stop_before_submit"),
                                                  ("ABORTED", "leg1_live_odds_shift_non_positive"))):
                store._conn.execute(
                    "INSERT INTO pilot_attempts(attempt_id, execution_id, mode, status, started_at, bratislava_date, match_name, "
                    "sport, market, leg1_bookmaker, leg2_bookmaker, unverified_pilot_override, anomaly_code, halt_triggered, "
                    "counts_toward_daily_cap, reason, meta_json) VALUES "
                    "(?,?,'DRY_RUN',?,?,'2026-12-16','A - B','soccer','h2h','NikeSK','Tipos',0,'none',0,0,?,?)",
                    (f"20261216-12000{n}_x", f"e{n}", status, 1797424230.0 - 7200 * n, reason, json.dumps({"latency_waterfall": wf})))
            with _running_server(routes) as port:
                st, _, raw = _call(port, "GET", "/api/pilot/attempts", headers=GET_CREDS)
                self.assertEqual(st, 200, raw)
                self.assertNotIn(b"SECRET", raw)
                body = json.loads(raw)
                self.assertEqual([i["outcome"]["category"] for i in body["items"]], ["success", "market"])
                self.assertEqual(body["items"][0]["latency_waterfall"]["legs"]["NikeSK"]["total_prep_ms"], 1790)
                self.assertEqual((body["summary"]["completion_pct"], body["summary"]["technical_reliability_pct"]), (50.0, 100.0))
                for query, ids in (("category=market", 1), ("bookmaker=Tipos", 2), ("bookmaker=Stake", 0), ("hours=1", 1), ("limit=1&offset=1", 1)):
                    st, _, raw = _call(port, "GET", f"/api/pilot/attempts?{query}", headers=GET_CREDS)
                    self.assertEqual((st, len(json.loads(raw)["items"])), (200, ids), query)
                for query in ("category=nope", "bookmaker=nope", "limit=0", "hours=-1", "offset=x", "unknown=1", "limit=1&limit=2"):
                    self.assertEqual(_call(port, "GET", f"/api/pilot/attempts?{query}", headers=GET_CREDS)[0], 400, query)

    def test_audits_timeline_screenshots_path_traversal_and_zero_secret_leak(self):
        for use_pilot_store in (False, True):
            with self.subTest(use_pilot_audit_store=use_pilot_store), _tmp_dir() as tmp:
                root = Path(tmp).resolve()
                os.chmod(root, 0o700)
                _auth, _store, _wrapper, _bridge, audit_dir, routes = self._make_stack(
                    root, env_live="0", use_pilot_audit_store=use_pilot_store
                )
                a1 = _create_sample_audit(
                    audit_dir, "20261216-120000_first", started_at=1765886400.0, mode="DRY_RUN", status="DRY_RUN_COMPLETE", date_sk="2026-12-16"
                )
                _create_sample_audit(
                    audit_dir, "20261216-130000_second", started_at=1765890000.0, mode="LIVE", status="HEDGED", date_sk="2026-12-16"
                )
                # Plant symlink attacks inside audit_dir and attempt_dir
                secret_outside = root / "outside_secret.png"
                secret_outside.write_bytes(VALID_PNG + b"OUTSIDE_SECRET")
                (a1 / "evil_link.png").symlink_to(secret_outside)
                outside_dir = root / "outside_attempt"
                outside_dir.mkdir()
                (outside_dir / "attempt.json").write_text('{"attempt_id":"outside_attempt"}')
                (outside_dir / "0001_leak.png").write_bytes(VALID_PNG)
                (audit_dir / "20261216-140000_symlink").symlink_to(outside_dir)

                logs: list[str] = []
                lh = logging.Handler(logging.DEBUG)
                lh.emit = lambda rec: logs.append(rec.getMessage())
                plog = logging.getLogger("surebet.inspector.pilot")
                plog.addHandler(lh)
                plog.setLevel(logging.DEBUG)
                try:
                    with _running_server(routes) as port:
                        # List audits: newest first, symlink attempt excluded, secrets stripped
                        st, _, raw = _call(port, "GET", "/api/pilot/audits?limit=10&offset=0", headers=GET_CREDS)
                        self.assertEqual(st, 200, raw)
                        self.assertNotIn(b"SHOULD_BE_STRIPPED", raw)
                        self.assertNotIn(b"9.9.9.9", raw)
                        lst = json.loads(raw)
                        self.assertEqual(lst["total"], 2)
                        self.assertEqual([i["attempt_id"] for i in lst["items"]], ["20261216-130000_second", "20261216-120000_first"])

                        # Filters (status, mode uppercase & lowercase per #22 P1-3, date) + invalid query rejection
                        for mode_q, expected_id in (
                            ("LIVE", "20261216-130000_second"),
                            ("live", "20261216-130000_second"),
                            ("DRY_RUN", "20261216-120000_first"),
                            ("dry_run", "20261216-120000_first"),
                        ):
                            st, _, raw = _call(port, "GET", f"/api/pilot/audits?mode={mode_q}&date=2026-12-16", headers=GET_CREDS)
                            self.assertEqual(st, 200, (mode_q, raw))
                            self.assertEqual([i["attempt_id"] for i in json.loads(raw)["items"]], [expected_id])
                        st, _, raw = _call(port, "GET", "/api/pilot/audits?status=HEDGED&mode=live&date=2026-12-16", headers=GET_CREDS)
                        self.assertEqual(st, 200)
                        self.assertEqual([i["attempt_id"] for i in json.loads(raw)["items"]], ["20261216-130000_second"])
                        for bad_qs in (
                            "limit=0",
                            "limit=201",
                            "offset=-1",
                            "status=BOGUS",
                            "mode=BAD",
                            "date=2026-02-30",
                            "limit=1&limit=2",
                            "unknown=1",
                        ):
                            self.assertEqual(_call(port, "GET", f"/api/pilot/audits?{bad_qs}", headers=GET_CREDS)[0], 400, bad_qs)

                        # Audit detail with inline timeline, normalized click_xy, redacted frame_url & zero secrets
                        st, _, raw = _call(port, "GET", "/api/pilot/audits/20261216-120000_first", headers=GET_CREDS)
                        self.assertEqual(st, 200, raw)
                        for forbidden_marker in (
                            b"SECRET_URL_TOK",
                            b"SECRET_BEARER_IN_TEXT",
                            b"MUST_BE_STRIPPED_HDR",
                            b"MUST_BE_STRIPPED_META",
                            b"SHOULD_BE_STRIPPED",
                            KEY.encode(),
                        ):
                            self.assertNotIn(forbidden_marker, raw, forbidden_marker)
                        det = json.loads(raw)
                        self.assertEqual(det["attempt_id"], "20261216-120000_first")
                        self.assertNotIn("evil_link.png", det["screenshots"])
                        self.assertIn("0001_prepare_before.png", det["screenshots"])
                        row = det["timeline"][0]
                        self.assertEqual(row["click_xy"], {"x": 412, "y": 288})
                        self.assertEqual(row["frame_url"], "https://www.ifortuna.sk/stavkovanie/futbal")
                        self.assertEqual(
                            row["marked_screenshot_url"],
                            "/api/pilot/audits/20261216-120000_first/screenshot/0001_prepare_marked.png",
                        )

                        # Valid screenshot fetch -> 200 image/png
                        st, hdrs, raw = _call(
                            port,
                            "GET",
                            "/api/pilot/audits/20261216-120000_first/screenshot/0001_prepare_marked.png",
                            headers=GET_CREDS,
                        )
                        self.assertEqual(st, 200)
                        self.assertEqual(hdrs.get("content-type"), "image/png")
                        self.assertEqual(hdrs.get("cache-control"), "no-store")
                        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
                        self.assertEqual(hdrs.get("referrer-policy"), "no-referrer")
                        self.assertEqual(raw, VALID_PNG)

                        # Path traversal, non-PNG, fake PNG, symlink PNG, symlink attempt -> strictly blocked!
                        traversal_paths = (
                            "/api/pilot/audits/../owner.sha256",
                            "/api/pilot/audits/..%2fowner.sha256",
                            "/api/pilot/audits/20261216-120000_first/screenshot/../attempt.json",
                            "/api/pilot/audits/20261216-120000_first/screenshot/..%2fattempt.json",
                            "/api/pilot/audits/20261216-120000_first/screenshot/0001_prepare_dom.html",
                            "/api/pilot/audits/20261216-120000_first/screenshot/attempt.json",
                            "/api/pilot/audits/20261216-120000_first/screenshot/timeline.jsonl",
                            "/api/pilot/audits/20261216-120000_first/screenshot/a.b.png",
                            "/api/pilot/audits/20261216-120000_first/screenshot/0001_prepare_before.png?token=" + KEY,
                        )
                        for tp in traversal_paths:
                            st, _, raw = _call(port, "GET", tp, headers=GET_CREDS)
                            self.assertEqual(st, 400, (tp, st, raw))
                            self.assertNotIn(b"OUTSIDE_SECRET", raw)
                            self.assertNotIn(b"secret dom", raw)

                        # Symlink PNG, non-PNG header, symlink attempt dir, nonexistent -> 404 (or 400), never 200
                        for blocked in (
                            "/api/pilot/audits/20261216-120000_first/screenshot/evil_link.png",
                            "/api/pilot/audits/20261216-120000_first/screenshot/fake_not_png.png",
                            "/api/pilot/audits/20261216-140000_symlink",
                            "/api/pilot/audits/20261216-140000_symlink/screenshot/0001_leak.png",
                            "/api/pilot/audits/20261216-999999_missing",
                        ):
                            st, _, raw = _call(port, "GET", blocked, headers=GET_CREDS)
                            self.assertIn(st, (400, 404), (blocked, st, raw))
                            self.assertNotIn(b"OUTSIDE_SECRET", raw)

                        # Ensure zero secrets leaked into logs
                        joined_logs = "\n".join(logs)
                        self.assertNotIn(KEY, joined_logs)
                        self.assertNotIn("SECRET", joined_logs)
                finally:
                    plog.removeHandler(lh)

    def test_unix_socket_session_bridge_and_normalizers(self):
        # Unit checks on normalizers
        with self.assertRaises(PilotApiError) as cm:
            normalize_vnc_info({"bind": "127.0.0.1:5901"}, active=True)
        self.assertEqual(cm.exception.code, "vnc_unsafe_bind")
        with self.assertRaises(PilotApiError):
            normalize_vnc_info({"port": 5999, "bind": "127.0.0.1:5998"}, active=True)

        # CLI check-session normalizer fail-closed when permissions_ok=False or active_browser_lock=True
        bad_perm = normalize_check_session_payload(
            "FortunaSK", {"logged_in": True, "status": "logged_in", "permissions_ok": False, "balance_eur": "10.00"}
        )
        self.assertFalse(bad_perm["logged_in"])
        self.assertEqual(bad_perm["status"], "needs_attention")
        self.assertIsNone(bad_perm["balance_minor"])

        locked_out = normalize_logout_payload("FortunaSK", {"status": "already_clean"})
        self.assertEqual(locked_out["status"], "logged_out")
        with self.assertRaises(PilotApiError) as cm2:
            normalize_logout_payload("FortunaSK", {"exit_code": 15, "status": "error"})
        self.assertEqual(cm2.exception.status, 409)
        self.assertEqual(cm2.exception.code, "profile_locked")

        # Real local AF_UNIX broker socket round-trip (100% offline)
        with _tmp_dir() as tmp:
            sock_path = Path(tmp) / "pilot_session.sock"
            received: list[dict] = []
            srv_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv_sock.bind(str(sock_path))
            srv_sock.listen(4)
            srv_sock.settimeout(5.0)

            def _serve_one():
                try:
                    conn, _ = srv_sock.accept()
                    with conn:
                        line = conn.makefile("rb").readline(4096)
                        req = json.loads(line.decode("utf-8"))
                        received.append(req)
                        reply = {
                            "http_status": 200,
                            "bind": "127.0.0.1:5999",
                            "port": 5999,
                            "vnc_url": "vnc://127.0.0.1:5999",
                            "vnc_password": "MUST_NOT_PASS_THROUGH",
                        }
                        conn.sendall(json.dumps(reply).encode("utf-8") + b"\n")
                finally:
                    srv_sock.close()

            t = Thread(target=_serve_one, daemon=True)
            t.start()
            bridge = UnixSocketSessionBridge(sock_path, timeout_sec=5.0)
            out = bridge.login_start("FortunaSK")
            t.join(timeout=5.0)
            self.assertEqual(received, [{"action": "login-start", "bookmaker": "FortunaSK"}])
            self.assertEqual(out["bind"], "127.0.0.1:5999")
            self.assertNotIn("vnc_password", out)

    def test_adversarial_edge_cases_in_flight_truncation_revocation_boot_reset_and_setup(self):
        with _tmp_dir() as tmp:
            root = Path(tmp).resolve()
            os.chmod(root, 0o700)
            auth_file, store, _wrapper, bridge, audit_dir, routes = self._make_stack(root, env_live="1")

            # Verify RouteRegistry.paths() & 1-arg get_handler/post_handler backwards compatibility
            self.assertIn("/api/pilot/*", routes.paths()["GET"])
            self.assertIn("/api/pilot/*", routes.paths()["POST"])
            self.assertIsNotNone(routes.get_handler("/api/pilot/status"))
            self.assertIsNotNone(routes.post_handler("/api/pilot/config"))

            # Build audit with 505 timeline rows -> timeline_truncated=True, len==500
            adir = _create_sample_audit(
                audit_dir,
                "20261216-150000_bigtl",
                started_at=1765895000.0,
                mode="DRY_RUN",
                status="DRY_RUN_COMPLETE",
                date_sk="2026-12-16",
            )
            big_lines = [
                json.dumps(
                    {
                        "step_seq": i,
                        "ts_utc": "2026-12-16T15:00:00Z",
                        "bookmaker": "FortunaSK",
                        "action": "step",
                        "outcome": "ok",
                    }
                )
                for i in range(1, 506)
            ]
            (adir / "timeline.jsonl").write_text("\n".join(big_lines) + "\n", encoding="utf-8")

            with _running_server(routes) as port:
                # >500 timeline rows truncated cleanly
                st, _, raw = _call(port, "GET", "/api/pilot/audits/20261216-150000_bigtl", headers=GET_CREDS)
                self.assertEqual(st, 200, raw)
                det = json.loads(raw)
                self.assertTrue(det["timeline_truncated"])
                self.assertEqual(len(det["timeline"]), 500)

                # Transfer-Encoding & session body caps & non-empty session body
                st, _, _ = _call_raw(
                    port,
                    "POST",
                    "/api/pilot/config",
                    [
                        ("Host", NETLOC),
                        ("Origin", ORIGIN),
                        ("Authorization", f"Bearer {KEY}"),
                        ("Content-Type", "application/json"),
                        ("Transfer-Encoding", "chunked"),
                    ],
                    b'{"dry_run":true}',
                )
                self.assertEqual(st, 400)
                st, _, _ = _call(
                    port,
                    "POST",
                    "/api/pilot/session/FortunaSK/login-start",
                    headers=POST_CREDS,
                    raw=b'{"x":"' + (b"a" * 5000) + b'"}',
                )
                self.assertEqual(st, 413)
                st, _, raw = _call(
                    port,
                    "POST",
                    "/api/pilot/session/FortunaSK/login-start",
                    {"bookmaker": "NikeSK"},
                    headers=POST_CREDS,
                )
                self.assertEqual((st, json.loads(raw)["error"]), (400, "unknown_field"))

                # Empty 0-byte body on emergency-stop works and preserves more severe anomaly halt
                store.latch_halt(code="STORNO_FAILED", reason="Kritické zlyhanie storna")
                st, _, raw = _call(port, "POST", "/api/pilot/emergency-stop", headers=POST_CREDS, raw=b"")
                self.assertEqual(st, 200, raw)
                self.assertEqual(json.loads(raw)["status"]["halted_code"], "STORNO_FAILED")

                # Clear halt, check both sessions, arm LIVE
                self.assertEqual(
                    _call(port, "POST", "/api/pilot/config", {"acknowledge_halt": True}, headers=POST_CREDS)[0], 200
                )
                self.assertEqual(_call(port, "POST", "/api/pilot/session/FortunaSK/check", {}, headers=POST_CREDS)[0], 200)
                self.assertEqual(_call(port, "POST", "/api/pilot/session/NikeSK/check", {}, headers=POST_CREDS)[0], 200)
                self.assertEqual(
                    _call(
                        port,
                        "POST",
                        "/api/pilot/config",
                        {"mode": "live", "max_stake_eur": 12, "allow_unverified_pilot": False},
                        headers=POST_CREDS,
                    )[0],
                    200,
                )

                # A second start cannot claim an existing reservation, even for the same owner.
                st, _, raw = _call(port, "POST", "/api/pilot/session/FortunaSK/login-start", {}, headers=POST_CREDS)
                self.assertEqual(st, 200, raw)
                self.assertFalse(json.loads(raw)["status"]["live_enabled"])
                st2, _, raw2 = _call(port, "POST", "/api/pilot/session/FortunaSK/login-start", {}, headers=POST_CREDS)
                self.assertEqual((st2, json.loads(raw2)["error"]), (409, "vnc_login_active"))
                self.assertEqual(_call(port, "POST", "/api/pilot/session/FortunaSK/login-stop", {}, headers=POST_CREDS)[0], 200)

                # Mid-request key revocation before bridge.logout -> 403, 0 logout calls!
                before_calls = list(bridge.calls)
                orig_force_off = store.force_pilot_off

                def _revoke_during_force_off(reason: str):
                    orig_force_off(reason)
                    _write_auth(auth_file, KEY_ALT)

                store.force_pilot_off = _revoke_during_force_off  # type: ignore[method-assign]
                try:
                    st, _, raw = _call(port, "POST", "/api/pilot/session/FortunaSK/logout", {}, headers=POST_CREDS)
                    self.assertEqual((st, json.loads(raw)), (403, {"error": "forbidden"}))
                    self.assertEqual(bridge.calls, before_calls)
                finally:
                    store.force_pilot_off = orig_force_off  # type: ignore[method-assign]
                    _write_auth(auth_file, KEY)

                # Active in-flight attempt blocks login-start, check, and logout with 409 execution_in_progress
                store.reserve_attempt(
                    attempt_id="20261216-151000_inflight",
                    execution_id="exec-inflight-1",
                    mode="LIVE",
                    started_at=1797424230.0,
                    match_name="A - B",
                    sport="soccer",
                    market="1X2",
                    unverified_pilot_override=False,
                )
                for bk in SESSION_BOOKMAKERS:
                    for action in ("login-start", "check", "logout"):
                        st, _, raw = _call(port, "POST", f"/api/pilot/session/{bk}/{action}", {}, headers=POST_CREDS)
                        code = "access_stop" if bk == "MonacoBetSK" else "execution_in_progress"
                        self.assertEqual((st, json.loads(raw)["error"]), (409, code), (bk, action))
                self.assertEqual(bridge.calls, before_calls)
                store.finalize_attempt(
                    attempt_id="20261216-151000_inflight",
                    status=PilotAttemptStatus.ABORTED,
                    execution_state="ABORTED",
                    finished_at=1797424235.0,
                    counts_toward_daily_cap=False,
                )

            # Boot safety: re-check FortunaSK, arm live, reopen DB with reset_live_on_boot=True -> live_enabled=False, config persisted!
            store.update_session_state(
                "FortunaSK",
                {"status": "logged_in", "logged_in": True, "balance_minor": 12450, "last_checked_at": 1797424230.0},
            )
            store.update_config({"mode": "live"}, env={"PHASE_B_LIVE_EXECUTION": "1"})
            self.assertTrue(store.get_config().live_enabled)
            db_path = store.db_path
            store.close()
            reopened = PilotStore(db_path, reset_live_on_boot=True, env={"PHASE_B_LIVE_EXECUTION": "1"})
            self.addCleanup(reopened.close)
            re_st = reopened.build_status()
            self.assertFalse(re_st["live_enabled"])
            self.assertEqual(re_st["mode"], "off")
            self.assertEqual(re_st["max_stake_eur"], 12)
            self.assertFalse(re_st["allow_unverified_pilot"])

            # Symlink audit_root fails closed (404 on screenshot, empty list on audits)
            sym_audit = root / "sym_audits"
            sym_audit.symlink_to(audit_dir)
            r_sym = RouteRegistry()
            register_pilot_routes(r_sym, reopened, ORIGIN, auth_file, audit_root=sym_audit)
            with _running_server(r_sym) as port2:
                st, _, raw = _call(port2, "GET", "/api/pilot/audits", headers=GET_CREDS)
                self.assertEqual((st, json.loads(raw)["total"]), (200, 0))
                st, _, _ = _call(
                    port2,
                    "GET",
                    "/api/pilot/audits/20261216-150000_bigtl/screenshot/0001_prepare_before.png",
                    headers=GET_CREDS,
                )
                self.assertEqual(st, 404)
                # UnconfiguredSessionBridge fails closed with 503 vnc_helper_unavailable
                st, _, raw = _call(port2, "POST", "/api/pilot/session/FortunaSK/login-start", {}, headers=POST_CREDS)
                self.assertEqual((st, json.loads(raw)["error"]), (503, "vnc_helper_unavailable"))
                self.assertIsNone(reopened.build_status()["vnc_active_bookmaker"])

            # Happy-path _setup_pilot wires real PilotStore + PilotAuditStore into RouteRegistry
            setup_routes = RouteRegistry()
            setup_args = SimpleNamespace(
                pilot_state_db=str(root / "setup_pilot" / "state.sqlite3"),
                pilot_audit_dir=str(audit_dir),
                pilot_session_socket=None,
                bettracker_auth_file=str(auth_file),
                history_dir=str(root),
            )
            setup_store = _setup_pilot(setup_args, setup_routes, ORIGIN, "127.0.0.1", logging.getLogger("test"), True)
            self.assertIsNotNone(setup_store)
            self.addCleanup(setup_store.close)
            with _running_server(setup_routes) as port3:
                self.assertEqual(_call(port3, "GET", "/api/pilot/status", headers={"Host": NETLOC})[0], 403)
                st, _, raw = _call(port3, "GET", "/api/pilot/status", headers=GET_CREDS)
                self.assertEqual(st, 200)
                self.assertEqual(json.loads(raw)["mode"], "off")
                self.assertEqual(json.loads(raw)["recent_audit_count"], 1)


    def test_stale_expired_session_ttl_and_guest_probe_safeguards(self):
        """#17 regression: 22-min idle expiry TTL fails closed on live arming; guest/logout probe halts armed pilot."""
        now_box = [1797424230.0]  # 2026-12-16T12:30:30Z
        with _tmp_dir() as tmp:
            root = Path(tmp).resolve()
            os.chmod(root, 0o700)
            _auth, _store, _wrapper, bridge, _audit_dir, routes = self._make_stack(
                root, env_live="1", clock=lambda: now_box[0]
            )
            with _running_server(routes) as port:
                # Fresh probe checks on both bookmakers -> arming succeeds
                self.assertEqual(_call(port, "POST", "/api/pilot/session/FortunaSK/check", {}, headers=POST_CREDS)[0], 200)
                self.assertEqual(_call(port, "POST", "/api/pilot/session/NikeSK/check", {}, headers=POST_CREDS)[0], 200)
                st, _, raw = _call(port, "GET", "/api/pilot/status", headers=GET_CREDS)
                self.assertEqual(st, 200)
                s0 = json.loads(raw)
                self.assertTrue(s0["can_enable_live"])
                self.assertFalse(s0["sessions"]["FortunaSK"]["session_stale"])
                self.assertFalse(s0["sessions"]["NikeSK"]["session_stale"])

                # Advance clock by 22 minutes (1320s > 900s stale TTL) -> both sessions stale, live arming BLOCKED!
                now_box[0] += 1320.0
                st, _, raw = _call(port, "GET", "/api/pilot/status", headers=GET_CREDS)
                self.assertEqual(st, 200)
                s_stale = json.loads(raw)
                self.assertFalse(s_stale["can_enable_live"])
                self.assertTrue(s_stale["sessions"]["FortunaSK"]["session_stale"])
                self.assertTrue(s_stale["sessions"]["NikeSK"]["session_stale"])
                self.assertIn("session_FortunaSK_stale", s_stale["enable_live_blockers"])
                self.assertIn("session_NikeSK_stale", s_stale["enable_live_blockers"])

                st, _, raw = _call(port, "POST", "/api/pilot/config", {"live_enabled": True}, headers=POST_CREDS)
                self.assertEqual(st, 422, raw)
                err = json.loads(raw)
                self.assertEqual(err["error"], "precondition_failed")
                self.assertIn("session_FortunaSK_stale", err["reasons"])
                self.assertIn("session_NikeSK_stale", err["reasons"])

                # Fresh probe refreshes timestamps -> live arming succeeds
                bridge.check_responses["FortunaSK"]["last_checked_at"] = now_box[0]
                bridge.check_responses["NikeSK"]["checked_at"] = now_box[0]
                self.assertEqual(_call(port, "POST", "/api/pilot/session/FortunaSK/check", {}, headers=POST_CREDS)[0], 200)
                self.assertEqual(_call(port, "POST", "/api/pilot/session/NikeSK/check", {}, headers=POST_CREDS)[0], 200)
                self.assertEqual(_call(port, "POST", "/api/pilot/config", {"mode": "live"}, headers=POST_CREDS)[0], 200)

                # Live probe sees guest marker / idle logout on FortunaSK while armed -> forces pilot OFF + HALTED!
                bridge.check_responses["FortunaSK"] = {
                    "schema": "surebet.phase_b.check_session.v1",
                    "logged_in": False,
                    "status": "guest",
                    "guest_detected": True,
                    "last_checked_at": now_box[0] + 10.0,
                    "reason": "guest_marker:#login-btn",
                }
                st, _, raw = _call(port, "POST", "/api/pilot/session/FortunaSK/check", {}, headers=POST_CREDS)
                self.assertEqual(st, 200, raw)
                res = json.loads(raw)
                self.assertEqual(res["session"]["status"], "logged_out")
                self.assertFalse(res["session"]["logged_in"])
                self.assertIsNone(res["session"]["balance_minor"])
                self.assertTrue(res["status"]["halted"])
                self.assertFalse(res["status"]["live_enabled"])
                self.assertEqual(res["status"]["mode"], "halted")

        # Verify UnixSocketSessionBridge.check sends mode="probe"
        with _tmp_dir() as tmp:
            sock_path = Path(tmp) / "probe.sock"
            seen_reqs: list[dict] = []
            srv_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv_sock.bind(str(sock_path))
            srv_sock.listen(2)
            srv_sock.settimeout(5.0)

            def _serve():
                try:
                    conn, _ = srv_sock.accept()
                    with conn:
                        seen_reqs.append(json.loads(conn.makefile("rb").readline(4096).decode("utf-8")))
                        conn.sendall(b'{"http_status":200,"logged_in":false,"status":"logged_out"}\n')
                finally:
                    srv_sock.close()

            t = Thread(target=_serve, daemon=True)
            t.start()
            br = UnixSocketSessionBridge(sock_path, timeout_sec=5.0)
            br.check("NikeSK")
            t.join(timeout=5.0)
            self.assertEqual(seen_reqs, [{"action": "check", "bookmaker": "NikeSK", "mode": "probe"}])

        # Hardened redaction & huge-exponent balance DoS guard (#18 proactive checks)
        huge_bal = normalize_check_session_payload(
            "FortunaSK",
            {
                "logged_in": True,
                "status": "logged_in",
                "balance_eur": "1e50000",
                "reason": (
                    "err Cookie: sid=abc; auth=MySecretCookieVal99 | "
                    "Authorization: Basic dXNlcjpwYXNz== | "
                    "X-API-Key: superSecretApiKey99 | "
                    "socks5://user:MySocksPass123@1.2.3.4:1080 | "
                    "123456789:AAAAAAAAAAAAAAAAAAAA-"
                ),
            },
        )
        self.assertIsNone(huge_bal["balance_minor"])
        redacted_att = normalize_check_session_payload(
            "FortunaSK",
            {
                "logged_in": False,
                "status": "needs_attention",
                "reason": (
                    "inline Cookie: sid=abc; auth=MySecretCookieVal99\n"
                    "Basic dXNlcjpwYXNz== X-API-Key: superSecretApiKey99 "
                    "socks5://user:MySocksPass123@1.2.3.4:1080 123456789:AAAAAAAAAAAAAAAAAAAA-"
                ),
            },
        )["attention_reason"]
        for leaked in ("MySecretCookieVal99", "dXNlcjpwYXNz==", "superSecretApiKey99", "MySocksPass123", "AAAAAAAAAAAAAAAAAAAA-"):
            self.assertNotIn(leaked, redacted_att or "", (leaked, redacted_att))

        # #22 P1-1 redaction counterexamples (Telegram URL/bot-prefix, raw 64-hex key, socks4/ftp/wss/user-only, cookie= pairs)
        from .pilot_routes import _redact_text

        p1_samples = [
            ("https://api.telegram.org/bot123456789:SecretBotTok9876543210/sendMessage", "SecretBotTok9876543210"),
            ("bot123456789:SecretBotTok9876543210", "SecretBotTok9876543210"),
            (f"raw key {KEY} leaked", KEY),
            ("socks4://u:SecretSocks4@1.2.3.4:1080", "SecretSocks4"),
            ("socks4a://u:SecretSocks4a@1.2.3.4:1080", "SecretSocks4a"),
            ("ftp://u:SecretFtp@1.2.3.4/path", "SecretFtp"),
            ("wss://u:SecretWss@example.com/ws", "SecretWss"),
            ("http://OnlyUserSecretTok@example.com/api", "OnlyUserSecretTok"),
            ("cookie=sid=abc; auth=MySecretCookieVal; theme=1", "MySecretCookieVal"),
        ]
        for raw_txt, secret_part in p1_samples:
            cleaned = _redact_text(raw_txt)
            self.assertNotIn(secret_part, cleaned, (raw_txt, cleaned))

        # #22 P1-2 fail-closed check-session counterexamples (profile_exists=False, healthy=False)
        no_profile = normalize_check_session_payload(
            "FortunaSK", {"profile_exists": False, "logged_in": True, "status": "logged_in", "balance_eur": "50.00"}
        )
        self.assertFalse(no_profile["logged_in"])
        self.assertEqual((no_profile["status"], no_profile["attention_reason"]), ("needs_attention", "profile_missing"))
        self.assertIsNone(no_profile["balance_minor"])

        unhealthy = normalize_check_session_payload(
            "NikeSK", {"healthy": False, "logged_in": True, "balance_eur": "50.00"}
        )
        self.assertFalse(unhealthy["logged_in"])
        self.assertEqual(unhealthy["status"], "needs_attention")
        self.assertIsNone(unhealthy["balance_minor"])

        # #29 cross-branch sync: Python 3.11+ (str, Enum) coercion, vnc_bind/ssh_tunnel aliases, ISO-8601 timestamps
        from enum import Enum as _Enum
        from .pilot_routes import _normalize_attempt_summary

        class _FakeHealthStatus(str, _Enum):
            HEALTHY = "HEALTHY"
            CHALLENGE_2FA = "CHALLENGE_2FA"

        enum_ok = normalize_check_session_payload(
            "FortunaSK",
            {
                **_adapter_health("FortunaSK", 1500),
                "status": _FakeHealthStatus.HEALTHY,
                "last_checked_at": "2026-12-16T12:30:00Z",
            },
            now_ts=1797424230.0,
        )
        self.assertTrue(enum_ok["logged_in"])
        self.assertEqual(enum_ok["status"], "logged_in")
        self.assertEqual(enum_ok["balance_minor"], 1500)
        self.assertEqual(enum_ok["last_checked_at"], 1797424200.0)

        enum_2fa = normalize_check_session_payload(
            "NikeSK", {"logged_in": False, "status": _FakeHealthStatus.CHALLENGE_2FA}
        )
        self.assertEqual(enum_2fa["status"], "needs_attention")

        vnc_alias = normalize_vnc_info(
            {
                "vnc_bind": "127.0.0.1:5999",
                "ssh_tunnel": "ssh -L 5999:127.0.0.1:5999 proxmox2",
                "started_at": "2026-12-16T12:30:00Z",
            },
            active=True,
        )
        self.assertEqual(vnc_alias["vnc_url"], "vnc://127.0.0.1:5999")
        self.assertEqual(vnc_alias["ssh_tunnel_cmd"], "ssh -L 5999:127.0.0.1:5999 proxmox2")
        self.assertEqual(vnc_alias["started_at"], 1797424200.0)

        iso_summary = _normalize_attempt_summary(
            "20261216-123000_iso01",
            {"started_at": "2026-12-16T12:30:00Z", "finished_at": "2026-12-16T12:30:05Z"},
        )
        self.assertEqual(iso_summary["started_at"], 1797424200.0)
        self.assertEqual(iso_summary["finished_at"], 1797424205.0)

        # #32 P1-7 locked AG-ADAPTERS-FN CLI JSON checks
        cli_both_ts = normalize_check_session_payload(
            "FortunaSK",
            {
                "logged_in": True,
                "status": "logged_in",
                "checked_at": 1797424211.5,
                "last_checked_at": "2026-12-16T12:30:11Z",
                "balance_eur": "42.00",
            },
            now_ts=1797424230.0,
        )
        self.assertEqual(cli_both_ts["last_checked_at"], 1797424211.5)
        mismatched = normalize_check_session_payload(
            "FortunaSK", {"logged_in": True, "status": "logged_in", "checked_at": 1797424211.5,
                          "last_checked_at": "2026-12-16T12:30:00Z"}, now_ts=1797424230.0)
        self.assertEqual((mismatched["status"], mismatched["last_checked_at"]), ("needs_attention", None))
        self.assertFalse(mismatched["logged_in"])

        cli_guest = normalize_check_session_payload(
            "FortunaSK",
            {"logged_in": True, "guest_detected": True, "balance_eur": "42.00"},
        )
        self.assertEqual((cli_guest["status"], cli_guest["logged_in"], cli_guest["balance_minor"]), ("needs_attention", False, None))

        cli_lock = normalize_check_session_payload(
            "NikeSK",
            {"logged_in": True, "vnc_login_active": False, "active_browser_lock": True, "balance_eur": "42.00"},
        )
        self.assertEqual(cli_lock["status"], "needs_attention")
        self.assertEqual(cli_lock["attention_reason"], "active_browser_lock")
        self.assertFalse(cli_lock["logged_in"])
        self.assertIsNone(cli_lock["balance_minor"])

        with self.assertRaises(PilotApiError) as cm_l14:
            normalize_logout_payload(
                "FortunaSK",
                {"ok": False, "exit_code": 14, "error_code": 14, "error": "profile_locked", "detail": "Chromium lock held"},
            )
        self.assertEqual((cm_l14.exception.status, cm_l14.exception.code), (409, "profile_locked"))
        self.assertIn("Chromium lock held", cm_l14.exception.detail or "")

        with self.assertRaises(PilotApiError) as cm_l15:
            normalize_logout_payload(
                "NikeSK",
                {"ok": False, "error_code": 15, "detail": "VNC session active"},
            )
        self.assertEqual((cm_l15.exception.status, cm_l15.exception.code), (409, "profile_locked"))

        # #22 P2-2 log hygiene: untrusted GET path segments are never logged verbatim
        with _tmp_dir() as tmp:
            root = Path(tmp).resolve()
            os.chmod(root, 0o700)
            auth_file = root / "owner.sha256"
            _write_auth(auth_file)
            boom_svc = SimpleNamespace(get_status=lambda: (_ for _ in ()).throw(RuntimeError("boom")))
            r_log = RouteRegistry()
            register_pilot_routes(r_log, boom_svc, ORIGIN, auth_file)
            captured: list[str] = []
            lh = logging.Handler(logging.DEBUG)
            lh.emit = lambda rec: captured.append(rec.getMessage())
            plog = logging.getLogger("surebet.inspector.pilot")
            plog.addHandler(lh)
            try:
                with _running_server(r_log) as port:
                    st, _, _ = _call(port, "GET", "/api/pilot/status", headers=GET_CREDS)
                    self.assertEqual(st, 503)
                    st2, _, _ = _call(port, "GET", "/api/pilot/UNTRUSTED_SEG_999", headers=GET_CREDS)
                    self.assertEqual(st2, 404)
            finally:
                plog.removeHandler(lh)
            self.assertNotIn("UNTRUSTED_SEG_999", "\n".join(captured))

    def test_p1_7_non_default_vnc_metadata_persists_and_clears(self):
        """AG-REVIEW P1-7: non-default VNC port/idle_timeout/ssh_tunnel_cmd must persist across status & clear on stop/logout."""
        with _tmp_dir() as tmp:
            root = Path(tmp).resolve()
            os.chmod(root, 0o700)
            _auth, _store, _wrapper, bridge, _audit_dir, routes = self._make_stack(root, env_live="1")
            bridge.vnc_response = {
                "bind": "127.0.0.1:5998",
                "port": 5998,
                "vnc_url": "vnc://127.0.0.1:5998",
                "ssh_tunnel_cmd": "ssh -N -L 5998:127.0.0.1:5998 admin@proxmox2",
                "idle_timeout_sec": 180,
            }
            with _running_server(routes) as port:
                st, _, raw = _call(port, "POST", "/api/pilot/session/FortunaSK/login-start", {}, headers=POST_CREDS)
                self.assertEqual(st, 200, raw)
                d = json.loads(raw)
                for vnc_obj in (
                    d["vnc"],
                    d["session"]["vnc"],
                    d["status"]["sessions"]["FortunaSK"]["vnc"],
                ):
                    self.assertTrue(vnc_obj["active"])
                    self.assertEqual(vnc_obj["port"], 5998)
                    self.assertEqual(vnc_obj["bind"], "127.0.0.1:5998")
                    self.assertEqual(vnc_obj["vnc_url"], "vnc://127.0.0.1:5998")
                    self.assertEqual(vnc_obj["idle_timeout_sec"], 180)
                    self.assertEqual(vnc_obj["ssh_tunnel_cmd"], "ssh -N -L 5998:127.0.0.1:5998 admin@proxmox2")

                # Subsequent GET /api/pilot/status must NOT revert to hardcoded 5999 / 300
                st2, _, raw2 = _call(port, "GET", "/api/pilot/status", headers=GET_CREDS)
                self.assertEqual(st2, 200, raw2)
                fv = json.loads(raw2)["sessions"]["FortunaSK"]["vnc"]
                self.assertTrue(fv["active"])
                self.assertEqual(fv["port"], 5998)
                self.assertEqual(fv["idle_timeout_sec"], 180)
                self.assertEqual(fv["ssh_tunnel_cmd"], "ssh -N -L 5998:127.0.0.1:5998 admin@proxmox2")

                # login-stop clears active VNC metadata back to inactive defaults
                st3, _, raw3 = _call(port, "POST", "/api/pilot/session/FortunaSK/login-stop", {}, headers=POST_CREDS)
                self.assertEqual(st3, 200, raw3)
                stopped_vnc = json.loads(raw3)["session"]["vnc"]
                self.assertFalse(stopped_vnc["active"])
                self.assertIsNone(stopped_vnc["vnc_url"])
                self.assertIsNone(stopped_vnc["ssh_tunnel_cmd"])
                self.assertIsNone(stopped_vnc["started_at"])

                st4, _, raw4 = _call(port, "GET", "/api/pilot/status", headers=GET_CREDS)
                self.assertEqual(st4, 200)
                self.assertFalse(json.loads(raw4)["sessions"]["FortunaSK"]["vnc"]["active"])
                self.assertIsNone(json.loads(raw4)["sessions"]["FortunaSK"]["vnc"]["ssh_tunnel_cmd"])

                # Even the owner has to stop VNC before logout.
                bridge.vnc_response = {
                    "bind": "127.0.0.1:5997",
                    "port": 5997,
                    "vnc_url": "vnc://127.0.0.1:5997",
                    "idle_timeout_sec": 240,
                }
                self.assertEqual(
                    _call(port, "POST", "/api/pilot/session/NikeSK/login-start", {}, headers=POST_CREDS)[0], 200
                )
                rejected, _, err = _call(port, "POST", "/api/pilot/session/NikeSK/logout", {}, headers=POST_CREDS)
                self.assertEqual((rejected, json.loads(err)["error"]), (409, "vnc_login_active"))
                self.assertEqual(bridge.calls[-1], ("login-start", "NikeSK"))
                self.assertEqual(_call(port, "POST", "/api/pilot/session/NikeSK/login-stop", {}, headers=POST_CREDS)[0], 200)
                st5, _, raw5 = _call(port, "POST", "/api/pilot/session/NikeSK/logout", {}, headers=POST_CREDS)
                self.assertEqual(st5, 200, raw5)
                nv = json.loads(raw5)["session"]["vnc"]
                self.assertFalse(nv["active"])
                self.assertIsNone(nv["vnc_url"])
                self.assertIsNone(nv["ssh_tunnel_cmd"])

    def test_p1_8a_emergency_stop_telegram_notifier_and_no_duplicate_with_engine(self):
        """AG-REVIEW P1-8(a): emergency-stop & armed session drop notify Telegram on PilotStore, zero duplicates with PilotEngine."""
        with _tmp_dir() as tmp:
            root = Path(tmp).resolve()
            os.chmod(root, 0o700)
            auth_file = root / "owner.sha256"
            _write_auth(auth_file)
            eff_clock = lambda: 1797424230.0
            store = PilotStore(
                root / "p18a" / "pilot.sqlite3",
                reset_live_on_boot=True,
                env={"PHASE_B_LIVE_EXECUTION": "1"},
                clock=eff_clock,
            )
            self.addCleanup(store.close)
            bridge = _FakeSessionBridge(eff_clock)
            alerts: list[dict] = []

            class _MockTelegram:
                enabled = True

                def notify_anomaly_stop(self, anomaly_kind: str, reason: str, **kwargs):
                    alerts.append({"anomaly_kind": anomaly_kind, "reason": reason, **kwargs})
                    return {"ok": True}

            mock_tg = _MockTelegram()
            routes = RouteRegistry()
            register_pilot_routes(
                routes,
                store,
                ORIGIN,
                auth_file,
                session_bridge=bridge,
                telegram_notifier=mock_tg,
                clock=eff_clock,
            )
            with _running_server(routes) as port:
                # 1) Emergency stop directly against PilotStore -> fires notify_anomaly_stop ONCE
                st, _, raw = _call(
                    port, "POST", "/api/pilot/emergency-stop", {"reason": "Ručný STOP test"}, headers=POST_CREDS
                )
                self.assertEqual(st, 200, raw)
                self.assertEqual(len(alerts), 1)
                self.assertEqual(alerts[0]["anomaly_kind"], "OPERATOR_EMERGENCY_STOP")
                self.assertIn("Ručný STOP test", alerts[0]["reason"])

                # 2) Clear halt, arm LIVE, then session probe sees logout -> fires LOGGED_OUT ONCE
                self.assertEqual(
                    _call(port, "POST", "/api/pilot/config", {"acknowledge_halt": True}, headers=POST_CREDS)[0], 200
                )
                self.assertEqual(_call(port, "POST", "/api/pilot/session/FortunaSK/check", {}, headers=POST_CREDS)[0], 200)
                self.assertEqual(_call(port, "POST", "/api/pilot/session/NikeSK/check", {}, headers=POST_CREDS)[0], 200)
                self.assertEqual(_call(port, "POST", "/api/pilot/config", {"mode": "live"}, headers=POST_CREDS)[0], 200)
                bridge.check_responses["FortunaSK"] = {
                    "logged_in": False,
                    "status": "logged_out",
                    "guest_detected": True,
                    "reason": "idle_logout",
                }
                st2, _, raw2 = _call(port, "POST", "/api/pilot/session/FortunaSK/check", {}, headers=POST_CREDS)
                self.assertEqual(st2, 200, raw2)
                self.assertEqual(len(alerts), 2)
                self.assertEqual(alerts[1]["anomaly_kind"], "LOGGED_OUT")
                self.assertEqual(alerts[1]["bookmaker"], "FortunaSK")

            # 3) Raising telegram_notifier must NEVER break emergency-stop HTTP 200
            class _BoomTelegram:
                enabled = True

                def notify_anomaly_stop(self, *args, **kwargs):
                    raise RuntimeError("telegram transport failure")

            routes_boom = RouteRegistry()
            register_pilot_routes(
                routes_boom, store, ORIGIN, auth_file, telegram_notifier=_BoomTelegram(), clock=eff_clock
            )
            with _running_server(routes_boom) as port_b:
                st_b, _, raw_b = _call(port_b, "POST", "/api/pilot/emergency-stop", {}, headers=POST_CREDS)
                self.assertEqual(st_b, 200, raw_b)
                self.assertTrue(json.loads(raw_b)["halted"])

            # 4) Engine-style service that owns `.telegram` & `.emergency_stop` -> ZERO duplicate sends!
            engine_alerts: list[dict] = []

            class _EngineTg:
                enabled = True

                def notify_anomaly_stop(self, anomaly_kind: str, reason: str, **kwargs):
                    engine_alerts.append({"anomaly_kind": anomaly_kind, "reason": reason, **kwargs})
                    return {"ok": True}

            shared_tg = _EngineTg()

            class _FakeEngineService:
                def __init__(self, st_obj, tg_obj):
                    self._store = st_obj
                    self.telegram = tg_obj

                def get_status(self):
                    return self._store.build_status()

                def emergency_stop(self, reason=None, *, authorize=None):
                    out = self._store.latch_halt(
                        code="OPERATOR_EMERGENCY_STOP",
                        reason=reason or "engine_stop",
                        preserve_existing_if_more_severe=True,
                        authorize=authorize,
                    )
                    self.telegram.notify_anomaly_stop("OPERATOR_EMERGENCY_STOP", reason or "engine_stop")
                    return out

            routes_eng = RouteRegistry()
            register_pilot_routes(
                routes_eng,
                _FakeEngineService(store, shared_tg),
                ORIGIN,
                auth_file,
                telegram_notifier=shared_tg,
                clock=eff_clock,
            )
            with _running_server(routes_eng) as port_e:
                st_e, _, raw_e = _call(
                    port_e, "POST", "/api/pilot/emergency-stop", {"reason": "no_dup"}, headers=POST_CREDS
                )
                self.assertEqual(st_e, 200, raw_e)
                self.assertEqual(len(engine_alerts), 1)

            # 5) _setup_pilot wires PilotTelegramNotifier.from_env() cleanly when enabled
            setup_alerts: list[dict] = []

            class _EnvMockTg:
                enabled = True

                def notify_anomaly_stop(self, anomaly_kind: str, reason: str, **kwargs):
                    setup_alerts.append({"anomaly_kind": anomaly_kind, "reason": reason, **kwargs})
                    return {"ok": True}

            setup_routes = RouteRegistry()
            setup_args = SimpleNamespace(
                pilot_state_db=str(root / "setup_tg" / "state.sqlite3"),
                pilot_audit_dir=str(root / "setup_tg_audits"),
                pilot_session_socket=None,
                pilot_audit_socket=None,
                bettracker_auth_file=str(auth_file),
                history_dir=str(root),
            )
            with patch(
                "surebet.execution.pilot_telegram.PilotTelegramNotifier.from_env",
                return_value=_EnvMockTg(),
            ):
                setup_store = _setup_pilot(
                    setup_args, setup_routes, ORIGIN, "127.0.0.1", logging.getLogger("test"), True
                )
            self.assertIsNotNone(setup_store)
            self.addCleanup(setup_store.close)
            with _running_server(setup_routes) as port_s:
                st_s, _, _ = _call(
                    port_s, "POST", "/api/pilot/emergency-stop", {"reason": "from_setup"}, headers=POST_CREDS
                )
                self.assertEqual(st_s, 200)
                self.assertEqual(len(setup_alerts), 1)
                self.assertEqual(setup_alerts[0]["anomaly_kind"], "OPERATOR_EMERGENCY_STOP")

    def test_p1_8b_unix_socket_audit_reader_and_setup_cli_flag(self):
        """AG-REVIEW P1-8(b): UnixSocketAuditReader enforces regex, secret stripping, PNG magic & size over AF_UNIX."""
        with _tmp_dir() as tmp:
            root = Path(tmp).resolve()
            os.chmod(root, 0o700)
            auth_file = root / "owner.sha256"
            _write_auth(auth_file)
            sock_path = root / "pilot_audit.sock"
            seen_reqs: list[dict] = []
            stop_flag = [False]

            srv_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv_sock.bind(str(sock_path))
            srv_sock.listen(16)
            srv_sock.settimeout(0.2)

            def _serve_audit_broker():
                try:
                    while not stop_flag[0]:
                        try:
                            conn, _ = srv_sock.accept()
                        except socket.timeout:
                            continue
                        except OSError:
                            break
                        with conn:
                            line = conn.makefile("rb").readline(16384)
                            if not line:
                                continue
                            req = json.loads(line.decode("utf-8"))
                            seen_reqs.append(req)
                            act = req.get("action")
                            if act == "count_attempts":
                                rep = {"ok": True, "total": 1}
                            elif act == "list_attempts":
                                rep = {
                                    "ok": True,
                                    "total": 1,
                                    "items": [
                                        {
                                            "attempt_id": "20261216-160000_ipc01",
                                            "started_at": 1797424200.0,
                                            "mode": "DRY_RUN",
                                            "status": "DRY_RUN_COMPLETE",
                                            "date_bratislava": "2026-12-16",
                                            "password": "IPC_SECRET_PASSWORD_STRIP",
                                        },
                                        {
                                            "attempt_id": "../evil_attempt_id",
                                            "mode": "DRY_RUN",
                                            "status": "DRY_RUN_COMPLETE",
                                        },
                                    ],
                                }
                            elif act == "read_attempt":
                                if req.get("attempt_id") == "20261216-160000_ipc01":
                                    rep = {
                                        "ok": True,
                                        "summary": {
                                            "attempt_id": "20261216-160000_ipc01",
                                            "started_at": 1797424200.0,
                                            "mode": "DRY_RUN",
                                            "status": "DRY_RUN_COMPLETE",
                                            "cookies": "IPC_SECRET_COOKIE_STRIP",
                                        },
                                        "screenshots": ["0001_step_before.png", "../evil.png", "bad.html"],
                                        "timeline": [
                                            {
                                                "step_seq": 1,
                                                "ts_utc": "2026-12-16T12:30:01Z",
                                                "bookmaker": "FortunaSK",
                                                "action": "prepare_leg",
                                                "frame_url": "https://www.ifortuna.sk/p?token=IPC_URL_SECRET",
                                                "stake_cents": 700,
                                                "stake_eur": 7,
                                                "authorization": "Bearer IPC_AUTH_SECRET",
                                            }
                                        ],
                                    }
                                else:
                                    rep = {"ok": False, "http_status": 404, "error": "not_found"}
                            elif act == "read_screenshot":
                                fn = req.get("filename")
                                if req.get("attempt_id") == "20261216-160000_ipc01" and fn == "0001_step_before.png":
                                    rep = {
                                        "ok": True,
                                        "png_base64": base64.b64encode(VALID_PNG).decode("ascii"),
                                    }
                                elif fn == "0002_fake.png":
                                    rep = {
                                        "ok": True,
                                        "png_base64": base64.b64encode(b"NOT_A_PNG_AT_ALL").decode("ascii"),
                                    }
                                elif fn == "0003_badb64.png":
                                    rep = {"ok": True, "png_base64": "!!!not-valid-base64!!!"}
                                else:
                                    rep = {"ok": False, "http_status": 404, "error": "not_found"}
                            else:
                                rep = {"ok": False, "http_status": 400, "error": "invalid_request"}
                            conn.sendall(json.dumps(rep).encode("utf-8") + b"\n")
                finally:
                    srv_sock.close()

            t = Thread(target=_serve_audit_broker, daemon=True)
            t.start()
            try:
                # 1) Direct client-side traversal rejection BEFORE any IPC send
                reader = UnixSocketAuditReader(sock_path, timeout_sec=5.0)
                with self.assertRaises(PilotApiError):
                    reader.read_attempt("../etc")
                with self.assertRaises(PilotApiError):
                    reader.read_screenshot_bytes("20261216-160000_ipc01", "../secret.png")
                with self.assertRaises(PilotApiError):
                    reader.read_screenshot_bytes("20261216-160000_ipc01", "dom.html")
                self.assertEqual(seen_reqs, [])

                # 2) _setup_pilot with --pilot-audit-socket wires UnixSocketAuditReader end-to-end
                setup_routes = RouteRegistry()
                setup_args = SimpleNamespace(
                    pilot_state_db=str(root / "ipc_pilot" / "state.sqlite3"),
                    pilot_audit_dir=str(root / "unreadable_never_used"),
                    pilot_session_socket=None,
                    pilot_audit_socket=str(sock_path),
                    bettracker_auth_file=str(auth_file),
                    history_dir=str(root),
                )
                setup_store = _setup_pilot(
                    setup_args, setup_routes, ORIGIN, "127.0.0.1", logging.getLogger("test"), True
                )
                self.assertIsNotNone(setup_store)
                self.addCleanup(setup_store.close)

                with _running_server(setup_routes) as port:
                    # status pulls recent_audit_count via count_attempts IPC
                    st, _, raw = _call(port, "GET", "/api/pilot/status", headers=GET_CREDS)
                    self.assertEqual(st, 200, raw)
                    self.assertEqual(json.loads(raw)["recent_audit_count"], 1)

                    # list_attempts strips secrets and drops invalid attempt_id rows
                    st, _, raw = _call(port, "GET", "/api/pilot/audits", headers=GET_CREDS)
                    self.assertEqual(st, 200, raw)
                    self.assertNotIn(b"IPC_SECRET_PASSWORD_STRIP", raw)
                    lst = json.loads(raw)
                    self.assertEqual([it["attempt_id"] for it in lst["items"]], ["20261216-160000_ipc01"])

                    # read_attempt strips secrets, filters non-PNG/traversal screenshots, preserves stake_cents
                    st, _, raw = _call(port, "GET", "/api/pilot/audits/20261216-160000_ipc01", headers=GET_CREDS)
                    self.assertEqual(st, 200, raw)
                    for sec in (b"IPC_SECRET_COOKIE_STRIP", b"IPC_URL_SECRET", b"IPC_AUTH_SECRET"):
                        self.assertNotIn(sec, raw, sec)
                    det = json.loads(raw)
                    self.assertEqual(det["screenshots"], ["0001_step_before.png"])
                    self.assertEqual(det["timeline"][0]["stake_cents"], 700)
                    self.assertEqual(det["timeline"][0]["frame_url"], "https://www.ifortuna.sk/p")

                    # Valid PNG screenshot returns exact bytes
                    st, hdrs, raw = _call(
                        port,
                        "GET",
                        "/api/pilot/audits/20261216-160000_ipc01/screenshot/0001_step_before.png",
                        headers=GET_CREDS,
                    )
                    self.assertEqual((st, hdrs.get("content-type"), raw), (200, "image/png", VALID_PNG))

                    # Fake PNG header, invalid base64, missing attempt -> 404
                    self.assertEqual(
                        _call(
                            port,
                            "GET",
                            "/api/pilot/audits/20261216-160000_ipc01/screenshot/0002_fake.png",
                            headers=GET_CREDS,
                        )[0],
                        404,
                    )
                    self.assertEqual(
                        _call(
                            port,
                            "GET",
                            "/api/pilot/audits/20261216-160000_ipc01/screenshot/0003_badb64.png",
                            headers=GET_CREDS,
                        )[0],
                        404,
                    )
                    self.assertEqual(
                        _call(port, "GET", "/api/pilot/audits/20261216-999999_missing", headers=GET_CREDS)[0], 404
                    )

                # Explicit --pilot-audit-socket without BetTracker auth fails closed with ValueError
                with self.assertRaises(ValueError):
                    _setup_pilot(
                        SimpleNamespace(
                            pilot_state_db=None,
                            pilot_audit_dir=None,
                            pilot_session_socket=None,
                            pilot_audit_socket=str(sock_path),
                            bettracker_auth_file=None,
                            history_dir=str(root),
                        ),
                        RouteRegistry(),
                        ORIGIN,
                        "127.0.0.1",
                        logging.getLogger("test"),
                        False,
                    )
            finally:
                stop_flag[0] = True
                t.join(timeout=5.0)

    def test_p2_round2_hardening_ssh_guest_timeout_stake_cents_urlsplit_content_length(self):
        """AG-REVIEW P2s: SSH regex, guest vs gate_kind precedence, 45s timeout, uppercase halted_code, stake_cents, urlsplit & Content-Length."""
        # P2-a: _SAFE_SSH_CMD_RE rejects mismatched ports, tabs, newlines, leading '-' option injection, multi-'@'
        for bad_ssh in (
            "ssh -N -L 5998:127.0.0.1:5999 proxmox2",
            "ssh -N -L 5999:127.0.0.1:5999 -oProxyCommand=id",
            "ssh -N -L 5999:127.0.0.1:5999 user@-evil",
            "ssh -N -L 5999:127.0.0.1:5999\tproxmox2",
            "ssh -N -L 5999:127.0.0.1:5999 proxmox2\n",
            "ssh -N -L 5999:127.0.0.1:5999 a@b@c",
        ):
            v = normalize_vnc_info({"port": 5999, "ssh_tunnel_cmd": bad_ssh}, active=True)
            self.assertEqual(
                v["ssh_tunnel_cmd"],
                "ssh -N -L 127.0.0.1:5999:127.0.0.1:5999 proxmox2",
                bad_ssh,
            )
        good_v = normalize_vnc_info(
            {"port": 5998, "ssh_tunnel_cmd": "ssh -N -L 127.0.0.1:5998:127.0.0.1:5998 ops@proxmox2"},
            active=True,
        )
        self.assertEqual(good_v["ssh_tunnel_cmd"], "ssh -N -L 127.0.0.1:5998:127.0.0.1:5998 ops@proxmox2")

        # P2-b: guest_detected / logged_out / login_required takes precedence over generic gate_kind/gate_blocked
        guest_login_gate = normalize_check_session_payload(
            "FortunaSK",
            {
                "logged_in": False,
                "status": "logged_out",
                "guest_detected": True,
                "gate_blocked": True,
                "gate_kind": "login_required",
            },
        )
        self.assertEqual(guest_login_gate["status"], "needs_attention")
        self.assertTrue(guest_login_gate["needs_attention"])

        # Real captcha/WAF gate still yields needs_attention
        captcha_gate = normalize_check_session_payload(
            "NikeSK",
            {
                "logged_in": False,
                "guest_detected": True,
                "gate_blocked": True,
                "gate_kind": "captcha",
            },
        )
        self.assertEqual(captcha_gate["status"], "needs_attention")
        self.assertTrue(captcha_gate["needs_attention"])

        # P2-c: UnixSocketSessionBridge default timeout is 45.0s; halted_code normalized uppercase
        self.assertEqual(UnixSocketSessionBridge("/tmp/nonexistent.sock")._timeout, 45.0)
        norm_st = _normalize_status_response(
            {"halted": True, "halted_code": "operator_emergency_stop", "halted_reason": "test"},
            now_ts=1797424230.0,
        )
        self.assertEqual(norm_st["halted_code"], "OPERATOR_EMERGENCY_STOP")

        # P2-d: _normalize_timeline_row preserves exact stake_cents (whole & fractional; rejects bool/neg)
        row_whole = _normalize_timeline_row("20261216-120000_t1", {"stake_cents": 700, "action": "submit"}, 1)
        self.assertEqual((row_whole["stake_cents"], row_whole["stake_eur"]), (700, 7))
        row_frac = _normalize_timeline_row(
            "20261216-120000_t1", {"stake_cents": 750, "stake_eur": "7.50", "action": "submit"}, 2
        )
        self.assertEqual((row_frac["stake_cents"], row_frac["stake_eur"]), (750, "7.50"))
        row_bad = _normalize_timeline_row("20261216-120000_t1", {"stake_cents": True, "action": "submit"}, 3)
        self.assertIsNone(row_bad["stake_cents"])

        # P2-e: server.py urlsplit rejects ';params' smuggling & malformed/duplicate Content-Length returns 400 (and 403 unauth)
        with _tmp_dir() as tmp:
            root = Path(tmp).resolve()
            os.chmod(root, 0o700)
            _auth, _store, _wrapper, _bridge, _audit_dir, routes = self._make_stack(root, env_live="0")
            with _running_server(routes) as port:
                # ';params' path smuggling must NOT match /api/pilot/status
                st_smug, _, _ = _call(port, "GET", "/api/pilot/status;foo=bar", headers=GET_CREDS)
                self.assertEqual(st_smug, 404)

                # Malformed & duplicate Content-Length on authenticated POST -> 400
                for cl_pairs in (
                    [("Content-Length", "1_000")],
                    [("Content-Length", "-5")],
                    [("Content-Length", "notanint")],
                    [("Content-Length", "2"), ("Content-Length", "2")],
                ):
                    st_cl, _, _ = _call_raw(
                        port,
                        "POST",
                        "/api/pilot/config",
                        [
                            ("Host", NETLOC),
                            ("Origin", ORIGIN),
                            ("Authorization", f"Bearer {KEY}"),
                            ("Content-Type", "application/json"),
                            *cl_pairs,
                        ],
                        b"{}",
                    )
                    self.assertEqual(st_cl, 400, cl_pairs)

                # Unauthenticated POST with malformed Content-Length still fails closed with 403 (auth-before-parse!)
                st_unauth, _, raw_unauth = _call_raw(
                    port,
                    "POST",
                    "/api/pilot/config",
                    [
                        ("Host", NETLOC),
                        ("Origin", ORIGIN),
                        ("Content-Type", "application/json"),
                        ("Content-Length", "1_000"),
                    ],
                    b"{}",
                )
                self.assertEqual((st_unauth, json.loads(raw_unauth)), (403, {"error": "forbidden"}))

    def test_r22_session_keepalive_config_and_endpoint_contract(self):
        """R22 Fix #2: verify status schema, config toggles, POST /api/pilot/sessions/keepalive auth & relogin."""
        t_now = [1797440000.0]

        class _R22Bridge(_FakeSessionBridge):
            def __init__(self) -> None:
                super().__init__(clock=lambda: t_now[0])
                self.ka_map = {
                    "FortunaSK": {"ok": True, "bookmaker": "FortunaSK", "status": "logged_in", "logged_in": True, "currency": "EUR", "checked_at": t_now[0], "balance_minor": 6420},
                    "NikeSK": {"ok": True, "bookmaker": "NikeSK", "status": "logged_in", "logged_in": True, "currency": "EUR", "checked_at": t_now[0], "balance_minor": 9150},
                }
                self.relogin_map = {
                    "FortunaSK": {"ok": True, "bookmaker": "FortunaSK", "status": "logged_in", "logged_in": True, "currency": "EUR", "checked_at": t_now[0], "balance_minor": 6500, "relogin_attempted": True},
                    "NikeSK": {"ok": True, "bookmaker": "NikeSK", "status": "needs_attention", "logged_in": False, "needs_attention": True, "manual_vnc_required": True, "relogin_attempted": True, "auto_relogin_status": "manual_vnc_required", "auto_relogin_reason": "challenge_2fa"},
                }

            def keepalive(self, bookmaker: str) -> dict:
                self.calls.append(("keepalive", bookmaker))
                return dict(self.ka_map[bookmaker])

            def relogin(self, bookmaker: str) -> dict:
                self.calls.append(("relogin", bookmaker))
                return dict(self.relogin_map[bookmaker])

        class _TgStub:
            def __init__(self) -> None:
                self.vnc_alerts: list[dict] = []

            def notify_session_vnc_required(self, **kwargs):
                self.vnc_alerts.append(dict(kwargs))
                return {"ok": True}

            def notify_anomaly_stop(self, **kwargs):
                return {"ok": True}

        with _tmp_dir() as tmp:
            root = Path(tmp).resolve()
            os.chmod(root, 0o700)
            auth = root / "bettracker.key.sha256"
            _write_auth(auth)
            store = PilotStore(root / "pilot_state.sqlite3", env={"PHASE_B_LIVE_EXECUTION": "0"}, clock=lambda: t_now[0])
            bridge = _R22Bridge()
            tg = _TgStub()
            routes = RouteRegistry()
            register_pilot_routes(
                routes,
                store,
                ORIGIN,
                auth,
                session_bridge=bridge,
                telegram_notifier=tg,
                clock=lambda: t_now[0],
            )
            try:
                with _running_server(routes) as port:
                    # 1) Unauth POST /api/pilot/sessions/keepalive -> uniform 403 {"error":"forbidden"}
                    st_u, _, raw_u = _call(port, "POST", "/api/pilot/sessions/keepalive", body={}, headers={"Host": NETLOC, "Origin": ORIGIN, "Content-Type": "application/json"})
                    self.assertEqual((st_u, json.loads(raw_u)), (403, {"error": "forbidden"}))
                    st_xf, _, raw_xf = _call(port, "POST", "/api/pilot/sessions/keepalive", body={}, headers={**POST_CREDS, "X-Forwarded-For": "1.2.3.4"})
                    self.assertEqual((st_xf, json.loads(raw_xf)), (403, {"error": "forbidden"}))

                    # 2) GET /api/pilot/status exposes locked R22 contract defaults
                    st_s, _, raw_s = _call(port, "GET", "/api/pilot/status", headers=GET_CREDS)
                    self.assertEqual(st_s, 200)
                    sd = json.loads(raw_s)
                    self.assertTrue(sd["auto_keepalive_enabled"])
                    self.assertFalse(sd["auto_relogin_enabled"])
                    self.assertEqual(sd["keepalive_interval_sec"], 1200)
                    self.assertEqual(sd["effective_keepalive_interval_sec"], 600)
                    self.assertEqual(sd["keepalive_stagger_sec"], 25)
                    self.assertEqual(sd["relogin_cooldown_sec"], 1200)
                    for bm in ("FortunaSK", "NikeSK"):
                        self.assertFalse(sd["sessions"][bm]["manual_vnc_required"])
                        self.assertEqual(sd["sessions"][bm]["keepalive_status"], "idle")
                        self.assertEqual(sd["sessions"][bm]["auto_relogin_status"], "idle")
                        self.assertEqual(sd["sessions"][bm]["auto_relogin_cooldown_remaining_sec"], 0)

                    # 3) POST /api/pilot/config updates keepalive/relogin toggles & validates bounds
                    st_c, _, raw_c = _call(
                        port,
                        "POST",
                        "/api/pilot/config",
                        body={"auto_keepalive_enabled": False, "auto_relogin_enabled": True, "keepalive_interval_sec": 900},
                        headers=POST_CREDS,
                    )
                    self.assertEqual(st_c, 200)
                    cd = json.loads(raw_c)["status"]
                    self.assertFalse(cd["auto_keepalive_enabled"])
                    self.assertTrue(cd["auto_relogin_enabled"])
                    self.assertEqual(cd["keepalive_interval_sec"], 900)
                    self.assertEqual(_call(port, "POST", "/api/pilot/config", body={"keepalive_interval_sec": 60}, headers=POST_CREDS)[0], 400)
                    self.assertEqual(_call(port, "POST", "/api/pilot/config", body={"auto_relogin_enabled": "true"}, headers=POST_CREDS)[0], 400)

                    # 4) Validation errors on POST /api/pilot/sessions/keepalive
                    self.assertEqual(_call(port, "POST", "/api/pilot/sessions/keepalive", body={"bookmaker": "TipsportSK"}, headers=POST_CREDS)[0], 400)
                    self.assertEqual(_call(port, "POST", "/api/pilot/sessions/keepalive", body={"password": "x"}, headers=POST_CREDS)[0], 400)
                    self.assertEqual(_call(port, "POST", "/api/pilot/sessions/keepalive", body={"extra": 1}, headers=POST_CREDS)[0], 400)

                    # 5) Manual keepalive for both bookmakers -> updates balances & last_keepalive_at
                    st_k, _, raw_k = _call(port, "POST", "/api/pilot/sessions/keepalive", body={}, headers=POST_CREDS)
                    self.assertEqual(st_k, 200)
                    kd = json.loads(raw_k)
                    self.assertTrue(kd["ok"])
                    self.assertEqual(kd["action"], "keepalive")
                    self.assertEqual(kd["results"]["FortunaSK"]["outcome"], "ok")
                    self.assertEqual(kd["results"]["NikeSK"]["outcome"], "ok")
                    self.assertEqual(kd["status"]["sessions"]["FortunaSK"]["balance_minor"], 6420)
                    self.assertEqual(kd["status"]["sessions"]["NikeSK"]["balance_minor"], 9150)
                    self.assertEqual(kd["status"]["sessions"]["FortunaSK"]["last_keepalive_at"], t_now[0])

                    # 6) NikeSK logs out -> auto_relogin hits 2FA -> manual_vnc_required + cooldown + 1 TG alert!
                    bridge.ka_map["NikeSK"] = {"ok": True, "bookmaker": "NikeSK", "status": "logged_out", "logged_in": False, "guest_detected": True}
                    t_now[0] += 30.0
                    st_r, _, raw_r = _call(port, "POST", "/api/pilot/sessions/keepalive", body={"bookmaker": "NikeSK"}, headers=POST_CREDS)
                    self.assertEqual(st_r, 200)
                    rd = json.loads(raw_r)
                    self.assertEqual(rd["results"]["NikeSK"]["outcome"], "manual_vnc_required")
                    nk = rd["status"]["sessions"]["NikeSK"]
                    self.assertTrue(nk["manual_vnc_required"])
                    self.assertEqual(nk["auto_relogin_status"], "manual_vnc_required")
                    self.assertEqual(nk["auto_relogin_reason"], "challenge_2fa")
                    self.assertGreaterEqual(nk["auto_relogin_cooldown_remaining_sec"], 1200)
                    self.assertEqual(len(tg.vnc_alerts), 1)

                    # 7) Active VNC blocks manual keepalive with 409 vnc_session_active
                    st_v, _, _ = _call(port, "POST", "/api/pilot/session/NikeSK/login-start", body={}, headers=POST_CREDS)
                    self.assertEqual(st_v, 200)
                    st_kb, _, raw_kb = _call(port, "POST", "/api/pilot/sessions/keepalive", body={}, headers=POST_CREDS)
                    self.assertEqual(st_kb, 409)
                    self.assertEqual(json.loads(raw_kb)["error"], "vnc_session_active")

                    # 8) Stopping VNC + verifying check logged_in clears manual_vnc_required & cooldown!
                    bridge.check_responses["NikeSK"]["checked_at"] = t_now[0]
                    self.assertEqual(_call(port, "POST", "/api/pilot/session/NikeSK/login-stop", body={}, headers=POST_CREDS)[0], 200)
                    st_chk, _, raw_chk = _call(port, "POST", "/api/pilot/session/NikeSK/check", body={}, headers=POST_CREDS)
                    self.assertEqual(st_chk, 200)
                    nk_after = json.loads(raw_chk)["session"]
                    self.assertTrue(nk_after["logged_in"])
                    self.assertFalse(nk_after["manual_vnc_required"])
                    self.assertEqual(nk_after["auto_relogin_cooldown_remaining_sec"], 0)

                    # 9) Deferred CPU PSI / busy lock emit exact UI-parity outcomes ("deferred_cpu_psi" / "deferred_busy")
                    bridge.ka_map["FortunaSK"] = {"ok": True, "deferred": True, "defer_reason": "cpu_psi_high", "keepalive_status": "deferred_cpu_psi"}
                    bridge.ka_map["NikeSK"] = {"ok": True, "deferred": True, "defer_reason": "lock_busy", "keepalive_status": "deferred_busy"}
                    t_now[0] += 10.0
                    st_def, _, raw_def = _call(port, "POST", "/api/pilot/sessions/keepalive", body={}, headers=POST_CREDS)
                    self.assertEqual(st_def, 200)
                    dfd = json.loads(raw_def)
                    self.assertEqual(dfd["results"]["FortunaSK"]["outcome"], "deferred_cpu_psi")
                    self.assertEqual(dfd["results"]["NikeSK"]["outcome"], "deferred_busy")
                    self.assertEqual(dfd["status"]["sessions"]["FortunaSK"]["keepalive_status"], "deferred_cpu_psi")
                    self.assertEqual(dfd["status"]["sessions"]["NikeSK"]["keepalive_status"], "deferred_busy")
            finally:
                store.close()

    def test_r23_active_hours_status_and_config_toggle(self) -> None:
        with _tmp_dir() as td:
            td_p = Path(td)
            auth = td_p / "bt.auth"
            _write_auth(auth)
            t_day = 1797418800.0  # 2026-12-16 12:00:00 Europe/Bratislava
            store = PilotStore(td_p / "pilot.sqlite3", env={}, clock=lambda: t_day)
            routes = RouteRegistry()
            register_pilot_routes(routes, store, ORIGIN, auth, clock=lambda: t_day)
            try:
                with _running_server(routes) as port:
                    # 1) GET /api/pilot/status exposes active_hours_enabled=True + full active_hours object
                    st_g, _, raw_g = _call(port, "GET", "/api/pilot/status", headers=GET_CREDS)
                    self.assertEqual(st_g, 200)
                    sd = json.loads(raw_g)
                    self.assertTrue(sd["active_hours_enabled"])
                    ah = sd["active_hours"]
                    self.assertTrue(ah["enabled"])
                    self.assertEqual(ah["timezone"], "Europe/Bratislava")
                    self.assertEqual(ah["service_day"], "2026-12-16")
                    self.assertEqual(ah["start_local"], "08:00")
                    self.assertRegex(ah["cutoff_local"], r"^(?:23:[3-5][0-9]|00:[0-5][0-9]|01:[0-2][0-9]|01:30)$")
                    self.assertIsInstance(ah["cutoff_at"], float)
                    self.assertTrue(ah["in_window"])
                    self.assertIsNone(ah["next_open_at"])
                    self.assertEqual(ah["window_label"], f"08:00 – {ah['cutoff_local']}")
                    self.assertNotIn("active_hours_seed", sd)
                    self.assertNotIn("active_hours_seed", ah)

                    # 2) POST /api/pilot/config toggles active_hours_enabled OFF while OFF
                    st_off, _, raw_off = _call(
                        port,
                        "POST",
                        "/api/pilot/config",
                        body={"active_hours_enabled": False},
                        headers=POST_CREDS,
                    )
                    self.assertEqual(st_off, 200)
                    d_off = json.loads(raw_off)["status"]
                    self.assertFalse(d_off["active_hours_enabled"])
                    self.assertFalse(d_off["active_hours"]["enabled"])

                    # 3) Non-bool active_hours_enabled rejected with 400 invalid_field
                    for bad in ("false", 0, 1, None):
                        st_bad, _, raw_bad = _call(
                            port,
                            "POST",
                            "/api/pilot/config",
                            body={"active_hours_enabled": bad},
                            headers=POST_CREDS,
                        )
                        self.assertEqual((st_bad, json.loads(raw_bad)["error"]), (400, "invalid_field"))

                    # 4) Toggle active_hours_enabled back ON even while HALTED
                    st_es, _, _ = _call(port, "POST", "/api/pilot/emergency-stop", body={}, headers=POST_CREDS)
                    self.assertEqual(st_es, 200)
                    st_on, _, raw_on = _call(
                        port,
                        "POST",
                        "/api/pilot/config",
                        body={"active_hours_enabled": True},
                        headers=POST_CREDS,
                    )
                    self.assertEqual(st_on, 200)
                    d_on = json.loads(raw_on)["status"]
                    self.assertTrue(d_on["halted"])
                    self.assertTrue(d_on["active_hours_enabled"])
                    self.assertTrue(d_on["active_hours"]["enabled"])
            finally:
                store.close()

    def test_r24_warm_pool_status_vnc_teardown_and_latency_waterfall(self) -> None:
        """R24: /api/pilot/status warm_pool, pre-VNC/logout warm_teardown (+409 busy), and sanitized latency_waterfall."""
        with _tmp_dir() as td:
            td_p = Path(td).resolve()
            os.chmod(td_p, 0o700)
            auth = td_p / "bt.auth"
            _write_auth(auth)
            audit_dir = td_p / "audits"
            audit_dir.mkdir(mode=0o700)
            t_day = 1797418800.0  # 2026-12-16 12:00:00 Europe/Bratislava (in active hours)

            # Seed 1 R24 attempt (with latency_waterfall + secret traps) and 1 legacy pre-R24 attempt
            aid_r24 = "20261216T120000Z_r24_wf01"
            d_r24 = audit_dir / aid_r24
            d_r24.mkdir(mode=0o700)
            (d_r24 / "attempt.json").write_text(
                json.dumps(
                    {
                        "attempt_id": aid_r24,
                        "mode": "DRY_RUN",
                        "status": "DRY_RUN_COMPLETE",
                        "started_at": t_day,
                        "finished_at": t_day + 0.9,
                        "date_bratislava": "2026-12-16",
                        "event_name": "Slovan vs Kosice",
                        "leg1_bookmaker": "FortunaSK",
                        "leg2_bookmaker": "NikeSK",
                        "latency_waterfall": {
                            "schema_version": PILOT_LATENCY_WATERFALL_SCHEMA,
                            "mode": "dry_run",
                            "browser_mode": "warm",
                            "leg1_bookmaker": "FortunaSK",
                            "leg2_bookmaker": "NikeSK",
                            "leg1_odds_observed_at": t_day - 0.5,
                            "leg2_odds_observed_at": t_day - 0.2,
                            "oldest_odds_at": t_day - 0.5,
                            "arb_detected_at": t_day - 0.1,
                            "leg1_age_at_detection_ms": 400.0,
                            "leg2_age_at_detection_ms": 100.0,
                            "pilot_dispatched_at": t_day - 0.08,
                            "exec_broker_received_at": t_day - 0.05,
                            "parallel_prep_started_at": t_day - 0.04,
                            "barrier_passed_at": t_day + 0.80,
                            "finished_at": t_day + 0.90,
                            "legs": {
                                "FortunaSK": {
                                    "browser_mode": "warm",
                                    "browser_ready_ms": 12.5,
                                    "open_match_started_at": t_day - 0.03,
                                    "open_match_done_ms": 220.0,
                                    "check_login_ms": 45.0,
                                    "select_and_odds_ms": 180.0,
                                    "fill_stake_ms": 60.0,
                                    "ready_for_submit_at": t_day + 0.72,
                                    "total_prep_ms": 517.5,
                                    "outcome": "ready",
                                    "cookies": "SHOULD_BE_STRIPPED",
                                    "balance_minor": 99999,
                                },
                                "NikeSK": {
                                    "browser_mode": "warm",
                                    "browser_ready_ms": 14.0,
                                    "open_match_started_at": t_day - 0.03,
                                    "open_match_done_ms": 260.0,
                                    "check_login_ms": 50.0,
                                    "select_and_odds_ms": 195.0,
                                    "fill_stake_ms": 55.0,
                                    "ready_for_submit_at": t_day + 0.78,
                                    "total_prep_ms": 574.0,
                                    "outcome": "ready",
                                },
                            },
                            "live_submit": None,
                            "detected_to_ready_ms": 900.0,
                            "oldest_odds_to_ready_ms": 1300.0,
                            "dispatch_to_broker_ms": 30.0,
                            "parallel_prep_wall_ms": 840.0,
                            "peak_cpu_psi_avg10": 6.4,
                            "peak_mem_mib": 780.5,
                            "password": "SECRET_PASSWORD_NEVER_EXPOSE",
                        },
                    }
                ),
                encoding="utf-8",
            )
            (d_r24 / "timeline.jsonl").write_text("", encoding="utf-8")

            aid_legacy = "20261215T120000Z_legacy01"
            d_leg = audit_dir / aid_legacy
            d_leg.mkdir(mode=0o700)
            (d_leg / "attempt.json").write_text(
                json.dumps(
                    {
                        "attempt_id": aid_legacy,
                        "mode": "DRY_RUN",
                        "status": "DRY_RUN_COMPLETE",
                        "started_at": t_day - 86400.0,
                        "date_bratislava": "2026-12-15",
                        "event_name": "Legacy Match",
                        "leg1_bookmaker": "FortunaSK",
                        "leg2_bookmaker": "NikeSK",
                    }
                ),
                encoding="utf-8",
            )
            (d_leg / "timeline.jsonl").write_text("", encoding="utf-8")

            events: list[tuple[str, object]] = []
            teardown_busy = [False]
            mode_off_synced = threading.Event()

            class _TrackedBridge(_FakeSessionBridge):
                def login_start(self, bookmaker: str) -> dict:
                    events.append(("bridge_login_start", bookmaker))
                    return super().login_start(bookmaker)

                def logout(self, bookmaker: str) -> dict:
                    events.append(("bridge_logout", bookmaker))
                    return super().logout(bookmaker)

            class _FakeExecClient:
                def __init__(self) -> None:
                    self.sync_calls: list[dict] = []
                    self.teardown_calls: list[dict] = []
                    self.warm_pool_state = {
                        "desired_warm": True,
                        "reason": "ready",
                        "state": "ready",
                        "browsers": {
                            "FortunaSK": {
                                "state": "ready",
                                "browser_mode": "warm",
                                "parked_url": "about:blank",
                                "rss_mib": 390.5,
                                "tab_count": 1,
                                "warmed_at": t_day - 60.0,
                                "last_used_at": t_day - 5.0,
                                "last_error": None,
                            },
                            "NikeSK": {
                                "state": "ready",
                                "browser_mode": "warm",
                                "parked_url": "about:blank",
                                "rss_mib": 420.2,
                                "tab_count": 1,
                                "warmed_at": t_day - 55.0,
                                "last_used_at": t_day - 5.0,
                                "last_error": None,
                            },
                        },
                        "total_rss_mib": 810.7,
                        "updated_at": t_day,
                    }

                def health(self, *, timeout_sec: float | None = None) -> dict:
                    return {
                        "ok": True,
                        "exec_broker_live_allowed": False,
                        "in_flight": False,
                        "warm_pool": dict(self.warm_pool_state),
                    }

                def warm_sync(
                    self,
                    desired_warm: bool,
                    *,
                    reason: str = "",
                    blocking: bool = False,
                ) -> dict:
                    self.sync_calls.append({"desired_warm": desired_warm, "reason": reason, "blocking": blocking})
                    events.append(("exec_warm_sync", desired_warm, reason))
                    self.warm_pool_state["desired_warm"] = desired_warm
                    self.warm_pool_state["reason"] = reason
                    self.warm_pool_state["state"] = "ready" if desired_warm else "off"
                    if not desired_warm and reason == "mode_off":
                        mode_off_synced.set()
                    return {"ok": True, "warm_pool": dict(self.warm_pool_state)}

                def warm_teardown(
                    self,
                    *,
                    bookmaker=None,
                    reason: str = "teardown",
                    holdoff_sec: float | None = None,
                    timeout_sec: float | None = None,
                ) -> dict:
                    self.teardown_calls.append({"bookmaker": bookmaker, "reason": reason})
                    events.append(("exec_warm_teardown", bookmaker, reason))
                    if teardown_busy[0]:
                        raise PilotDeferError("single_flight_busy", "active attempt")
                    return {"ok": True, "torn_down": [bookmaker] if bookmaker else ["FortunaSK", "NikeSK"]}

            store = PilotStore(td_p / "pilot.sqlite3", env={"PHASE_B_LIVE_EXECUTION": "0"}, clock=lambda: t_day)
            self.addCleanup(store.close)
            store.update_config({"mode": "dry_run"})
            bridge = _TrackedBridge(clock=lambda: t_day)
            exec_client = _FakeExecClient()
            routes = RouteRegistry()
            register_pilot_routes(
                routes,
                store,
                ORIGIN,
                auth,
                session_bridge=bridge,
                audit_reader=FilesystemAuditReader(audit_dir),
                exec_client=exec_client,
                clock=lambda: t_day,
            )
            try:
                with _running_server(routes) as port:
                    # 1) GET /api/pilot/status exposes locked warm_pool schema from exec-broker
                    st, _, raw = _call(port, "GET", "/api/pilot/status", headers=GET_CREDS)
                    self.assertEqual(st, 200, raw)
                    sd = json.loads(raw)
                    wp = sd["warm_pool"]
                    self.assertTrue(wp["desired_warm"])
                    self.assertEqual(wp["state"], "ready")
                    self.assertEqual(wp["total_rss_mib"], 810.7)
                    self.assertEqual(wp["browsers"]["FortunaSK"]["parked_url"], "about:blank")
                    self.assertEqual(wp["browsers"]["FortunaSK"]["tab_count"], 1)
                    self.assertEqual(wp["browsers"]["NikeSK"]["rss_mib"], 420.2)

                    # 2) login-start & logout call exec_client.warm_teardown STRICTLY BEFORE bridge!
                    events.clear()
                    st_ls, _, raw_ls = _call(
                        port, "POST", "/api/pilot/session/FortunaSK/login-start", body={}, headers=POST_CREDS
                    )
                    self.assertEqual(st_ls, 200, raw_ls)
                    self.assertEqual(events[0], ("exec_warm_teardown", None, "vnc_login_start:FortunaSK"))
                    self.assertEqual(events[1], ("bridge_login_start", "FortunaSK"))
                    # The successful start schedules an asynchronous sync. Account for it
                    # before measuring side effects of the next, rejected request.
                    self.assertTrue(mode_off_synced.wait(timeout=2))

                    # Active FortunaSK VNC rejects a cross-book logout with zero side effects...
                    events.clear()
                    st_rej, _, raw_rej = _call(
                        port, "POST", "/api/pilot/session/NikeSK/logout", body={}, headers=POST_CREDS
                    )
                    self.assertEqual(st_rej, 409, raw_rej)
                    self.assertEqual(json.loads(raw_rej)["error"], "vnc_login_active")
                    self.assertEqual(json.loads(raw_rej)["active_bookmaker"], "FortunaSK")
                    self.assertEqual(events, [])

                    # ...so close the owner session first, then NikeSK logout keeps the teardown-before-bridge order.
                    self.assertEqual(
                        _call(port, "POST", "/api/pilot/session/FortunaSK/login-stop", body={}, headers=POST_CREDS)[0],
                        200,
                    )
                    events.clear()
                    st_lo, _, raw_lo = _call(
                        port, "POST", "/api/pilot/session/NikeSK/logout", body={}, headers=POST_CREDS
                    )
                    self.assertEqual(st_lo, 200, raw_lo)
                    self.assertEqual(events[0], ("exec_warm_teardown", None, "session_logout:NikeSK"))
                    self.assertEqual(events[1], ("bridge_logout", "NikeSK"))

                    # 3) If exec_client is mid-attempt (409 single_flight_busy) -> 409 execution_in_progress, 0 bridge calls!
                    teardown_busy[0] = True
                    events.clear()
                    st_b1, _, raw_b1 = _call(
                        port, "POST", "/api/pilot/session/FortunaSK/login-start", body={}, headers=POST_CREDS
                    )
                    self.assertEqual(st_b1, 409, raw_b1)
                    self.assertEqual(json.loads(raw_b1)["error"], "execution_in_progress")
                    self.assertEqual([e[0] for e in events], ["exec_warm_teardown"])
                    self.assertIsNone(store.build_status()["vnc_active_bookmaker"])

                    events.clear()
                    st_b2, _, raw_b2 = _call(
                        port, "POST", "/api/pilot/session/NikeSK/logout", body={}, headers=POST_CREDS
                    )
                    self.assertEqual(st_b2, 409, raw_b2)
                    self.assertEqual(json.loads(raw_b2)["error"], "execution_in_progress")
                    self.assertEqual([e[0] for e in events], ["exec_warm_teardown"])
                    teardown_busy[0] = False

                    # 4) GET /api/pilot/audits & /api/pilot/audits/{id} expose sanitized latency_waterfall & omit legacy
                    st_al, _, raw_al = _call(port, "GET", "/api/pilot/audits", headers=GET_CREDS)
                    self.assertEqual(st_al, 200, raw_al)
                    self.assertNotIn(b"SHOULD_BE_STRIPPED", raw_al)
                    self.assertNotIn(b"SECRET_PASSWORD_NEVER_EXPOSE", raw_al)
                    self.assertNotIn(b"balance_minor", raw_al)
                    items_by_id = {it["attempt_id"]: it for it in json.loads(raw_al)["items"]}
                    self.assertEqual(
                        items_by_id[aid_r24]["latency_waterfall"]["schema_version"],
                        PILOT_LATENCY_WATERFALL_SCHEMA,
                    )
                    self.assertEqual(items_by_id[aid_r24]["latency_waterfall"]["parallel_prep_wall_ms"], 840)
                    self.assertIsInstance(items_by_id[aid_r24]["latency_waterfall"]["parallel_prep_wall_ms"], int)
                    self.assertNotIn("latency_waterfall", items_by_id[aid_legacy])

                    st_ad, _, raw_ad = _call(port, "GET", f"/api/pilot/audits/{aid_r24}", headers=GET_CREDS)
                    self.assertEqual(st_ad, 200, raw_ad)
                    self.assertNotIn(b"SHOULD_BE_STRIPPED", raw_ad)
                    self.assertNotIn(b"SECRET_PASSWORD_NEVER_EXPOSE", raw_ad)
                    wf_det = json.loads(raw_ad)["summary"]["latency_waterfall"]
                    self.assertEqual(wf_det["browser_mode"], "warm")
                    self.assertEqual(wf_det["legs"]["FortunaSK"]["total_prep_ms"], 518)
                    self.assertIsInstance(wf_det["legs"]["FortunaSK"]["total_prep_ms"], int)
                    self.assertNotIn("cookies", wf_det["legs"]["FortunaSK"])
                    self.assertNotIn("balance_minor", wf_det["legs"]["FortunaSK"])

                    st_leg, _, raw_leg = _call(port, "GET", f"/api/pilot/audits/{aid_legacy}", headers=GET_CREDS)
                    self.assertEqual(st_leg, 200, raw_leg)
                    self.assertNotIn("latency_waterfall", json.loads(raw_leg)["summary"])

                    # 5) POST /api/pilot/emergency-stop triggers async warm_sync(desired_warm=False)
                    exec_client.sync_calls.clear()
                    st_es, _, _ = _call(port, "POST", "/api/pilot/emergency-stop", body={}, headers=POST_CREDS)
                    self.assertEqual(st_es, 200)
                    deadline = time.monotonic() + 2.0
                    while not exec_client.sync_calls and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertTrue(
                        any(c["desired_warm"] is False for c in exec_client.sync_calls),
                        exec_client.sync_calls,
                    )
            finally:
                store.close()

    def test_p0_2_p0_3_routes_fail_closed_teardown_and_check_warm_reuse_plus_halt_sync(self) -> None:
        """P0-2 & P0-3 regression: routes fail closed on teardown timeout/EACCES/non-ok; check reuses warm slot & syncs on HALT."""
        import errno as _errno

        with _tmp_dir() as td:
            td_p = Path(td).resolve()
            os.chmod(td_p, 0o700)
            auth = td_p / "bt.auth"
            _write_auth(auth)
            t_day = 1797418800.0
            live_env = {"PHASE_B_LIVE_EXECUTION": "1"}

            store = PilotStore(td_p / "pilot.sqlite3", env=live_env, clock=lambda: t_day)
            self.addCleanup(store.close)
            for bk in ("FortunaSK", "NikeSK"):
                store.update_session_state(
                    bk,
                    {
                        "bookmaker": bk,
                        "status": "logged_in",
                        "logged_in": True,
                        "healthy": True,
                        "checked_at": t_day,
                        "currency": "EUR", "balance_minor": 10_000,
                    },
                    now_ts=t_day,
                )
            store.update_config({"mode": "live"}, now_ts=t_day, env=live_env)

            bridge_calls: list[tuple[str, str]] = []

            class _SpyBridge(_FakeSessionBridge):
                def login_start(self, bookmaker: str) -> dict:
                    bridge_calls.append(("login_start", bookmaker))
                    return super().login_start(bookmaker)

                def logout(self, bookmaker: str) -> dict:
                    bridge_calls.append(("logout", bookmaker))
                    return super().logout(bookmaker)

                def check(self, bookmaker: str) -> dict:
                    bridge_calls.append(("check", bookmaker))
                    return super().check(bookmaker)

            td_mode: list[object] = ["ok"]
            warm_check_resp: list[dict] = [
                {
                    "ok": True,
                    "health": {
                        "bookmaker": "FortunaSK",
                        "status": "logged_in",
                        "logged_in": True,
                        "healthy": True,
                        "checked_at": t_day,
                        "currency": "EUR", "balance_minor": 9450,
                        "detail": "ok",
                    },
                }
            ]

            class _ExecMock:
                def __init__(self) -> None:
                    self.sync_calls: list[dict] = []
                    self.health_check_calls: list[str] = []
                    self.fortuna_state = "ready"

                def health(self, *, timeout_sec: float | None = None) -> dict:
                    del timeout_sec
                    return {
                        "ok": True,
                        "exec_broker_live_allowed": True,
                        "warm_pool": {
                            "desired_warm": True,
                            "reason": "mode_live",
                            "state": "ready" if self.fortuna_state == "ready" else "degraded",
                            "browsers": {
                                "FortunaSK": {
                                    "state": self.fortuna_state,
                                    "browser_mode": "warm" if self.fortuna_state == "ready" else "off",
                                    "parked_url": "about:blank",
                                    "rss_mib": 390.0,
                                    "tab_count": 1,
                                },
                                "NikeSK": {
                                    "state": "ready",
                                    "browser_mode": "warm",
                                    "parked_url": "about:blank",
                                    "rss_mib": 410.0,
                                    "tab_count": 1,
                                },
                            },
                            "total_rss_mib": 800.0,
                            "updated_at": t_day,
                        },
                    }

                def warm_sync(self, desired_warm: bool, *, reason: str = "", blocking: bool = False, clear_holdoff: bool = False) -> dict:
                    self.sync_calls.append(
                        {"desired_warm": desired_warm, "reason": reason, "blocking": blocking, "clear_holdoff": clear_holdoff}
                    )
                    return {"ok": True}

                def warm_teardown(self, *, bookmaker=None, reason: str = "", holdoff_sec=None, timeout_sec=None) -> dict:
                    del bookmaker, reason, holdoff_sec, timeout_sec
                    m = td_mode[0]
                    if m == "timeout":
                        raise socket.timeout("teardown timed out")
                    if m == "eacces":
                        raise PilotDeferError("exec_broker_unavailable", "perm denied", os_errno=_errno.EACCES)
                    if m == "non_ok":
                        return {"ok": False, "error": "internal_teardown_error"}
                    if m == "enoent":
                        raise PilotDeferError("exec_broker_unavailable", "stopped", os_errno=_errno.ENOENT)
                    if m == "partial":
                        return {"ok": True, "torn_down": ["FortunaSK"]}
                    return {"ok": True, "torn_down": ["FortunaSK", "NikeSK"]}

                def check_session_health(self, bookmaker: str, *, timeout_sec: float = 45.0) -> dict:
                    del timeout_sec
                    self.health_check_calls.append(bookmaker)
                    return dict(warm_check_resp[0])

            exec_mock = _ExecMock()
            bridge = _SpyBridge(clock=lambda: t_day)
            routes = RouteRegistry()
            register_pilot_routes(
                routes,
                store,
                ORIGIN,
                auth,
                session_bridge=bridge,
                exec_client=exec_mock,
                clock=lambda: t_day,
            )
            with _running_server(routes) as port:
                # 1) P0-2: timeout / EACCES / ok=False on warm_teardown MUST fail closed with 503 (0 bridge calls!)
                for bad_mode in ("timeout", "eacces", "non_ok"):
                    td_mode[0] = bad_mode
                    bridge_calls.clear()
                    st_f, _, raw_f = _call(
                        port, "POST", "/api/pilot/session/FortunaSK/logout", body={}, headers=POST_CREDS
                    )
                    self.assertEqual(st_f, 503, (bad_mode, raw_f))
                    self.assertEqual(json.loads(raw_f)["error"], "warm_teardown_failed", bad_mode)
                    self.assertEqual(bridge_calls, [], bad_mode)

                # A configured broker must confirm both closures before login starts.
                for bad_mode in ("enoent", "timeout", "partial", "non_ok"):
                    td_mode[0] = bad_mode
                    st, _, raw = _call(port, "POST", "/api/pilot/session/FortunaSK/login-start", {}, headers=POST_CREDS)
                    self.assertEqual((st, json.loads(raw)["error"]), (503, "warm_teardown_failed"), bad_mode)
                    cur = store.build_status()
                    self.assertIsNone(cur["vnc_active_bookmaker"])
                    self.assertFalse(cur["session_action_active"])
                    self.assertTrue(cur["live_enabled"])
                    self.assertEqual(bridge_calls, [])
                td_mode[0] = "ok"
                bridge_calls.clear()
                st_ok, _, raw_ok = _call(
                    port, "POST", "/api/pilot/session/FortunaSK/login-start", body={}, headers=POST_CREDS
                )
                self.assertEqual(st_ok, 200, raw_ok)
                self.assertEqual(bridge_calls, [("login_start", "FortunaSK")])
                # Stop VNC & re-arm LIVE for step 3
                self.assertEqual(
                    _call(port, "POST", "/api/pilot/session/FortunaSK/login-stop", body={}, headers=POST_CREDS)[0], 200
                )
                td_mode[0] = "ok"
                store.update_session_state(
                    "FortunaSK",
                    {"bookmaker": "FortunaSK", "status": "logged_in", "logged_in": True, "healthy": True, "checked_at": t_day, "currency": "EUR", "balance_minor": 10_000},
                    now_ts=t_day,
                )
                store.update_config({"mode": "live"}, now_ts=t_day, env=live_env)

                # 3) P0-3: POST /api/pilot/session/FortunaSK/check reuses warm exec-broker slot directly (0 bridge.check!)
                bridge_calls.clear()
                exec_mock.health_check_calls.clear()
                st_c1, _, raw_c1 = _call(
                    port, "POST", "/api/pilot/session/FortunaSK/check", body={}, headers=POST_CREDS
                )
                self.assertEqual(st_c1, 200, raw_c1)
                self.assertEqual(exec_mock.health_check_calls, ["FortunaSK"])
                self.assertEqual(bridge_calls, [])
                self.assertEqual(json.loads(raw_c1)["session"]["balance_minor"], 9450)

                # 4) P0-3: If check discovers logged_out while armed LIVE -> latches HALT AND triggers warm_sync(False)!
                exec_mock.sync_calls.clear()
                warm_check_resp[0] = {
                    "ok": True,
                    "health": {
                        "bookmaker": "FortunaSK",
                        "status": "logged_out",
                        "logged_in": False,
                        "healthy": False,
                        "guest_detected": True,
                        "checked_at": t_day,
                    },
                }
                st_c2, _, raw_c2 = _call(
                    port, "POST", "/api/pilot/session/FortunaSK/check", body={}, headers=POST_CREDS
                )
                self.assertEqual(st_c2, 200, raw_c2)
                self.assertTrue(json.loads(raw_c2)["status"]["halted"])
                deadline = time.monotonic() + 2.0
                while not exec_mock.sync_calls and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(
                    any(c["desired_warm"] is False for c in exec_mock.sync_calls),
                    exec_mock.sync_calls,
                )

    def test_missing_profile_requires_guest_evidence_and_never_masks_access_gate(self):
        for evidence in (
            {"gate_kind": "cloudflare_waf"}, {"gate": "http_403_forbidden"},
            {"status": "challenge_2fa"}, {"needs_attention": True},
            {"http_status": 403}, {"anomaly_code": "ACCESS_DENIED_WAF"},
        ):
            raw = dict(profile_exists=False, guest_detected=True, logged_in=True, balance_eur="42.00")
            session = normalize_check_session_payload("TipsportSK", {**raw, **evidence})
            self.assertEqual(session["status"], "needs_attention", evidence)
            self.assertTrue(session["needs_attention"])
            self.assertFalse(session["logged_in"])
            self.assertIsNone(session["balance_minor"])
            self.assertNotEqual(session["attention_reason"], "profile_missing")
        for raw in ({}, {"profile_exists": False, "status": "logged_out"}, {"logged_in": False}):
            self.assertEqual(normalize_check_session_payload("TipsportSK", raw)["status"], "needs_attention")
        guest = normalize_check_session_payload("TipsportSK", {"profile_exists": False, "guest_detected": True})
        self.assertEqual(guest["status"], "logged_out")

    def test_missing_profile_roundtrip_does_not_invent_guest_or_balance(self):
        with _tmp_dir() as tmp:
            _, store, _, bridge, _, routes = self._make_stack(Path(tmp).resolve())
            with _running_server(routes) as port:
                for evidence, expected in (
                    ({"status": "logged_out"}, "needs_attention"),
                    ({"guest_detected": True}, "logged_out"),
                    ({"guest_detected": True, "gate": "cloudflare_waf"}, "needs_attention"),
                ):
                    bridge.check_responses["TipsportSK"] = dict(profile_exists=False, balance_minor=5000, **evidence)
                    st, _, raw = _call(port, "POST", "/api/pilot/session/TipsportSK/check", {}, headers=POST_CREDS)
                    self.assertEqual(st, 200, raw)
                    for sess in (json.loads(raw)["session"], store.build_status()["sessions"]["TipsportSK"]):
                        self.assertEqual(sess["status"], expected)
                        self.assertIsNone(sess["balance_minor"])

    def test_check_promotes_host_vnc_through_engine_from_guest_or_fresh(self):
        from ..execution.journal import ExecutionJournal
        from ..execution.pilot_engine import PilotEngine

        with _tmp_dir() as tmp:
            root = Path(tmp).resolve()
            auth, store, _, bridge, audit_dir, _ = self._make_stack(root)
            now = 1797424230.0
            store.update_config({"mode": "dry_run"})
            journal = ExecutionJournal(root / "journal.sqlite3")
            self.addCleanup(journal.close)
            engine = PilotEngine(store, journal, PilotAuditStore(audit_dir), clock=lambda: now)
            routes = RouteRegistry()
            register_pilot_routes(routes, engine, ORIGIN, auth, session_bridge=bridge, clock=lambda: now)
            with _running_server(routes) as port:
                for prior, extra, expected in (
                    ({"guest_detected": True}, {}, "login_in_progress"),
                    ({"logged_in": True, "balance_minor": 4500}, {"active_browser_lock": True}, "login_in_progress"),
                    ({"guest_detected": True}, {"http_status": 403}, "needs_attention"),
                ):
                    store.update_session_state("Tipos", prior)
                    bridge.check_responses["Tipos"] = {
                        "ok": True, "bookmaker": "Tipos", "status": "login_in_progress",
                        "reason": "active_vnc_login_session", "logged_in": False, "vnc_login_active": True,
                        "needs_attention": False, "profile_exists": True, "perms_ok": True, **extra,
                    }
                    st, _, raw = _call(port, "POST", "/api/pilot/session/Tipos/check", {}, headers=POST_CREDS)
                    self.assertEqual(st, 200, raw)
                    status = json.loads(_call(port, "GET", "/api/pilot/status", headers=GET_CREDS)[2])
                    for view in (json.loads(raw)["status"], status, store.build_status()):
                        self.assertEqual(view["vnc_active_bookmaker"], "Tipos")
                        self.assertFalse(view["session_action_active"])
                        self.assertTrue(view["dry_run"])
                        self.assertEqual(view["sessions"]["Tipos"]["status"], expected)
                        self.assertIsNone(view["sessions"]["Tipos"]["balance_minor"])
                    self.assertFalse(status["warm_pool"]["desired_warm"])
                    self.assertEqual(_call(port, "POST", "/api/pilot/session/FortunaSK/check", {}, headers=POST_CREDS)[0], 409)
                    self.assertEqual(_call(port, "POST", "/api/pilot/session/Tipos/login-stop", {}, headers=POST_CREDS)[0], 200)

    def test_whole_pool_stops_before_bridge_and_get_cannot_rewarm_during_reservation(self):
        with _tmp_dir() as tmp:
            auth, store, service, bridge, _, _ = self._make_stack(Path(tmp).resolve())
            pair = ("FortunaSK", "NikeSK")
            events = []
            during = []
            slots = {}

            def health(**kwargs):
                return {"ok": True, "warm_pool": {"desired_warm": False, "browsers": slots.copy()}}

            def teardown(*, bookmaker, **kwargs):
                events.append(("teardown", bookmaker))
                slots.update({bk: {"state": "off"} for bk in pair if bookmaker in (None, bk)})
                st, _, raw = _call(port, "GET", "/api/pilot/status", headers=GET_CREDS)
                during.append((st, json.loads(raw)))
                return {"ok": True, "torn_down": list(pair), "warm_pool": {
                    "desired_warm": False, "state": "off", "browsers": slots.copy(),
                }}

            def at_bridge(action, bk):
                cur = store.build_status()
                events.append((action, bk, [slots[b]["state"] for b in pair],
                               cur["session_action_active"], cur["vnc_active_bookmaker"]))

            client = SimpleNamespace(health=health, warm_teardown=teardown)
            routes = RouteRegistry()
            register_pilot_routes(routes, service, ORIGIN, auth, session_bridge=bridge, exec_client=client,
                                  clock=lambda: 1797424230.0)
            with _running_server(routes) as port:
                for bk in ("Tipos", "FortunaSK"):
                    for action in ("check", "logout", "login-start"):
                        store.update_config({"mode": "dry_run"})
                        slots.update({b: {"state": "ready"} for b in pair})
                        events.clear()
                        bridge.on_before_call = at_bridge
                        st, _, raw = _call(port, "POST", f"/api/pilot/session/{bk}/{action}", {}, headers=POST_CREDS)
                        self.assertEqual(st, 200, raw)
                        login = action == "login-start"
                        self.assertEqual(events, [
                            ("teardown", None), (action, bk, ["off", "off"], not login, bk if login else None),
                        ])
                        get_code, status = during.pop()
                        self.assertEqual(get_code, 200)
                        self.assertTrue(status["session_action_active"])
                        self.assertIsNone(status["vnc_active_bookmaker"])
                        self.assertFalse(status["warm_pool"]["desired_warm"])
                        self.assertFalse(json.loads(raw)["status"]["session_action_active"])
                        if bk == "Tipos":
                            self.assertTrue(store.build_status()["dry_run"])
                        if login:
                            self.assertEqual(_call(port, "POST", f"/api/pilot/session/{bk}/login-stop", {}, headers=POST_CREDS)[0], 200)

    def test_start_rejects_bad_pool_revoked_auth_and_missing_socket_before_promotion(self):
        with _tmp_dir() as tmp:
            root = Path(tmp).resolve()
            auth, store, service, bridge, _, _ = self._make_stack(root)
            store.update_config({"mode": "dry_run"})
            calls = []
            pair = ["FortunaSK", "NikeSK"]
            replies = [
                {"ok": True}, {"ok": True, "torn_down": ["NikeSK", "NikeSK"]},
                {"ok": True, "torn_down": pair, "warm_pool": {
                    "state": "off", "desired_warm": False,
                    "browsers": {"FortunaSK": {"state": "ready"}, "NikeSK": {"state": "off"}},
                }},
            ]

            def teardown(**kwargs):
                calls.append("teardown")
                if replies:
                    return replies.pop()
                _write_auth(auth, KEY_ALT)
                return {"ok": True, "torn_down": pair}

            routes = RouteRegistry()
            client = SimpleNamespace(warm_teardown=teardown)
            register_pilot_routes(routes, service, ORIGIN, auth, session_bridge=bridge, exec_client=client)
            path = "/api/pilot/session/FortunaSK/login-start"
            with _running_server(routes) as port:
                self.assertEqual(_call(port, "POST", path, {}, headers={})[0], 403)
                self.assertFalse(calls)
                for expected in (503, 503, 503, 403):
                    self.assertEqual(_call(port, "POST", path, {}, headers=POST_CREDS)[0], expected)
                    cur = store.build_status()
                    self.assertFalse(cur["session_action_active"])
                    self.assertIsNone(cur["vnc_active_bookmaker"])
                    self.assertTrue(cur["dry_run"])
                self.assertFalse(bridge.calls)
            _write_auth(auth)
            routes = RouteRegistry()
            register_pilot_routes(routes, service, ORIGIN, auth, session_bridge=UnixSocketSessionBridge(root / "absent.sock"))
            with _running_server(routes) as port:
                st, _, raw = _call(port, "POST", path, {}, headers=POST_CREDS)
                self.assertEqual((st, json.loads(raw)["error"]), (503, "vnc_helper_unavailable"))
                self.assertIsNone(store.build_status()["vnc_active_bookmaker"])
                self.assertFalse(store.build_status()["session_action_active"])
                self.assertTrue(store.build_status()["dry_run"])

    def test_socket_start_lost_reply_keeps_vnc_after_dispatch(self):
        with _tmp_dir() as tmp, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            root = Path(tmp).resolve()
            auth, store, service, _, _, _ = self._make_stack(root)
            sock_path = root / "login.sock"
            listener.bind(str(sock_path))
            listener.listen(1)
            listener.settimeout(3)
            seen = []

            def lose_reply():
                conn, _ = listener.accept()
                with conn, conn.makefile("rb") as reader:
                    req = json.loads(reader.readline(4096))
                    status = store.build_status()
                    seen.append((req, status["vnc_active_bookmaker"], status["session_action_active"]))

            routes = RouteRegistry()
            register_pilot_routes(routes, service, ORIGIN, auth, session_bridge=UnixSocketSessionBridge(sock_path))
            thread = Thread(target=lose_reply, daemon=True)
            thread.start()
            with _running_server(routes) as port:
                st, _, raw = _call(port, "POST", "/api/pilot/session/Tipos/login-start", {}, headers=POST_CREDS)
                self.assertEqual((st, json.loads(raw)["error"]), (503, "vnc_helper_unavailable"))
                thread.join(timeout=3)
                self.assertEqual(seen, [({"action": "login-start", "bookmaker": "Tipos"}, "Tipos", False)])
                self.assertEqual(store.build_status()["vnc_active_bookmaker"], "Tipos")
                self.assertEqual(_call(port, "POST", "/api/pilot/session/NikeSK/check", {}, headers=POST_CREDS)[0], 409)

    def test_reservation_covers_bridge_io_and_uncertain_vnc_until_confirmed_stop(self):
        with _tmp_dir() as tmp:
            root = Path(tmp).resolve()
            _, store, _, bridge, _, routes = self._make_stack(root)
            conflicts = []

            def try_reserve(action, bk):
                try:
                    store.reserve_attempt(
                        attempt_id="20261216-151000_race", execution_id="exec-race", mode="DRY_RUN",
                        started_at=1797424230.0, match_name="A - B", sport="soccer", market="1X2",
                        unverified_pilot_override=False,
                    )
                except PilotConflictError as exc:
                    conflicts.append((action, exc.code))

            with _running_server(routes) as port:
                def post(action):
                    return _call(port, "POST", f"/api/pilot/session/TipsportSK/{action}", {}, headers=POST_CREDS)

                with store.session_action():
                    for action in ("login-start", "check", "logout"):
                        st, _, raw = post(action)
                        self.assertEqual((st, json.loads(raw)["error"]), (409, "execution_in_progress"))
                    self.assertFalse(bridge.calls)
                for action in ("check", "logout"):
                    bridge.on_before_call = try_reserve
                    st, _, raw = post(action)
                    self.assertEqual(st, 200, raw)
                    self.assertNotIn("execution_in_progress", json.loads(raw)["status"]["enable_live_blockers"])
                bridge.on_before_call = try_reserve
                with patch.object(bridge, "vnc_response", {"bookmaker": "NikeSK"}):
                    self.assertEqual(post("login-start")[0], 503)
                self.assertEqual(conflicts, [
                    ("check", "execution_in_progress"), ("logout", "execution_in_progress"),
                    ("login-start", "vnc_login_active"),
                ])
                with patch.object(bridge, "login_stop", return_value={"ok": False, "active": True}):
                    self.assertEqual(post("login-stop")[0], 503)
                self.assertEqual(store.build_status()["vnc_active_bookmaker"], "TipsportSK")
                self.assertEqual(post("logout")[0], 409)
                with patch.object(bridge, "login_stop", return_value={"ok": True, "status": "stopped", "active": False}):
                    self.assertEqual(post("login-stop")[0], 503)
                self.assertEqual(post("login-stop")[0], 200)
                self.assertIsNone(store.build_status()["vnc_active_bookmaker"])
                self.assertEqual(post("check")[0], 200)

    def test_vnc_cache_expires_on_external_stop_for_all_session_books(self):
        with _tmp_dir() as tmp:
            _, store, service, bridge, _, routes = self._make_stack(Path(tmp).resolve())
            bridge.vnc_response = {"port": 5998, "idle_timeout_sec": 180}
            # Simulate status snapshots that omit optional VNC metadata.
            def sparse_status():
                status = store.build_status()
                for sess in status["sessions"].values():
                    for key in list(sess):
                        if key == "vnc" or key.startswith("vnc_"):
                            del sess[key]
                return status

            service.get_status = sparse_status
            with _running_server(routes) as port:
                def vnc(bk):
                    return json.loads(_call(port, "GET", "/api/pilot/status", headers=GET_CREDS)[2])["sessions"][bk]["vnc"]

                for bk in SESSION_BOOKMAKERS:
                    st, _, raw = _call(port, "POST", f"/api/pilot/session/{bk}/login-start", {}, headers=POST_CREDS)
                    if bk == "MonacoBetSK":
                        self.assertEqual((st, json.loads(raw)["error"]), (409, "access_stop"))
                        self.assertFalse(vnc(bk)["active"])
                        continue
                    self.assertEqual(st, 200, raw)
                    self.assertEqual(vnc(bk)["port"], 5998, bk)
                    store.update_session_state(bk, {"status": "logged_out", "login_active": False}, confirmed_vnc_stop=True)
                    self.assertFalse(vnc(bk)["active"])
                    store.update_session_state(bk, {"status": "login_in_progress", "login_active": True})
                    self.assertNotEqual(vnc(bk)["port"], 5998, bk)
                    store.update_session_state(bk, {"status": "logged_out", "login_active": False}, confirmed_vnc_stop=True)

    def test_seven_session_books_manual_actions_pair_guardrails(self) -> None:
        """A registered account under STOP can still terminate VNC."""
        seven = ["FortunaSK", "NikeSK", "Tipos", "TipsportSK", "Synottip", "Stake", "MonacoBetSK"]
        with _tmp_dir() as td:
            td_p = Path(td).resolve()
            os.chmod(td_p, 0o700)
            auth = td_p / "bt.auth"
            _write_auth(auth)
            # 30 s after the fake bridge's 2026-12-16T12:30:00Z checked_at (store rejects >60 s future skew).
            t_day = 1797424230.0

            store = PilotStore(td_p / "pilot.sqlite3", env={"PHASE_B_LIVE_EXECUTION": "0"}, clock=lambda: t_day)
            self.addCleanup(store.close)
            store.update_config({"mode": "dry_run"}, now_ts=t_day)

            custom_store_calls: list[str] = []
            orig_update = store.update_session_state

            def _tracked_update(bookmaker, snapshot, **kwargs):
                custom_store_calls.append(bookmaker)
                return orig_update(bookmaker, snapshot, **kwargs)

            store.update_session_state = _tracked_update

            bridge = _FakeSessionBridge(lambda: t_day)
            exec_calls: list[tuple[str, str | None]] = []
            exec_health_calls: list[str] = []

            class _ExecFake:
                def health(self, *, timeout_sec: float | None = None) -> dict:
                    return {
                        "ok": True,
                        "exec_broker_live_allowed": False,
                        "warm_pool": {
                            "desired_warm": True,
                            "reason": "mode_dry_run",
                            "state": "ready",
                            "browsers": {
                                "FortunaSK": {"state": "ready", "browser_mode": "warm", "parked_url": "about:blank", "rss_mib": 10.0, "tab_count": 1},
                                "NikeSK": {"state": "ready", "browser_mode": "warm", "parked_url": "about:blank", "rss_mib": 10.0, "tab_count": 1},
                            },
                        },
                    }

                def warm_teardown(self, *, bookmaker=None, reason: str = "", holdoff_sec=None, timeout_sec=None) -> dict:
                    exec_calls.append(("warm_teardown", bookmaker))
                    return {"ok": True, "torn_down": ["FortunaSK", "NikeSK"]}

                def check_session_health(self, bookmaker: str, *, timeout_sec: float = 45.0) -> dict:
                    exec_health_calls.append(bookmaker)
                    return {
                        "ok": True,
                        "health": {
                            "bookmaker": bookmaker,
                            "status": "logged_in",
                            "logged_in": True,
                            "healthy": True,
                            "checked_at": t_day,
                            "currency": "EUR", "balance_minor": 3000,
                        },
                    }
            routes = RouteRegistry()
            cleared = []
            from ..execution.pilot_session_keeper import PilotSessionKeeper
            keeper = PilotSessionKeeper(store, bridge, clock=lambda: t_day)
            keeper.clear_alerted = cleared.append
            register_pilot_routes(
                routes,
                store,
                ORIGIN,
                auth,
                session_bridge=bridge,
                session_keeper=keeper,
                exec_client=_ExecFake(),
                clock=lambda: t_day,
            )
            with _running_server(routes) as port:
                # Status exposes all 7 in canonical order with pair-only blockers.
                st_g, _, raw_g = _call(port, "GET", "/api/pilot/status", headers=GET_CREDS)
                self.assertEqual(st_g, 200, raw_g)
                self.assertEqual(list(json.loads(raw_g)["sessions"].keys()), seven)
                self.assertTrue(all(f"session_{bk}_not_logged_in" not in json.loads(raw_g)["enable_live_blockers"] for bk in seven[2:]))
                keepalive_st, _, raw_ka = _call(port, "POST", "/api/pilot/sessions/keepalive", body={"bookmaker": "Tipos"}, headers=POST_CREDS)
                self.assertEqual(keepalive_st, 400, raw_ka)
                self.assertEqual(json.loads(raw_ka)["error"], "invalid_bookmaker")

                # Non-pair books release the pool but never become a warm/exec target.
                samples = _adapter_checks(bridge)
                for bk in ("Tipos", "TipsportSK", "Synottip", "Stake", "MonacoBetSK"):
                    original = bridge.check_responses[bk]
                    bridge.check_responses[bk] = samples[bk]
                    exec_calls.clear()
                    exec_health_calls.clear()
                    custom_store_calls.clear()
                    bridge.calls.clear()
                    st_c, _, raw_c = _call(port, "POST", f"/api/pilot/session/{bk}/check", body={}, headers=POST_CREDS)
                    if bk == "MonacoBetSK":
                        self.assertEqual((st_c, json.loads(raw_c)["error"]), (409, "access_stop"))
                        for act in ("login-start", "logout"):
                            code, _, body = _call(port, "POST", f"/api/pilot/session/{bk}/{act}", {}, headers=POST_CREDS)
                            self.assertEqual((code, json.loads(body)["error"]), (409, "access_stop"))
                        self.assertEqual((exec_calls, exec_health_calls, custom_store_calls, bridge.calls), ([], [], [], []))
                        code, _, _ = _call(port, "POST", f"/api/pilot/session/{bk}/login-stop", {}, headers=POST_CREDS)
                        self.assertEqual(code, 200)
                        self.assertNotIn(("check", bk), bridge.calls)
                        continue
                    self.assertEqual(st_c, 200, (bk, raw_c))
                    self.assertEqual(cleared.pop(), bk)
                    self.assertNotIn(f"SECRET-COOKIE-{bk.upper()}".encode(), raw_c)
                    self.assertEqual(json.loads(raw_c)["session"]["balance_minor"], 5000)
                    self.assertEqual(bridge.calls, [("check", bk)])
                    self.assertEqual(exec_calls, [("warm_teardown", None)], bk)
                    self.assertEqual(exec_health_calls, [], bk)
                    self.assertEqual(custom_store_calls, [bk], bk)
                    st_s, _, raw_s = _call(port, "GET", "/api/pilot/status", headers=GET_CREDS)
                    self.assertEqual(json.loads(raw_s)["sessions"][bk]["balance_minor"], 5000)

                    bridge.check_responses[bk] = original
                    for act in ("login-start", "login-stop", "logout"):
                        exec_calls.clear()
                        stx, _, rawx = _call(port, "POST", f"/api/pilot/session/{bk}/{act}", body={}, headers=POST_CREDS)
                        self.assertEqual(stx, 200, (bk, act, rawx))
                        self.assertEqual(exec_calls, [] if act == "login-stop" else [("warm_teardown", None)], (bk, act))
                        self.assertTrue(json.loads(rawx)["status"]["dry_run"])
                        if act == "logout":
                            self.assertEqual(cleared.pop(), bk)
                            self.assertFalse(json.loads(rawx)["pilot_disabled"])
                            self.assertTrue(json.loads(rawx)["cookies_wiped"])

                # Store failures fail closed instead of route cache fallback.
                orig_update_fail = store.update_session_state

                def _boom_update(bookmaker, snapshot, **kwargs):
                    if bookmaker == "Tipos":
                        raise RuntimeError("store_offline")
                    return orig_update_fail(bookmaker, snapshot, **kwargs)

                store.update_session_state = _boom_update
                try:
                    st_f, _, raw_f = _call(port, "POST", "/api/pilot/session/Tipos/check", body={}, headers=POST_CREDS)
                    self.assertEqual(st_f, 503, raw_f)
                finally:
                    store.update_session_state = orig_update_fail

                # Wrong-book bridge reply for check -> 503, no state write.
                orig_check = bridge.check
                bridge.check = lambda bk: {"bookmaker": "FortunaSK", "logged_in": True, "status": "logged_in", "checked_at": t_day}
                try:
                    st_w, _, raw_w = _call(port, "POST", "/api/pilot/session/Tipos/check", body={}, headers=POST_CREDS)
                    self.assertEqual(st_w, 503, raw_w)
                    self.assertEqual(json.loads(raw_w)["error"], "wrong_bookmaker_reply")
                finally:
                    bridge.check = orig_check

                # Wrong-book bridge reply for login-start -> 503.
                orig_ls = bridge.login_start
                bridge.login_start = lambda bk: {"bookmaker": "NikeSK", "bind": "127.0.0.1:5999", "port": 5999}
                try:
                    st_w2, _, raw_w2 = _call(port, "POST", "/api/pilot/session/Tipos/login-start", body={}, headers=POST_CREDS)
                    self.assertEqual(st_w2, 503, raw_w2)
                    self.assertEqual(json.loads(raw_w2)["error"], "wrong_bookmaker_reply")
                finally:
                    bridge.login_start = orig_ls

                # Wrong-book bridge reply for login-stop -> 503.
                orig_stop = bridge.login_stop
                bridge.login_stop = lambda bk: {"bookmaker": "NikeSK", "ok": True, "stopped": True}
                try:
                    st_w3, _, raw_w3 = _call(port, "POST", "/api/pilot/session/Tipos/login-stop", body={}, headers=POST_CREDS)
                    self.assertEqual(st_w3, 503, raw_w3)
                    self.assertEqual(json.loads(raw_w3)["error"], "wrong_bookmaker_reply")
                finally:
                    bridge.login_stop = orig_stop

                self.assertEqual(store.build_status()["vnc_active_bookmaker"], "Tipos")
                self.assertEqual(_call(port, "POST", "/api/pilot/session/Tipos/login-stop", {}, headers=POST_CREDS)[0], 200)

                # Wrong-book bridge reply for logout -> 503.
                orig_logout = bridge.logout
                bridge.logout = lambda bk: {"bookmaker": "NikeSK", "status": "logged_out"}
                try:
                    st_w4, _, raw_w4 = _call(port, "POST", "/api/pilot/session/Tipos/logout", body={}, headers=POST_CREDS)
                    self.assertEqual(st_w4, 503, raw_w4)
                    self.assertEqual(json.loads(raw_w4)["error"], "wrong_bookmaker_reply")
                finally:
                    bridge.logout = orig_logout

                # Concurrency: Tipos VNC blocks every other book's start/check/keepalive,
                # and login-stop must target its owner.
                st_t, _, raw_t = _call(port, "POST", "/api/pilot/session/Tipos/login-start", body={}, headers=POST_CREDS)
                self.assertEqual(st_t, 200, raw_t)
                self.assertEqual(json.loads(raw_t)["status"]["vnc_active_bookmaker"], "Tipos")
                for other in ("FortunaSK", "NikeSK", "TipsportSK", "Synottip", "Stake", "MonacoBetSK"):
                    st_x, _, raw_x = _call(port, "POST", f"/api/pilot/session/{other}/login-start", body={}, headers=POST_CREDS)
                    self.assertEqual(st_x, 409, (other, raw_x))
                    stopped = other == "MonacoBetSK"
                    self.assertEqual(json.loads(raw_x)["error"], "access_stop" if stopped else "vnc_session_already_active")
                    if not stopped:
                        self.assertEqual(json.loads(raw_x)["active_bookmaker"], "Tipos")
                    st_chk, _, raw_chk = _call(port, "POST", f"/api/pilot/session/{other}/check", body={}, headers=POST_CREDS)
                    self.assertEqual(st_chk, 409, (other, raw_chk))
                    self.assertEqual(json.loads(raw_chk)["error"], "access_stop" if stopped else "vnc_login_active")
                    st_stop, _, raw_stop = _call(port, "POST", f"/api/pilot/session/{other}/login-stop", body={}, headers=POST_CREDS)
                    self.assertEqual(st_stop, 409, (other, raw_stop))
                    self.assertEqual(json.loads(raw_stop)["error"], "vnc_session_active")
                    self.assertEqual(json.loads(raw_stop)["active_bookmaker"], "Tipos")
                    st_logout, _, raw_logout = _call(port, "POST", f"/api/pilot/session/{other}/logout", body={}, headers=POST_CREDS)
                    self.assertEqual(st_logout, 409, (other, raw_logout))
                    self.assertEqual(json.loads(raw_logout)["error"], "access_stop" if stopped else "vnc_login_active")
                    if not stopped:
                        self.assertEqual(json.loads(raw_logout)["active_bookmaker"], "Tipos")
                st_k, _, raw_k = _call(port, "POST", "/api/pilot/sessions/keepalive", body={}, headers=POST_CREDS)
                self.assertEqual(st_k, 409, raw_k)
                self.assertEqual(json.loads(raw_k)["error"], "vnc_session_active")
                self.assertEqual(json.loads(raw_k)["active_bookmaker"], "Tipos")

                st_owner_stop, _, raw_owner_stop = _call(port, "POST", "/api/pilot/session/Tipos/login-stop", body={}, headers=POST_CREDS)
                self.assertEqual(st_owner_stop, 200, raw_owner_stop)


    def test_r29c_three_slot_warm_teardown_contract(self) -> None:
        t_day = 1797418800.0  # 2026-12-16 12:00:00 Europe/Bratislava
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td).resolve()
            os.chmod(td_p, 0o700)
            auth = td_p / "bt.auth"
            _write_auth(auth)
            store = PilotStore(td_p / "pilot.sqlite3", env={"PHASE_B_LIVE_EXECUTION": "0"}, clock=lambda: t_day)
            try:
                store.update_config({"mode": "dry_run"}, now_ts=t_day)
                bridge_calls: list[tuple[str, str]] = []
                td_resp: list[dict] = [{}]
                td_reasons: list[tuple[str | None, str]] = []

                class _Bridge:
                    def login_start(self, bk: str) -> dict:
                        bridge_calls.append(("login_start", bk))
                        return {
                            "ok": True,
                            "bookmaker": bk,
                            "bind": "127.0.0.1:5999",
                            "port": 5999,
                            "url": "http://127.0.0.1:6080/vnc.html",
                            "ssh_tunnel_cmd": "ssh -L 6080:127.0.0.1:6080 proxmox2",
                        }

                    def login_stop(self, bk: str) -> dict:
                        bridge_calls.append(("login_stop", bk))
                        return _vnc_receipt(bk, t_day, stopped=True)

                    def login_status(self, bk: str) -> dict:
                        return _vnc_receipt(bk, t_day, stopped=False)

                class _Exec:
                    def health(self, *, timeout_sec: float | None = None) -> dict:
                        del timeout_sec
                        return {"ok": True, "exec_broker_live_allowed": False, "warm_pool": {"state": "ready", "desired_warm": True}}

                    def warm_teardown(self, *, bookmaker=None, reason: str = "", holdoff_sec=None, timeout_sec=None) -> dict:
                        del holdoff_sec, timeout_sec
                        td_reasons.append((bookmaker, reason))
                        return dict(td_resp[0])

                routes = RouteRegistry()
                register_pilot_routes(
                    routes,
                    store,
                    ORIGIN,
                    auth,
                    session_bridge=_Bridge(),
                    exec_client=_Exec(),
                    clock=lambda: t_day,
                )
                with _running_server(routes) as port:
                    off_pool = {
                        "state": "off",
                        "desired_warm": False,
                        "browsers": {
                            "FortunaSK": {"state": "off"},
                            "NikeSK": {"state": "off"},
                            "Tipos": {"state": "off"},
                        },
                    }
                    # Happy path: 3-slot warm_teardown allowed for both FortunaSK and Tipos login-start
                    for bk in ("FortunaSK", "Tipos"):
                        bridge_calls.clear()
                        td_resp[0] = {
                            "ok": True,
                            "torn_down": ["FortunaSK", "NikeSK", "Tipos"],
                            "warm_pool": off_pool,
                        }
                        st, _, raw = _call(port, "POST", f"/api/pilot/session/{bk}/login-start", body={}, headers=POST_CREDS)
                        self.assertEqual(st, 200, (bk, raw))
                        self.assertEqual(bridge_calls, [("login_start", bk)])
                        st_stop, _, raw_stop = _call(port, "POST", f"/api/pilot/session/{bk}/login-stop", body={}, headers=POST_CREDS)
                        self.assertEqual(st_stop, 200, (bk, raw_stop))

                    # Fail-closed 503 cases (0 bridge calls)
                    bad_cases = [
                        (
                            "tipos_still_ready",
                            {
                                "ok": True,
                                "torn_down": ["FortunaSK", "NikeSK", "Tipos"],
                                "warm_pool": {
                                    "state": "off",
                                    "desired_warm": False,
                                    "browsers": {
                                        "FortunaSK": {"state": "off"},
                                        "NikeSK": {"state": "off"},
                                        "Tipos": {"state": "ready"},
                                    },
                                },
                            },
                        ),
                        (
                            "unknown_bookmaker",
                            {
                                "ok": True,
                                "torn_down": ["FortunaSK", "NikeSK", "BogusSK"],
                                "warm_pool": off_pool,
                            },
                        ),
                        (
                            "tier23_still_ready",
                            {
                                "ok": True,
                                "torn_down": ["FortunaSK", "NikeSK", "Tipos", "Synottip", "Stake"],
                                "warm_pool": {
                                    "state": "off",
                                    "desired_warm": False,
                                    "browsers": {
                                        "FortunaSK": {"state": "off"},
                                        "NikeSK": {"state": "off"},
                                        "Tipos": {"state": "off"},
                                        "Synottip": {"state": "off"},
                                        "Stake": {"state": "ready"},
                                    },
                                },
                            },
                        ),
                        (
                            "duplicate_bookmaker",
                            {
                                "ok": True,
                                "torn_down": ["FortunaSK", "NikeSK", "Tipos", "Tipos"],
                                "warm_pool": off_pool,
                            },
                        ),
                    ]
                    for label, payload in bad_cases:
                        bridge_calls.clear()
                        td_resp[0] = payload
                        st, _, raw = _call(port, "POST", "/api/pilot/session/FortunaSK/login-start", body={}, headers=POST_CREDS)
                        self.assertEqual(st, 503, (label, raw))
                        self.assertEqual(json.loads(raw)["error"], "warm_teardown_failed", label)
                        self.assertEqual(bridge_calls, [], label)

                    # R30: 2/3/4/5/7-slot valid subsets containing ALLOWED_BOOKMAKERS all succeed.
                    for torn_list in (
                        ["FortunaSK", "NikeSK"],
                        ["FortunaSK", "NikeSK", "Tipos"],
                        ["FortunaSK", "NikeSK", "Tipos", "Synottip"],
                        ["FortunaSK", "NikeSK", "Tipos", "Synottip", "MonacoBetSK"],
                        ["FortunaSK", "NikeSK", "Tipos", "Synottip", "MonacoBetSK", "Stake", "TipsportSK"],
                    ):
                        bridge_calls.clear()
                        td_resp[0] = {
                            "ok": True,
                            "torn_down": torn_list,
                            "warm_pool": {
                                "state": "off",
                                "desired_warm": False,
                                "browsers": {bk: {"state": "off"} for bk in torn_list},
                            },
                        }
                        st, _, raw = _call(port, "POST", "/api/pilot/session/FortunaSK/login-start", body={}, headers=POST_CREDS)
                        self.assertEqual(st, 200, (torn_list, raw))
                        self.assertEqual(bridge_calls, [("login_start", "FortunaSK")])
                        st_stop, _, raw_stop = _call(port, "POST", "/api/pilot/session/FortunaSK/login-stop", body={}, headers=POST_CREDS)
                        self.assertEqual(st_stop, 200, (torn_list, raw_stop))

                    # R32 P0-1: vnc_login_start:Synottip succeeds on 1st try with Tier-2/3 slots all "off"
                    # and STILL fails closed with 503 if any torn-down slot is missing or not "off".
                    tier23_torn = ["FortunaSK", "NikeSK", "Tipos", "Synottip", "MonacoBetSK", "TipsportSK"]
                    td_reasons.clear()
                    bridge_calls.clear()
                    td_resp[0] = {
                        "ok": True,
                        "torn_down": tier23_torn,
                        "warm_pool": {
                            "state": "off",
                            "desired_warm": False,
                            "browsers": {bk: {"state": "off"} for bk in tier23_torn},
                        },
                    }
                    st, _, raw = _call(port, "POST", "/api/pilot/session/Synottip/login-start", body={}, headers=POST_CREDS)
                    self.assertEqual(st, 200, raw)
                    self.assertEqual(td_reasons, [(None, "vnc_login_start:Synottip")])
                    self.assertEqual(bridge_calls, [("login_start", "Synottip")])
                    st_stop, _, raw_stop = _call(port, "POST", "/api/pilot/session/Synottip/login-stop", body={}, headers=POST_CREDS)
                    self.assertEqual(st_stop, 200, raw_stop)

                    for label, bad_browsers in (
                        ("missing_synottip", {bk: {"state": "off"} for bk in tier23_torn if bk != "Synottip"}),
                        ("missing_monacobet", {bk: {"state": "off"} for bk in tier23_torn if bk != "MonacoBetSK"}),
                        (
                            "tipsport_error",
                            {bk: {"state": "error" if bk == "TipsportSK" else "off"} for bk in tier23_torn},
                        ),
                        (
                            "synottip_ready",
                            {bk: {"state": "ready" if bk == "Synottip" else "off"} for bk in tier23_torn},
                        ),
                    ):
                        bridge_calls.clear()
                        td_reasons.clear()
                        td_resp[0] = {
                            "ok": True,
                            "torn_down": tier23_torn,
                            "warm_pool": {
                                "state": "off",
                                "desired_warm": False,
                                "browsers": bad_browsers,
                            },
                        }
                        st, _, raw = _call(port, "POST", "/api/pilot/session/Synottip/login-start", body={}, headers=POST_CREDS)
                        self.assertEqual(st, 503, (label, raw))
                        self.assertEqual(json.loads(raw)["error"], "warm_teardown_failed", label)
                        self.assertEqual(td_reasons, [(None, "vnc_login_start:Synottip")], label)
                        self.assertEqual(bridge_calls, [], label)
            finally:
                store.close()

    def test_r30_sync_warm_pool_passes_logged_in_bookmakers_and_typeerror_fallback(self) -> None:
        t_day = 1797418800.0  # 2026-12-16 12:00:00 Europe/Bratislava
        for stub_kind in ("modern", "no_logged_in_kw", "legacy_minimal"):
            with self.subTest(stub_kind=stub_kind):
                with tempfile.TemporaryDirectory() as td:
                    td_p = Path(td).resolve()
                    os.chmod(td_p, 0o700)
                    auth = td_p / "bt.auth"
                    _write_auth(auth)
                    store = PilotStore(td_p / "pilot.sqlite3", env={"PHASE_B_LIVE_EXECUTION": "0"}, clock=lambda: t_day)
                    try:
                        for bk in ("FortunaSK", "NikeSK", "Tipos", "Synottip", "Stake"):
                            store.update_session_state(bk, {"status": "logged_in", "logged_in": True, "last_checked_at": t_day}, now_ts=t_day)
                        store.update_session_state("MonacoBetSK", {"status": "logged_out", "logged_in": False, "last_checked_at": t_day}, now_ts=t_day)
                        store.update_session_state("TipsportSK", {"status": "logged_out", "logged_in": False, "last_checked_at": t_day}, now_ts=t_day)
                        done = threading.Event()
                        calls: list[dict] = []

                        class _ExecModern:
                            def health(self, *, timeout_sec: float | None = None) -> dict:
                                del timeout_sec
                                return {"ok": True, "exec_broker_live_allowed": False, "warm_pool": {"state": "off", "desired_warm": False}}

                            def warm_sync(self, desired_warm: bool, *, reason: str = "", blocking: bool = False, clear_holdoff: bool = False, logged_in_bookmakers=None) -> dict:
                                calls.append({
                                    "desired": desired_warm,
                                    "reason": reason,
                                    "blocking": blocking,
                                    "clear_holdoff": clear_holdoff,
                                    "logged_in_bookmakers": logged_in_bookmakers,
                                })
                                if clear_holdoff:
                                    done.set()
                                return {"ok": True}

                        class _ExecNoLoggedIn:
                            def health(self, *, timeout_sec: float | None = None) -> dict:
                                del timeout_sec
                                return {"ok": True, "exec_broker_live_allowed": False, "warm_pool": {"state": "off", "desired_warm": False}}

                            def warm_sync(self, desired_warm: bool, *, reason: str = "", blocking: bool = False, clear_holdoff: bool = False) -> dict:
                                calls.append({
                                    "desired": desired_warm,
                                    "reason": reason,
                                    "blocking": blocking,
                                    "clear_holdoff": clear_holdoff,
                                })
                                if clear_holdoff:
                                    done.set()
                                return {"ok": True}

                        class _ExecLegacyMinimal:
                            def health(self, *, timeout_sec: float | None = None) -> dict:
                                del timeout_sec
                                return {"ok": True, "exec_broker_live_allowed": False, "warm_pool": {"state": "off", "desired_warm": False}}

                            def warm_sync(self, desired_warm: bool, *, reason: str = "", blocking: bool = False) -> dict:
                                calls.append({"desired": desired_warm, "reason": reason, "blocking": blocking})
                                done.set()
                                return {"ok": True}

                        exec_obj = {
                            "modern": _ExecModern(),
                            "no_logged_in_kw": _ExecNoLoggedIn(),
                            "legacy_minimal": _ExecLegacyMinimal(),
                        }[stub_kind]
                        routes = RouteRegistry()
                        register_pilot_routes(routes, store, ORIGIN, auth, exec_client=exec_obj, clock=lambda: t_day)
                        with _running_server(routes) as port:
                            st, _, raw = _call(port, "POST", "/api/pilot/config", body={"mode": "dry_run"}, headers=POST_CREDS)
                            self.assertEqual(st, 200, raw)
                            self.assertTrue(done.wait(timeout=3.0), f"warm_sync was not invoked for {stub_kind}")
                            self.assertGreaterEqual(len(calls), 1)
                            last = calls[-1]
                            self.assertTrue(last["desired"])
                            self.assertFalse(last["blocking"])
                            if stub_kind == "modern":
                                self.assertTrue(any(c["clear_holdoff"] for c in calls))
                                self.assertTrue(all(
                                    set(c["logged_in_bookmakers"]) == {"FortunaSK", "NikeSK", "Tipos", "Synottip", "Stake"}
                                    for c in calls
                                ))
                            elif stub_kind == "no_logged_in_kw":
                                self.assertTrue(any(c["clear_holdoff"] for c in calls))
                    finally:
                        store.close()


    def _assert_check_cash(self, routes, store, book, *, expected=None, logged_in=True):
        """Check the persisted result and both registered response paths without printing money."""
        post = routes.post_handler(f"/api/pilot/session/{book}/check")[0]
        code, wire, *_ = post(b"{}", {}, POST_CREDS)
        self.assertEqual(code, 200)
        result = json.loads(wire)
        session = store.get_session(book)
        self.assertEqual(session.logged_in, logged_in)
        self.assertTrue(session.balance_minor == expected)
        code, wire, *_ = routes.get_handler("/api/pilot/status")({}, GET_CREDS)
        self.assertEqual(code, 200)
        for item in (result["session"], result["status"]["sessions"][book], json.loads(wire)["sessions"][book]):
            self.assertEqual(item["logged_in"], logged_in)
            self.assertTrue(item["balance_minor"] == expected)
            for key in ("balance_eur", "balance_display"):
                self.assertEqual(item[key] is not None, expected is not None)

    def test_ownerless_checks_preserve_login_without_account_cash(self):
        from enum import Enum as _Enum
        from ..execution.pilot_session_keeper import PilotSessionKeeper, _parse_balance_minor

        class _FakeHealthStatus(str, _Enum):
            HEALTHY = "HEALTHY"

        enum_reply = {
                "logged_in": True,
                "status": _FakeHealthStatus.HEALTHY,
                "last_checked_at": "2026-12-16T12:30:00Z",
                "currency": "EUR", "balance_cents": 1500,
            }
        now = 1797424200.0
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _, store, _, bridge, _, routes = self._make_stack(root, clock=lambda: now)
        self.assertEqual(set(bridge.check_responses), set(SESSION_BOOKMAKERS))
        samples = _health_samples()
        self.assertEqual(set(samples), set(SESSION_BOOKMAKERS))
        cases = [("cli", book, reply) for book, reply in bridge.check_responses.items()]
        cases.append(("enum", "FortunaSK", enum_reply))
        for source, book, reply in cases:
            with self.subTest(source=source, book=book), patch.dict(bridge.check_responses, {book: reply}):
                self.assertNotIn("bookmaker", reply)
                normalized = normalize_check_session_payload(book, reply, now_ts=now + 1)
                self.assertTrue(normalized["logged_in"])
                self.assertEqual(normalized["last_checked_at"], now)
                self.assertTrue(normalized["balance_minor"] is None)
                self.assertTrue(_parse_balance_minor(reply, now) is None)
                amount = samples[book]["balance_minor"]
                self.assertTrue(_parse_balance_minor(samples[book], now) == amount)
                keeper = PilotSessionKeeper(store, bridge, clock=lambda: now)
                if keeper.access_stopped(book):
                    # A stopped session must reject the check before reading either fixture.
                    before = store.get_session(book)
                    post = routes.post_handler(f"/api/pilot/session/{book}/check")[0]
                    code, wire, *_ = post(b"{}", {}, POST_CREDS)
                    self.assertEqual((code, json.loads(wire)["error"]), (409, "access_stop"))
                    with store.session_io():
                        _, called = keeper._keepalive_one(book, now=now, force=True)
                    self.assertFalse(called)
                    self.assertTrue(store.get_session(book) == before and before.balance_minor is None)
                    code, wire, *_ = routes.get_handler("/api/pilot/status")({}, GET_CREDS)
                    self.assertEqual(code, 200)
                    item = json.loads(wire)["sessions"][book]
                    self.assertTrue(item["access_stopped"] and not item["logged_in"])
                    self.assertTrue(all(item[k] is None for k in ("balance_minor", "balance_eur", "balance_display")))
                    continue

                # First prove this book can carry current cash, then replace it with the original reply.
                with patch.dict(bridge.check_responses, samples):
                    with store.session_io():
                        _, called = keeper._keepalive_one(book, now=now, force=True)
                    self.assertTrue(called)
                    self.assertTrue(store.get_session(book).balance_minor == amount)
                    self._assert_check_cash(routes, store, book, expected=amount)
                self._assert_check_cash(routes, store, book)
                # The ownerless recheck can neither refresh the independent login nor add cash.
                keeper = PilotSessionKeeper(store, bridge, clock=lambda: now + 1)
                with store.session_io():
                    _, called = keeper._keepalive_one(book, now=now + 1, force=True)
                self.assertTrue(called)
                session = store.get_session(book)
                self.assertTrue(session.logged_in and session.balance_minor is None)
                self.assertEqual(session.checked_at, now)

    def test_check_cash_requires_matching_source_owner_currency_and_clock(self):
        now = 1797424230.0
        book = "FortunaSK"
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _, store, _, bridge, _, routes = self._make_stack(root, clock=lambda: now)
        samples = _health_samples()
        good = samples[book]
        for field in ("bookmaker", "currency", "checked_at"):
            with self.subTest(missing=field):
                bridge.check_responses[book] = good
                self._assert_check_cash(routes, store, book, expected=good["balance_minor"])
                bridge.check_responses[book] = {k: v for k, v in good.items() if k != field}
                self._assert_check_cash(routes, store, book)

        # A reply for another book is a transport error and must not overwrite the previous state.
        before = store.get_session(book)
        bridge.check_responses[book] = samples["NikeSK"]
        post = routes.post_handler(f"/api/pilot/session/{book}/check")[0]
        code, wire, *_ = post(b"{}", {}, POST_CREDS)
        self.assertEqual((code, json.loads(wire)["error"]), (503, "wrong_bookmaker_reply"))
        self.assertTrue(store.get_session(book) == before)

        for case, change, logged_in in (
            ("foreign", {"currency": "USD"}, True),
            ("conflicting_currency", {"balance_currency": "USD"}, True),
            ("other_owner", {"metadata": {"bookmaker": "NikeSK"}}, True),
            ("missing_check_clock", {"checked_at": None}, False),
            ("conflicting_clocks", {"observed_at": now}, False),
            ("stale", {"checked_at": now - store.max_session_age_sec - 1}, False),
        ):
            with self.subTest(case=case):
                bridge.check_responses[book] = {**good, **change}
                self._assert_check_cash(routes, store, book, logged_in=logged_in)

    def _automation_routes(
        self, root: Path, service, *, exec_client=None, dispatcher_running=None,
        search_running=None, clock=None,
    ):
        """Fresh RouteRegistry per call: the exec-health cache is closure state (4 s TTL)."""
        auth_file = root / "owner.sha256"
        _write_auth(auth_file)
        routes = RouteRegistry()
        register_pilot_routes(
            routes, service, ORIGIN, auth_file,
            exec_client=exec_client, dispatcher_running=dispatcher_running,
            search_running=search_running,
            clock=clock or (lambda: 1797424230.0),
        )
        return routes

    def _get_automation(self, routes) -> dict:
        with _running_server(routes) as port:
            st, _, raw = _call(port, "GET", "/api/pilot/status", headers=GET_CREDS)
            self.assertEqual(st, 200, raw)
            body = json.loads(raw)
        self.assertIn("automation", body)
        return body

    def test_status_automation_saved_dry_run_is_not_a_running_automation(self):
        """A persisted dry_run flag must never be presented as a prepared automation."""
        with _tmp_dir() as tmp:
            root = Path(tmp).resolve()
            os.chmod(root, 0o700)
            now = 1797424230.0
            _auth, store, wrapper, _bridge, _audit_dir, routes = self._make_stack(root, clock=lambda: now)
            with _running_server(routes) as port:
                # Mode off: nothing saved, nothing running.
                body = json.loads(_call(port, "GET", "/api/pilot/status", headers=GET_CREDS)[2])
                auto = body["automation"]
                self.assertEqual(body["mode"], "off")
                self.assertEqual(auto["state"], "off")
                self.assertEqual(auto["reason"], "mode_off")
                self.assertFalse(auto["ready"] or auto["dispatcher_running"] or auto["exec_available"])
                self.assertEqual(auto["label_sk"], "Automatika vypnutá")

                # Save dry_run via the real config endpoint: still no exec client
                # and no dispatcher callback, so the UI must not show success.
                st, _, raw = _call(port, "POST", "/api/pilot/config", {"mode": "dry_run"}, headers=POST_CREDS)
                self.assertEqual(st, 200, raw)
                status = json.loads(raw)["status"]
                self.assertTrue(status["dry_run"])
                self.assertEqual(status["mode"], "dry_run")
                auto = status["automation"]
                self.assertEqual(auto["state"], "saved_not_running")
                self.assertEqual(auto["reason"], "dispatcher_not_running")
                self.assertFalse(auto["ready"])
                self.assertFalse(auto["dispatcher_running"])
                self.assertFalse(auto["exec_available"])
                self.assertIn("DRY-RUN", auto["label_sk"])
                self.assertIn("uložený", auto["label_sk"])
                self.assertIn("nebeží", auto["label_sk"])

                # GET status agrees with the POST response.
                auto = json.loads(_call(port, "GET", "/api/pilot/status", headers=GET_CREDS)[2])["automation"]
                self.assertEqual(auto["state"], "saved_not_running")
                self.assertFalse(auto["ready"])
            self.assertTrue(store.get_config().dry_run)

    def test_status_automation_ready_only_with_dispatcher_and_healthy_exec(self):
        """Ready requires: callback returning True AND configured, healthy exec broker."""
        with _tmp_dir() as tmp:
            root = Path(tmp).resolve()
            os.chmod(root, 0o700)
            now = 1797424230.0
            store = PilotStore(
                root / "pilot_dir" / "pilot.sqlite3",
                reset_live_on_boot=True,
                env={"PHASE_B_LIVE_EXECUTION": "0"},
                clock=lambda: now,
            )
            self.addCleanup(store.close)
            store.update_config({"mode": "dry_run"})
            service = _RevokingPilotServiceWrapper(store)
            health_reply = {"ok": True, "exec_broker_live_allowed": False, "warm_pool": None}

            def health(**_kwargs):
                if isinstance(health_reply["ok"], Exception):
                    raise health_reply["ok"]
                return dict(health_reply)

            client = SimpleNamespace(health=health)

            def automation_for(dispatcher_running, *, search_running=lambda: True):
                routes = self._automation_routes(
                    root, service, exec_client=client,
                    dispatcher_running=dispatcher_running,
                    search_running=search_running,
                    clock=lambda: now,
                )
                return self._get_automation(routes)["automation"]

            # No callback wired -> fail closed even with a healthy exec broker.
            auto = automation_for(None)
            self.assertFalse(auto["dispatcher_running"])
            self.assertTrue(auto["exec_available"])
            self.assertEqual((auto["state"], auto["reason"]), ("saved_not_running", "dispatcher_not_running"))
            self.assertFalse(auto["ready"])

            # Explicit False, an exception and a truthy non-True result all fail closed.
            for bad_callback in (lambda: False, lambda: 1, lambda: "yes"):
                with self.subTest(callback=bad_callback):
                    auto = automation_for(bad_callback)
                    self.assertFalse(auto["dispatcher_running"])
                    self.assertFalse(auto["ready"])
                    self.assertEqual(auto["reason"], "dispatcher_not_running")

            def boom():
                raise RuntimeError("dispatcher probe failed")

            auto = automation_for(boom)
            self.assertFalse(auto["dispatcher_running"])
            self.assertFalse(auto["ready"])
            self.assertEqual(auto["reason"], "dispatcher_not_running")

            # Dispatcher running + healthy exec + saved dry_run -> genuinely ready.
            auto = automation_for(lambda: True)
            self.assertTrue(auto["dispatcher_running"])
            self.assertTrue(auto["exec_available"])
            self.assertEqual((auto["state"], auto["reason"]), ("ready", None))
            self.assertTrue(auto["ready"])
            self.assertEqual(auto["label_sk"], "DRY-RUN pripravený")

            # Exec broker reports not ok -> never a successful run.
            health_reply["ok"] = False
            auto = automation_for(lambda: True)
            self.assertTrue(auto["dispatcher_running"])
            self.assertFalse(auto["exec_available"])
            self.assertEqual((auto["state"], auto["reason"]), ("saved_not_running", "exec_unavailable"))
            self.assertFalse(auto["ready"])

            # Exec health probe raising -> fail closed as unavailable.
            health_reply["ok"] = RuntimeError("broker down")
            auto = automation_for(lambda: True)
            self.assertFalse(auto["exec_available"])
            self.assertEqual(auto["reason"], "exec_unavailable")
            self.assertFalse(auto["ready"])

            # HALT wins over everything: never ready, never a successful run.
            health_reply["ok"] = True
            store.latch_halt(code="OPERATOR_EMERGENCY_STOP", reason="test stop")
            routes = self._automation_routes(root, service, exec_client=client,
                                             dispatcher_running=lambda: True,
                                             search_running=lambda: True, clock=lambda: now)
            body = self._get_automation(routes)
            self.assertEqual(body["mode"], "halted")
            self.assertTrue(body["halted"])
            auto = body["automation"]
            self.assertEqual((auto["state"], auto["reason"]), ("halted", "halted"))
            self.assertFalse(auto["ready"])
            self.assertEqual(auto["label_sk"], "Automatika zastavená chybou")

    def test_status_automation_live_never_shows_success_with_blockers(self):
        """LIVE readiness additionally needs the broker live allowance and clear live gates."""
        with _tmp_dir() as tmp:
            root = Path(tmp).resolve()
            os.chmod(root, 0o700)
            now = 1797424230.0
            auth_file = root / "owner.sha256"
            _write_auth(auth_file)

            def live_service(logged_in: bool):
                sessions = {
                    bk: ({"status": "logged_in", "logged_in": True, "last_checked_at": now}
                         if logged_in else {"status": "logged_out", "logged_in": False})
                    for bk in ("FortunaSK", "NikeSK")
                }
                raw = {
                    "now": now, "mode": "live", "live_enabled": True, "dry_run": False,
                    "master_env_live_allowed": True, "halted": False, "sessions": sessions,
                }
                return SimpleNamespace(get_status=lambda: dict(raw))

            def live_automation(
                service, *, live_allowed, dispatcher_running=lambda: True, search_running=lambda: True,
            ):
                client = SimpleNamespace(
                    health=lambda **_kw: {"ok": True, "exec_broker_live_allowed": live_allowed, "warm_pool": None}
                )
                routes = self._automation_routes(
                    root, service, exec_client=client,
                    dispatcher_running=dispatcher_running,
                    search_running=search_running,
                    clock=lambda: now,
                )
                return self._get_automation(routes)

            # Live saved, dispatcher running, exec healthy, but sessions logged out
            # -> live blockers exist, so no successful run may be shown.
            body = live_automation(live_service(logged_in=False), live_allowed=True)
            self.assertEqual(body["mode"], "live")
            self.assertFalse(body["can_enable_live"])
            auto = body["automation"]
            self.assertTrue(auto["dispatcher_running"])
            self.assertTrue(auto["exec_available"])
            self.assertEqual((auto["state"], auto["reason"]), ("saved_not_running", "live_blocked"))
            self.assertFalse(auto["ready"])
            self.assertIn("LIVE", auto["label_sk"])
            self.assertIn("nebeží", auto["label_sk"])

            # Broker forbids live even with clear gates -> still not ready.
            body = live_automation(live_service(logged_in=True), live_allowed=False)
            self.assertFalse(body["can_enable_live"])
            self.assertIn("exec_broker_live_disabled", body["enable_live_blockers"])
            auto = body["automation"]
            self.assertEqual((auto["state"], auto["reason"]), ("saved_not_running", "live_blocked"))
            self.assertFalse(auto["ready"])

            # All conditions met: clear gates, broker live allowance, dispatcher running.
            body = live_automation(live_service(logged_in=True), live_allowed=True)
            self.assertTrue(body["can_enable_live"])
            auto = body["automation"]
            self.assertEqual((auto["state"], auto["reason"]), ("ready", None))
            self.assertTrue(auto["ready"])
            self.assertEqual(auto["label_sk"], "LIVE pripravený")

            # ...but a not-running dispatcher still fails closed for live.
            body = live_automation(live_service(logged_in=True), live_allowed=True,
                                   dispatcher_running=lambda: False)
            auto = body["automation"]
            self.assertEqual((auto["state"], auto["reason"]), ("saved_not_running", "dispatcher_not_running"))
            self.assertFalse(auto["ready"])

    def test_status_automation_broker_startup_halt_is_connecting_not_pilot_halt(self):
        """health.halted=True from a booting broker = temporary connection wait.

        The broker starts with halted=True until its first PilotStore sync; the
        status must show a distinct 'connecting' state, must NOT present it as a
        pilot HALT and must never write any halt into the PilotStore DB.
        """
        with _tmp_dir() as tmp:
            root = Path(tmp).resolve()
            os.chmod(root, 0o700)
            now = 1797424230.0
            store = PilotStore(
                root / "pilot_dir" / "pilot.sqlite3",
                reset_live_on_boot=True,
                env={"PHASE_B_LIVE_EXECUTION": "0"},
                clock=lambda: now,
            )
            self.addCleanup(store.close)
            store.update_config({"mode": "dry_run"})
            service = _RevokingPilotServiceWrapper(store)
            health_reply = {"ok": True, "halted": True, "exec_broker_live_allowed": False, "warm_pool": None}

            def health(**_kwargs):
                return dict(health_reply)

            client = SimpleNamespace(health=health)

            def status_with_current_health():
                routes = self._automation_routes(
                    root, service, exec_client=client,
                    dispatcher_running=lambda: True,
                    search_running=lambda: True,
                    clock=lambda: now,
                )
                return self._get_automation(routes)

            # 1) Broker booted halted, store NOT halted: temporary 'connecting',
            #    not a pilot HALT, not a successful run.
            body = status_with_current_health()
            self.assertFalse(body["halted"])
            self.assertEqual(body["mode"], "dry_run")
            self.assertTrue(body["exec_broker_halted"])
            auto = body["automation"]
            self.assertEqual((auto["state"], auto["reason"]), ("connecting", "broker_sync_pending"))
            self.assertFalse(auto["ready"])
            self.assertTrue(auto["broker_halted"])
            self.assertTrue(auto["exec_available"])
            self.assertEqual(auto["label_sk"], "Čaká sa na pripojenie exekúcie")
            # No false HALT may be created in the DB by reading the status.
            self.assertFalse(store.get_config().halted)
            self.assertFalse(store.build_status()["halted"])
            self.assertTrue(store.get_config().dry_run)

            # 2) After the store sync reaches the broker (halted=False), the same
            #    setup becomes genuinely ready.
            health_reply["halted"] = False
            body = status_with_current_health()
            auto = body["automation"]
            self.assertEqual((auto["state"], auto["reason"]), ("ready", None))
            self.assertTrue(auto["ready"])
            self.assertFalse(auto["broker_halted"])
            self.assertFalse(body["exec_broker_halted"])

            # 3) A real pilot HALT always wins over the broker flag.
            health_reply["halted"] = True
            store.latch_halt(code="OPERATOR_EMERGENCY_STOP", reason="test stop")
            body = status_with_current_health()
            self.assertTrue(body["halted"])
            auto = body["automation"]
            self.assertEqual((auto["state"], auto["reason"]), ("halted", "halted"))
            self.assertFalse(auto["ready"])
            self.assertEqual(auto["label_sk"], "Automatika zastavená chybou")

            # 4) Broker unreachable (ok=False): fail closed as unavailable,
            #    never as 'connecting' and never as a pilot HALT.
            store.update_config({"acknowledge_halt": True, "acknowledge_reason": "test"})
            store.update_config({"mode": "dry_run"})
            health_reply["ok"] = False
            body = status_with_current_health()
            self.assertFalse(body["halted"])
            auto = body["automation"]
            self.assertEqual((auto["state"], auto["reason"]), ("saved_not_running", "exec_unavailable"))
            self.assertFalse(auto["ready"])
            self.assertFalse(store.get_config().halted)

            # 5) Mode off: the broker startup halt is irrelevant, state stays 'off'.
            health_reply["ok"] = True
            health_reply["halted"] = True
            store.update_config({"mode": "off"})
            body = status_with_current_health()
            auto = body["automation"]
            self.assertEqual((auto["state"], auto["reason"]), ("off", "mode_off"))
            self.assertFalse(auto["ready"])
            self.assertFalse(store.get_config().halted)

    def test_status_automation_browser_close_unconfirmed_blocks_and_recovers(self):
        """P1: warm_pool browser_close_unconfirmed with health.ok=True stays visible, blocks ready and recovers."""
        with _tmp_dir() as tmp:
            root = Path(tmp).resolve()
            os.chmod(root, 0o700)
            now = 1797424230.0
            store = PilotStore(
                root / "pilot_dir" / "pilot.sqlite3",
                reset_live_on_boot=True,
                env={"PHASE_B_LIVE_EXECUTION": "0"},
                clock=lambda: now,
            )
            self.addCleanup(store.close)
            store.update_config({"mode": "dry_run"})
            service = _RevokingPilotServiceWrapper(store)
            health_calls = [0]
            sync_calls = [0]
            health_reply = {
                "ok": True,
                "halted": False,
                "exec_broker_live_allowed": False,
                "cpu_psi_avg10": 3.0,
                "mem_avail_gib": 14.0,
                "warm_pool": {
                    "desired_warm": False,
                    "state": "degraded",
                    "reason": "browser_close_unconfirmed",
                    "browsers": {
                        "FortunaSK": {"state": "error", "last_error": "browser_close_unconfirmed"},
                        "NikeSK": {"state": "off", "last_error": None},
                    },
                },
            }

            def health(**_kwargs):
                health_calls[0] += 1
                return json.loads(json.dumps(health_reply))

            def warm_sync(*_args, **_kwargs):
                sync_calls[0] += 1
                return {"ok": True}

            client = SimpleNamespace(health=health, warm_sync=warm_sync)
            routes = self._automation_routes(
                root, service, exec_client=client,
                dispatcher_running=lambda: True,
                search_running=lambda: True,
                clock=lambda: now,
            )
            real_monotonic = time.monotonic
            offset = [0.0]
            with patch.object(pilot_routes_mod.time, "monotonic", side_effect=lambda: real_monotonic() + offset[0]):
                with _running_server(routes) as port:
                    def fetch():
                        st, _, raw = _call(port, "GET", "/api/pilot/status", headers=GET_CREDS)
                        self.assertEqual(st, 200, raw)
                        return json.loads(raw)

                    # 1) Pool reason + slot error with health.ok=True.
                    body = fetch()
                    self.assertTrue(body["exec_broker_ok"])
                    self.assertFalse(body["halted"])
                    self.assertFalse(store.get_config().halted)
                    self.assertEqual(body["warm_pool"]["reason"], "browser_close_unconfirmed")
                    self.assertEqual(body["warm_pool"]["state"], "degraded")
                    auto = body["automation"]
                    self.assertEqual((auto["state"], auto["reason"]), ("saved_not_running", "browser_close_unconfirmed"))
                    self.assertFalse(auto["ready"])
                    self.assertFalse(body["can_enable_live"])
                    self.assertIn("browser_close_unconfirmed", body["enable_live_blockers"])
                    self.assertEqual(health_calls[0], 1)
                    self.assertEqual(sync_calls[0], 0)

                    # 2) Slot-level last_error alone still preserves browser_close_unconfirmed.
                    offset[0] += 5.0
                    health_reply["warm_pool"] = {
                        "desired_warm": True,
                        "state": "degraded",
                        "reason": "mode_dry_run",
                        "browsers": {
                            "FortunaSK": {"state": "ready", "last_error": None},
                            "NikeSK": {"state": "error", "last_error": "browser_close_unconfirmed"},
                        },
                    }
                    body = fetch()
                    self.assertEqual(body["warm_pool"]["reason"], "browser_close_unconfirmed")
                    self.assertEqual(body["warm_pool"]["state"], "degraded")
                    self.assertEqual(
                        (body["automation"]["state"], body["automation"]["reason"]),
                        ("saved_not_running", "browser_close_unconfirmed"),
                    )
                    self.assertFalse(body["automation"]["ready"])
                    self.assertEqual(sync_calls[0], 0)

                    # 3) Non-pool broker shape (empty browsers) with pool reason.
                    offset[0] += 5.0
                    health_reply["warm_pool"] = {
                        "desired_warm": False,
                        "state": "degraded",
                        "reason": "browser_close_unconfirmed",
                        "browsers": {},
                    }
                    body = fetch()
                    self.assertEqual(body["warm_pool"]["reason"], "browser_close_unconfirmed")
                    self.assertEqual(body["warm_pool"]["state"], "degraded")
                    self.assertEqual(body["automation"]["reason"], "browser_close_unconfirmed")
                    self.assertFalse(body["automation"]["ready"])

                    # 4) Broker halted=True must NOT mask browser_close_unconfirmed as connecting.
                    offset[0] += 5.0
                    health_reply["halted"] = True
                    body = fetch()
                    self.assertEqual(
                        (body["automation"]["state"], body["automation"]["reason"]),
                        ("saved_not_running", "browser_close_unconfirmed"),
                    )
                    self.assertFalse(body["automation"]["ready"])

                    # 5) Mode off still preserves warm_pool.reason while automation is off.
                    offset[0] += 5.0
                    health_reply["halted"] = False
                    store.update_config({"mode": "off"})
                    body = fetch()
                    self.assertEqual(body["warm_pool"]["reason"], "browser_close_unconfirmed")
                    self.assertEqual(body["warm_pool"]["state"], "degraded")
                    self.assertEqual((body["automation"]["state"], body["automation"]["reason"]), ("off", "mode_off"))
                    self.assertFalse(body["automation"]["ready"])

                    # 6) Recovery on the SAME server after confirmed close.
                    store.update_config({"mode": "dry_run"})
                    offset[0] += 5.0
                    health_reply["warm_pool"] = {
                        "desired_warm": False,
                        "state": "off",
                        "reason": "mode_off",
                        "browsers": {
                            "FortunaSK": {"state": "off", "last_error": None},
                            "NikeSK": {"state": "off", "last_error": None},
                        },
                    }
                    before_calls = health_calls[0]
                    body = fetch()
                    self.assertEqual(health_calls[0], before_calls + 1)
                    self.assertEqual(body["warm_pool"]["reason"], "mode_dry_run")
                    self.assertEqual((body["automation"]["state"], body["automation"]["reason"]), ("ready", None))
                    self.assertTrue(body["automation"]["ready"])
                    self.assertNotIn("browser_close_unconfirmed", body["enable_live_blockers"])
                    self.assertFalse(store.get_config().halted)

    def test_status_automation_cpu_and_ram_guards_block_and_recover(self):
        """P1: CPU PSI >= 35.0, MemAvailable < 9.0 GiB or warm_pool guard reasons block ready and recover."""
        with _tmp_dir() as tmp:
            root = Path(tmp).resolve()
            os.chmod(root, 0o700)
            now = 1797424230.0
            store = PilotStore(
                root / "pilot_dir" / "pilot.sqlite3",
                reset_live_on_boot=True,
                env={"PHASE_B_LIVE_EXECUTION": "0"},
                clock=lambda: now,
            )
            self.addCleanup(store.close)
            store.update_config({"mode": "dry_run"})
            service = _RevokingPilotServiceWrapper(store)
            health_calls = [0]
            health_reply: dict = {
                "ok": True,
                "halted": False,
                "exec_broker_live_allowed": False,
                "cpu_psi_avg10": 35.0,
                "mem_avail_gib": 14.0,
                "warm_pool": {"desired_warm": True, "state": "ready", "reason": "mode_dry_run", "browsers": {}},
            }

            def health(**_kwargs):
                health_calls[0] += 1
                return json.loads(json.dumps(health_reply))

            client = SimpleNamespace(health=health)
            routes = self._automation_routes(
                root, service, exec_client=client,
                dispatcher_running=lambda: True,
                search_running=lambda: True,
                clock=lambda: now,
            )
            real_monotonic = time.monotonic
            offset = [0.0]
            with patch.object(pilot_routes_mod.time, "monotonic", side_effect=lambda: real_monotonic() + offset[0]):
                with _running_server(routes) as port:
                    def fetch():
                        st, _, raw = _call(port, "GET", "/api/pilot/status", headers=GET_CREDS)
                        self.assertEqual(st, 200, raw)
                        return json.loads(raw)

                    # 1) Exact CPU PSI boundary (35.0 >= 35.0).
                    body = fetch()
                    self.assertEqual(health_calls[0], 1)
                    self.assertEqual(
                        (body["automation"]["state"], body["automation"]["reason"]),
                        ("saved_not_running", "cpu_psi_guard"),
                    )
                    self.assertFalse(body["automation"]["ready"])

                    # 2) Low RAM (< 9.0 GiB).
                    offset[0] += 5.0
                    health_reply["cpu_psi_avg10"] = 5.0
                    health_reply["mem_avail_gib"] = 8.9
                    body = fetch()
                    self.assertEqual(health_calls[0], 2)
                    self.assertEqual(
                        (body["automation"]["state"], body["automation"]["reason"]),
                        ("saved_not_running", "mem_guard"),
                    )
                    self.assertFalse(body["automation"]["ready"])

                    # 3) warm_pool reason cpu_psi_guard / mem_guard with omitted numeric metrics.
                    for guard_reason in ("cpu_psi_guard", "mem_guard"):
                        offset[0] += 5.0
                        health_reply.pop("cpu_psi_avg10", None)
                        health_reply.pop("mem_avail_gib", None)
                        health_reply["warm_pool"] = {
                            "desired_warm": True,
                            "state": "degraded",
                            "reason": guard_reason,
                            "browsers": {},
                        }
                        body = fetch()
                        self.assertEqual(body["warm_pool"]["reason"], guard_reason)
                        self.assertEqual(
                            (body["automation"]["state"], body["automation"]["reason"]),
                            ("saved_not_running", guard_reason),
                        )
                        self.assertFalse(body["automation"]["ready"])

                    # 4) Recovery at exact healthy boundary (34.9 < 35.0, 9.0 >= 9.0).
                    offset[0] += 5.0
                    health_reply["cpu_psi_avg10"] = 34.9
                    health_reply["mem_avail_gib"] = 9.0
                    health_reply["warm_pool"] = {
                        "desired_warm": True,
                        "state": "ready",
                        "reason": "mode_dry_run",
                        "browsers": {},
                    }
                    before = health_calls[0]
                    body = fetch()
                    self.assertEqual(health_calls[0], before + 1)
                    self.assertEqual((body["automation"]["state"], body["automation"]["reason"]), ("ready", None))
                    self.assertTrue(body["automation"]["ready"])

    def test_status_automation_dispatcher_not_running_beats_connecting_on_broker_halt(self):
        """P2: dispatcher_not_running must win over connecting when broker reports halted=True."""
        with _tmp_dir() as tmp:
            root = Path(tmp).resolve()
            os.chmod(root, 0o700)
            now = 1797424230.0
            auth_file = root / "owner.sha256"
            _write_auth(auth_file)
            for mode, extra in (
                ("dry_run", {"dry_run": True, "live_enabled": False}),
                ("live", {"dry_run": False, "live_enabled": True, "master_env_live_allowed": True}),
            ):
                with self.subTest(mode=mode):
                    raw = {
                        "now": now, "mode": mode, "halted": False, "sessions": {}, **extra,
                    }
                    service = SimpleNamespace(get_status=lambda r=raw: dict(r))
                    client = SimpleNamespace(
                        health=lambda **_kw: {
                            "ok": True, "halted": True, "exec_broker_live_allowed": False, "warm_pool": None,
                        }
                    )
                    routes_stopped = self._automation_routes(
                        root, service, exec_client=client,
                        dispatcher_running=lambda: False,
                        search_running=lambda: True,
                        clock=lambda: now,
                    )
                    body = self._get_automation(routes_stopped)
                    auto = body["automation"]
                    self.assertEqual((auto["state"], auto["reason"]), ("saved_not_running", "dispatcher_not_running"))
                    self.assertFalse(auto["ready"])
                    self.assertTrue(auto["broker_halted"])

                    routes_running = self._automation_routes(
                        root, service, exec_client=client,
                        dispatcher_running=lambda: True,
                        search_running=lambda: True,
                        clock=lambda: now,
                    )
                    body_conn = self._get_automation(routes_running)
                    auto_conn = body_conn["automation"]
                    self.assertEqual((auto_conn["state"], auto_conn["reason"]), ("connecting", "broker_sync_pending"))
                    self.assertFalse(auto_conn["ready"])

    def test_status_automation_search_stopped_blocks_and_setup_pilot_uses_real_arb(self):
        """P2: stopped search blocks ready/connecting, and _setup_pilot probes the real ArbSearch instance."""
        from .tests_thread_gate import _Writer, _make_arb, _wait_until
        from .tests import _Clock

        with _tmp_dir() as tmp:
            root = Path(tmp).resolve()
            os.chmod(root, 0o700)
            now = 1797424230.0
            store = PilotStore(
                root / "pilot_dir" / "pilot.sqlite3",
                reset_live_on_boot=True,
                env={"PHASE_B_LIVE_EXECUTION": "0"},
                clock=lambda: now,
            )
            self.addCleanup(store.close)
            store.update_config({"mode": "dry_run"})
            service = _RevokingPilotServiceWrapper(store)
            health_reply = {"ok": True, "halted": False, "exec_broker_live_allowed": False, "warm_pool": None}
            client = SimpleNamespace(health=lambda **_kw: dict(health_reply))

            # Part A: fail-closed search_running callback variations (even when broker_halted=True).
            for cb in (None, lambda: False, lambda: 1, lambda: "yes", lambda: (_ for _ in ()).throw(RuntimeError("boom"))):
                for b_halted in (False, True):
                    with self.subTest(cb=cb, broker_halted=b_halted):
                        health_reply["halted"] = b_halted
                        routes = self._automation_routes(
                            root, service, exec_client=client,
                            dispatcher_running=lambda: True,
                            search_running=cb,
                            clock=lambda: now,
                        )
                        auto = self._get_automation(routes)["automation"]
                        self.assertFalse(auto["search_running"])
                        self.assertEqual((auto["state"], auto["reason"]), ("saved_not_running", "search_stopped"))
                        self.assertFalse(auto["ready"])

            # Part B: real _setup_pilot wired to real ArbSearch and local AF_UNIX stub exec-broker.
            sock_path = root / "exec_stub.sock"
            stop_stub = threading.Event()
            srv_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv_sock.bind(str(sock_path))
            srv_sock.listen(8)
            srv_sock.settimeout(0.2)
            warm_reply = {
                "desired_warm": False,
                "state": "off",
                "reason": "mode_off",
                "browsers": {},
            }

            def _serve_exec():
                while not stop_stub.is_set():
                    try:
                        conn, _ = srv_sock.accept()
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    with conn:
                        try:
                            raw_line = conn.makefile("rb").readline(65536)
                            if not raw_line:
                                continue
                            req = json.loads(raw_line.decode("utf-8"))
                            op = req.get("op")
                            if op == "health":
                                reply = {
                                    "ok": True,
                                    "halted": False,
                                    "exec_broker_live_allowed": False,
                                    "cpu_psi_avg10": 1.0,
                                    "mem_avail_gib": 14.0,
                                    "warm_pool": warm_reply,
                                }
                            else:
                                reply = {"ok": True, "warm_pool": warm_reply}
                            conn.sendall((json.dumps(reply) + "\n").encode("utf-8"))
                        except OSError:
                            continue

            stub_thread = threading.Thread(target=_serve_exec, daemon=True, name="test-exec-stub")
            stub_thread.start()

            writer = _Writer()
            arb = _make_arb(_Clock(now), writer=writer)
            arb._incorrect_match_journal_path = str(root / "incorrect-match-journal.sqlite3")
            arb.run_once = lambda: 0.0  # type: ignore[method-assign]
            auth_file = root / "setup_owner.sha256"
            _write_auth(auth_file)
            setup_routes = RouteRegistry()
            setup_args = SimpleNamespace(
                pilot_state_db=str(root / "real_setup" / "state.sqlite3"),
                pilot_audit_dir=str(root / "real_audits"),
                pilot_session_socket=None,
                pilot_audit_socket=None,
                pilot_exec_socket=str(sock_path),
                bettracker_auth_file=str(auth_file),
                history_dir=str(root / "real_hist"),
            )
            pilot_ctx = _setup_pilot(
                setup_args, setup_routes, ORIGIN, "127.0.0.1", logging.getLogger("test"), True, arb=arb,
            )
            self.assertIsNotNone(pilot_ctx)
            try:
                with _running_server(setup_routes) as port:
                    st, _, raw = _call(port, "POST", "/api/pilot/config", {"mode": "dry_run"}, headers=POST_CREDS)
                    self.assertEqual(st, 200, raw)
                    # ArbSearch not started yet -> dispatcher runs, search stopped.
                    body = json.loads(_call(port, "GET", "/api/pilot/status", headers=GET_CREDS)[2])
                    auto = body["automation"]
                    self.assertTrue(auto["dispatcher_running"])
                    self.assertFalse(auto["search_running"])
                    self.assertEqual((auto["state"], auto["reason"]), ("saved_not_running", "search_stopped"))
                    self.assertFalse(auto["ready"])

                    # Start real ArbSearch -> becomes ready.
                    ok, why = arb.start(min_profit=1.0, stake=10.0)
                    self.assertTrue(ok, why)
                    self.assertTrue(_wait_until(lambda: arb._thread is not None and arb._thread.is_alive()))
                    body = json.loads(_call(port, "GET", "/api/pilot/status", headers=GET_CREDS)[2])
                    auto = body["automation"]
                    self.assertTrue(auto["search_running"])
                    self.assertEqual((auto["state"], auto["reason"]), ("ready", None))
                    self.assertTrue(auto["ready"])

                    # Archive RAM block -> immediately fails closed as search_stopped.
                    writer.ram_pending = 1
                    body = json.loads(_call(port, "GET", "/api/pilot/status", headers=GET_CREDS)[2])
                    auto = body["automation"]
                    self.assertFalse(auto["search_running"])
                    self.assertEqual((auto["state"], auto["reason"]), ("saved_not_running", "search_stopped"))
                    self.assertFalse(auto["ready"])

                    # Stop real ArbSearch -> stays search_stopped even after RAM clears.
                    writer.ram_pending = 0
                    self.assertTrue(arb.stop(join_timeout=5.0))
                    body = json.loads(_call(port, "GET", "/api/pilot/status", headers=GET_CREDS)[2])
                    auto = body["automation"]
                    self.assertFalse(auto["search_running"])
                    self.assertEqual((auto["state"], auto["reason"]), ("saved_not_running", "search_stopped"))
                    self.assertFalse(auto["ready"])
            finally:
                try:
                    arb.stop(join_timeout=2.0)
                except Exception:
                    pass
                pilot_ctx.close()
                stop_stub.set()
                try:
                    srv_sock.close()
                except OSError:
                    pass
                stub_thread.join(timeout=3.0)


def run() -> None:
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(PilotRoutesTest)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        raise SystemExit(1)


if __name__ == "__main__":
    run()
