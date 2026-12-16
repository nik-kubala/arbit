"""Offline: žiadne produkčné ani bookmaker požiadavky."""
import http.client
import json
import socket
import subprocess
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

from .server import AppState, INSPECTOR_STATIC, make_server
from .tests_event_projection import _diag_payload, _event_payload, _resolution_payload, SECRET


def _unused_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class LiveBoundary(unittest.TestCase):
    def test_upstream_does_not_initialize_tracker_storage(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "personal"
            AppState(path, "http://127.0.0.1:1", seed=True)
            self.assertFalse(path.exists())

    def test_preview_balances_are_local_and_same_origin_only(self):
        tmp = Path(self.enterContext(TemporaryDirectory()))
        app = AppState(tmp, "http://127.0.0.1:1", seed=False, preview_tracker=True)
        server = make_server(app, port=0)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        origin = f"http://127.0.0.1:{server.server_port}"

        def request(method, path, source=origin):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=2)
            try:
                body = None if method == "GET" else b'{"available_eur":25}'
                conn.request(method, path, body, {"Origin": source})
                response = conn.getresponse()
                return response.status, json.loads(response.read())
            finally:
                conn.close()

        balances = "/api/app/balances"
        self.assertEqual(request("PUT", balances + "/nike", "https://example.org")[0], 403)
        self.assertEqual(request("POST", "/api/arb/start", "https://example.org")[0], 403)
        self.assertEqual(request("POST", "/api/arb/stop")[0], 403)
        self.assertEqual(request("PUT", balances + "/nike")[0], 200)
        self.assertEqual(request("GET", balances)[1]["balances"]["nike"]["available_eur"], 25)
        self.assertFalse((tmp / "tracker.sqlite3").exists())

    def test_only_exact_reads_cross_boundary(self):
        seen = []
        continuation = "group?cursor=%5B%22gep%22%2C9%2C11%5D&group_key=abc"

        class Fake(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.path)
                status = {"/api/ops": 302, "/api/arb/history/browse?cursor=gone": 410,
                          "/api/arb/history/" + continuation: 503,
                          "/api/arb/history/browse": 413}.get(self.path, 200)
                body = b'{"now":123}'
                if self.path.startswith("/api/arb/leg?"):
                    url = "https://www.nike.sk/tipovanie/zapas/42"
                    if "fixture=43" in self.path:
                        url += "?token=" + SECRET
                    body = json.dumps({"event_url": url, "extra": SECRET}).encode()
                if self.path.startswith("/api/event?"):
                    status, payload = ((404, {"error": "unknown_event", "extra": SECRET})
                                       if "fid=gone" in self.path else (200, _event_payload()))
                    if status == 200:
                        payload["source_state"]["reasons"] = ["offline", "Bearer SYNTHETIC_ONLY"]
                    body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header('Location', '/api/arb')
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(body)

        upstream = HTTPServer(('127.0.0.1', 0), Fake)
        self.addCleanup(upstream.server_close)
        tmp = self.enterContext(TemporaryDirectory())
        state = AppState(Path(tmp), f'http://127.0.0.1:{upstream.server_port}', seed=False)
        preview = make_server(state, port=0)
        self.addCleanup(preview.server_close)
        for server in (upstream, preview):
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.shutdown)
        for method, path, status in [('GET', '/api/books', 200), ('GET', '/api/books', 200), ('GET', '/api/ops', 502), ('GET', '/api/arb', 403), ('GET', '/api/books?x=1', 403), ('GET', '/__preview/scenario?name=error', 403), ('POST', '/api/arb/start', 403), ('PUT', '/api/app/balances/x', 403)]:
            with self.subTest(path=path, method=method):
                c = http.client.HTTPConnection('127.0.0.1', preview.server_port, timeout=2)
                try:
                    c.request(method, path, body=b'{}' if method != 'GET' else None)
                    r = c.getresponse()
                    self.assertEqual(r.status, status)
                    body = r.read()
                    if status == 200:
                        self.assertEqual(body, b'{"now":123}')
                finally:
                    c.close()
        self.assertEqual(seen, ['/api/books', '/api/ops'])
        for method, path, status in (
                ("GET", "/api/arb/pending", 200),
                ("GET", "/api/arb/pending?live=1", 403),
                ("POST", "/api/arb/pending", 403)):
            with self.subTest(path=path, method=method):
                c = http.client.HTTPConnection("127.0.0.1", preview.server_port, timeout=2)
                try:
                    c.request(method, path, body=b"{}" if method == "POST" else None)
                    response = c.getresponse()
                    self.assertEqual(response.status, status)
                    response.read()
                finally:
                    c.close()
        self.assertEqual(seen[2:], ["/api/arb/pending"])
        seen[2:] = []
        for path, status in [("browse?cursor=gone", 410), ("browse", 413), ("group?stable=1&group_key=abc", 200),
                             (continuation, 503), ("group?cursor=bad&group_key=abc", 403),
                             ("episode?id=1&limit=200", 200), ("recent?limit=1001", 403),
                             ("browse?sort=bad", 403), ("browse?limit=1&limit=2", 403), ("episode?id=-1", 403)]:
            c = http.client.HTTPConnection('127.0.0.1', preview.server_port, timeout=2)
            try:
                c.request("GET", "/api/arb/history/" + path)
                response = c.getresponse()
                self.assertEqual(response.status, status)
                response.read()
            finally:
                c.close()
        self.assertEqual(seen[2:], ["/api/arb/history/browse?cursor=gone", "/api/arb/history/browse",
                                    "/api/arb/history/group?group_key=abc&stable=1",
                                    "/api/arb/history/" + continuation, "/api/arb/history/episode?id=1&limit=200"])
        seen.clear()
        for query, status in [("limit=200&bk=NikeSK", 200), ("limit=200&bk=NikeSK", 200),
                              ("limit=201&bk=NikeSK", 403), ("limit=1&bk=NikeSK&bk=Stake", 403)]:
            c = http.client.HTTPConnection("127.0.0.1", preview.server_port, timeout=2)
            try:
                c.request("GET", "/api/feed?" + query)
                response = c.getresponse()
                self.assertEqual(response.status, status)
                response.read()
            finally:
                c.close()
        self.assertEqual(seen, ["/api/feed?bk=NikeSK&limit=200"] * 2)
        leg = "/api/arb/leg?bookmaker=NikeSK&source=prematch&fixture=42"
        for target, expected in [(leg, 200), (leg + "&fixture=43", 403),
                                 (leg.replace("prematch", "live"), 403), (leg.replace("42", "43"), 502)]:
            code, body = state.upstream.get(target)
            self.assertEqual(code, expected)
            self.assertNotIn(SECRET.encode(), body)
            if code == 200:
                self.assertEqual(json.loads(body), {"event_url": "https://www.nike.sk/tipovanie/zapas/42"})
        for target, expected in [("/api/event?bk=FortunaSK&src=prematch&fid=42", 200),
                                 ("/api/event?bk=FortunaSK&src=prematch&fid=wrong", 502),
                                 ("/api/event?bk=FortunaSK&src=prematch&fid=gone", 404),
                                 ("/api/raw?bk=FortunaSK&src=prematch&fid=42", 403)]:
            c = http.client.HTTPConnection("127.0.0.1", preview.server_port, timeout=2)
            try:
                c.request("GET", target)
                response = c.getresponse()
                body = response.read()
                self.assertEqual(response.status, expected)
                self.assertNotIn(SECRET.encode(), body)
                self.assertNotIn(b"SYNTHETIC_ONLY", body)
                if expected == 200:
                    self.assertEqual(json.loads(body)["markets"][0]["selections"][0]["price"], 2.1)
                    self.assertIn("offline", json.loads(body)["source_state"]["reasons"])
            finally:
                c.close()


class PreviewTrackerProxyRoutes(unittest.TestCase):
    def _start_server(self, srv):
        self.addCleanup(srv.server_close)
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(srv.shutdown)
        return srv

    def _req(self, port, method, path, *, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            try:
                conn.request(method, path, body=body, headers=headers or {})
            except (BrokenPipeError, ConnectionResetError):
                pass
            res = conn.getresponse()
            raw = res.read()
            return res.status, dict(res.getheaders()), raw
        finally:
            conn.close()

    def test_monacobet_live_reads_and_leg_validation(self):
        seen = []

        class FakeUpstream(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                seen.append(self.path)
                body = {"ok": True}
                if self.path.startswith("/api/event?"):
                    body = {**_event_payload(), "bookmaker": "MonacoBetSK"}
                elif self.path.startswith("/api/resolution?"):
                    body = {**_resolution_payload(), "bookmaker": "MonacoBetSK", "id": "42"}
                elif self.path.startswith("/api/diag?"):
                    body = {**_diag_payload(), "bookmaker": "MonacoBetSK"}
                elif self.path.startswith("/api/arb/leg?"):
                    if "fixture=null" in self.path:
                        body = {"event_url": None, "extra": SECRET}
                    elif "fixture=capfalse" in self.path:
                        body = {"event_url": "https://kurzy.monacobet.sk/zapas/1",
                                "capabilities": {"event_link": False}, "extra": SECRET}
                    elif "fixture=kurzy" in self.path:
                        body = {"event_url": "https://kurzy.monacobet.sk/zapas/1", "extra": SECRET}
                    elif "fixture=dualsoft" in self.path:
                        body = {"event_url": "https://ibet-monaco.dualsoft.bet/event/1", "extra": SECRET}
                    elif "fixture=bad" in self.path:
                        body = {"event_url": "https://evil.example/zapas/1", "extra": SECRET}
                    else:
                        body = {}
                raw = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        upstream = self._start_server(HTTPServer(("127.0.0.1", 0), FakeUpstream))
        tmp = Path(self.enterContext(TemporaryDirectory()))
        state = AppState(tmp, f"http://127.0.0.1:{upstream.server_port}", seed=False)
        for path in ("/api/tree?bk=MonacoBetSK", "/api/odds?bk=MonacoBetSK&limit=50",
                     "/api/feed?bk=MonacoBetSK&limit=50", "/api/event?bk=MonacoBetSK&src=prematch&fid=42",
                     "/api/resolution?bk=MonacoBetSK&fid=42", "/api/diag?bk=MonacoBetSK"):
            code, raw = state.upstream.get(path)
            self.assertEqual(code, 200, (path, raw))

        for fixture, exp_code, exp_url in (
                ("null", 200, None),
                ("empty", 200, None),
                ("capfalse", 200, None),
                ("kurzy", 200, "https://kurzy.monacobet.sk/zapas/1"),
                ("dualsoft", 200, "https://ibet-monaco.dualsoft.bet/event/1"),
                ("bad", 502, None)):
            code, raw = state.upstream.get(f"/api/arb/leg?bookmaker=MonacoBetSK&source=prematch&fixture={fixture}")
            self.assertEqual(code, exp_code, (fixture, raw))
            self.assertNotIn(SECRET.encode(), raw)
            if exp_code == 200:
                self.assertEqual(json.loads(raw), {"event_url": exp_url})

    def test_favicon_shared_static_and_meta(self):
        upstream_hits = []
        serve_freshness = [False]

        class FakeUpstream(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                upstream_hits.append(self.path)
                if self.path == "/freshness.js" and serve_freshness[0]:
                    raw = b"globalThis.SurebetFreshness = { SCHEMA_VERSION: 1 };\n"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/javascript; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                raw = b'{"error":"not_found"}'
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        upstream = self._start_server(HTTPServer(("127.0.0.1", 0), FakeUpstream))
        up_url = f"http://127.0.0.1:{upstream.server_port}"
        tmp = Path(self.enterContext(TemporaryDirectory()))

        ro_app = AppState(tmp / "ro", up_url, seed=False, preview_tracker=False)
        ro_srv = self._start_server(make_server(ro_app, port=0))
        code, _, raw = self._req(ro_srv.server_port, "GET", "/favicon.ico")
        self.assertEqual(code, 204)
        self.assertEqual(raw, b"")
        code, _, raw = self._req(ro_srv.server_port, "GET", "/api/app/meta")
        self.assertEqual(code, 200)
        meta_ro = json.loads(raw)
        self.assertFalse(meta_ro["preview_tracker"])
        self.assertFalse(meta_ro["bettracker_v2"])
        self.assertFalse(meta_ro["helper_proxy"])
        code, _, raw = self._req(ro_srv.server_port, "GET", "/static/shared/freshness.js")
        self.assertEqual(code, 200)
        self.assertIn(b"SurebetFreshness", raw)
        self.assertEqual(upstream_hits, [])

        pt_app = AppState(tmp / "pt", up_url, seed=False, preview_tracker=True)
        pt_srv = self._start_server(make_server(pt_app, port=0))
        code, _, raw = self._req(pt_srv.server_port, "GET", "/favicon.ico")
        self.assertEqual(code, 204)
        self.assertEqual(raw, b"")

        code, hdrs, raw = self._req(pt_srv.server_port, "GET", "/")
        self.assertEqual(code, 200)
        self.assertIn(b'rel="icon"', raw)
        self.assertIn(b'src="static/shared/execution.js"', raw)
        self.assertIn(b'src="static/shared/assisted.js"', raw)
        self.assertIn(b'src="static/shared/freshness.js"', raw)
        for doc_path in ("/", "/index.html", "/static/preview.html"):
            dcode, dhdrs, _ = self._req(pt_srv.server_port, "GET", doc_path)
            self.assertEqual(dcode, 200)
            self.assertEqual(dhdrs.get("X-Frame-Options"), "DENY")
            csp = dhdrs.get("Content-Security-Policy") or ""
            self.assertIn("default-src 'self'", csp)
            self.assertIn("script-src 'self'", csp)
            self.assertIn("frame-ancestors 'none'", csp)
            self.assertIn("form-action 'self'", csp)
            self.assertIn("img-src 'self' data:", csp)
        # Non-preview_tracker mode stays untouched (no CSP header change on index.html)
        ro_code, ro_hdrs, _ = self._req(ro_srv.server_port, "GET", "/")
        self.assertEqual(ro_code, 200)
        self.assertIsNone(ro_hdrs.get("Content-Security-Policy"))
        self.assertIsNone(ro_hdrs.get("X-Frame-Options"))

        code, _, raw = self._req(pt_srv.server_port, "GET", "/api/app/meta")
        meta_pt = json.loads(raw)
        self.assertTrue(meta_pt["preview_tracker"])
        self.assertTrue(meta_pt["bettracker_v2"])
        self.assertTrue(meta_pt["helper_proxy"])

        for name in ("execution.js", "assisted.js"):
            code, hdrs, raw = self._req(pt_srv.server_port, "GET", f"/static/shared/{name}")
            self.assertEqual(code, 200)
            self.assertEqual(hdrs.get("Content-Type"), "text/javascript; charset=utf-8")
            self.assertEqual(hdrs.get("Cache-Control"), "no-store")
            self.assertEqual(hdrs.get("X-Content-Type-Options"), "nosniff")
            self.assertEqual(raw, (INSPECTOR_STATIC / name).read_bytes())

        code, _, _ = self._req(pt_srv.server_port, "GET", "/static/shared/app.js")
        self.assertEqual(code, 404)

        if not (INSPECTOR_STATIC / "freshness.js").is_file():
            code, hdrs, raw = self._req(pt_srv.server_port, "GET", "/static/shared/freshness.js")
            self.assertEqual(code, 200)
            self.assertEqual(hdrs.get("Content-Type"), "text/javascript; charset=utf-8")
            self.assertIn(b"SurebetFreshness loaded when merged", raw)

            serve_freshness[0] = True
            code, _, raw = self._req(pt_srv.server_port, "GET", "/static/shared/freshness.js")
            self.assertEqual(code, 200)
            self.assertIn(b"SCHEMA_VERSION: 1", raw)

    def test_helper_proxy_offline_online_and_validation(self):
        tmp = Path(self.enterContext(TemporaryDirectory()))
        for bad in ("http://example.org:18791", "http://localhost:18791", "https://127.0.0.1:18791",
                    "http://127.0.0.1:18791/status", "http://user@127.0.0.1:18791"):
            with self.assertRaises(ValueError):
                AppState(tmp / "bad", "http://127.0.0.1:1", seed=False, preview_tracker=True, helper_url=bad)

        dead_port = _unused_loopback_port()
        off_app = AppState(tmp / "off", "http://127.0.0.1:1", seed=False, preview_tracker=True,
                           helper_url=f"http://127.0.0.1:{dead_port}")
        off_srv = self._start_server(make_server(off_app, port=0))
        origin = f"http://127.0.0.1:{off_srv.server_port}"

        code, hdrs, raw = self._req(off_srv.server_port, "GET", "/api/helper/status")
        self.assertEqual(code, 200)
        self.assertEqual(hdrs.get("Cache-Control"), "no-store")
        self.assertEqual(json.loads(raw), {"ok": False, "reachable": False, "status": "offline"})

        code, _, raw = self._req(off_srv.server_port, "POST", "/api/helper/hud",
                                 body=b'{"mode":"MANUAL"}', headers={"Origin": origin})
        self.assertEqual(code, 503)
        self.assertEqual(json.loads(raw), {"ok": False, "reachable": False, "error": "helper_unreachable"})

        helper_seen = []

        class FakeHelper(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                helper_seen.append(("GET", self.path, self.headers.get_all("Host"), self.headers.get_all("Origin")))
                raw = json.dumps({"ok": True, "status": "ok", "state": "idle"}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                payload = json.loads(self.rfile.read(n))
                helper_seen.append(("POST", self.path, self.headers.get_all("Host"),
                                    self.headers.get_all("Origin"), self.headers.get("Content-Type"), payload))
                raw = json.dumps({"ok": True, "launched": 2}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        helper = self._start_server(HTTPServer(("127.0.0.1", 0), FakeHelper))
        on_app = AppState(tmp / "on", "http://127.0.0.1:1", seed=False, preview_tracker=True,
                          helper_url=f"http://127.0.0.1:{helper.server_port}")
        on_srv = self._start_server(make_server(on_app, port=0))
        on_origin = f"http://127.0.0.1:{on_srv.server_port}"

        code, _, raw = self._req(on_srv.server_port, "GET", "/api/helper/status")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["status"], "ok")
        self.assertEqual(helper_seen[0], ("GET", "/status", [f"127.0.0.1:{helper.server_port}"], ["http://127.0.0.1:18790"]))

        # Cross-origin and missing-origin rejected; oversized (>16 KiB) rejected with 413
        self.assertEqual(self._req(on_srv.server_port, "POST", "/api/helper/hud-pair", body=b'{}')[0], 403)
        self.assertEqual(self._req(on_srv.server_port, "POST", "/api/helper/hud-pair",
                                   body=b'{}', headers={"Origin": "https://evil.example"})[0], 403)
        big = json.dumps({"pad": "x" * (16 * 1024 + 64)}).encode()
        self.assertEqual(self._req(on_srv.server_port, "POST", "/api/helper/hud-pair",
                                   body=big, headers={"Origin": on_origin})[0], 413)
        self.assertEqual(self._req(on_srv.server_port, "POST", "/api/helper/preview",
                                   body=b'{}', headers={"Origin": on_origin})[0], 403)

        code, _, raw = self._req(on_srv.server_port, "POST", "/api/helper/hud-pair",
                                 body=b'{"key":"abc","mode":"MANUAL"}', headers={"Origin": on_origin})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw), {"ok": True, "launched": 2})
        self.assertEqual(helper_seen[1], (
            "POST", "/hud-pair", [f"127.0.0.1:{helper.server_port}"],
            ["http://127.0.0.1:18790"], "application/json", {"key": "abc", "mode": "MANUAL"},
        ))

    def test_preview_upstream_get_post_and_bettracker_v2_proxy(self):
        seen = []
        valid_token = "Bearer " + "a" * 64

        class FakeUpstream(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _record(self, method, raw_len=0):
                seen.append({
                    "method": method,
                    "path": self.path,
                    "host": self.headers.get_all("Host"),
                    "origin": self.headers.get_all("Origin"),
                    "auth": self.headers.get_all("Authorization"),
                    "ctype": self.headers.get("Content-Type"),
                    "cl": self.headers.get("Content-Length"),
                    "xfwd": [h for h in ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto")
                             if self.headers.get_all(h)],
                    "te": self.headers.get("Transfer-Encoding"),
                    "len": raw_len,
                })

            def _reply(self, status, payload):
                raw = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                self._record("GET")
                if self.path.startswith("/api/bettracker/v2/"):
                    if self.headers.get_all("Authorization") == ["Bearer " + "b" * 64]:
                        return self._reply(401, {"error": "unauthorized"})
                    if self.headers.get_all("Authorization") != [valid_token]:
                        return self._reply(403, {"error": "forbidden"})
                    if "rate_limit=1" in self.path:
                        return self._reply(429, {"error": "rate_limited"})
                    return self._reply(200, {"ok": True, "path": self.path, "seq": len(seen)})
                return self._reply(200, {"ok": True, "path": self.path, "seq": len(seen)})

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                self._record("POST", len(raw))
                if self.path.startswith("/api/bettracker/v2/"):
                    if self.headers.get_all("Authorization") != [valid_token]:
                        return self._reply(403, {"error": "forbidden"})
                return self._reply(200, {"ok": True, "path": self.path, "bytes": len(raw)})

        upstream = self._start_server(HTTPServer(("127.0.0.1", 0), FakeUpstream))
        up_netloc = f"127.0.0.1:{upstream.server_port}"
        up_origin = f"http://{up_netloc}"
        tmp = Path(self.enterContext(TemporaryDirectory()))

        # 1) Plain upstream mode MUST keep all new R16-R20 routes blocked (403, zero upstream hits)
        ro_app = AppState(tmp / "ro", up_origin, seed=False, preview_tracker=False)
        ro_srv = self._start_server(make_server(ro_app, port=0))
        ro_origin = f"http://127.0.0.1:{ro_srv.server_port}"
        for method, path in (
                ("GET", "/api/arb"), ("GET", "/api/execution-policy/presets"),
                ("GET", "/api/analytics/scorecard"), ("GET", "/api/arb-analytics"),
                ("GET", "/api/prefill/support-matrix"), ("GET", "/api/prefill/telemetry"),
                ("GET", "/api/arb/prep/stats"), ("GET", "/api/bettracker/v2/overview"),
                ("GET", "/api/helper/status"),
                ("POST", "/api/arb/start"), ("POST", "/api/arb/revalidate"),
                ("POST", "/api/prefill/telemetry"), ("POST", "/api/arb/prep/start"),
                ("POST", "/api/arb/prep/finish"), ("POST", "/api/bettracker/v2/command"),
                ("POST", "/api/helper/hud")):
            code, _, _ = self._req(ro_srv.server_port, method, path,
                                   body=b"{}" if method == "POST" else None,
                                   headers={"Origin": ro_origin})
            self.assertEqual(code, 403, (method, path))
        self.assertEqual(seen, [])

        # 2) preview_tracker mode enables all R16-R20 proxy routes with strict caching & security headers
        pt_app = AppState(tmp / "pt", up_origin, seed=False, preview_tracker=True)
        pt_srv = self._start_server(make_server(pt_app, port=0))
        pt_origin = f"http://127.0.0.1:{pt_srv.server_port}"

        # Uncached GET /api/arb -> 2 hits = 2 upstream calls
        self.assertEqual(self._req(pt_srv.server_port, "GET", "/api/arb")[0], 200)
        self.assertEqual(self._req(pt_srv.server_port, "GET", "/api/arb")[0], 200)
        self.assertEqual(sum(1 for r in seen if r["path"] == "/api/arb"), 2)

        # Cached GET /api/arb-analytics (45s) & /api/execution-policy/presets (60s) & /api/prefill/support-matrix (60s)
        for path in ("/api/arb-analytics", "/api/execution-policy/presets",
                     "/api/prefill/support-matrix?bookmaker=MonacoBetSK"):
            c1, _, b1 = self._req(pt_srv.server_port, "GET", path)
            c2, _, b2 = self._req(pt_srv.server_port, "GET", path)
            self.assertEqual((c1, c2), (200, 200), path)
            self.assertEqual(b1, b2, path)
            self.assertEqual(sum(1 for r in seen if r["path"] == path), 1, path)
            self.assertIn(path, pt_app.upstream.cache)

        # Pass-through GET /api/analytics/scorecard (optional low_sample_n 1..10000)
        self.assertEqual(self._req(pt_srv.server_port, "GET", "/api/analytics/scorecard")[0], 200)
        self.assertEqual(self._req(pt_srv.server_port, "GET", "/api/analytics/scorecard?low_sample_n=25")[0], 200)
        self.assertEqual(self._req(pt_srv.server_port, "GET", "/api/analytics/scorecard?low_sample_n=25")[0], 200)
        self.assertEqual(sum(1 for r in seen if r["path"] == "/api/analytics/scorecard?low_sample_n=25"), 2)
        for bad_q in ("?low_sample_n=0", "?low_sample_n=10001", "?low_sample_n=abc", "?other=1"):
            self.assertEqual(self._req(pt_srv.server_port, "GET", "/api/analytics/scorecard" + bad_q)[0], 400)

        # Uncached GET /api/prefill/telemetry & /api/arb/prep/stats
        self.assertEqual(self._req(pt_srv.server_port, "GET", "/api/prefill/telemetry?limit=10")[0], 200)
        self.assertEqual(self._req(pt_srv.server_port, "GET", "/api/arb/prep/stats?sport=soccer")[0], 200)

        # POST /api/arb/start + other upstream POSTs: origin check (incl. scheme), headers, no X-Forwarded-*, body caps
        self.assertEqual(self._req(pt_srv.server_port, "POST", "/api/arb/start", body=b"{}")[0], 403)
        self.assertEqual(self._req(pt_srv.server_port, "POST", "/api/arb/start",
                                   body=b"{}", headers={"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self._req(pt_srv.server_port, "POST", "/api/arb/start",
                                   body=b"{}", headers={"Origin": f"https://127.0.0.1:{pt_srv.server_port}"})[0], 403)
        code, _, raw = self._req(
            pt_srv.server_port, "POST", "/api/arb/start",
            body=b'{"stake":100}',
            headers={"Origin": pt_origin, "X-Forwarded-For": "10.0.0.1"},
        )
        self.assertEqual(code, 200)
        last = seen[-1]
        self.assertEqual(last["host"], [up_netloc])
        self.assertEqual(last["origin"], [up_origin])
        self.assertEqual(last["ctype"], "application/json")
        self.assertEqual(last["cl"], str(len(b'{"stake":100}')))
        self.assertEqual(last["xfwd"], [])

        for path, cap in (("/api/arb/start", 64 * 1024), ("/api/arb/revalidate", 16 * 1024),
                          ("/api/prefill/telemetry", 8 * 1024), ("/api/arb/prep/start", 16 * 1024),
                          ("/api/arb/prep/finish", 16 * 1024)):
            self.assertEqual(self._req(pt_srv.server_port, "POST", path,
                                       body=b'{"ok":true}', headers={"Origin": pt_origin})[0], 200, path)
            oversized = b'{"x":"' + (b"a" * cap) + b'"}'
            self.assertEqual(self._req(pt_srv.server_port, "POST", path,
                                       body=oversized, headers={"Origin": pt_origin})[0], 413, path)

        # BetTracker v2 GET: locked 403, Sec-Fetch-Site check, auth pass-through, never cached
        self.assertEqual(self._req(pt_srv.server_port, "GET", "/api/bettracker/v2/overview",
                                   headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self._req(pt_srv.server_port, "GET", "/api/bettracker/v2/unknown")[0], 403)
        code, _, raw = self._req(pt_srv.server_port, "GET", "/api/bettracker/v2/overview")
        self.assertEqual(code, 403)
        self.assertEqual(json.loads(raw), {"error": "forbidden"})
        # Upstream 401 and 429 pass through verbatim (never masked as 502)
        code, _, raw = self._req(pt_srv.server_port, "GET", "/api/bettracker/v2/overview",
                                 headers={"Authorization": "Bearer " + "b" * 64})
        self.assertEqual(code, 401)
        self.assertEqual(json.loads(raw), {"error": "unauthorized"})
        code, _, raw = self._req(pt_srv.server_port, "GET", "/api/bettracker/v2/overview?rate_limit=1",
                                 headers={"Authorization": valid_token})
        self.assertEqual(code, 429)
        self.assertEqual(json.loads(raw), {"error": "rate_limited"})

        c1, h1, b1 = self._req(pt_srv.server_port, "GET", "/api/bettracker/v2/overview?as_of_seq=1",
                               headers={"Authorization": valid_token, "X-Forwarded-For": "1.2.3.4"})
        c2, _, b2 = self._req(pt_srv.server_port, "GET", "/api/bettracker/v2/overview?as_of_seq=1",
                              headers={"Authorization": valid_token})
        self.assertEqual((c1, c2), (200, 200))
        self.assertEqual(h1.get("Cache-Control"), "no-store")
        self.assertNotEqual(json.loads(b1)["seq"], json.loads(b2)["seq"])  # never cached!
        self.assertFalse(any("/api/bettracker/v2/" in k for k in pt_app.upstream.cache))
        last_bt = seen[-1]
        self.assertEqual(last_bt["auth"], [valid_token])
        self.assertEqual(last_bt["host"], [up_netloc])
        self.assertEqual(last_bt["origin"], [up_origin])
        self.assertEqual(last_bt["xfwd"], [])

        # BetTracker v2 POST: reject query string, origin check, 64 KiB / 5 MiB / 5.5 MiB caps
        self.assertEqual(self._req(pt_srv.server_port, "POST", "/api/bettracker/v2/command?x=1",
                                   body=b"{}", headers={"Origin": pt_origin, "Authorization": valid_token})[0], 400)
        self.assertEqual(self._req(pt_srv.server_port, "POST", "/api/bettracker/v2/command",
                                   body=b"{}", headers={"Authorization": valid_token})[0], 403)
        self.assertEqual(self._req(pt_srv.server_port, "POST", "/api/bettracker/v2/command",
                                   body=b'{"a":1}', headers={"Origin": pt_origin})[0], 403)
        self.assertEqual(self._req(pt_srv.server_port, "POST", "/api/bettracker/v2/command",
                                   body=b'{"a":1}', headers={"Origin": pt_origin, "Authorization": valid_token})[0], 200)
        self.assertEqual(self._req(pt_srv.server_port, "POST", "/api/bettracker/v2/command",
                                   body=b'{"x":"' + b"a" * (64 * 1024) + b'"}',
                                   headers={"Origin": pt_origin, "Authorization": valid_token})[0], 413)

        over_5m = b'{"x":"' + b"a" * (5 * 1024 * 1024) + b'"}'
        self.assertEqual(self._req(pt_srv.server_port, "POST", "/api/bettracker/v2/statements/preview",
                                   body=over_5m, headers={"Origin": pt_origin, "Authorization": valid_token})[0], 413)

        # 5.25 MiB accepted by statements/confirm (<= 5.5 MiB), 5.5 MiB + 1 rejected with 413
        body_525m = b'{"x":"' + b"a" * (5 * 1024 * 1024 + 256 * 1024) + b'"}'
        code, _, raw = self._req(pt_srv.server_port, "POST", "/api/bettracker/v2/statements/confirm",
                                 body=body_525m, headers={"Origin": pt_origin, "Authorization": valid_token})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["bytes"], len(body_525m))
        over_55m = b'{"x":"' + b"a" * (5 * 1024 * 1024 + 512 * 1024) + b'"}'
        self.assertEqual(self._req(pt_srv.server_port, "POST", "/api/bettracker/v2/statements/confirm",
                                   body=over_55m, headers={"Origin": pt_origin, "Authorization": valid_token})[0], 413)

    def test_cli_rejects_non_loopback_helper_url(self):
        root = Path(__file__).resolve().parents[3]
        result = subprocess.run(
            [sys.executable, "-m", "surebet.inspector.redesign",
             "--upstream", "http://127.0.0.1:18790", "--preview-tracker",
             "--data-dir", "/tmp/surebet-test-cli", "--helper-url", "http://example.org:18791"],
            cwd=root, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))

    def test_prefill_build_pair_legs_python_node_contract(self):
        """P1-1: Real Python tools/prefill.py:checked_pair() & checked_pick() accept Node buildPairLegs()."""
        import importlib.util
        import time as _time

        from ..betproof import checked_row

        root = Path(__file__).resolve().parents[3]
        spec = importlib.util.spec_from_file_location("surebet_tools_prefill_contract", root / "tools" / "prefill.py")
        assert spec and spec.loader
        prefill = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(prefill)

        now = _time.time()
        episode = now - 30.0
        start = now + 7200.0
        conf_at = now - 3.0
        fort_url = "https://www.ifortuna.sk/stavkovanie/futbal/slovensko/slovan-trnava?filter=all&tab=offer"
        fort_sid = "ufo:opt:ab12-cd34-ef56-gh78"
        nike_url = "https://www.nike.sk/tipovanie/zapas/987654"

        confirmed_opp = {
            "key": "arb:contract-confirmed",
            "live": False,
            "state": "active",
            "market": "h2h",
            "canonical_market": "h2h",
            "label": "Víťaz zápasu",
            "payout_basis": "market_outcomes",
            "profit": 3.85,
            "first_seen": episode,
            "active_since": episode,
            "confirmed_at": conf_at,
            "actionable": True,
            "actionable_until": now + 27.0,
            "identity_verified": True,
            "identity_provisional": False,
            "identity_valid_until": now + 300.0,
            "settlement": "verified",
            "settlement_status": "compatible",
            "event": {
                "id": "ev-c1",
                "sport": "soccer",
                "league": "Fallback League That Must Not Overwrite Empty String",
                "home": "Slovan Bratislava",
                "away": "Spartak Trnava",
                "start": start + 60.0,
                "live": False,
            },
            "legs": [
                {
                    "bookmaker": "FortunaSK",
                    "source": "prematch",
                    "fixture": "ufo:mtch:ab12-cd34",
                    "market_id": "ufo:mkt:ab12-cd34-ef56",
                    "selection_id": fort_sid,
                    "outcome": "home",
                    "price": 2.15,
                    "stake": 12.0,
                    "updated": conf_at,
                    "confirmed_at": conf_at,
                    "event_name": "Slovan Bratislava - Spartak Trnava",
                    "market_name": "Víťaz zápasu",
                    "selection_name": "Slovan Bratislava",
                    "native_start": start,
                    "native_competition": "",  # empty string MUST stay "" (not None / not event.league!)
                    "deep_link": {
                        "schema": "surebet-deeplink/1",
                        "bookmaker": "FortunaSK",
                        "native_event_id": "ufo:mtch:ab12-cd34",
                        "native_market_id": "ufo:mkt:ab12-cd34-ef56",
                        "native_selection_id": fort_sid,
                        "event_url": fort_url,
                        "betslip_url": fort_url + "&productSelections=PREMATCH-" + fort_sid.replace(":", "%3A"),
                        "capabilities": {"event_link": True, "prefill_betslip": True},
                    },
                },
                {
                    "bookmaker": "NikeSK",
                    "source": "prematch",
                    "fixture": "987654",
                    "market_id": "112233",
                    "selection_id": "445566",
                    "outcome": "away",
                    "price": 2.05,
                    "stake": 13.0,
                    "updated": conf_at,
                    "confirmed_at": conf_at,
                    "event_name": "Slovan Bratislava - Spartak Trnava",
                    "market_name": "Víťaz zápasu",
                    "selection_name": "Spartak Trnava",
                    "native_start": start,
                    "native_competition": None,
                    "deep_link": {
                        "schema": "surebet-deeplink/1",
                        "bookmaker": "NikeSK",
                        "native_event_id": "987654",
                        "native_market_id": "112233",
                        "native_selection_id": "445566",
                        "event_url": nike_url,
                        "betslip_url": f"{nike_url}?betId=112233&selectionCode=445566",
                        "capabilities": {"event_link": True, "prefill_betslip": True},
                    },
                },
            ],
            "allocation": {
                "valid": True,
                "guarantee_safe": True,
                "preliminary": False,
                "payout_basis": "market_outcomes",
                "profit_pct": 3.85,
                "legs": [
                    {"bookmaker": "FortunaSK", "fixture": "ufo:mtch:ab12-cd34", "market_id": "ufo:mkt:ab12-cd34-ef56",
                     "selection_id": fort_sid, "outcome": "home", "price": 2.15, "stake": 12.0},
                    {"bookmaker": "NikeSK", "fixture": "987654", "market_id": "112233",
                     "selection_id": "445566", "outcome": "away", "price": 2.05, "stake": 13.0},
                ],
            },
            "revalidation": {
                "status": "confirmed",
                "force_fresh": True,
                "guarantee_verified": True,
                "quotes_fresh": True,
                "generation": 7,
                "episode_since": episode,
                "completed_at": conf_at,
                "legs": [
                    {"bookmaker": "FortunaSK", "fixture_id": "ufo:mtch:ab12-cd34", "market_id": "ufo:mkt:ab12-cd34-ef56",
                     "selection_id": fort_sid, "outcome": "home", "price": 2.15, "confirmed_at": conf_at, "quote_updated_at": conf_at},
                    {"bookmaker": "NikeSK", "fixture_id": "987654", "market_id": "112233",
                     "selection_id": "445566", "outcome": "away", "price": 2.05, "confirmed_at": conf_at, "quote_updated_at": conf_at},
                ],
            },
        }

        estimated_opp = {
            "key": "arb:contract-estimated",
            "live": False,
            "state": "active",
            "klass": "confirmed",
            "market": "h2h",
            "canonical_market": "h2h",
            "label": "Víťaz zápasu",
            "payout_basis": "market_outcomes",
            "profit": 4.10,
            "first_seen": episode,
            "active_since": episode,
            "confirmed_at": conf_at,
            "actionable": False,
            "manual_review_until": now + 27.0,
            "identity_verified": True,
            "identity_provisional": False,
            "identity_valid_until": now + 300.0,
            "settlement": "unverified",
            "settlement_status": "unknown",
            "event": {
                "id": "ev-e1",
                "sport": "icehockey",
                "league": "Tipos Extraliga",
                "home": "HC Slovan",
                "away": "HC Košice",
                "start": start,
                "live": False,
            },
            "legs": [
                {
                    "bookmaker": "FortunaSK",
                    "source": "prematch",
                    "fixture": "ufo:mtch:ab12-cd34",
                    "market_id": "ufo:mkt:ab12-cd34-ef56",
                    "selection_id": fort_sid,
                    "outcome": "home",
                    "price": 2.18,
                    "stake": 12.0,
                    "updated": conf_at,
                    "confirmed_at": conf_at,
                    "event_name": "HC Slovan - HC Košice",
                    "market_name": "Víťaz zápasu",
                    "selection_name": "",  # empty string MUST stay "" (never synthesized!)
                    "native_start": start,
                    "native_competition": "",
                    "deep_link": {
                        "schema": "surebet-deeplink/1",
                        "bookmaker": "FortunaSK",
                        "native_event_id": "ufo:mtch:ab12-cd34",
                        "native_market_id": "ufo:mkt:ab12-cd34-ef56",
                        "native_selection_id": fort_sid,
                        "event_url": fort_url,
                        "capabilities": {"event_link": True, "prefill_betslip": False},
                    },
                },
                {
                    "bookmaker": "MonacoBetSK",
                    "source": "prematch",
                    "fixture": "mb-1001",
                    "market_id": "mb-m-1",
                    "selection_id": "mb-s-2",
                    "outcome": "away",
                    "price": 2.08,
                    "stake": 13.0,
                    "updated": conf_at,
                    "confirmed_at": conf_at,
                    "event_name": "HC Slovan - HC Košice",
                    "market_name": "Víťaz zápasu",
                    "selection_name": "HC Košice",
                    "native_start": start,
                    "native_competition": "",
                    "deep_link": {
                        "schema": "surebet-deeplink/1",
                        "bookmaker": "MonacoBetSK",
                        "native_event_id": "mb-1001",
                        "native_market_id": "mb-m-1",
                        "native_selection_id": "mb-s-2",
                        "event_url": None,
                        "capabilities": {"event_link": False, "prefill_betslip": False},
                    },
                },
            ],
            "revalidation": {
                "status": "estimated",
                "guarantee_verified": False,
                "quotes_fresh": True,
                "episode_since": episode,
                "completed_at": conf_at,
                "estimated_profit": 4.10,
                "allocation": {
                    "valid": True,
                    "preliminary": True,
                    "guarantee_safe": False,
                    "payout_basis": "market_outcomes",
                    "states": [{"net": 1.0}],
                    "profit_pct": 4.10,
                    "legs": [
                        {"bookmaker": "FortunaSK", "fixture": "ufo:mtch:ab12-cd34", "market_id": "ufo:mkt:ab12-cd34-ef56",
                         "selection_id": fort_sid, "outcome": "home", "price": 2.18, "stake": 12.0},
                        {"bookmaker": "MonacoBetSK", "fixture": "mb-1001", "market_id": "mb-m-1",
                         "selection_id": "mb-s-2", "outcome": "away", "price": 2.08, "stake": 13.0},
                    ],
                },
                "legs": [
                    {"bookmaker": "FortunaSK", "fixture_id": "ufo:mtch:ab12-cd34", "market_id": "ufo:mkt:ab12-cd34-ef56",
                     "selection_id": fort_sid, "outcome": "home", "price": 2.18, "confirmed_at": conf_at, "quote_updated_at": conf_at},
                    {"bookmaker": "MonacoBetSK", "fixture_id": "mb-1001", "market_id": "mb-m-1",
                     "selection_id": "mb-s-2", "outcome": "away", "price": 2.08, "confirmed_at": conf_at, "quote_updated_at": conf_at},
                ],
            },
        }

        state = {
            "now": now,
            "running": True,
            "error": None,
            "eligibility": {"ok": True},
            "opportunities": [confirmed_opp, estimated_opp],
        }

        node_script = (
            "import { normalizeArbPayload, buildPairLegs } from './surebet/inspector/redesign/static/preview_arb.js';\n"
            "let buf = '';\n"
            "for await (const c of process.stdin) buf += c;\n"
            "const state = JSON.parse(buf);\n"
            "const rows = normalizeArbPayload(state, state.now);\n"
            "const out = Object.fromEntries(rows.map(r => [r.key, buildPairLegs(r)]));\n"
            "process.stdout.write(JSON.stringify(out));\n"
        )
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", node_script],
            input=json.dumps(state),
            cwd=root,
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        emitted = json.loads(proc.stdout)

        # 1) Confirmed pair -> checked_pair() AND checked_row() AND checked_pick() (both legs!) MUST pass
        conf_legs = emitted["arb:contract-confirmed"]
        self.assertEqual(conf_legs[0][11], "")
        self.assertIsNone(conf_legs[1][11])
        pair_req_conf = {
            "mode": "MANUAL",
            "key": "arb:contract-confirmed",
            "episode": episode,
            "until": now + 25.0,
            "legs": conf_legs,
        }
        checked = prefill.checked_pair(pair_req_conf, state)
        self.assertEqual(len(checked["legs"]), 2)
        self.assertIs(checked["manual_review"], False)
        self.assertEqual(checked["row"]["key"], "arb:contract-confirmed")

        rv_result = {"ok": True, "key": "arb:contract-confirmed", "revalidation": confirmed_opp["revalidation"], "state": state}
        for idx in (0, 1):
            pick_req = {
                "key": "arb:contract-confirmed",
                "episode": episode,
                "until": now + 25.0,
                "index": idx,
                "legs": conf_legs,
            }
            cr = checked_row(pick_req, rv_result, now)
            self.assertEqual(cr["row"]["key"], "arb:contract-confirmed")
            target = prefill.checked_pick(pick_req, rv_result)
            self.assertEqual(target["bookmaker"], confirmed_opp["legs"][idx]["bookmaker"])

        # 2) Estimated pair with "" selection_name & "" native_competition -> checked_pair() MUST pass
        est_legs = emitted["arb:contract-estimated"]
        self.assertEqual(est_legs[0][9], "")
        self.assertEqual(est_legs[0][11], "")
        pair_req_est = {
            "mode": "MANUAL",
            "key": "arb:contract-estimated",
            "episode": episode,
            "until": now + 25.0,
            "legs": est_legs,
        }
        est_checked = prefill.checked_pair(pair_req_est, state)
        self.assertEqual(len(est_checked["legs"]), 2)
        self.assertIs(est_checked["manual_review"], True)
        self.assertEqual(est_checked["row"]["key"], "arb:contract-estimated")
