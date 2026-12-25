"""Offline unit testy pre `/api/pilot/*` proxy passthrough na `:18796` (`server.py`).

Overuje zamknutú zmluvu v1 (`AG-PILOT-CORE`):
- GET/POST passthrough a zachovanie query parametrov (len `/api/pilot/audits`)
- jediné `Authorization: Bearer <64-hex>` bez Cookie / X-Forwarded-* / Forwarded
- strict Origin / Sec-Fetch-Site / Host kontroly a nulové CORS hlavičky
- binárny `image/png` passthrough (`<= 8 MiB`) bez UTF-8 korupcie + path-traversal ochrana
- zachovanie upstream status kódov (200, 400, 401, 403, 404, 409, 422, 429, 502, 503)
  a čistý 502 JSON pri nedostupnom upstreame
- `PREVIEW_CSP` (`img-src 'self' data: blob:`, `frame-ancestors 'none'`)
- `/api/app/meta` `pilot_available` sonda bez 404 pre starší R20 upstream
- nulové úniky v read-only `upstream` a `production` režimoch
"""
from __future__ import annotations

import http.client
import json
import socket
import struct
import threading
import time
import unittest
import zlib
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from . import server as redesign_server
from .server import AppState, PILOT_MAX_PNG_BYTES, PILOT_MAX_POST, make_server

VALID_KEY = "a" * 64
VALID_AUTH = f"Bearer {VALID_KEY}"
ALT_AUTH = "Bearer " + "b" * 64


def _unused_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _make_real_png() -> bytes:
    """Vygeneruje reálny validný 1x1 PNG obrázok obsahujúci ne-UTF-8 bajty (0x89, 0xFF, 0x00)."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(kind + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    # 1 filter byte + RGB(255, 0, 254) -> garantuje ne-UTF-8 sekvencie aj po kompresii aj v CRC
    raw_scanline = b"\x00\xff\x00\xfe"
    idat = zlib.compress(raw_scanline)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")
    # Over, že bajty skutočne nie sú platné UTF-8 (zachytí prípadné nežiaduce .decode("utf-8"))
    try:
        png.decode("utf-8")
        raise AssertionError("PNG fixture must contain non-UTF-8 bytes")
    except UnicodeDecodeError:
        pass
    return png


SAMPLE_PNG = _make_real_png()


class PilotProxyTests(unittest.TestCase):
    def _start_server(self, srv):
        self.addCleanup(srv.server_close)
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(srv.shutdown)
        return srv

    def _req(self, port: int, method: str, path: str, *, body: bytes | None = None, headers: dict | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            try:
                conn.request(method, path, body=body, headers=headers or {})
            except (BrokenPipeError, ConnectionResetError):
                pass
            res = conn.getresponse()
            raw = res.read()
            hdrs = {k.lower(): v for k, v in res.getheaders()}
            return res.status, hdrs, raw
        finally:
            conn.close()

    def _raw_http(self, port: int, payload: bytes) -> tuple[int, dict[str, str], bytes]:
        """Odošle surovú HTTP/1.1 požiadavku (umožní duplicitné hlavičky a Transfer-Encoding)."""
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.sendall(payload)
            chunks = []
            while True:
                data = sock.recv(65536)
                if not data:
                    break
                chunks.append(data)
        raw = b"".join(chunks)
        head, _, body = raw.partition(b"\r\n\r\n")
        lines = head.decode("iso-8859-1").split("\r\n")
        status = int(lines[0].split(" ", 2)[1])
        hdrs: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                hdrs[k.strip().lower()] = v.strip()
        return status, hdrs, body

    def _assert_security_headers(self, hdrs: dict[str, str]) -> None:
        self.assertEqual(hdrs.get("cache-control"), "no-store")
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        self.assertEqual(hdrs.get("referrer-policy"), "no-referrer")
        for k in hdrs:
            self.assertFalse(k.startswith("access-control-"), f"Unexpected CORS header: {k}")

    def _make_fake_upstream(self, state: dict):
        seen: list[dict] = state.setdefault("seen", [])

        class FakePilotUpstream(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _record(self, method: str, raw_body: bytes = b"") -> None:
                seen.append({
                    "method": method,
                    "path": self.path,
                    "host": self.headers.get_all("Host"),
                    "origin": self.headers.get_all("Origin"),
                    "auth": self.headers.get_all("Authorization"),
                    "cookie": self.headers.get_all("Cookie"),
                    "ctype": self.headers.get("Content-Type"),
                    "cl": self.headers.get("Content-Length"),
                    "forwarded": [
                        h for h in ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "Forwarded")
                        if self.headers.get_all(h)
                    ],
                    "body": raw_body,
                })

            def _send_json(self, status: int, payload: object, *, extra: dict | None = None) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                # Aj keby upstream poslal CORS hlavičku, :18796 ju nesmie prepustiť
                self.send_header("Access-Control-Allow-Origin", "*")
                for k, v in (extra or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw)

            def _send_bytes(self, status: int, ctype: str, data: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                try:
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def _check_auth(self) -> tuple[bool, int, dict]:
                auths = self.headers.get_all("Authorization", [])
                if not auths:
                    unauth_code = state.get("unauth_status", 401)
                    return False, unauth_code, {"error": "forbidden" if unauth_code == 403 else "unauthorized"}
                if auths == [ALT_AUTH]:
                    return False, 403, {"error": "forbidden"}
                if auths != [VALID_AUTH]:
                    return False, 401, {"error": "invalid_token"}
                return True, 200, {}

            def do_GET(self):
                self._record("GET")
                if not state.get("pilot_enabled", True):
                    return self._send_json(404, {"error": "not_found"})

                ok, err_code, err_body = self._check_auth()
                if not ok:
                    return self._send_json(err_code, err_body)

                if self.path == "/api/pilot/status":
                    if state.get("force_status"):
                        st, payload = state["force_status"]
                        return self._send_json(st, payload)
                    if state.get("force_html"):
                        return self._send_bytes(200, "text/html", b"<html>bad</html>")
                    return self._send_json(200, {
                        "schema": "surebet.pilot.status.v1",
                        "seq": len(seen),
                        "mode": "off",
                        "mode_label_sk": "VYPNUTÝ",
                        "live_enabled": False,
                        "today_count": 1,
                        "daily_limit": 3,
                        "max_stake_eur": 15,
                        "sessions": {
                            "FortunaSK": {"bookmaker": "FortunaSK", "status": "logged_in", "logged_in": True},
                            "NikeSK": {"bookmaker": "NikeSK", "status": "logged_out", "logged_in": False},
                        },
                    })

                if self.path.startswith(("/api/pilot/audits?", "/api/pilot/attempts?")) or self.path == "/api/pilot/audits":
                    return self._send_json(200, {
                        "schema": "surebet.pilot.audits.list.v1",
                        "path": self.path,
                        "total": 1,
                        "limit": 50,
                        "offset": 0,
                        "items": [{"attempt_id": "att_20261216_01", "status": "dry_run_ok"}],
                    })

                if self.path == "/api/pilot/audits/att_20261216_01":
                    return self._send_json(200, {
                        "schema": "surebet.pilot.audit.detail.v1",
                        "attempt_id": "att_20261216_01",
                        "timeline": [{"step_seq": 1, "action": "submit_click", "marked_screenshot": "0001_submit_click_marked.png"}],
                    })

                if self.path == "/api/pilot/audits/missing_attempt":
                    return self._send_json(404, {"error": "audit_not_found"})

                if self.path == "/api/pilot/audits/att_20261216_01/screenshot/0001_submit_click_marked.png":
                    return self._send_bytes(200, "image/png", SAMPLE_PNG)

                if self.path == "/api/pilot/audits/att_20261216_01/screenshot/oversized.png":
                    return self._send_bytes(200, "image/png", b"\x89PNG\r\n\x1a\n" + (b"\x00" * PILOT_MAX_PNG_BYTES))

                if self.path == "/api/pilot/audits/att_20261216_01/screenshot/bad_html.png":
                    return self._send_bytes(200, "text/html", b"<script>alert(1)</script>")

                if self.path == "/api/pilot/audits/att_20261216_01/screenshot/fake_png.png":
                    return self._send_bytes(200, "image/png", b"NOT_A_REAL_PNG_HEADER")

                if self.path == "/api/pilot/audits/att_20261216_01/screenshot/missing.png":
                    return self._send_json(404, {"error": "screenshot_not_found"})

                return self._send_json(404, {"error": "not_found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                self._record("POST", raw)
                if not state.get("pilot_enabled", True):
                    return self._send_json(404, {"error": "not_found"})

                ok, err_code, err_body = self._check_auth()
                if not ok:
                    return self._send_json(err_code, err_body)

                payload = json.loads(raw.decode("utf-8"))
                if self.path == "/api/pilot/config":
                    if payload.get("simulate_status"):
                        return self._send_json(int(payload["simulate_status"]), {"error": payload["simulate_error"]})
                    return self._send_json(200, {"ok": True, "received": payload})

                if self.path == "/api/pilot/emergency-stop":
                    return self._send_json(200, {"ok": True, "halted": True, "received": payload})

                if self.path == "/api/pilot/sessions/keepalive":
                    if state.get("vnc_active"):
                        return self._send_json(409, {"error": "vnc_session_active"})
                    if state.get("execution_active"):
                        return self._send_json(409, {"error": "execution_in_progress"})
                    bk = payload.get("bookmaker")
                    books = [bk] if bk else ["FortunaSK", "NikeSK"]
                    results = {
                        b: {
                            "bookmaker": b,
                            "outcome": "ok",
                            "logged_in": True,
                            "relogin_attempted": False,
                            "manual_vnc_required": False,
                            "detail": "ok",
                        }
                        for b in books
                    }
                    return self._send_json(200, {
                        "ok": True,
                        "action": "keepalive",
                        "results": results,
                        "received": payload,
                    })

                if self.path.startswith("/api/pilot/session/"):
                    parts = self.path.split("/")
                    bookmaker, action = parts[4], parts[5]
                    if bookmaker not in ("FortunaSK", "NikeSK"):
                        return self._send_json(400, {"error": "invalid_bookmaker", "allowed": ["FortunaSK", "NikeSK"]})
                    if action == "check" and state.get("vnc_active"):
                        return self._send_json(409, {"error": "vnc_session_active"})
                    return self._send_json(200, {"ok": True, "bookmaker": bookmaker, "action": action, "received": payload})

                return self._send_json(404, {"error": "not_found"})

        return FakePilotUpstream

    def test_mode_gating_blocks_pilot_outside_preview_tracker(self):
        state = {"pilot_enabled": True}
        upstream = self._start_server(HTTPServer(("127.0.0.1", 0), self._make_fake_upstream(state)))
        up_url = f"http://127.0.0.1:{upstream.server_port}"
        tmp = Path(self.enterContext(TemporaryDirectory()))

        # 1) Plain read-only upstream mode
        ro_app = AppState(tmp / "ro", up_url, seed=False, preview_tracker=False)
        ro_srv = self._start_server(make_server(ro_app, port=0))
        ro_origin = f"http://127.0.0.1:{ro_srv.server_port}"

        code, _, raw = self._req(ro_srv.server_port, "GET", "/api/app/meta")
        self.assertEqual(code, 200)
        self.assertFalse(json.loads(raw)["pilot_available"])

        for method, path in (
            ("GET", "/api/pilot/status"),
            ("GET", "/api/pilot/audits"),
            ("GET", "/api/pilot/audits/att_20261216_01"),
            ("GET", "/api/pilot/audits/att_20261216_01/screenshot/0001_submit_click_marked.png"),
            ("POST", "/api/pilot/config"),
            ("POST", "/api/pilot/emergency-stop"),
            ("POST", "/api/pilot/sessions/keepalive"),
            ("POST", "/api/pilot/session/FortunaSK/login-start"),
        ):
            code, _, raw = self._req(
                ro_srv.server_port,
                method,
                path,
                body=b"{}" if method == "POST" else None,
                headers={"Origin": ro_origin, "Authorization": VALID_AUTH},
            )
            self.assertEqual((code, json.loads(raw)), (403, {"error": "forbidden"}), (method, path))
        self.assertEqual(state["seen"], [])

        # 2) Explicit production mode
        scanner = tmp / "scanner.json"
        scanner.write_text('{"updated": 1, "surebets_count": 0, "surebets": []}', encoding="utf-8")
        prod_app = AppState(tmp / "prod", up_url, seed=False, scanner_state_path=scanner, production=True)
        prod_srv = self._start_server(make_server(prod_app, port=0))
        prod_origin = f"http://127.0.0.1:{prod_srv.server_port}"

        for server, origin in ((ro_srv, ro_origin), (prod_srv, prod_origin)):
            for method, path in (
                ("GET", "/api/proxies"), ("POST", "/api/proxies/test"),
                ("POST", "/api/proxies/save"), ("POST", "/api/proxies/resume"),
                ("GET", "/api/pilot/chrome-proxy"), ("POST", "/api/pilot/chrome-proxy"),
            ):
                code, _, _ = self._req(server.server_port, method, path,
                                        body=b"{}" if method == "POST" else None,
                                        headers={"Origin": origin, "Authorization": VALID_AUTH})
                self.assertEqual(code, 403, (method, path))
        self.assertEqual(state["seen"], [])

        code, _, raw = self._req(prod_srv.server_port, "GET", "/api/app/meta")
        self.assertEqual(code, 200)
        self.assertFalse(json.loads(raw)["pilot_available"])

        code, _, raw = self._req(prod_srv.server_port, "GET", "/api/pilot/status", headers={"Authorization": VALID_AUTH})
        self.assertEqual((code, json.loads(raw)), (403, {"error": "forbidden"}))
        code, _, raw = self._req(
            prod_srv.server_port,
            "POST",
            "/api/pilot/emergency-stop",
            body=b"{}",
            headers={"Origin": prod_origin, "Authorization": VALID_AUTH},
        )
        self.assertEqual((code, json.loads(raw)), (403, {"error": "forbidden"}))
        self.assertEqual(state["seen"], [])

    def test_meta_pilot_available_probe_and_no_stale_false_cache(self):
        state = {"pilot_enabled": False}
        upstream = self._start_server(HTTPServer(("127.0.0.1", 0), self._make_fake_upstream(state)))
        up_url = f"http://127.0.0.1:{upstream.server_port}"
        tmp = Path(self.enterContext(TemporaryDirectory()))

        pt_app = AppState(tmp / "pt", up_url, seed=False, preview_tracker=True)
        pt_srv = self._start_server(make_server(pt_app, port=0))

        # R20 upstream bez /api/pilot/status -> 404 => pilot_available: false
        code, hdrs, raw = self._req(pt_srv.server_port, "GET", "/api/app/meta")
        self.assertEqual(code, 200)
        self._assert_security_headers(hdrs)
        self.assertFalse(json.loads(raw)["pilot_available"])

        # False sa neukladá do cache: hneď ako upstream zapne /api/pilot/status (vráti 401 bez auth),
        # meta vráti pilot_available: true
        state["pilot_enabled"] = True
        code, _, raw = self._req(pt_srv.server_port, "GET", "/api/app/meta")
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(raw)["pilot_available"])

        # Upstream vráti 403 bez auth (ako BetTracker v2) -> tiež pilot_available: true
        state["unauth_status"] = 403
        pt403_app = AppState(tmp / "pt403", up_url, seed=False, preview_tracker=True)
        pt403_srv = self._start_server(make_server(pt403_app, port=0))
        code, _, raw = self._req(pt403_srv.server_port, "GET", "/api/app/meta")
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(raw)["pilot_available"])

        # Upstream vráti 503/502 bez auth -> pilot_available: false (nekešuje sa ako True)
        for bad_st in (502, 503):
            state["unauth_status"] = bad_st
            bad_app = AppState(tmp / f"pt{bad_st}", up_url, seed=False, preview_tracker=True)
            bad_srv = self._start_server(make_server(bad_app, port=0))
            code, _, raw = self._req(bad_srv.server_port, "GET", "/api/app/meta")
            self.assertEqual(code, 200, bad_st)
            self.assertFalse(json.loads(raw)["pilot_available"], bad_st)

        # Nedostupný upstream -> pilot_available: false bez chyby
        dead_port = _unused_loopback_port()
        dead_app = AppState(tmp / "dead", f"http://127.0.0.1:{dead_port}", seed=False, preview_tracker=True)
        dead_srv = self._start_server(make_server(dead_app, port=0))
        code, _, raw = self._req(dead_srv.server_port, "GET", "/api/app/meta")
        self.assertEqual(code, 200)
        self.assertFalse(json.loads(raw)["pilot_available"])

    def test_pilot_get_post_auth_headers_and_status_preservation(self):
        state = {"pilot_enabled": True}
        upstream = self._start_server(HTTPServer(("127.0.0.1", 0), self._make_fake_upstream(state)))
        up_netloc = f"127.0.0.1:{upstream.server_port}"
        up_origin = f"http://{up_netloc}"
        tmp = Path(self.enterContext(TemporaryDirectory()))

        pt_app = AppState(tmp / "pt", up_origin, seed=False, preview_tracker=True)
        pt_srv = self._start_server(make_server(pt_app, port=0))
        pt_origin = f"http://127.0.0.1:{pt_srv.server_port}"

        # 1) Unauthenticated / malformed Authorization -> uniform local 403 {"error":"forbidden"}
        #    BEFORE any path/query/JSON/size parsing (zero upstream hits); wrong Bearer reaches upstream
        for bad_hdrs in (
            {},
            {"Authorization": ""},
            {"Authorization": "Basic dXNlcjpwYXNz"},
            {"Authorization": "Bearer "},
            {"Authorization": "Bearer    "},
            {"Authorization": "Bearer tok with space"},
            {"Authorization": "bearer " + VALID_KEY},
        ):
            for method, path, body in (
                ("GET", "/api/pilot/status", None),
                ("GET", "/api/pilot/status?bad=1", None),
                ("GET", "/api/pilot/unknown", None),
                ("GET", "/api/pilot/audits?status=", None),
                ("GET", "/api/pilot/audits/att_20261216_01/screenshot/../../../etc/passwd", None),
                ("POST", "/api/pilot/config", b"{}"),
                ("POST", "/api/pilot/config?bad=1", b"{not-json"),
                ("POST", "/api/pilot/sessions/keepalive", b"{}"),
                ("POST", "/api/pilot/sessions/keepalive?bad=1", b"{not-json"),
                ("POST", "/api/pilot/sessions/keepalive", b'{"x":"' + b"a" * (PILOT_MAX_POST + 64) + b'"}'),
                ("POST", "/api/pilot/unknown", b"{not-json"),
                ("POST", "/api/pilot/config", b'{"x":"' + b"a" * (PILOT_MAX_POST + 64) + b'"}'),
            ):
                hdrs_in = dict(bad_hdrs)
                if method == "POST":
                    hdrs_in["Origin"] = pt_origin
                code, hdrs, raw = self._req(pt_srv.server_port, method, path, body=body, headers=hdrs_in)
                self.assertEqual((code, json.loads(raw)), (403, {"error": "forbidden"}), (bad_hdrs, method, path))
                self._assert_security_headers(hdrs)
        unauth_te_status, _, unauth_te_body = self._raw_http(
            pt_srv.server_port,
            (
                f"POST /api/pilot/config HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{pt_srv.server_port}\r\n"
                f"Origin: {pt_origin}\r\n"
                f"Transfer-Encoding: chunked\r\n"
                f"Connection: close\r\n\r\n"
                f"2\r\n{{}}\r\n0\r\n\r\n"
            ).encode("ascii"),
        )
        self.assertEqual((unauth_te_status, json.loads(unauth_te_body)), (403, {"error": "forbidden"}))
        self.assertEqual(state["seen"], [])

        # Syntactically valid Bearer token with wrong secret -> forwarded to upstream (401/403 preserved verbatim)
        code, hdrs, raw = self._req(
            pt_srv.server_port, "GET", "/api/pilot/status", headers={"Authorization": "Bearer wrong-token"}
        )
        self.assertEqual(code, 401)
        self.assertEqual(json.loads(raw), {"error": "invalid_token"})
        self._assert_security_headers(hdrs)

        code, _, raw = self._req(pt_srv.server_port, "GET", "/api/pilot/status", headers={"Authorization": ALT_AUTH})
        self.assertEqual(code, 403)
        self.assertEqual(json.loads(raw), {"error": "forbidden"})

        # 2) Unlocked GET /api/pilot/status: nikdy sa nekešuje; Cookie a X-Forwarded-* sa odstránia
        c1, h1, b1 = self._req(
            pt_srv.server_port,
            "GET",
            "/api/pilot/status",
            headers={
                "Authorization": VALID_AUTH,
                "Cookie": "unrelated=secret",
                "X-Forwarded-For": "10.0.0.1",
                "X-Forwarded-Host": "evil.example",
                "X-Forwarded-Proto": "https",
                "Forwarded": "for=10.0.0.1",
            },
        )
        c2, _, b2 = self._req(
            pt_srv.server_port,
            "GET",
            "/api/pilot/status",
            headers={"Authorization": VALID_AUTH, "Origin": pt_origin},
        )
        self.assertEqual((c1, c2), (200, 200))
        self._assert_security_headers(h1)
        self.assertNotEqual(json.loads(b1)["seq"], json.loads(b2)["seq"])
        self.assertFalse(any("/api/pilot/" in k for k in pt_app.upstream.cache))
        last_get = state["seen"][-2]
        self.assertEqual(last_get["host"], [up_netloc])
        self.assertEqual(last_get["origin"], [up_origin])
        self.assertEqual(last_get["auth"], [VALID_AUTH])
        self.assertIsNone(last_get["cookie"])
        self.assertEqual(last_get["forwarded"], [])

        # 3) GET Origin / Sec-Fetch-Site / Host / duplicate Authorization checks
        self.assertEqual(
            self._req(
                pt_srv.server_port,
                "GET",
                "/api/pilot/status",
                headers={"Authorization": VALID_AUTH, "Origin": "https://evil.example"},
            )[0],
            403,
        )
        self.assertEqual(
            self._req(
                pt_srv.server_port,
                "GET",
                "/api/pilot/status",
                headers={"Authorization": VALID_AUTH, "Sec-Fetch-Site": "cross-site"},
            )[0],
            403,
        )
        self.assertEqual(
            self._req(
                pt_srv.server_port,
                "GET",
                "/api/pilot/status",
                headers={"Host": "evil.example:18796", "Authorization": VALID_AUTH},
            )[0],
            403,
        )
        for raw_req in (
            (
                f"GET /api/pilot/status HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{pt_srv.server_port}\r\n"
                f"Authorization: {VALID_AUTH}\r\n"
                f"Authorization: {ALT_AUTH}\r\n"
                f"Connection: close\r\n\r\n"
            ),
            (
                f"GET /api/pilot/status?bad=1 HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{pt_srv.server_port}\r\n"
                f"Authorization: {VALID_AUTH}\r\n"
                f"Authorization: {ALT_AUTH}\r\n"
                f"Connection: close\r\n\r\n"
            ),
            (
                f"POST /api/pilot/config?bad=1 HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{pt_srv.server_port}\r\n"
                f"Origin: {pt_origin}\r\n"
                f"Authorization: {VALID_AUTH}\r\n"
                f"Authorization: {ALT_AUTH}\r\n"
                f"Content-Length: 2\r\n"
                f"Connection: close\r\n\r\n{{}}"
            ),
        ):
            dup_auth_status, _, _ = self._raw_http(pt_srv.server_port, raw_req.encode("ascii"))
            self.assertEqual(dup_auth_status, 403)

        # 4) GET /api/pilot/audits query preservation + rejection of query-string tokens / unknown keys
        q_path = "/api/pilot/audits?limit=50&offset=0&status=all&mode=all&date=2026-12-16"
        code, _, raw = self._req(pt_srv.server_port, "GET", q_path, headers={"Authorization": VALID_AUTH})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["path"], q_path)
        a_path = "/api/pilot/attempts?limit=50&offset=0&category=market&bookmaker=Tipos&hours=24"
        code, _, raw = self._req(pt_srv.server_port, "GET", a_path, headers={"Authorization": VALID_AUTH})
        self.assertEqual((code, json.loads(raw)["path"]), (200, a_path))

        before_bad_q = len(state["seen"])
        for bad_path in (
            "/api/pilot/status?x=1",
            "/api/pilot/audits?",
            "/api/pilot/audits?status=",
            "/api/pilot/audits?limit=",
            "/api/pilot/audits?offset=",
            "/api/pilot/audits?mode=",
            "/api/pilot/audits?date=",
            "/api/pilot/audits?status=%20",
            "/api/pilot/audits?limit=10&status=",
            "/api/pilot/audits?token=" + VALID_KEY,
            "/api/pilot/audits?category=market",
            "/api/pilot/attempts?token=" + VALID_KEY,
            "/api/pilot/attempts?category=",
            "/api/pilot/audits?limit=10&limit=20",
            "/api/pilot/audits/att_20261216_01?foo=1",
            "/api/pilot/audits/x",  # 1-char attempt_id invalid per ^[A-Za-z0-9][A-Za-z0-9_-]{1,127}$
            "/api/pilot/audits/bad.dot",
            "/api/pilot/status;injected",
        ):
            self.assertEqual(
                self._req(pt_srv.server_port, "GET", bad_path, headers={"Authorization": VALID_AUTH})[0],
                400,
                bad_path,
            )
        self.assertEqual(
            self._req(pt_srv.server_port, "GET", "/api/pilot/unknown", headers={"Authorization": VALID_AUTH})[0],
            403,
        )
        self.assertEqual(
            self._req(pt_srv.server_port, "GET", "/api/pilot/sessions/keepalive", headers={"Authorization": VALID_AUTH})[0],
            403,
        )
        self.assertEqual(len(state["seen"]), before_bad_q)

        # 5) GET /api/pilot/audits/{attempt_id} 200 + 404 passthrough
        code, _, raw = self._req(
            pt_srv.server_port, "GET", "/api/pilot/audits/att_20261216_01", headers={"Authorization": VALID_AUTH}
        )
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["attempt_id"], "att_20261216_01")

        code, _, raw = self._req(
            pt_srv.server_port, "GET", "/api/pilot/audits/missing_attempt", headers={"Authorization": VALID_AUTH}
        )
        self.assertEqual(code, 404)
        self.assertEqual(json.loads(raw), {"error": "audit_not_found"})

        # 6) POST /api/pilot/config, /emergency-stop, /session/{FortunaSK|NikeSK}/{action}
        post_hdrs = {"Origin": pt_origin, "Authorization": VALID_AUTH, "Cookie": "drop=me", "X-Forwarded-For": "1.2.3.4"}
        code, hdrs, raw = self._req(
            pt_srv.server_port,
            "POST",
            "/api/pilot/config",
            body=b'{"live_enabled":false,"allow_unverified_pilot":true,"max_stake_eur":15}',
            headers=post_hdrs,
        )
        self.assertEqual(code, 200)
        self._assert_security_headers(hdrs)
        self.assertTrue(json.loads(raw)["ok"])
        last_post = state["seen"][-1]
        self.assertEqual(last_post["host"], [up_netloc])
        self.assertEqual(last_post["origin"], [up_origin])
        self.assertEqual(last_post["ctype"], "application/json")
        self.assertEqual(last_post["auth"], [VALID_AUTH])
        self.assertIsNone(last_post["cookie"])
        self.assertEqual(last_post["forwarded"], [])

        # Bodyless POST /api/pilot/emergency-stop -> normalizované na {} s Content-Type: application/json
        code, _, raw = self._req(
            pt_srv.server_port,
            "POST",
            "/api/pilot/emergency-stop",
            body=None,
            headers={"Origin": pt_origin, "Authorization": VALID_AUTH},
        )
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw), {"ok": True, "halted": True, "received": {}})
        self.assertEqual(state["seen"][-1]["body"], b"{}")
        self.assertEqual(state["seen"][-1]["cl"], "2")

        # POST /api/pilot/sessions/keepalive (bodyless, {}, aj pre 1 stávkovku) + 60s timeout + R22 config polia
        code, hdrs, raw = self._req(
            pt_srv.server_port,
            "POST",
            "/api/pilot/sessions/keepalive",
            body=None,
            headers=post_hdrs,
        )
        self.assertEqual(code, 200)
        self._assert_security_headers(hdrs)
        ka_data = json.loads(raw)
        self.assertEqual((ka_data["ok"], ka_data["action"], ka_data["received"]), (True, "keepalive", {}))
        self.assertEqual(sorted(ka_data["results"].keys()), ["FortunaSK", "NikeSK"])
        ka_seen = state["seen"][-1]
        self.assertEqual(ka_seen["host"], [up_netloc])
        self.assertEqual(ka_seen["origin"], [up_origin])
        self.assertEqual(ka_seen["auth"], [VALID_AUTH])
        self.assertIsNone(ka_seen["cookie"])
        self.assertEqual(ka_seen["forwarded"], [])

        orig_pilot_json = pt_app.upstream.pilot_json
        seen_timeouts: list[float] = []

        def _spy_pilot_json(*args, **kwargs):
            seen_timeouts.append(kwargs.get("timeout"))
            return orig_pilot_json(*args, **kwargs)

        with mock.patch.object(pt_app.upstream, "pilot_json", side_effect=_spy_pilot_json):
            code, _, raw = self._req(
                pt_srv.server_port,
                "POST",
                "/api/pilot/sessions/keepalive",
                body=b'{"bookmaker":"NikeSK"}',
                headers={"Origin": pt_origin, "Authorization": VALID_AUTH},
            )
            self.assertEqual(code, 200)
            self.assertEqual(list(json.loads(raw)["results"].keys()), ["NikeSK"])
            self.assertEqual(seen_timeouts, [60.0])

        code, _, raw = self._req(
            pt_srv.server_port,
            "POST",
            "/api/pilot/config",
            body=b'{"auto_keepalive_enabled":true,"auto_relogin_enabled":false,"keepalive_interval_sec":1200}',
            headers={"Origin": pt_origin, "Authorization": VALID_AUTH},
        )
        self.assertEqual(code, 200)
        self.assertEqual(
            json.loads(raw)["received"],
            {"auto_keepalive_enabled": True, "auto_relogin_enabled": False, "keepalive_interval_sec": 1200},
        )

        for bk in ("FortunaSK", "NikeSK"):
            for action in ("login-start", "login-stop", "check", "logout"):
                code, _, raw = self._req(
                    pt_srv.server_port,
                    "POST",
                    f"/api/pilot/session/{bk}/{action}",
                    body=b"{}",
                    headers={"Origin": pt_origin, "Authorization": VALID_AUTH},
                )
                self.assertEqual(code, 200, (bk, action))
                data = json.loads(raw)
                self.assertEqual((data["bookmaker"], data["action"]), (bk, action))

        # Invalid bookmaker slug passes through to upstream auth + 400 invalid_bookmaker
        code, _, raw = self._req(
            pt_srv.server_port,
            "POST",
            "/api/pilot/session/fortuna/login-start",
            body=b"{}",
            headers={"Origin": pt_origin, "Authorization": VALID_AUTH},
        )
        self.assertEqual(code, 400)
        self.assertEqual(json.loads(raw), {"error": "invalid_bookmaker", "allowed": ["FortunaSK", "NikeSK"]})

        # 7) Upstream 409 / 422 / 429 / 502 / 503 error payloads preserved verbatim
        state["vnc_active"] = True
        code, _, raw = self._req(
            pt_srv.server_port,
            "POST",
            "/api/pilot/session/FortunaSK/check",
            body=b"{}",
            headers={"Origin": pt_origin, "Authorization": VALID_AUTH},
        )
        self.assertEqual(code, 409)
        self.assertEqual(json.loads(raw), {"error": "vnc_session_active"})

        code, _, raw = self._req(
            pt_srv.server_port,
            "POST",
            "/api/pilot/sessions/keepalive",
            body=b"{}",
            headers={"Origin": pt_origin, "Authorization": VALID_AUTH},
        )
        self.assertEqual(code, 409)
        self.assertEqual(json.loads(raw), {"error": "vnc_session_active"})

        state["vnc_active"] = False
        state["execution_active"] = True
        code, _, raw = self._req(
            pt_srv.server_port,
            "POST",
            "/api/pilot/sessions/keepalive",
            body=b"{}",
            headers={"Origin": pt_origin, "Authorization": VALID_AUTH},
        )
        self.assertEqual(code, 409)
        self.assertEqual(json.loads(raw), {"error": "execution_in_progress"})
        state["execution_active"] = False

        for st, err in (
            (409, "pilot_halted"),
            (422, "live_locked_by_env"),
            (429, "rate_limited"),
            (502, "vnc_start_failed"),
            (503, "pilot_temporarily_unavailable"),
        ):
            code, _, raw = self._req(
                pt_srv.server_port,
                "POST",
                "/api/pilot/config",
                body=json.dumps({"simulate_status": st, "simulate_error": err}).encode(),
                headers={"Origin": pt_origin, "Authorization": VALID_AUTH},
            )
            self.assertEqual(code, st, err)
            self.assertEqual(json.loads(raw), {"error": err})

        # 8) POST validation: missing/bad Origin, query string, Transfer-Encoding, >8192B, bad JSON, unknown route
        before_bad_post = len(state["seen"])
        self.assertEqual(
            self._req(pt_srv.server_port, "POST", "/api/pilot/config", body=b"{}", headers={"Authorization": VALID_AUTH})[0],
            403,
        )
        self.assertEqual(
            self._req(
                pt_srv.server_port,
                "POST",
                "/api/pilot/config",
                body=b"{}",
                headers={"Origin": "https://evil.example", "Authorization": VALID_AUTH},
            )[0],
            403,
        )
        self.assertEqual(
            self._req(
                pt_srv.server_port,
                "POST",
                "/api/pilot/config?x=1",
                body=b"{}",
                headers={"Origin": pt_origin, "Authorization": VALID_AUTH},
            )[0],
            400,
        )
        self.assertEqual(
            self._req(
                pt_srv.server_port,
                "POST",
                "/api/pilot/config",
                body=b"{not-json",
                headers={"Origin": pt_origin, "Authorization": VALID_AUTH},
            )[0],
            400,
        )
        self.assertEqual(
            self._req(
                pt_srv.server_port,
                "POST",
                "/api/pilot/config",
                body=b'{"x":"' + b"a" * PILOT_MAX_POST + b'"}',
                headers={"Origin": pt_origin, "Authorization": VALID_AUTH},
            )[0],
            413,
        )
        self.assertEqual(
            self._req(
                pt_srv.server_port,
                "POST",
                "/api/pilot/unknown",
                body=b"{}",
                headers={"Origin": pt_origin, "Authorization": VALID_AUTH},
            )[0],
            403,
        )
        self.assertEqual(
            self._req(
                pt_srv.server_port,
                "POST",
                "/api/pilot/session/FortunaSK/unknown-action",
                body=b"{}",
                headers={"Origin": pt_origin, "Authorization": VALID_AUTH},
            )[0],
            403,
        )
        self.assertEqual(
            self._req(
                pt_srv.server_port,
                "POST",
                "/api/pilot/sessions/keepalive?bad=1",
                body=b"{}",
                headers={"Origin": pt_origin, "Authorization": VALID_AUTH},
            )[0],
            400,
        )
        self.assertEqual(
            self._req(
                pt_srv.server_port,
                "POST",
                "/api/pilot/sessions/unknown",
                body=b"{}",
                headers={"Origin": pt_origin, "Authorization": VALID_AUTH},
            )[0],
            403,
        )
        te_status, _, _ = self._raw_http(
            pt_srv.server_port,
            (
                f"POST /api/pilot/config HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{pt_srv.server_port}\r\n"
                f"Origin: {pt_origin}\r\n"
                f"Authorization: {VALID_AUTH}\r\n"
                f"Transfer-Encoding: chunked\r\n"
                f"Connection: close\r\n\r\n"
                f"2\r\n{{}}\r\n0\r\n\r\n"
            ).encode("ascii"),
        )
        self.assertEqual(te_status, 400)
        self.assertEqual(len(state["seen"]), before_bad_post)

    def test_binary_png_streaming_and_path_traversal_protection(self):
        state = {"pilot_enabled": True}
        upstream = self._start_server(HTTPServer(("127.0.0.1", 0), self._make_fake_upstream(state)))
        up_origin = f"http://127.0.0.1:{upstream.server_port}"
        tmp = Path(self.enterContext(TemporaryDirectory()))

        pt_app = AppState(tmp / "pt", up_origin, seed=False, preview_tracker=True)
        pt_srv = self._start_server(make_server(pt_app, port=0))
        pt_origin = f"http://127.0.0.1:{pt_srv.server_port}"

        shot_path = "/api/pilot/audits/att_20261216_01/screenshot/0001_submit_click_marked.png"

        # 1) Missing auth on screenshot -> local 403 {"error":"forbidden"} with ZERO upstream hits
        code, hdrs, raw = self._req(pt_srv.server_port, "GET", shot_path)
        self.assertEqual(code, 403)
        self.assertEqual(hdrs.get("content-type"), "application/json; charset=utf-8")
        self.assertEqual(json.loads(raw), {"error": "forbidden"})
        self._assert_security_headers(hdrs)
        self.assertEqual(state["seen"], [])

        # Wrong Bearer token -> upstream 401 JSON preserved verbatim
        code, hdrs, raw = self._req(
            pt_srv.server_port, "GET", shot_path, headers={"Authorization": "Bearer wrong-token"}
        )
        self.assertEqual(code, 401)
        self.assertEqual(hdrs.get("content-type"), "application/json; charset=utf-8")
        self.assertEqual(json.loads(raw), {"error": "invalid_token"})
        self._assert_security_headers(hdrs)

        # 2) Wrong key -> upstream 403 JSON preserved verbatim
        code, hdrs, raw = self._req(pt_srv.server_port, "GET", shot_path, headers={"Authorization": ALT_AUTH})
        self.assertEqual(code, 403)
        self.assertEqual(json.loads(raw), {"error": "forbidden"})

        # 3) Valid auth -> exact binary PNG bytes without UTF-8 corruption
        code, hdrs, raw = self._req(pt_srv.server_port, "GET", shot_path, headers={"Authorization": VALID_AUTH})
        self.assertEqual(code, 200)
        self.assertEqual(hdrs.get("content-type"), "image/png")
        self.assertEqual(int(hdrs["content-length"]), len(SAMPLE_PNG))
        self.assertEqual(raw, SAMPLE_PNG)
        self._assert_security_headers(hdrs)

        # 4) Upstream 404 JSON on missing screenshot preserved verbatim
        code, hdrs, raw = self._req(
            pt_srv.server_port,
            "GET",
            "/api/pilot/audits/att_20261216_01/screenshot/missing.png",
            headers={"Authorization": VALID_AUTH},
        )
        self.assertEqual(code, 404)
        self.assertEqual(hdrs.get("content-type"), "application/json; charset=utf-8")
        self.assertEqual(json.loads(raw), {"error": "screenshot_not_found"})

        # 5) Oversized PNG (> 8 MiB) and non-PNG Content-Type rejected cleanly with 502
        code, _, raw = self._req(
            pt_srv.server_port,
            "GET",
            "/api/pilot/audits/att_20261216_01/screenshot/oversized.png",
            headers={"Authorization": VALID_AUTH},
        )
        self.assertEqual(code, 502)
        self.assertEqual(json.loads(raw), {"error": "upstream_unavailable"})

        code, _, raw = self._req(
            pt_srv.server_port,
            "GET",
            "/api/pilot/audits/att_20261216_01/screenshot/bad_html.png",
            headers={"Authorization": VALID_AUTH},
        )
        self.assertEqual(code, 502)
        self.assertEqual(json.loads(raw), {"error": "upstream_unavailable"})

        # Spoofed Content-Type: image/png without valid PNG magic signature -> rejected with 502
        code, _, raw = self._req(
            pt_srv.server_port,
            "GET",
            "/api/pilot/audits/att_20261216_01/screenshot/fake_png.png",
            headers={"Authorization": VALID_AUTH},
        )
        self.assertEqual(code, 502)
        self.assertEqual(json.loads(raw), {"error": "upstream_unavailable"})

        # 6) Path traversal, percent-encoding, wrong extension, query string -> 400 (ZERO upstream hits)
        before_traversal = len(state["seen"])
        for bad_shot in (
            "/api/pilot/audits/att_20261216_01/screenshot/../../../etc/passwd",
            "/api/pilot/audits/att_20261216_01/screenshot/..%2f..%2fsecret.png",
            "/api/pilot/audits/att_20261216_01/screenshot/%2e%2e/secret.png",
            "/api/pilot/audits/att_20261216_01/screenshot/foo%00.png",
            "/api/pilot/audits/att_20261216_01/screenshot/sub/0001.png",
            "/api/pilot/audits/att_20261216_01/screenshot/0001_dom.html",
            "/api/pilot/audits/att_20261216_01/screenshot/foo..png",
            "/api/pilot/audits/att_20261216_01/screenshot/.hidden.png",
            "/api/pilot/audits/att_20261216_01/screenshot/0001.PNG",
            "/api/pilot/audits/att_20261216_01/screenshot/0001.png?dl=1",
            "/api/pilot/audits/att_20261216_01/screenshot/0001.png;param",
            "/api/pilot/audits/../status",
            "/api/pilot/audits/..%2fstatus",
            "/api/pilot/audits/a/screenshot/0001.png",
            "/api/pilot/audits/att_20261216_01/screenshot/a\\b.png",
        ):
            code, _, _ = self._req(pt_srv.server_port, "GET", bad_shot, headers={"Authorization": VALID_AUTH})
            self.assertEqual(code, 400, bad_shot)
        # POST to screenshot route must never reach upstream
        self.assertEqual(
            self._req(
                pt_srv.server_port,
                "POST",
                shot_path,
                body=b"{}",
                headers={"Origin": pt_origin, "Authorization": VALID_AUTH},
            )[0],
            403,
        )
        self.assertEqual(len(state["seen"]), before_traversal)

    def test_pilot_binary_early_content_length_and_magic_signature_rejection(self):
        """Overuje, že `pilot_binary` odmietne nadrozmerný Content-Length PRED čítaním
        a neplatný PNG podpis po prvých 8 bajtoch bez buffrovania zvyšku tela."""
        release_stream = threading.Event()
        self.addCleanup(release_stream.set)

        class SlowMaliciousUpstream(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.path.endswith("/huge_cl.png"):
                    # Oznámi Content-Length > 8 MiB a nepošle ani 1 bajt tela (blokuje na evente)
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(PILOT_MAX_PNG_BYTES + 1024))
                    self.end_headers()
                    release_stream.wait(timeout=3.0)
                    return
                if self.path.endswith("/tiny_cl.png"):
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", "4")
                    self.end_headers()
                    release_stream.wait(timeout=3.0)
                    return
                if self.path.endswith("/early_bad_magic.png"):
                    # Oznámi 4 MiB, odošle len prvých 8 ne-PNG bajtov a zablokuje zvyšok
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(4 * 1024 * 1024))
                    self.end_headers()
                    try:
                        self.wfile.write(b"NOT_PNG!")
                        self.wfile.flush()
                    except OSError:
                        return
                    release_stream.wait(timeout=3.0)
                    return
                raw = b'{"error":"not_found"}'
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        upstream = self._start_server(ThreadingHTTPServer(("127.0.0.1", 0), SlowMaliciousUpstream))
        tmp = Path(self.enterContext(TemporaryDirectory()))
        pt_app = AppState(tmp / "pt", f"http://127.0.0.1:{upstream.server_port}", seed=False, preview_tracker=True)
        pt_srv = self._start_server(make_server(pt_app, port=0))

        for name in ("huge_cl.png", "tiny_cl.png", "early_bad_magic.png"):
            t0 = time.monotonic()
            code, hdrs, raw = self._req(
                pt_srv.server_port,
                "GET",
                f"/api/pilot/audits/att_20261216_01/screenshot/{name}",
                headers={"Authorization": VALID_AUTH},
            )
            elapsed = time.monotonic() - t0
            self.assertEqual(code, 502, name)
            self.assertEqual(json.loads(raw), {"error": "upstream_unavailable"}, name)
            self._assert_security_headers(hdrs)
            # Ak by proxy čakalo na zvyšok tela, trvalo by to ~3.0 s
            self.assertLess(elapsed, 1.0, f"{name} buffered body instead of failing early ({elapsed:.2f}s)")
        release_stream.set()

    def test_upstream_unavailable_and_malformed_response_return_clean_502(self):
        tmp = Path(self.enterContext(TemporaryDirectory()))
        dead_port = _unused_loopback_port()
        dead_app = AppState(tmp / "dead", f"http://127.0.0.1:{dead_port}", seed=False, preview_tracker=True)
        dead_srv = self._start_server(make_server(dead_app, port=0))
        origin = f"http://127.0.0.1:{dead_srv.server_port}"

        for method, path in (
            ("GET", "/api/pilot/status"),
            ("GET", "/api/pilot/audits/att_20261216_01/screenshot/0001_before.png"),
            ("POST", "/api/pilot/emergency-stop"),
        ):
            code, hdrs, raw = self._req(
                dead_srv.server_port,
                method,
                path,
                body=b"{}" if method == "POST" else None,
                headers={"Origin": origin, "Authorization": VALID_AUTH},
            )
            self.assertEqual(code, 502, (method, path))
            self.assertEqual(hdrs.get("content-type"), "application/json; charset=utf-8")
            self.assertEqual(json.loads(raw), {"error": "upstream_unavailable"})
            self._assert_security_headers(hdrs)

        # Malformed HTML on JSON endpoint -> clean 502 JSON
        state = {"pilot_enabled": True, "force_html": True}
        upstream = self._start_server(HTTPServer(("127.0.0.1", 0), self._make_fake_upstream(state)))
        bad_app = AppState(tmp / "bad", f"http://127.0.0.1:{upstream.server_port}", seed=False, preview_tracker=True)
        bad_srv = self._start_server(make_server(bad_app, port=0))
        code, hdrs, raw = self._req(bad_srv.server_port, "GET", "/api/pilot/status", headers={"Authorization": VALID_AUTH})
        self.assertEqual(code, 502)
        self.assertEqual(json.loads(raw), {"error": "upstream_unavailable"})
        self._assert_security_headers(hdrs)

    def test_csp_allows_blob_images_preserves_frame_ancestors_and_serves_pilot_static(self):
        state = {"pilot_enabled": True}
        upstream = self._start_server(HTTPServer(("127.0.0.1", 0), self._make_fake_upstream(state)))
        tmp = Path(self.enterContext(TemporaryDirectory()))

        pt_app = AppState(tmp / "pt", f"http://127.0.0.1:{upstream.server_port}", seed=False, preview_tracker=True)
        pt_srv = self._start_server(make_server(pt_app, port=0))

        for doc_path in ("/", "/index.html", "/static/preview.html"):
            code, hdrs, _ = self._req(pt_srv.server_port, "GET", doc_path)
            self.assertEqual(code, 200, doc_path)
            self.assertEqual(hdrs.get("x-frame-options"), "DENY")
            csp = hdrs.get("content-security-policy", "")
            self.assertIn("frame-ancestors 'none'", csp)
            self.assertIn("img-src 'self' data: blob:", csp)
            self.assertIn("connect-src 'self'", csp)
            self.assertIn("script-src 'self'", csp)
            self._assert_security_headers(hdrs)

        # Over statické servírovanie preview_pilot.js a preview_pilot.css cez STATIC
        fake_static = tmp / "static"
        fake_static.mkdir()
        (fake_static / "preview_pilot.js").write_text("export const PILOT_OK = true;\n", encoding="utf-8")
        (fake_static / "preview_pilot.css").write_text(".pilot-strip { display: flex; }\n", encoding="utf-8")
        with mock.patch.object(redesign_server, "STATIC", fake_static):
            code, hdrs, raw = self._req(pt_srv.server_port, "GET", "/static/preview_pilot.js")
            self.assertEqual(code, 200)
            self.assertEqual(hdrs.get("content-type"), "text/javascript; charset=utf-8")
            self.assertIn(b"PILOT_OK", raw)
            self._assert_security_headers(hdrs)

            code, hdrs, raw = self._req(pt_srv.server_port, "GET", "/static/preview_pilot.css")
            self.assertEqual(code, 200)
            self.assertEqual(hdrs.get("content-type"), "text/css; charset=utf-8")
            self.assertIn(b".pilot-strip", raw)
            self._assert_security_headers(hdrs)


if __name__ == "__main__":
    unittest.main()
