"""Samostatný preview server redizajnu (Arbitráž | BetTracker | Administrácia).

Neimportuje scanner ani Inspector hub a nikdy nevolá stávkovky. Zapisuje iba do `--data-dir` (zostatky, stávky, nahlásenia).
Arbitráž je vždy ukážková (arb_mock.py): `/api/arb` produkčného Inspectora NIE JE read-only (revaliduje a zapisuje históriu),
preto sa nikdy neproxuje. Administrácia číta buď ukážkové dáta, alebo (s `--upstream`) iba povolené GET cesty produkčného Inspectora.
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import admin_mock, arb_mock
from .bettracker_store import BetError, BetStore, seed_demo

STATIC = Path(__file__).resolve().parent / "static"
LOCAL_HOSTS = ("127.0.0.1", "localhost", "[::1]")
MAX_POST = 2 * 1024 * 1024
VERSION = "redesign-preview/1"
CONTENT_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8",
                 ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png"}
# Jediné cesty, ktoré sa smú preposlať na produkčný Inspector (čisté GET bez vedľajších účinkov).
UPSTREAM_GET = ("/api/books", "/api/ops", "/api/host", "/api/servers", "/api/quality/history", "/api/bandwidth")
SCENARIOS = ("normal", "empty", "slow", "error")


def _atomic_write(path: Path, data: object) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


class ReviewQueue:
    """Lokálna ukážka Review Queue pre „Toto nie je arbitráž“. V produkcii ide odoslanie na existujúci POST /api/arb/incorrect-match."""

    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()
        self.items: list[dict] = json.loads(path.read_text("utf-8")) if path.exists() else []

    def add(self, key: str, payload: dict) -> dict:
        with self.lock:
            for it in self.items:
                if it["key"] == key and payload.get("episode") == it.get("episode"):
                    return it
            item = {"id": f"imr_{len(self.items) + 1:04d}", "ts": time.time(), "key": key, **payload, "source": "preview"}
            self.items.insert(0, item)
            _atomic_write(self.path, self.items)
            return item

    def keys(self) -> set[str]:
        with self.lock:
            return {i["key"] for i in self.items}

    def clear(self) -> None:
        with self.lock:
            self.items = []
            _atomic_write(self.path, self.items)


class Upstream:
    """Read-only proxy s krátkou cache (produkčný Inspector je CPU-vyťažený; panel nesmie spôsobiť záťaž)."""

    def __init__(self, base: str, ttl: float = 10.0):
        self.base, self.ttl = base.rstrip("/"), ttl
        self.cache: dict[str, tuple[float, int, bytes]] = {}
        self.lock = threading.Lock()

    def get(self, path_qs: str) -> tuple[int, bytes]:
        now = time.time()
        with self.lock:
            hit = self.cache.get(path_qs)
            if hit and now - hit[0] < self.ttl:
                return hit[1], hit[2]
        try:
            with urllib.request.urlopen(urllib.request.Request(self.base + path_qs, method="GET"), timeout=20) as r:
                code, body = r.status, r.read()
        except urllib.error.HTTPError as e:
            code, body = e.code, e.read()
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            code, body = 502, json.dumps({"error": "upstream_unreachable", "message": str(e)}).encode()
        if code == 200:
            with self.lock:
                self.cache[path_qs] = (now, code, body)
        return code, body


class AppState:
    def __init__(self, data_dir: Path, upstream: str | None, seed: bool):
        data_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir = data_dir
        self.store = BetStore(data_dir / "tracker.json")
        if seed and not self.store.snapshot()["bets"]:
            seed_demo(self.store)
        self.review = ReviewQueue(data_dir / "review.json")
        self.upstream = Upstream(upstream) if upstream else None
        self.admin = admin_mock.routes()
        self.t0 = time.time()
        self.base = arb_mock.build(self.t0)
        self.scenario = "normal"
        self.logos = sorted(p.stem for p in (STATIC / "logos").glob("*.*")) if (STATIC / "logos").is_dir() else []

    def opportunities(self, now: float) -> list[dict]:
        """Ceny sú pevné; vek kurzov sa simuluje (každých ~45 s sa kurz znovu potvrdí, okrem zámerne zastaraného riadku)."""
        hidden = self.review.keys()
        out = []
        for row in self.base:
            if row["key"] in hidden:
                continue
            stale = row["legs"][0]["quote_age_sec"] > 100
            legs = []
            for leg in row["legs"]:
                age = leg["quote_age_sec"] + (now - self.t0) if stale else (leg["quote_age_sec"] + (now - self.t0)) % 45
                legs.append({**leg, "quote_age_sec": round(age, 1), "quote_updated_at": now - age, "updated": now - age})
            out.append({**row, "legs": legs, "last_seen": now, "last_check": now - min(l["quote_age_sec"] for l in legs),
                        "checks": row["checks"] + int((now - self.t0) / 9)})
        return out


def make_server(app: AppState, host: str = "127.0.0.1", port: int = 18795) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = VERSION

        def log_message(self, *a):
            pass

        # ------------------------------------------------------------------ pomocníci
        def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8") -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            if body and self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, code: int, data: object) -> None:
            self._send(code, json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str).encode())

        def _host_ok(self) -> bool:
            return (self.headers.get("Host") or "").rsplit(":", 1)[0] in LOCAL_HOSTS

        def _origin_ok(self) -> bool:
            origin = self.headers.get("Origin")
            if not origin:
                return False
            return urlparse(origin).netloc == (self.headers.get("Host") or "")

        def _body(self) -> dict | None:
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return None
            if n > MAX_POST:
                return None
            try:
                data = json.loads(self.rfile.read(n) or b"{}")
            except (ValueError, UnicodeDecodeError):
                return None
            return data if isinstance(data, dict) else None

        def _scenario_gate(self, path: str) -> bool:
            if not path.startswith("/api/app/arb"):
                return False
            if app.scenario == "error":
                self._json(503, {"error": "scenario_error", "message": "Simulovaná chyba servera"})
                return True
            if app.scenario == "slow":
                time.sleep(2.5)
            return False

        # ------------------------------------------------------------------ GET
        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            if not self._host_ok():
                return self._json(403, {"error": "host"})
            url = urlparse(self.path)
            path, q = url.path, {k: v[0] for k, v in parse_qs(url.query).items()}
            now = time.time()
            if path in ("/", "/index.html"):
                return self._send(200, (STATIC / "index.html").read_bytes(), CONTENT_TYPES[".html"])
            if path.startswith("/static/"):
                rel = Path(path[len("/static/"):])
                f = (STATIC / rel).resolve()
                if STATIC.resolve() not in f.parents or not f.is_file() or f.suffix not in CONTENT_TYPES:
                    return self._json(404, {"error": "not_found"})
                return self._send(200, f.read_bytes(), CONTENT_TYPES[f.suffix])
            if path == "/api/app/meta":
                return self._json(200, {"mode": "upstream" if app.upstream else "mock", "upstream": bool(app.upstream), "logos": app.logos,
                                        "now": now, "version": VERSION, "scenario": app.scenario})
            if path == "/api/app/arb":
                if self._scenario_gate(path):
                    return
                rows = [] if app.scenario == "empty" else app.opportunities(now)
                return self._json(200, {"mode": "mock", "now": now, "running": True, "opportunities": rows,
                                        "reported": len(app.review.keys())})
            if path == "/api/app/balances":
                snap = app.store.snapshot()
                return self._json(200, {"balances": snap["balances"], "log": snap.get("log", [])})
            if path == "/api/app/bets":
                return self._json(200, {"bets": app.store.snapshot()["bets"]})
            if path == "/api/app/review":
                return self._json(200, {"items": app.review.items, "mode": "preview"})
            if path == "/preview/bookmaker-page":
                return self._send(200, _mock_page(q.get("book", ""), q.get("event", "")).encode(), CONTENT_TYPES[".html"])
            if path == "/__preview/scenario":
                name = q.get("name", "")
                if name in SCENARIOS:
                    app.scenario = name
                return self._json(200, {"scenario": app.scenario, "available": SCENARIOS})
            if path in UPSTREAM_GET:
                if app.upstream:
                    code, body = app.upstream.get(self.path)
                    return self._send(code, body)
                fn = app.admin.get(path)
                return self._json(200, fn(q)) if fn else self._json(404, {"error": "not_found"})
            return self._json(404, {"error": "not_found"})

        # ------------------------------------------------------------------ POST / PUT
        def _mutating(self):
            if not self._host_ok():
                return None, self._json(403, {"error": "host"})
            if not self._origin_ok():
                return None, self._json(403, {"error": "origin", "message": "Chýba alebo nesedí Origin"})
            body = self._body()
            if body is None:
                return None, self._json(400, {"error": "invalid_json"})
            return body, None

        def do_PUT(self):
            body, err = self._mutating()
            if body is None:
                return
            path = urlparse(self.path).path
            if path.startswith("/api/app/balances/"):
                try:
                    app.store.set_available(path.rsplit("/", 1)[1], body.get("available_eur"), note=body.get("note"))
                except BetError as e:
                    return self._json(e.status, {"error": e.code, "message": str(e), **e.extra})
                snap = app.store.snapshot()
                return self._json(200, {"balances": snap["balances"], "log": snap.get("log", [])})
            return self._json(404, {"error": "not_found"})

        def do_POST(self):
            body, err = self._mutating()
            if body is None:
                return
            path = urlparse(self.path).path
            try:
                if path == "/api/app/bets":
                    bet, created = app.store.add_bet(body)
                    return self._json(201 if created else 200, {"bet": bet, "balances": app.store.balances(), "duplicate": not created})
                parts = path.strip("/").split("/")
                if len(parts) == 5 and parts[:3] == ["api", "app", "bets"] and parts[4] in ("settle", "cancel"):
                    if parts[4] == "settle":
                        return self._json(200, {"bet": app.store.settle(parts[3], body.get("legs"), confirmed=body.get("confirmed") is True), "balances": app.store.balances()})
                    return self._json(200, {"bet": app.store.cancel(parts[3], body.get("reason")), "balances": app.store.balances()})
                if path == "/api/app/review/incorrect":
                    key = str(body.get("key") or "")
                    if not key or not any(r["key"] == key for r in app.base):
                        return self._json(404, {"error": "opportunity_not_found"})
                    item = app.review.add(key, {"reason": str(body.get("reason") or "").strip()[:500] or "operator_incorrect_match",
                                                "episode": body.get("episode"), "snapshot": body.get("snapshot")})
                    return self._json(200, {"ok": True, "item": item})
                if path == "/__preview/reset-reports":
                    app.review.clear()
                    return self._json(200, {"ok": True})
            except BetError as e:
                return self._json(e.status, {"error": e.code, "message": str(e), **e.extra})
            return self._json(404, {"error": "not_found"})

    return ThreadingHTTPServer((host, port), Handler)


def _mock_page(book: str, event: str) -> str:
    esc = lambda s: "".join(c for c in s if c.isalnum() or c in "-_ .")[:60]
    return (f"<!doctype html><meta charset=utf-8><title>Ukážková stránka zápasu</title>"
            "<style>body{font:16px system-ui;background:#0d0e11;color:#f1f2f5;display:grid;place-items:center;height:100vh;margin:0}"
            "div{max-width:480px;padding:28px;border:1px solid #2a2c34;border-radius:16px;background:#16171b}</style>"
            f"<div><h2>Ukážková stránka zápasu</h2><p>Stávkovka: <b>{esc(book)}</b> · zápas <code>{esc(event)}</code></p>"
            "<p>Toto je výhradne mock. V ostrej aplikácii sa otvorí presná URL zápasu, ktorú dodal zdroj; "
            "ak ju zdroj nedodá, tlačidlo je vypnuté.</p></div>")
