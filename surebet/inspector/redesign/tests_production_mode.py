"""Offline regresia integrovaného produkčného režimu redesignu.

Žiadny skutočný upstream ani Scanner: lokálny fake Inspector na 127.0.0.1
a lokálny Scanner state.json v TemporaryDirectory. Overuje explicitný opt-in,
read-only upstream allowlist, lokálny bounded current/resolve a to, že sa
osobné zápisy nikdy nepreposielajú na pôvodný Inspector.
"""
from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
import unittest
from copy import deepcopy
from datetime import datetime, timezone
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

from .server import AppState, Upstream, make_server
from .tests_bettracker_http import call, running, scanner_state


class FakeInspector(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        self.server.seen.append(self.path)
        if self.path == "/api/books":
            body = {"books": [], "configured": True}
            code = 200
        elif self.path == "/api/arb":
            body = {"error": "must-not-be-proxied"}
            code = 200
        elif self.path.startswith("/api/arb/history/browse"):
            body = {"groups": [], "next_cursor": None}
            code = 200
        else:
            body = {"error": "not_found"}
            code = 404
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _get(port, path):
    conn = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", path, headers={"Sec-Fetch-Site": "same-origin"})
        res = conn.getresponse()
        return res.status, json.loads(res.read() or b"{}")
    finally:
        conn.close()


class ProductionMode(unittest.TestCase):
    def _start_fake(self):
        fake = HTTPServer(("127.0.0.1", 0), FakeInspector)
        fake.seen = []
        thread = threading.Thread(target=fake.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(fake.server_close)
        self.addCleanup(fake.shutdown)
        return fake

    def test_upstream_url_must_be_loopback(self):
        for bad in ("http://localhost:8790", "https://127.0.0.1:8790", "http://127.0.0.1:8790/x",
                    "http://user@127.0.0.1:8790", "http://127.0.0.1:8790?q=1"):
            with self.assertRaises(ValueError):
                Upstream(bad)

    def test_production_requires_explicit_opt_in(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state.json"
            state.write_text(json.dumps(scanner_state(1_800_000_000.0)), encoding="utf-8")
            with self.assertRaises(ValueError):
                AppState(root / "data", "http://127.0.0.1:1", seed=False, scanner_state_path=state)
            with self.assertRaises(ValueError):
                AppState(root / "data", None, seed=False, scanner_state_path=state, production=True)
            with self.assertRaises(ValueError):
                AppState(root / "data", "http://127.0.0.1:1", seed=True, scanner_state_path=state, production=True)
            with self.assertRaises(ValueError):
                AppState(root / "data", "http://127.0.0.1:1", seed=False,
                         scanner_state_path=root / "data" / "state.json", production=True)
            self.assertFalse((root / "data").exists())

    def test_production_integrates_without_upstream_writes(self):
        fake = self._start_fake()
        upstream_url = f"http://127.0.0.1:{fake.server_port}"
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            scanner = root / "scanner-state.json"
            published = scanner_state(time.time())
            scanner.write_text(json.dumps(published), encoding="utf-8")
            data_dir = root / "production-data"
            app = AppState(data_dir, upstream_url, seed=False, scanner_state_path=scanner, production=True)
            self.assertEqual(app.mode, "production")
            self.assertTrue((data_dir / "tracker.sqlite3").exists())
            self.assertFalse((data_dir / "tracker-demo.sqlite3").exists())
            with running(app) as port:
                self.assertEqual(_get(port, "/api/app/meta")[1]["mode"], "production")
                self.assertTrue(_get(port, "/api/app/meta")[1]["production"])
                current_status, current = _get(port, "/api/app/current")
                self.assertEqual(current_status, 200)
                self.assertEqual(current["source"], "scanner.prematch")
                self.assertEqual(len(current["opportunities"]), 1)
                self.assertEqual(_get(port, "/api/books")[0], 200)
                self.assertEqual(_get(port, "/api/arb")[0], 403)
                self.assertEqual(_get(port, "/api/arb/history/browse")[0], 200)
                self.assertEqual(_get(port, "/__preview/scenario?name=error")[0], 403)
                for book in ("fortuna", "tipsport"):
                    self.assertEqual(call(port, "PUT", f"/api/app/balances/{book}", {"available_eur": 100})[0], 200)
                row = published["surebets"][0]
                payload = {"client_request_id": "prod-1", "stakes_eur": [10.01, 10.01],
                           "opportunity": {"key": row["key"], "episode": row["first_seen"], "market": row["market"],
                                           "start": row["start"], "legs": deepcopy(row["legs"]), "raw": deepcopy(row)}}
                status, created = call(port, "POST", "/api/app/bets", payload)
                self.assertEqual(status, 201, created)
                for method, path, body in (
                        ("POST", "/api/arb/start", {}),
                        ("POST", "/api/arb/history/clear", {}),
                        ("POST", "/api/app/review/incorrect", {"key": row["key"]}),
                        ("POST", "/__preview/reset-reports", {})):
                    self.assertEqual(call(port, method, path, body), (403, {"error": "read_only"}), (method, path))
                self.assertEqual(call(port, "GET", "/api/app/bets")[1]["total"], 1)
            self.assertNotIn("/api/arb", fake.seen)
            self.assertTrue(all(not path.startswith("/api/app/") for path in fake.seen))

    def test_cli_rejects_partial_production(self):
        root = Path(__file__).resolve().parents[3]
        for argv in (
                ["--production", "--upstream", "http://127.0.0.1:1"],
                ["--production", "--scanner-state-path", "/tmp/state.json", "--data-dir", "/tmp/data"],
                ["--upstream", "http://127.0.0.1:1", "--scanner-state-path", "/tmp/state.json", "--data-dir", "/tmp/data"],
                ["--legacy-path", "/tmp/tracker.json"],
                ["--production", "--upstream", "http://127.0.0.1:1", "--scanner-state-path", "/tmp/state.json",
                 "--data-dir", "/tmp/data", "--no-seed"]):
            result = subprocess.run([sys.executable, "-m", "surebet.inspector.redesign", *argv],
                                    cwd=root, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 2, (argv, result.stdout, result.stderr))

def run() -> None:
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(ProductionMode)
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    if not result.wasSuccessful():
        raise AssertionError("production mode tests failed")
    print("OK: explicit production mode (upstream GET-only, local current/ledger, personal writes only)")


if __name__ == "__main__":
    unittest.main()
