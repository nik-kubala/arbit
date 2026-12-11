"""Offline: žiadne produkčné ani bookmaker požiadavky."""
import http.client
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

from .server import AppState, make_server
from .tests_event_projection import _event_payload, SECRET


class LiveBoundary(unittest.TestCase):
    def test_upstream_does_not_initialize_tracker_storage(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "personal"
            AppState(path, "http://127.0.0.1:1", seed=True)
            self.assertFalse(path.exists())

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
