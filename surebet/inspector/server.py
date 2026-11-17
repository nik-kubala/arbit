"""HTTP server inšpektora: statické súbory, JSON API a SSE kanál zmien.

Štandardný ThreadingHTTPServer (vlákno na spojenie) – SSE spojenie drží vlastné vlákno a nič sa nebufferuje.
Počúva len na localhoste; Host hlavička musí byť localhost (ochrana pred DNS rebindingom), POST navyše
vyžaduje rovnaký Origin.
"""
from __future__ import annotations

import json
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .arb import ArbSearch
from .hub import Hub

log = logging.getLogger("surebet.inspector")
STATIC = Path(__file__).with_name("static")
FILES = {"/": ("index.html", "text/html; charset=utf-8"), "/app.js": ("app.js", "text/javascript; charset=utf-8"),
         "/app.css": ("app.css", "text/css; charset=utf-8")}
LOCAL_HOSTS = ("127.0.0.1", "localhost", "[::1]")
SSE_WAIT_SEC = 15.0
SSE_BATCH = 500


def _num(q: dict, key: str, default=None, cast=int):
    try:
        return cast(q[key]) if q.get(key) not in (None, "") else default
    except ValueError:
        return default


def make_server(hub: Hub, arb: ArbSearch, host: str = "127.0.0.1", port: int = 8790) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _host_ok(self) -> bool:
            name = (self.headers.get("Host") or "").rsplit(":", 1)[0]
            return name in LOCAL_HOSTS

        def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8",
                  cache: str = "no-store") -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, data) -> None:
            self._send(code, json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str).encode())

        def do_GET(self):
            if not self._host_ok():
                return self._json(403, {"error": "host"})
            url = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            path = url.path
            if path in FILES:
                name, ctype = FILES[path]
                return self._send(200, (STATIC / name).read_bytes(), ctype)
            if path == "/api/books":
                return self._json(200, hub.books())
            if path == "/api/tree":
                if _num(q, "version") == hub.tracker.version:
                    return self._json(200, {"same": True, "version": hub.tracker.version})
                return self._json(200, hub.tree(q.get("bk", "")))
            if path in ("/api/event", "/api/raw"):
                fn = hub.event if path == "/api/event" else hub.raw
                data = fn(q.get("bk", ""), q.get("src", ""), q.get("fid", ""))
                return self._json(200, data) if data is not None else self._json(404, {"error": "unknown_event"})
            if path == "/api/feed":
                kinds = set(q["kinds"].split(",")) if q.get("kinds") else None
                rows = hub.tracker.page(q.get("bk") or None, _num(q, "before"), min(_num(q, "limit", 200), 2000),
                                        kinds, q.get("fid") or None)
                return self._json(200, {"epoch": hub.tracker.epoch, "seq": hub.tracker.seq, "entries": rows})
            if path == "/api/diag":
                return self._json(200, hub.diag(q.get("bk", "")))
            if path == "/api/arb":
                return self._json(200, arb.state())
            if path == "/api/stream":
                return self._stream(q)
            return self._json(404, {"error": "not_found"})

        def do_POST(self):
            origin = self.headers.get("Origin")
            host = self.headers.get("Host") or ""
            if not self._host_ok() or (origin is not None and urlparse(origin).netloc != host):
                return self._json(403, {"error": "origin"})
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(length) or b"{}") if length else {}
            except ValueError:
                return self._json(400, {"error": "json"})
            path = urlparse(self.path).path
            if path == "/api/arb/start":
                try:
                    mp = None if body.get("min_profit") in (None, "") else float(body["min_profit"])
                    stake = None if body.get("stake") in (None, "") else float(body["stake"])
                except (TypeError, ValueError):
                    return self._json(400, {"error": "parametre"})
                if stake is not None and not 0 < stake <= 1e6:
                    return self._json(400, {"error": "vklad"})
                ok, msg = arb.start(mp, stake)
                return self._json(200 if ok else 409, {"ok": ok, "message": msg, "state": arb.state()})
            if path == "/api/arb/stop":
                arb.stop()
                return self._json(200, {"ok": True, "state": arb.state()})
            return self._json(404, {"error": "not_found"})

        def _stream(self, q: dict) -> None:
            """SSE: `hello` (epocha + seq), `entries` (dávky záznamov, id = posledné seq), `gap` (časť záznamov
            vypadla z kanála – klient má dočítať /api/feed), komentár ako ping. Obnova cez Last-Event-ID."""
            bk = q.get("bk") or None
            tr = hub.tracker
            last = self.headers.get("Last-Event-ID") or q.get("after")
            try:
                after = int(last) if last not in (None, "") else tr.seq
            except ValueError:
                after = tr.seq
            if q.get("epoch") and q["epoch"] != tr.epoch:
                after = tr.seq                       # klient pozná iný beh inšpektora: začne od teraz
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            try:
                self._event("hello", {"epoch": tr.epoch, "seq": tr.seq, "after": after}, None)
                while True:
                    rows, lost, upto = tr.since(after, bk, SSE_BATCH)
                    if lost:
                        self._event("gap", {"after": after, "oldest": rows[0]["q"] if rows else upto}, None)
                    after = upto                        # aj záznamy iných stávkoviek posunú kurzor
                    if rows:
                        self._event("entries", rows, after)
                        continue
                    if not tr.wait(after, SSE_WAIT_SEC):
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
                return

        def _event(self, name: str, data, eid) -> None:
            head = f"event: {name}\n" + (f"id: {eid}\n" if eid is not None else "")
            self.wfile.write((head + "data: " + json.dumps(data, ensure_ascii=False, separators=(",", ":"))
                              + "\n\n").encode())
            self.wfile.flush()

    if host not in ("127.0.0.1", "localhost", "::1"):
        raise SystemExit("Inšpektor počúva len na localhoste (bez prihlasovania).")
    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    return server
