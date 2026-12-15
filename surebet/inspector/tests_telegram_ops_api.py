"""Testy pre `/api/telegram/config` a pasívny `/api/ops` Smart Telegram v2.

Časť 1 (`TestTelegramRoutesUnit`) je 100 % stdlib-only a beží na Pythone 3.11–3.15.
Časť 2 (`TestTelegramOpsAndConfigHttpIntegration`) spúšťa reálny `make_server` s
`TelegramConfigStore`, `TelegramAlerter` (100 % mockovaný transport) a
`TelegramDigestScheduler` (100 % offline, žiadne reálne Telegram volania).
"""
from __future__ import annotations

import copy
import http.client
import json
import os
import stat
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .telegram_digest import TelegramDigestScheduler
from .telegram_policy import DEFAULT_TELEGRAM_CONFIG, TelegramConfigStore
from .telegram_routes import MAX_CONFIG_POST_BYTES, register_telegram_routes

try:
    from .arb import ArbSearch
    from .hub import Hub
    from .server import RouteRegistry, make_server
    from .telegram_alerts import TelegramAlerter
    _HAS_HTTP_STACK = True
except ModuleNotFoundError as _exc:
    if _exc.name != "requests":
        raise
    ArbSearch = Hub = RouteRegistry = make_server = TelegramAlerter = None  # type: ignore[assignment]
    _HAS_HTTP_STACK = False


SECRET_TOKEN = "777888999:PRIVATE-BOT-TOKEN-NEVER-LEAK-XYZ"
SECRET_CHAT = "-1009988776655"


class _FakeRegistry:
    def __init__(self) -> None:
        self.gets: dict[str, Any] = {}
        self.posts: dict[str, tuple[Any, bool, int, Any]] = {}

    def add_get(self, path: str, handler) -> None:
        self.gets[path] = handler

    def add_post(self, path: str, handler, *, raw_body: bool = False,
                 max_bytes: int = 0, preflight=None) -> None:
        self.posts[path] = (handler, bool(raw_body), max_bytes, preflight)

    def call_get(self, path: str, q: dict | None = None, headers: dict | None = None):
        return self.gets[path](q or {}, headers or {})

    def call_post(self, path: str, raw: bytes, q: dict | None = None, headers: dict | None = None):
        fn, is_raw, max_bytes, preflight = self.posts[path]
        hdrs = dict(headers or {})
        if preflight is not None:
            fail = preflight(q or {}, hdrs)
            if fail is not None:
                return fail
        if len(raw) > max_bytes:
            return 413, {"error": "size"}
        if is_raw:
            return fn(raw, q or {}, hdrs)
        return fn(json.loads(raw or b"{}"), q or {}, hdrs)


class _FakeAlerter:
    def __init__(self, *, enabled: bool = True) -> None:
        self.enabled = enabled
        self.updated_configs: list[dict[str, Any]] = []
        self.sent_messages: list[str] = []

    def stats_snapshot(self) -> dict[str, Any]:
        return {
            "attempted": 2,
            "successes": 2,
            "http_errors": 0,
            "errors": 0,
            "cooldown": 1,
            "gate_rejections": {"quiet_hours": 3, "pair_blocked": 1},
            "last_digest_at": 1765868702.5,
        }

    def update_config(self, cfg: dict[str, Any]) -> dict[str, Any]:
        self.updated_configs.append(copy.deepcopy(cfg))
        return cfg

    def send_message(self, text: str):
        self.sent_messages.append(text)
        raise AssertionError("Config API nesmie nikdy poslať Telegram správu")


class _FakeDigest:
    def __init__(self) -> None:
        self.updated_configs: list[dict[str, Any]] = []

    def telemetry_snapshot(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "schedule": {"morning": "08:05", "evening": "21:55", "timezone": "Europe/Bratislava"},
            "last_digest_at": 1765868702.5,
            "last_digest_slot": "2026-12-16:morning",
            "next_digest_at": 1765918500.0,
            "next_digest_slot": "2026-12-16:evening",
            "sent_count": 1,
            "failed_count": 0,
            "last_error": None,
        }

    def update_config(self, cfg: dict[str, Any]) -> dict[str, Any]:
        self.updated_configs.append(copy.deepcopy(cfg))
        return cfg


class _MockTelegramResp:
    status = 200

    def __init__(self, body: bytes = b'{"ok":true,"result":{"message_id":42}}') -> None:
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self) -> bytes:
        return self._body


class _MockTelegramHTTP:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, req, timeout=None):
        self.calls.append((req.full_url, json.loads(req.data.decode("utf-8"))))
        return _MockTelegramResp()


def _valid_alert_row(
    now: float,
    *,
    key: str = "opp-ops-1",
    group_key: str | None = None,
    books: tuple[str, str] = ("FortunaSK", "NikeSK"),
    until_offset: float = 20.0,
) -> dict[str, Any]:
    prices = (2.05, 2.05)
    stakes = (12.5, 12.5)
    legs = []
    alloc_legs = []
    reval_legs = []
    for i, (bk, pr, st, oc) in enumerate(zip(books, prices, stakes, ("home", "away"))):
        fid, mid, sid = f"fix-{i}", f"mkt-{i}", f"sel-{i}"
        legs.append({
            "bookmaker": bk,
            "source": "prematch",
            "fixture": fid,
            "market_id": mid,
            "selection_id": sid,
            "outcome": oc,
            "price": pr,
            "stake": st,
            "event_name": "Slovan – Trnava",
            "market_name": "Počet gólov 2.5",
            "selection_name": "Nad 2.5" if i == 0 else "Pod 2.5",
        })
        alloc_legs.append({
            "bookmaker": bk,
            "fixture": fid,
            "market_id": mid,
            "selection_id": sid,
            "price": pr,
            "stake": st,
        })
        reval_legs.append({
            "bookmaker": bk,
            "fixture_id": fid,
            "market_id": mid,
            "selection_id": sid,
            "price": pr,
            "confirmed_at": now - 2.0,
            "quote_updated_at": now - 10.0,
        })
    alloc = {
        "valid": True,
        "guarantee_safe": True,
        "preliminary": False,
        "total_stake": 25.0,
        "profit_pct": 2.5,
        "payout_basis": "min_state",
        "states": [{"outcome": "home", "payout": 25.62}, {"outcome": "away", "payout": 25.62}],
        "legs": alloc_legs,
    }
    row: dict[str, Any] = {
        "key": key,
        "live": False,
        "state": "active",
        "identity_verified": True,
        "identity_provisional": False,
        "identity_valid_until": now + 3600.0,
        "settlement": "verified",
        "klass": "confirmed",
        "settlement_status": "compatible",
        "settlement_tiers": {"completed": "verified", "postponement": "verified"},
        "pending_recheck": False,
        "profit": 2.5,
        "confirmed_profit": 2.5,
        "stake": 25.0,
        "budget": 25.0,
        "actionable": True,
        "actionable_until": now + until_offset,
        "market": "totals_2.5",
        "label": "Počet gólov 2.5",
        "active_since": now - 60.0,
        "first_seen": now - 60.0,
        "event": {
            "sport": "soccer",
            "league": "Niké liga",
            "home": "Slovan Bratislava",
            "away": "Spartak Trnava",
            "start": now + 86400.0,
            "live": False,
        },
        "legs": legs,
        "allocation": alloc,
        "revalidation": {
            "status": "confirmed",
            "guarantee_verified": True,
            "quotes_fresh": True,
            "confirmed_profit": 2.5,
            "requested_at": now - 5.0,
            "completed_at": now - 3.0,
            "episode_since": now - 60.0,
            "force_fresh": False,
            "legs": reval_legs,
        },
    }
    if group_key is not None:
        row["group_key"] = group_key
    return row


class TestTelegramRoutesUnit(unittest.TestCase):
    """100 % stdlib-only testy (Python 3.11–3.15) s reálnym `TelegramConfigStore`."""

    ORIGIN = "http://127.0.0.1:8790"

    def _headers(self, *, host="127.0.0.1:8790", origin=None, content_type="application/json",
                 content_length=None, extra=None) -> dict[str, str]:
        h: dict[str, str] = {}
        if host is not None:
            h["Host"] = host
        if origin is not None:
            h["Origin"] = origin
        if content_type is not None:
            h["Content-Type"] = content_type
        if content_length is not None:
            h["Content-Length"] = str(content_length)
        if extra:
            h.update(extra)
        return h

    def test_get_and_post_config_real_store_atomic_persistence_and_hot_reload(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(os.path.realpath(td)) / "telegram_config.json"
            store = TelegramConfigStore(cfg_path)
            reg = _FakeRegistry()
            alerter = _FakeAlerter(enabled=True)
            digest = _FakeDigest()
            register_telegram_routes(reg, store, alerter=alerter, digest=digest, operator_origin=self.ORIGIN)

            # GET pred zápisom nevytvára súbor na disku (striktne read-only)
            code, body = reg.call_get("/api/telegram/config", headers=self._headers(content_type=None))
            self.assertEqual(code, 200)
            self.assertFalse(cfg_path.exists())
            self.assertTrue(body["configured"])
            self.assertEqual(body["config"], DEFAULT_TELEGRAM_CONFIG)
            self.assertEqual(body["defaults"], DEFAULT_TELEGRAM_CONFIG)
            self.assertEqual(body["telemetry"]["alerts"]["gate_rejections"]["quiet_hours"], 3)
            self.assertEqual(body["telemetry"]["digest"]["last_digest_slot"], "2026-12-16:morning")

            patch_data = {
                "quiet_hours_enabled": False,
                "active_hours_start": "09:00",
                "digest_evening_time": "21:45",
                "blocked_pairs": ["stake x synottip"],
            }
            raw = json.dumps(patch_data).encode()
            code, body = reg.call_post(
                "/api/telegram/config",
                raw,
                headers=self._headers(origin=self.ORIGIN, content_length=len(raw)),
            )
            self.assertEqual(code, 200)
            self.assertTrue(body["ok"])
            self.assertFalse(body["config"]["quiet_hours_enabled"])
            self.assertEqual(body["config"]["active_hours_start"], "09:00")
            self.assertEqual(body["config"]["digest_evening_time"], "21:45")
            self.assertEqual(body["config"]["blocked_pairs"], ["Stake × Synottip"])

            # Atomický súbor 0600 + prežitie reštartu (nová inštancia store)
            self.assertTrue(cfg_path.exists())
            self.assertEqual(stat.S_IMODE(cfg_path.stat().st_mode), 0o600)
            reloaded = TelegramConfigStore(cfg_path).get()
            self.assertEqual(reloaded["active_hours_start"], "09:00")
            self.assertFalse(reloaded["quiet_hours_enabled"])
            self.assertEqual(reloaded["digest_evening_time"], "21:45")

            # Hot-reload bez akéhokoľvek odoslania Telegram správy
            self.assertEqual(len(alerter.updated_configs), 1)
            self.assertEqual(len(digest.updated_configs), 1)
            self.assertEqual(alerter.sent_messages, [])

    def test_unconfigured_alerter_reports_configured_false_and_null_alerts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = TelegramConfigStore(Path(os.path.realpath(td)) / "telegram_config.json")
            reg = _FakeRegistry()
            alerter = _FakeAlerter(enabled=False)
            register_telegram_routes(reg, store, alerter=alerter, digest=None, operator_origin=self.ORIGIN)

            code, body = reg.call_get("/api/telegram/config", headers=self._headers(content_type=None))
            self.assertEqual(code, 200)
            self.assertFalse(body["configured"])
            self.assertIsNone(body["telemetry"]["alerts"])
            self.assertIsNone(body["telemetry"]["digest"])

    def test_security_guards_origin_host_forwarded_and_query_params(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = TelegramConfigStore(Path(os.path.realpath(td)) / "telegram_config.json")
            reg = _FakeRegistry()
            register_telegram_routes(reg, store, alerter=None, digest=None, operator_origin=self.ORIGIN)

            code, body = reg.call_get(
                "/api/telegram/config",
                headers=self._headers(host="127.0.0.1:9999", content_type=None),
            )
            self.assertEqual(code, 403)
            self.assertEqual(body["error"], "operator_origin")

            code, _ = reg.call_get(
                "/api/telegram/config",
                headers=self._headers(origin="http://evil.test", content_type=None),
            )
            self.assertEqual(code, 403)

            raw = b'{"alerts_enabled":false}'
            for hdr in ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "Forwarded"):
                code, body = reg.call_get(
                    "/api/telegram/config",
                    headers=self._headers(content_type=None, extra={hdr: "1.2.3.4"}),
                )
                self.assertEqual(code, 403, hdr)
                self.assertEqual(body["error"], "forwarded_headers_disallowed")

                code, body = reg.call_post(
                    "/api/telegram/config",
                    raw,
                    headers=self._headers(origin=self.ORIGIN, content_length=len(raw), extra={hdr: "1.2.3.4"}),
                )
                self.assertEqual(code, 403, hdr)

            # Missing Origin on POST rejected
            code, _ = reg.call_post(
                "/api/telegram/config",
                raw,
                headers=self._headers(origin=None, content_length=len(raw)),
            )
            self.assertEqual(code, 403)

            # Wrong Content-Type on POST rejected
            code, body = reg.call_post(
                "/api/telegram/config",
                raw,
                headers=self._headers(origin=self.ORIGIN, content_type="text/plain", content_length=len(raw)),
            )
            self.assertEqual(code, 400)
            self.assertEqual(body["error"], "content_type")

            # Transfer-Encoding rejected
            code, body = reg.call_post(
                "/api/telegram/config",
                raw,
                headers=self._headers(origin=self.ORIGIN, content_length=len(raw),
                                      extra={"Transfer-Encoding": "chunked"}),
            )
            self.assertEqual(code, 400)
            self.assertEqual(body["error"], "transfer_encoding")

            # Query params rejected
            code, body = reg.call_get("/api/telegram/config", q={"x": "1"}, headers=self._headers(content_type=None))
            self.assertEqual(code, 400)
            self.assertEqual(body["error"], "parameters")
            code, body = reg.call_post(
                "/api/telegram/config",
                raw,
                q={"x": "1"},
                headers=self._headers(origin=self.ORIGIN, content_length=len(raw)),
            )
            self.assertEqual(code, 400)
            self.assertEqual(body["error"], "parameters")

    def test_strict_json_validation_secret_rejection_and_size_limit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(os.path.realpath(td)) / "telegram_config.json"
            store = TelegramConfigStore(cfg_path)
            reg = _FakeRegistry()
            register_telegram_routes(reg, store, operator_origin=self.ORIGIN)

            for raw in (
                b"",
                b"[]",
                b'{"alerts_enabled": true, "alerts_enabled": false}',
                b'{"min_ttl_sec": NaN}',
                b'{"min_ttl_sec": Infinity}',
                b'{"min_ttl_sec": -Infinity}',
                b"\xff\xfe",
            ):
                code, body = reg.call_post(
                    "/api/telegram/config",
                    raw,
                    headers=self._headers(origin=self.ORIGIN, content_length=len(raw)),
                )
                self.assertEqual(code, 400, raw)
                self.assertEqual(body["error"], "json")

            # Neznáme polia aj zlé rozsahy -> 400 invalid_config
            for bad_obj in (
                {"unknown_field": 1},
                {"active_hours_start": "25:00"},
                {"active_hours_start": "08:00", "active_hours_end": "08:00"},
                {"min_ttl_sec": -1.0},
                {"alerts_enabled": "yes"},
                {"digest_morning_time": "08:05", "digest_evening_time": "08:05"},
            ):
                raw = json.dumps(bad_obj).encode()
                code, body = reg.call_post(
                    "/api/telegram/config",
                    raw,
                    headers=self._headers(origin=self.ORIGIN, content_length=len(raw)),
                )
                self.assertEqual(code, 400, bad_obj)
                self.assertEqual(body["error"], "invalid_config")

            # Tajné kľúče (snake_case aj camelCase) -> 400 secret_field_disallowed a nikdy v odpovedi
            for key in ("token", "bot_token", "TELEGRAM_BOT_TOKEN", "botToken", "chat_id", "chatId",
                        "password", "secret", "bearer", "authorization", "api_key"):
                raw = json.dumps({key: SECRET_TOKEN}).encode()
                code, body = reg.call_post(
                    "/api/telegram/config",
                    raw,
                    headers=self._headers(origin=self.ORIGIN, content_length=len(raw)),
                )
                self.assertEqual(code, 400, key)
                self.assertEqual(body["error"], "secret_field_disallowed")
                self.assertNotIn(SECRET_TOKEN, json.dumps(body))

            # > 8 KiB -> 413 size
            big = b'{"alerts_enabled":true}' + b" " * MAX_CONFIG_POST_BYTES
            code, body = reg.call_post(
                "/api/telegram/config",
                big,
                headers=self._headers(origin=self.ORIGIN, content_length=len(big)),
            )
            self.assertEqual(code, 413)
            self.assertEqual(body["error"], "size")
            self.assertFalse(cfg_path.exists())

    def test_concurrent_posts_keep_disk_and_live_in_sync(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = TelegramConfigStore(Path(os.path.realpath(td)) / "telegram_config.json")
            reg = _FakeRegistry()
            alerter = _FakeAlerter(enabled=True)
            digest = _FakeDigest()
            register_telegram_routes(reg, store, alerter=alerter, digest=digest, operator_origin=self.ORIGIN)

            barrier = threading.Barrier(6)
            errors: list[Exception] = []

            def worker(i: int) -> None:
                try:
                    barrier.wait(timeout=5)
                    raw = json.dumps({"min_ttl_sec": float(5 + i)}).encode()
                    code, _ = reg.call_post(
                        "/api/telegram/config",
                        raw,
                        headers=self._headers(origin=self.ORIGIN, content_length=len(raw)),
                    )
                    assert code == 200
                except Exception as exc:  # pragma: no cover
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)

            self.assertEqual(errors, [])
            self.assertEqual(alerter.updated_configs[-1]["min_ttl_sec"], store.get()["min_ttl_sec"])
            self.assertEqual(digest.updated_configs[-1]["min_ttl_sec"], store.get()["min_ttl_sec"])


@unittest.skipUnless(_HAS_HTTP_STACK, "vyžaduje `requests` (plný HTTP stack inšpektora)")
class TestTelegramOpsAndConfigHttpIntegration(unittest.TestCase):
    """End-to-end HTTP loopback testy na reálnom `make_server` (100 % offline, 0 reálnych TG správ)."""

    def _http_req(
        self,
        port: int,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            hdrs = {"Host": f"127.0.0.1:{port}"}
            if headers:
                hdrs.update(headers)
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw)
        finally:
            conn.close()

    def test_full_http_config_hot_reload_and_passive_ops_telemetry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(os.path.realpath(td))
            cfg_path = root / "telegram_config.json"
            digest_state_path = root / "telegram_digest_state.json"

            # 2026-12-16 09:00:00 CET (Europe/Bratislava) — v aktívnych hodinách 08:00–22:00
            clock = [datetime(2026, 12, 16, 8, 0, 0, tzinfo=timezone.utc).timestamp()]
            http_mock = _MockTelegramHTTP()
            daily_state: list[dict[str, Any]] = [{"status": "locked"}]

            store = TelegramConfigStore(cfg_path)
            digest_ref: list[TelegramDigestScheduler | None] = [None]
            alerter = TelegramAlerter(
                SECRET_TOKEN,
                SECRET_CHAT,
                clock=lambda: clock[0],
                opener=http_mock,
                background=False,
                config=store.get(),
                daily_limit_provider=lambda: dict(daily_state[0]),
                digest_status_fn=lambda: (digest_ref[0].telemetry_snapshot() if digest_ref[0] is not None else None),
            )

            hub = Hub([], [], history_dir=str(root / "hist"), clock=lambda: clock[0])
            arb = ArbSearch(hub, clock=lambda: clock[0], telegram_alerter=alerter)
            digest = TelegramDigestScheduler(
                sender=alerter,
                hub=hub,
                arb=arb,
                state_path=digest_state_path,
                config=store.get(),
                bettracker_reader=lambda: dict(daily_state[0]),
                clock=lambda: clock[0],
            )
            digest_ref[0] = digest

            routes = RouteRegistry()
            # Zistíme port až po `make_server(port=0)` -> zaregistrujeme po vytvorení servera
            server = make_server(hub, arb, "127.0.0.1", 0, routes=routes, operator_origin=None)
            port = server.server_address[1]
            origin = f"http://127.0.0.1:{port}"
            register_telegram_routes(routes, store, alerter=alerter, digest=digest, operator_origin=origin)

            srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
            srv_thread.start()
            try:
                # 1. GET /api/telegram/config (pasívne, zero arb.state(), zero secrets)
                with patch.object(arb, "state", side_effect=AssertionError("active arb read")):
                    code, data = self._http_req(port, "GET", "/api/telegram/config")
                self.assertEqual(code, 200)
                self.assertTrue(data["configured"])
                self.assertEqual(data["config"]["active_hours_start"], "08:00")
                self.assertEqual(data["config"]["digest_morning_time"], "08:05")
                self.assertIsNone(data["telemetry"]["alerts"]["last_digest_at"])
                self.assertNotIn(SECRET_TOKEN, json.dumps(data))
                self.assertNotIn(SECRET_CHAT, json.dumps(data))

                # 2. POST bez Origin / so zlým Origin / s X-Forwarded-For / tajným kľúčom -> zamietnuté
                raw_ok = json.dumps({"min_ttl_sec": 6.0, "digest_evening_time": "21:40"}).encode()
                code, _ = self._http_req(
                    port, "POST", "/api/telegram/config",
                    body=raw_ok,
                    headers={"Content-Type": "application/json", "Content-Length": str(len(raw_ok))},
                )
                self.assertEqual(code, 403)

                code, _ = self._http_req(
                    port, "POST", "/api/telegram/config",
                    body=raw_ok,
                    headers={
                        "Origin": origin,
                        "X-Forwarded-For": "10.0.0.1",
                        "Content-Type": "application/json",
                        "Content-Length": str(len(raw_ok)),
                    },
                )
                self.assertEqual(code, 403)

                raw_secret = json.dumps({"bot_token": SECRET_TOKEN, "chat_id": SECRET_CHAT}).encode()
                code, err_body = self._http_req(
                    port, "POST", "/api/telegram/config",
                    body=raw_secret,
                    headers={
                        "Origin": origin,
                        "Content-Type": "application/json",
                        "Content-Length": str(len(raw_secret)),
                    },
                )
                self.assertEqual(code, 400)
                self.assertEqual(err_body["error"], "secret_field_disallowed")
                self.assertNotIn(SECRET_TOKEN, json.dumps(err_body))
                self.assertNotIn(SECRET_CHAT, json.dumps(err_body))

                # 3. Platný POST -> atomický zápis + hot-reload alertera aj digestu + 0 Telegram volaní!
                code, post_data = self._http_req(
                    port, "POST", "/api/telegram/config",
                    body=raw_ok,
                    headers={
                        "Origin": origin,
                        "Content-Type": "application/json",
                        "Content-Length": str(len(raw_ok)),
                    },
                )
                self.assertEqual(code, 200)
                self.assertTrue(post_data["ok"])
                self.assertEqual(post_data["config"]["min_ttl_sec"], 6.0)
                self.assertEqual(post_data["config"]["digest_evening_time"], "21:40")
                self.assertEqual(alerter.config_snapshot()["min_ttl_sec"], 6.0)
                self.assertEqual(digest.config_snapshot()["digest_evening_time"], "21:40")
                self.assertEqual(len(http_mock.calls), 0)

                # Overenie perzistencie po reštarte (nový TelegramConfigStore) a žiadne tajomstvá na disku
                disk_text = cfg_path.read_text(encoding="utf-8")
                self.assertNotIn(SECRET_TOKEN, disk_text)
                self.assertNotIn(SECRET_CHAT, disk_text)
                self.assertEqual(TelegramConfigStore(cfg_path).get()["min_ttl_sec"], 6.0)

                # 4. Vyvolanie všetkých 4 nových Smart Telegram v2 gate_rejections:
                # (a) quiet_hours: 2026-12-16 02:30 CET (01:30 UTC)
                night_ts = datetime(2026, 12, 16, 1, 30, 0, tzinfo=timezone.utc).timestamp()
                clock[0] = night_ts
                self.assertFalse(alerter.notify(_valid_alert_row(night_ts, key="q1", group_key="gk:q1")))

                # (b) pair_blocked: 2026-12-16 09:00 CET (08:00 UTC), Stake × Synottip
                day_ts = datetime(2026, 12, 16, 8, 0, 0, tzinfo=timezone.utc).timestamp()
                clock[0] = day_ts
                self.assertFalse(alerter.notify(
                    _valid_alert_row(day_ts, key="p1", group_key="gk:p1", books=("Stake", "Synottip"))
                ))

                # (c) window_too_short: zostávajú 2.0 s < min_ttl_sec (6.0 s po hot-reloade!)
                self.assertFalse(alerter.notify(
                    _valid_alert_row(day_ts, key="w1", group_key="gk:w1", until_offset=2.0)
                ))

                # (d) daily_limit: odomknutý BetTracker s dosiahnutým denným limitom
                daily_state[0] = {
                    "status": "unlocked",
                    "date": "2026-12-16",
                    "tickets_placed": 4,
                    "daily_limit": 4,
                    "daily_limit_reached": True,
                    "daily_cap_eur": None,
                    "daily_cap_reached": False,
                }
                self.assertFalse(alerter.notify(
                    _valid_alert_row(day_ts, key="d1", group_key="gk:d1", until_offset=20.0)
                ))

                # 5. Mockovaný ranný digest tick (2026-12-16 08:10 CET = 07:10 UTC)
                digest_ts = datetime(2026, 12, 16, 7, 10, 0, tzinfo=timezone.utc).timestamp()
                clock[0] = digest_ts
                sent = digest.tick(now=digest_ts)
                self.assertIsNotNone(sent)
                self.assertEqual(sent["slot_key"], "2026-12-16:morning")

                # 6. Pasívny GET /api/ops: presné countery + last_digest_at, ZERO arb.state(), ZERO secrets!
                with patch.object(arb, "state", side_effect=AssertionError("active arb read")):
                    code, ops = self._http_req(port, "GET", "/api/ops")
                self.assertEqual(code, 200)
                tg_ops = ops["telegram"]
                self.assertIsInstance(tg_ops, dict)
                self.assertEqual(
                    set(tg_ops),
                    {"attempted", "successes", "http_errors", "errors", "cooldown", "gate_rejections", "last_digest_at"},
                )
                rej = tg_ops["gate_rejections"]
                self.assertEqual(rej.get("quiet_hours"), 1, rej)
                self.assertEqual(rej.get("pair_blocked"), 1, rej)
                self.assertEqual(rej.get("window_too_short"), 1, rej)
                self.assertEqual(rej.get("daily_limit"), 1, rej)
                self.assertEqual(tg_ops["last_digest_at"], digest_ts)

                ops_blob = json.dumps(ops)
                self.assertNotIn(SECRET_TOKEN, ops_blob)
                self.assertNotIn(SECRET_CHAT, ops_blob)

                # 7. GET /api/ops pri vypnutom alerteri (None) ostáva `telegram: None`
                with patch.object(arb, "telegram_alerter", None), \
                        patch.object(arb, "state", side_effect=AssertionError("active arb read")):
                    code, ops_none = self._http_req(port, "GET", "/api/ops")
                self.assertEqual(code, 200)
                self.assertIsNone(ops_none["telegram"])
            finally:
                server.shutdown()
                server.server_close()
                alerter.close(wait=True)
                hub.close()

    def test_loopback_mode_without_operator_origin_requires_same_origin_post(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(os.path.realpath(td))
            store = TelegramConfigStore(root / "telegram_config.json")
            hub = Hub([], [], history_dir=str(root / "hist"))
            arb = ArbSearch(hub)
            routes = RouteRegistry()
            register_telegram_routes(routes, store, alerter=None, digest=None, operator_origin=None)
            server = make_server(hub, arb, "127.0.0.1", 0, routes=routes, operator_origin=None)
            port = server.server_address[1]
            srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
            srv_thread.start()
            try:
                code, body = self._http_req(port, "GET", "/api/telegram/config")
                self.assertEqual(code, 200)
                self.assertFalse(body["configured"])

                raw = b'{"digest_enabled":false}'
                # Bez Origin -> 403
                code, _ = self._http_req(
                    port, "POST", "/api/telegram/config",
                    body=raw,
                    headers={"Content-Type": "application/json", "Content-Length": str(len(raw))},
                )
                self.assertEqual(code, 403)

                # So zhodným loopback Origin -> 200
                code, body = self._http_req(
                    port, "POST", "/api/telegram/config",
                    body=raw,
                    headers={
                        "Origin": f"http://127.0.0.1:{port}",
                        "Content-Type": "application/json",
                        "Content-Length": str(len(raw)),
                    },
                )
                self.assertEqual(code, 200)
                self.assertFalse(body["config"]["digest_enabled"])
            finally:
                server.shutdown()
                server.server_close()
                hub.close()

    def test_main_wiring_registers_telegram_routes_and_clean_shutdown(self) -> None:
        from .. import config as sb_config
        from . import __main__ as inspector_main

        with tempfile.TemporaryDirectory() as td:
            root = Path(os.path.realpath(td))
            hist_dir = root / "hist"
            hist_dir.mkdir()
            profiles_file = root / "profiles.json"
            store_file = root / "matches.sqlite3"
            seen: dict[str, Any] = {}

            real_make_server = inspector_main.make_server

            def _capturing_make_server(*args, **kwargs):
                srv = real_make_server(*args, **kwargs)
                seen["routes"] = kwargs.get("routes")
                seen["server"] = srv
                srv.serve_forever = lambda *a, **kw: None  # okamžitý návrat bez blokovania
                return srv

            env_patch = {
                "TELEGRAM_BOT_TOKEN": SECRET_TOKEN,
                "TELEGRAM_CHAT_ID": SECRET_CHAT,
                "TELEGRAM_MANUAL_REVIEW": "1",
                "TELEGRAM_ROI_JUMP_DELTA_PCT": "3.0",
            }
            with patch.dict(os.environ, env_patch, clear=False), \
                    patch.object(sb_config, "MATCH_PROFILES_FILE", str(profiles_file)), \
                    patch.object(sb_config, "MATCH_STORE_FILE", str(store_file)), \
                    patch.object(inspector_main, "make_server", side_effect=_capturing_make_server), \
                    patch.object(inspector_main.signal, "signal"), \
                    patch.object(TelegramAlerter, "_post", side_effect=AssertionError("no live TG HTTP")):
                rc = inspector_main.main([
                    "--host", "127.0.0.1",
                    "--port", "0",
                    "--only-export",
                    "--no-ingest",
                    "--history-dir", str(hist_dir),
                ])

            self.assertEqual(rc, 0)
            routes = seen["routes"]
            self.assertIsNotNone(routes)
            paths = routes.paths()
            self.assertIn("/api/telegram/config", paths["GET"])
            self.assertIn("/api/telegram/config", paths["POST"])
            # Overenie cez priamy handler (bez siete): configured=True, žiadne tajomstvá
            code, body = routes.get_handler("/api/telegram/config")({}, {"Host": "127.0.0.1:8790"})
            self.assertEqual(code, 200)
            self.assertTrue(body["configured"])
            self.assertIsNotNone(body["telemetry"]["alerts"])
            self.assertIsNotNone(body["telemetry"]["digest"])
            self.assertIn("last_digest_at", body["telemetry"]["alerts"])
            blob = json.dumps(body)
            self.assertNotIn(SECRET_TOKEN, blob)
            self.assertNotIn(SECRET_CHAT, blob)


if __name__ == "__main__":
    unittest.main()
